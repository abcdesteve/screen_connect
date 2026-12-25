import 'dart:async';
import 'dart:convert';
import 'dart:typed_data';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import 'services/app_logger.dart';
import 'services/input_bridge.dart';
import 'services/ws_client.dart';
import 'ui/screens/connection_screen.dart';
import 'ui/screens/log_screen.dart';
import 'ui/screens/video_screen.dart';
import 'ui/theme.dart';

void main() {
  WidgetsFlutterBinding.ensureInitialized();
  WidgetsBinding.instance.addObserver(session); // lifecycle: lock/unlock
  // Explicitly allow every orientation — on some ROMs (incl. HarmonyOS)
  // rotation only follows if the app declares it; the default system
  // policy may keep the app locked in one orientation.
  SystemChrome.setPreferredOrientations(const [
    DeviceOrientation.portraitUp,
    DeviceOrientation.portraitDown,
    DeviceOrientation.landscapeLeft,
    DeviceOrientation.landscapeRight,
  ]);
  runApp(const ScreenConnectApp());
}

/// 连接模式常量('share' | 'mirror' | 'extend' | 'closed')——全局唯一来源,
/// 避免各处散落字符串字面量。
/// 'closed' = 关闭:平板通知 PC 停掉所有模式(PC 会暂停投屏/清理虚拟屏),
/// 同时本地等同"什么都不做"——解码器停止、剪贴板轮询停止、不期望视频流。
class ConnectMode {
  const ConnectMode._();

  static const String share = 'share';
  static const String mirror = 'mirror';
  static const String extend = 'extend';
  static const String closed = 'closed';
}

class ScreenConnectApp extends StatelessWidget {
  const ScreenConnectApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'ScreenConnect',
      theme: AppTheme.light,
      darkTheme: AppTheme.dark,
      themeMode: ThemeMode.system,
      home: const RootScreen(),
    );
  }
}

/// Global session state shared across screens.
class Session extends ChangeNotifier with WidgetsBindingObserver {
  static const _tag = 'SESSION';

  final WsClient ws = WsClient();
  bool _streamsBound = false;
  // Handshake latch: completed when the server's hello reply arrives.
  // connect() must not return before it — otherwise callers checking
  // session.connected right after connect() race the reply (~50ms late).
  Completer<void>? _helloWait;
  // init decoder failed once: next attempt should first try to recover
  // the still-running native decoder (ping) instead of erroring out.
  bool _videoRestored = false;

  bool connected = false;
  String deviceName = '';
  String mode = ConnectMode.closed; // share | mirror | extend | closed
  String? textureIdStr;
  String? lastError;
  String? decoderError;
  int? _videoW;
  int? _videoH;
  int? _videoFps;
  // Size the live decoder was configured with. A config w/h differing
  // from it requires release + re-init: the native init() is a no-op
  // on a running decoder, so a late size change would otherwise be
  // ignored (black screen / wrong aspect in extend mode).
  int? _decoderW;
  int? _decoderH;

  // ---- video diagnostic counters (black-screen triage) ----
  int _videoFramesReceived = 0; // binary frames arriving from the PC
  int _videoDropped = 0; // frames not fed to the decoder (error / wrong mode)
  int _lastFrameSize = 0;
  DateTime _lastVideoStat = DateTime.fromMillisecondsSinceEpoch(0);
  DateTime _lastDropLog = DateTime.fromMillisecondsSinceEpoch(0);
  bool _firstFrameFedLogged = false;

  // Share-mode clipboard sync with the PC:
  // - 'clipboard' WS messages from the PC write the Android clipboard.
  // - a 2s poll pushes Android clipboard changes up as 'clipboard'.
  static const _orientationChannel = MethodChannel('screenconnect/orientation');
  static const _clipboardChannel = MethodChannel('screenconnect/clipboard');
  Timer? _clipboardPoll;
  String? _lastClipboard; // null until the first poll (first read only records)

  /// Stream (video) size, for aspect-fit rendering. Null before 'config'.
  int? get videoW => _videoW;
  int? get videoH => _videoH;

  /// Start/stop the native HEVC decoder as mode transitions in/out of
  /// streaming (mirror/extend). 'hello' carries the stream size.
  Future<void> _syncDecoder() async {
    // Only mirror/extend stream; 'closed' must NOT init (and must stop) the
    // decoder, so it is excluded explicitly rather than "not share".
    final shouldStream =
        (mode == ConnectMode.mirror || mode == ConnectMode.extend) &&
        _videoW != null &&
        _videoH != null;
    final hasDecoder = textureIdStr != null;
    if (shouldStream && !hasDecoder) {
      await _initDecoder();
    } else if (shouldStream &&
        hasDecoder &&
        (_videoW != _decoderW || _videoH != _decoderH)) {
      // The PC pushed a new capture size while the decoder is still
      // running (e.g. the extension display was re-created at another
      // resolution). The native side ignores init() on a live decoder,
      // so tear it down and rebuild it for the new size.
      AppLogger.instance.info(_tag, 'syncDecoder: rebuild',
          '$_decoderW x $_decoderH -> ${_videoW} x ${_videoH} mode=$mode');
      textureIdStr = null;
      _decoderW = null;
      _decoderH = null;
      await _releaseDecoder();
      await _initDecoder();
    } else if (!shouldStream && hasDecoder) {
      textureIdStr = null;
      _decoderW = null;
      _decoderH = null;
      _firstFrameFedLogged = false;
      await _releaseDecoder();
    } else {
      AppLogger.instance.debug(_tag, 'syncDecoder: skip',
          'shouldStream=$shouldStream hasDecoder=$hasDecoder');
    }
    notifyListeners();
  }

  /// (Re)create the decoder for the current _videoW/_videoH.
  Future<void> _initDecoder() async {
    AppLogger.instance.info(_tag, 'syncDecoder: init',
        '${_videoW}x$_videoH mode=$mode');
    try {
      // Probe the media channel first: distinguishes "native handler
      // missing" (MissingPluginException) from decoder init failure.
      // ping reports the live texture id (Long) or null.
      final alive = await InputBridge.pingMediaChannel();
      if (alive == null) {
        decoderError = 'screenconnect/media 通道无响应（ping 失败）';
        AppLogger.instance.error(_tag, 'decoder probe failed',
            'media channel unreachable');
        notifyListeners();
        return;
      }
      final id = await InputBridge.initDecoder(_videoW!, _videoH!,
          fps: _videoFps ?? 60);
      textureIdStr = id == null ? null : id.toString();
      if (textureIdStr == null && !_videoRestored) {
        // init "failed" (-1): the native decoder may still be alive
        // with a dead SurfaceTexture (screen was off while mirroring).
        // Adopt the live texture if the native side offers one; only
        // surface an error when nothing can be recovered.
        _videoRestored = true;
        final liveId = await InputBridge.restoreDecoder(_videoW!, _videoH!,
            fps: _videoFps ?? 60);
        textureIdStr = liveId == null ? null : liveId.toString();
        AppLogger.instance.info(_tag, 'syncDecoder: restored',
            'adopted live texture=$textureIdStr');
      }
      if (textureIdStr != null) {
        _videoRestored = false;
        decoderError = null;
        _decoderW = _videoW;
        _decoderH = _videoH;
        _firstFrameFedLogged = false; // next frame fed is a "first" again
        AppLogger.instance.ok(_tag, 'syncDecoder: init ok',
            'textureId=$textureIdStr');
      } else {
        decoderError = '视频解码器初始化失败（init 返回 -1）';
        AppLogger.instance.error(_tag, 'syncDecoder: init failed',
            decoderError!);
      }
    } catch (e) {
      textureIdStr = null;
      _decoderW = null;
      _decoderH = null;
      decoderError = '${e.runtimeType}: $e';
      AppLogger.instance.error(_tag, 'syncDecoder: init failed',
          decoderError!);
    }
  }

  Future<void> _releaseDecoder() async {
    AppLogger.instance.info(_tag, 'syncDecoder: release',
        'was=$textureIdStr');
    try {
      await InputBridge.releaseDecoder();
      AppLogger.instance.ok(_tag, 'syncDecoder: release ok');
    } catch (e) {
      AppLogger.instance.error(_tag, 'syncDecoder: release failed',
          '${e.runtimeType}: $e');
    }
  }

  // ---- app lifecycle: screen off kills the SurfaceTexture -----------------
  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.paused) {
      // The SurfaceTexture dies with the activity window. Release the
      // decoder proactively so it cannot wedge; the socket is untouched
      // and the PC keeps streaming. Re-created on resume.
      if ((mode == ConnectMode.mirror || mode == ConnectMode.extend) &&
          textureIdStr != null) {
        AppLogger.instance.info(_tag, 'lifecycle paused',
            'release decoder before SurfaceTexture dies');
        textureIdStr = null;
        _syncDecoder();
      }
    } else if (state == AppLifecycleState.resumed) {
      // Re-create the decoder if it was released on pause (or if an
      // earlier init failed and nothing was recovered yet).
      if (connected &&
          (mode == ConnectMode.mirror || mode == ConnectMode.extend) &&
          textureIdStr == null) {
        AppLogger.instance.info(_tag, 'lifecycle resumed', 're-init decoder');
        _syncDecoder();
      }
    }
  }

  void bindStreams() {
    if (_streamsBound) return;
    _streamsBound = true;
    // Android MotionEvents (finger/pen/mouse incl. MPencil2) -> PC.
    // Only meaningful in mirror/extend; in share mode the tablet input
    // stays local to Android.
    InputBridge.bindPenStream((json) {
      // share/closed: tablet input stays local to Android.
      if (mode == ConnectMode.mirror || mode == ConnectMode.extend) {
        final data = jsonDecode(json) as Map<String, dynamic>;
        ws.sendJson({'t': 'input', 'events': data['events']});
      }
    });
    ws.jsonStream.listen((json) {
      final data = jsonDecode(json) as Map<String, dynamic>;
      switch (data['t']) {
        case 'hello':
          deviceName = data['name']?.toString() ?? '';
          connected = true;
          // NB: hello's w/h echo the tablet's own dims (server side
          // echoes what we sent); the real stream size arrives via
          // 'config' — do NOT init the decoder from hello.
          AppLogger.instance.ok(_tag, 'connected', 'device=$deviceName');
          _helloWait?.complete();
          _syncDecoder();
        case 'config':
          final m = data['mode']?.toString();
          if (m != null && m.isNotEmpty && m != mode) {
            AppLogger.instance.info(_tag, 'mode changed', '$mode -> $m');
            mode = m;
            // Clipboard sync runs only in share mode: start/stop with it.
            _syncClipboardPoll();
          }
          // Real stream size (PC capture area); hello only echoes the
          // tablet's own dims, so decoder init must wait for this.
          final sw = (data['w'] as num?)?.toInt();
          final sh = (data['h'] as num?)?.toInt();
          if (sw != null && sh != null && (sw != _videoW || sh != _videoH)) {
            AppLogger.instance.info(_tag, 'video size', '$_videoW x $_videoH -> $sw x $sh');
            _videoW = sw;
            _videoH = sh;
          }
          // Live server fps drives decoder pacing (operating rate +
          // synthesized pts spacing on the native side).
          final fps = (data['fps'] as num?)?.toInt();
          // Full config dump: mode/w/h/fps + decoder state, so a wrong
          // or missing size from the PC is visible in one line.
          AppLogger.instance.info(_tag, 'config received',
              'mode=${m ?? mode} w=$sw h=$sh fps=$fps prev=${_videoW}x$_videoH '
              'decoder=${_decoderW}x$_decoderH textureId=$textureIdStr');
          _videoFps = fps;
          _syncDecoder();
        case 'cross':
          // PC cursor crossed onto the tablet (share mode)
          _handleCross(data);
        case 'vmouse':
          // PC mouse move on the tablet (normalized 0..1)
          InputBridge.showCursor(
              (data['x'] as num?)?.toDouble() ?? 0,
              (data['y'] as num?)?.toDouble() ?? 0);
        case 'vclick':
          // PC mouse button on the tablet
          if (data['down'] == true) {
            InputBridge.press((data['x'] as num?)?.toDouble() ?? 0,
                (data['y'] as num?)?.toDouble() ?? 0);
          }
        case 'vwheel':
          InputBridge.scroll((data['dy'] as num?)?.toInt() ?? 0);
        case 'vkey':
          // PC keyboard on the tablet: text via IME, special keys skipped
          final text = data['text']?.toString() ?? '';
          if (text.isNotEmpty) {
            InputBridge.imeCommit(text);
          }
        case 'clipboard':
          // PC clipboard changed -> mirror it onto the Android clipboard.
          _writeAndroidClipboard(data['text']?.toString() ?? '');
        case 'error':
          lastError = data['msg']?.toString();
          AppLogger.instance.warn(_tag, 'server error', lastError ?? '');
        case 'stats':
        case 'ping':
        case 'start':
        case 'stop':
          break;
      }
    }, onError: (Object e) {
      lastError = e.toString();
      connected = false;
      _helloWait?.completeError(e);
      AppLogger.instance.error(_tag, 'jsonStream error', '${e.runtimeType}: $e');
      notifyListeners();
    });

    // Android screen rotation -> report the new resolution to the PC.
    // Native side invokes 'changed' with {w, h} already swapped on
    // rotation (onConfigurationChanged + displayMetrics).
    _orientationChannel.setMethodCallHandler((MethodCall call) {
      if (call.method == 'changed' && call.arguments is Map) {
        final args = call.arguments as Map;
        final w = (args['w'] as num?)?.toInt();
        final h = (args['h'] as num?)?.toInt();
        if (w != null && h != null && w > 0 && h > 0) {
          ws.sendJson({'t': 'rotate', 'w': w, 'h': h});
          AppLogger.instance.debug(_tag, 'orientation changed', '${w}x$h');
        }
      }
      return Future.value();
    });

    ws.videoStream.listen((Uint8List frame) {
      _videoFramesReceived++;
      _lastFrameSize = frame.length;
      if (decoderError != null) {
        // stop spamming a dead channel, but keep a throttled tally so
        // "PC keeps sending, we refuse to feed" is visible.
        _videoDropped++;
        _logVideoDropped('decoderError=$decoderError');
        return;
      }
      // After a 'closed' switch the PC stops streaming, but frames may
      // still be in flight: don't feed a decoder that 'closed' released.
      if (mode != ConnectMode.mirror && mode != ConnectMode.extend) {
        _videoDropped++;
        _logVideoDropped('mode=$mode (decoder not streaming)');
        return;
      }
      // The PC pump prefixes every access unit with a 16-byte wire
      // header (MAGIC 0x53534331, size, w, h, seq). Strip it before
      // feeding MediaCodec, which expects raw Annex-B only.
      const magic = 0x53534331;
      var payload = frame;
      if (frame.length >= 16) {
        final m = frame[0] | (frame[1] << 8) | (frame[2] << 16) | (frame[3] << 24);
        if (m == magic) payload = frame.sublist(16);
      }
      // First frame actually fed after a decoder init/restore: pairs with
      // the native "FIRST FRAME RENDERED" line to split
      // "no data from PC" vs "decode/render failure".
      if (!_firstFrameFedLogged && textureIdStr != null) {
        _firstFrameFedLogged = true;
        AppLogger.instance.info(_tag, 'FIRST VIDEO FRAME FED',
            '${frame.length}B (wire header stripped) expected=${_videoW}x$_videoH '
            'textureId=$textureIdStr');
      }
      InputBridge.feedFrame(payload).catchError((Object e) {
        decoderError = '${e.runtimeType}: $e';
        AppLogger.instance.error(_tag, 'feedFrame failed', decoderError!);
        notifyListeners();
      });
      // 1/s summary: received vs dropped, last frame size, expected size.
      final now = DateTime.now();
      if (now.difference(_lastVideoStat).inMilliseconds >= 1000) {
        _lastVideoStat = now;
        AppLogger.instance.debug(_tag, 'video stat',
            'recv=$_videoFramesReceived dropped=$_videoDropped last=${_lastFrameSize}B '
            'mode=$mode expected=${_videoW}x$_videoH textureId=$textureIdStr');
      }
    });
    // Mid-stream drop: the socket died after a successful handshake.
    // Without this the UI would stay "已连接" forever (m02502).
    ws.closedStream.listen((_) {
      if (!connected) return;  // connect()'s internal disconnect() already cleared
      connected = false;
      mode = ConnectMode.share;
      _stopClipboardPoll();
      AppLogger.instance.error(_tag, 'connection lost',
          'socket dropped after handshake');
      _syncDecoder();
      notifyListeners();
    }, onError: (Object e) {
      AppLogger.instance.error(_tag, 'closedStream error',
          '${e.runtimeType}: $e');
    });
    AppLogger.instance.info(_tag, 'streams bound',
        'penEvents -> WS input, video -> MediaCodec, mode=$mode');
  }

  /// Throttled warning for frames received but NOT fed to the decoder
  /// (decoder error / wrong mode). One line per 5 s at most.
  void _logVideoDropped(String reason) {
    final now = DateTime.now();
    if (now.difference(_lastDropLog).inMilliseconds < 5000) return;
    _lastDropLog = now;
    AppLogger.instance.warn(_tag, 'video frames received but not fed',
        'recv=$_videoFramesReceived dropped=$_videoDropped last=${_lastFrameSize}B reason=$reason '
        'mode=$mode textureId=$textureIdStr');
  }

  void _handleCross(Map<String, dynamic> data) {
    final to = data['to']?.toString() ?? 'pc';
    if (to == 'tablet') {
      // cursor landed on the tablet: show overlay + grab input focus
      InputBridge.showOverlay();
      AppLogger.instance.debug(_tag, 'cross -> tablet (overlay shown)');
    } else {
      InputBridge.hideOverlay();
      AppLogger.instance.debug(_tag, 'cross -> pc (overlay hidden)');
    }
  }

  Future<void> connect(String uri, {Duration? timeout}) async {
    AppLogger.instance.info(_tag, 'connect start', 'uri=$uri');
    lastError = null;
    _helloWait = Completer<void>();
    try {
      await ws.connect(uri, timeout: timeout);
    } catch (e) {
      _helloWait = null;
      connected = false;
      AppLogger.instance.error(_tag, 'connect failed', '${e.runtimeType}: $e');
      rethrow;
    }
    await ws.sendJson({
      't': 'hello',
      'name': 'tablet',
      'model': 'android',
    });
    bindStreams();
    // Block until the PC's hello reply arrives: session.connected (and the
    // caller's success branch) is only valid once it has.
    try {
      await _helloWait!.future.timeout(const Duration(seconds: 5));
    } on TimeoutException {
      _helloWait = null;
      AppLogger.instance.error(_tag, 'connect failed',
          'handshake timeout: no hello reply from PC ($uri)');
      rethrow;
    }
    _helloWait = null;
    // Clipboard sync is active while connected in share mode.
    _syncClipboardPoll();
    AppLogger.instance.ok(_tag, 'connect handshake done', 'mode=$mode');
  }

  Future<void> disconnect() async {
    if (mode != ConnectMode.share) {
      AppLogger.instance.info(_tag, 'mode reset', '$mode -> share');
    }
    // 关掉所有模式：虚拟光标覆盖层 -> 解码器 -> WS -> 状态复位。
    InputBridge.hideCursor();
    _stopClipboardPoll();
    mode = ConnectMode.share;
    await _syncDecoder();
    await ws.disconnect();
    connected = false;
    // Release the video screen's one-time auto-rotation back to free
    // rotation so the home page follows the sensor again.
    await SystemChrome.setPreferredOrientations(const [
      DeviceOrientation.portraitUp,
      DeviceOrientation.portraitDown,
      DeviceOrientation.landscapeLeft,
      DeviceOrientation.landscapeRight,
    ]);
    AppLogger.instance.info(_tag, 'disconnected', 'mode=share');
    notifyListeners();
  }

  @override
  void dispose() {
    _stopClipboardPoll();
    ws.disconnect();
    super.dispose();
  }

  // ---- share-mode clipboard sync ---------------------------------------

  /// Write text received from the PC onto the Android clipboard.
  void _writeAndroidClipboard(String text) {
    _clipboardChannel.invokeMethod('set', {'text': text})
        .catchError((Object e) {
      AppLogger.instance.error(_tag, 'clipboard set failed',
          '${e.runtimeType}: $e');
    });
  }

  /// Start the 2s poll only while connected in share mode, else stop.
  void _syncClipboardPoll() {
    if (connected && mode == ConnectMode.share) {
      _startClipboardPoll();
    } else {
      _stopClipboardPoll();
    }
  }

  void _startClipboardPoll() {
    if (_clipboardPoll != null) return;
    AppLogger.instance.debug(_tag, 'clipboard poll started', '2s');
    _clipboardPoll = Timer.periodic(const Duration(seconds: 2),
        (_) => _pollClipboard());
  }

  void _stopClipboardPoll() {
    _clipboardPoll?.cancel();
    _clipboardPoll = null;
  }

  /// Read the Android clipboard and push changes up to the PC.
  /// The first read only records the baseline (no unsolicited push on
  /// connect — the PC keeps its own clipboard).
  void _pollClipboard() {
    if (!connected || mode != ConnectMode.share) return;
    _clipboardChannel.invokeMethod('get').then((Object? text) {
      final t = text?.toString() ?? '';
      final firstRead = _lastClipboard == null;
      final changed = !firstRead && _lastClipboard != t;
      _lastClipboard = t;
      if (changed) {
        ws.sendJson({'t': 'clipboard', 'text': t});
      }
    }).catchError((Object e) {
      AppLogger.instance.debug(_tag, 'clipboard get failed',
          '${e.runtimeType}: $e');
    });
  }
}

final session = Session();

/// Root widget switching between connection, log and video surfaces.
class RootScreen extends StatefulWidget {
  const RootScreen({super.key});

  @override
  State<RootScreen> createState() => _RootScreenState();
}

class _RootScreenState extends State<RootScreen> {
  // 0 = 连接页,1 = 日志页(底部导航独立页)。
  // 两页都常驻在 IndexedStack 中,切回时保留各自状态。
  // 日志不再以"子页面"压栈/同层覆盖呈现,而是由底部导航切换。
  int _tabIndex = 0;

  @override
  Widget build(BuildContext context) {
    return ListenableBuilder(
      listenable: session,
      builder: (context, _) {
        // 镜像/拓展模式:视频页保持全屏,底部导航让位给画面。
        // 'closed' 不再投屏(解码器已释放),回到连接页即可。
        if (session.connected &&
            (session.mode == ConnectMode.mirror ||
                session.mode == ConnectMode.extend)) {
          return const VideoScreen();
        }
        return Scaffold(
          body: IndexedStack(
            index: _tabIndex,
            children: const [
              ConnectionScreen(),
              LogScreen(),
            ],
          ),
          bottomNavigationBar: NavigationBar(
            selectedIndex: _tabIndex,
            onDestinationSelected: (i) => setState(() => _tabIndex = i),
            destinations: const [
              NavigationDestination(
                icon: Icon(Icons.link_outlined),
                selectedIcon: Icon(Icons.link),
                label: '连接',
              ),
              NavigationDestination(
                icon: Icon(Icons.list_alt_outlined),
                selectedIcon: Icon(Icons.list_alt),
                label: '日志',
              ),
            ],
          ),
        );
      },
    );
  }
}