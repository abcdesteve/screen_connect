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
import 'ui/screens/settings_screen.dart';
import 'ui/screens/video_screen.dart';
import 'ui/theme.dart';

void main() {
  WidgetsFlutterBinding.ensureInitialized();
  WidgetsBinding.instance.addObserver(session);
  InputBridge.bindNativeLogs();
  // Allow full 4-way auto-rotation across the entire app (incl. VideoScreen)!
  SystemChrome.setPreferredOrientations(const [
    DeviceOrientation.portraitUp,
    DeviceOrientation.portraitDown,
    DeviceOrientation.landscapeLeft,
    DeviceOrientation.landscapeRight,
  ]);
  runApp(const ScreenConnectApp());
}

/// 5 collaboration modes synchronized bidirectionally with PC.
class ConnectMode {
  const ConnectMode._();

  static const String closed = 'closed';
  static const String phoneMirror = 'phone_mirror';
  static const String pcMirror = 'pc_mirror';
  static const String extend = 'extend';
  static const String share = 'share';

  static String normalize(String? raw) {
    if (raw == 'mirror') return pcMirror;
    return switch (raw) {
      phoneMirror || pcMirror || extend || share || closed => raw!,
      _ => closed,
    };
  }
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

/// Global session state managing:
///  - WebSocket control channel to PC (:8765)
///  - Dual streaming protocols (RDP + Moonlight) via StreamEngineManager
///  - 5 modes (closed / phone_mirror / pc_mirror / extend / share)
///  - Share Mode floating PC windows (`0x53535731` binary packets) + cursor + IME
///  - Global deduplicated bidirectional clipboard (all active modes)
///  - Background-safe auto-rotation reporting -> PC VDD synchronous rotation
class Session extends ChangeNotifier with WidgetsBindingObserver {
  static const _tag = 'SESSION';
  static const int _magicShareWin = 0x53535731; // "SSW1"

  final WsClient ws = WsClient();
  bool _streamsBound = false;
  Completer<void>? _helloWait;

  bool connected = false;
  String connectedHost = '127.0.0.1';
  String deviceName = '';
  String mode = ConnectMode.closed;
  int? textureId;
  bool streamReady = false;
  String? lastError;
  String? streamError;
  String streamStage = '';
  String? moonlightPin;

  // Streaming parameters synced bidirectionally with PC
  String protocol = 'rdp'; // 'rdp' | 'moonlight'
  String codec = 'hevc';
  int fps = 60;
  int bitrateKbps = 12000;
  String resolutionTier = 'native'; // native | 360p | 540p | 720p | 1080p | 1440p | 2160p
  double scale = 1.0;
  String imeMode = 'android';
  String phoneMirrorSource = 'auto'; // 'auto' | 'scrcpy' | 'android_cast'
  bool phoneCastRunning = false;
  int rdpPort = 3390;
  int moonlightHttpPort = 47989;
  int moonlightHttpsPort = 47984;

  // Current stream dimensions & live stats
  int? videoW;
  int? videoH;
  int liveFps = 0;
  Map<String, dynamic>? _activeStreamSpec;

  // Clipboard sync state (active whenever connected && mode != closed)
  Timer? _clipboardPoll;
  String _lastClipHash = '';
  int _clipSeq = 0;

  bool get isStreamingMode =>
      mode == ConnectMode.pcMirror || mode == ConnectMode.extend;

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.resumed && connected && mode != ConnectMode.closed) {
      // Catch-up clipboard check when returning to foreground
      _pollClipboardOnce();
    }
  }

  void bindStreams() {
    if (_streamsBound) return;
    _streamsBound = true;
    InputBridge.bindNativeLogs();

    // 1. Stylus / touch -> PC Windows Ink (PC Mirror & Extend modes)
    InputBridge.bindPenStream((json) {
      if (connected && isStreamingMode) {
        final data = jsonDecode(json) as Map<String, dynamic>;
        ws.sendJson({'t': 'input', 'events': data['events']});
      }
    });

    // 2. Native RDP / Moonlight engine events
    InputBridge.bindStreamEvents((ev) {
      final type = ev['type']?.toString() ?? '';
      switch (type) {
        case 'connected':
          streamError = null;
          streamReady = true;
          streamStage = '已连接';
          videoW = (ev['w'] as num?)?.toInt() ?? videoW;
          videoH = (ev['h'] as num?)?.toInt() ?? videoH;
          AppLogger.instance.ok(_tag, 'stream connected', '${ev['protocol']} ${videoW}x$videoH');
          notifyListeners();
        case 'stage':
          streamStage = ev['stage']?.toString() ?? '';
          notifyListeners();
        case 'stats':
          final wasReady = streamReady;
          final prevFps = liveFps;
          streamReady = true;
          liveFps = (ev['fps'] as num?)?.toInt() ?? liveFps;
          final nw = (ev['w'] as num?)?.toInt();
          final nh = (ev['h'] as num?)?.toInt();
          var changed = !wasReady || liveFps != prevFps;
          if (nw != null && nh != null && (nw != videoW || nh != videoH)) {
            videoW = nw;
            videoH = nh;
            changed = true;
          }
          if (changed) {
            notifyListeners();
          }
          if (connected) {
            ws.sendJson({'t': 'stats', 'fps': liveFps, 'rtt': 0, 'drop': 0});
          }
        case 'moonlight_pin':
          moonlightPin = ev['pin']?.toString();
          AppLogger.instance.info(_tag, 'Moonlight PIN', 'pin=$moonlightPin');
          if (connected && moonlightPin != null) {
            ws.sendJson({'t': 'moonlight_pin', 'pin': moonlightPin, 'name': 'ScreenConnect-Android'});
          }
          notifyListeners();
        case 'error':
          streamError = ev['msg']?.toString() ?? '串流错误';
          AppLogger.instance.error(_tag, 'stream error', streamError!);
          notifyListeners();
        case 'disconnected':
          AppLogger.instance.warn(_tag, 'stream disconnected', '${ev['reason']}');
      }
    });

    // 3. Background-safe auto-rotation -> PC (syncs Parsec VDD in Extend & Share!)
    InputBridge.bindOrientationChannel((w, h, rotation) {
      AppLogger.instance.info(_tag, 'orientation changed', '${w}x$h rot=$rotation');
      if (connected) {
        ws.sendJson({'t': 'rotate', 'w': w, 'h': h, 'rotation': rotation});
      }
    });

    // 4. Share Mode floating PC window reverse touches -> PC
    InputBridge.bindShareOverlayInput((ev) {
      if (connected && mode == ConnectMode.share) {
        ws.sendJson({'t': 'share_win_input', ...ev});
      }
    });

    // 5. Android editable text focus + current text -> PC (keyboard routing in Share Mode)
    InputBridge.bindFocusChannel((editable, text) {
      if (connected && mode == ConnectMode.share) {
        ws.sendJson({'t': 'focus', 'editable': editable, 'text': text});
      }
    });

    // 6. Native clipboard listener -> PC (deduplicated, all active modes)
    InputBridge.bindClipboardChannel((text, hash) {
      if (connected && mode != ConnectMode.closed && hash != _lastClipHash) {
        _lastClipHash = hash;
        _clipSeq++;
        ws.sendJson({'t': 'clipboard', 'text': text, 'hash': hash, 'seq': _clipSeq});
      }
    });

    // 6b. Native Android Phone Cast frames & state (MediaProjection single-app / full-screen)
    InputBridge.bindPhoneCastFrames((Uint8List pkt) {
      if (connected && mode == ConnectMode.phoneMirror) {
        ws.sendBinary(pkt);
      }
    });
    InputBridge.bindPhoneCastState((Map<String, dynamic> ev) {
      final st = ev['state']?.toString() ?? '';
      if (st == 'started') {
        phoneCastRunning = true;
      } else if (st == 'stopped' || st == 'denied' || st == 'error') {
        phoneCastRunning = false;
      }
      AppLogger.instance.info(_tag, 'phoneCast state', '$ev');
      if (connected) {
        ws.sendJson({'t': 'phone_cast_state', ...ev});
      }
      notifyListeners();
    });

    // 7. WebSocket JSON messages from PC
    ws.jsonStream.listen(
      (raw) => _handleJson(jsonDecode(raw) as Map<String, dynamic>),
      onError: (Object e) {
        lastError = e.toString();
        connected = false;
        _helloWait?.completeError(e);
        AppLogger.instance.error(_tag, 'ws json error', '$e');
        notifyListeners();
      },
    );

    // 8. WebSocket Binary frames (Share Mode floating PC window JPEGs: MAGIC_SHARE_WIN)
    ws.videoStream.listen((Uint8List pkt) {
      if (pkt.length < 20) return;
      final bd = ByteData.sublistView(pkt);
      final magic = bd.getUint32(0, Endian.little);
      if (magic == _magicShareWin && mode == ConnectMode.share) {
        final winId = bd.getUint64(4, Endian.little);
        final payloadLen = bd.getUint32(16, Endian.little);
        if (20 + payloadLen <= pkt.length) {
          final jpeg = Uint8List.sublistView(pkt, 20, 20 + payloadLen);
          InputBridge.pushShareWindowFrame(winId, jpeg);
        }
      }
    });

    // 9. Socket close cleanup
    ws.closedStream.listen((_) async {
      if (!connected) return;
      AppLogger.instance.error(_tag, 'connection lost', 'socket closed');
      await _cleanupLocalMode();
      connected = false;
      mode = ConnectMode.closed;
      notifyListeners();
    });
  }

  Future<void> _handleJson(Map<String, dynamic> data) async {
    switch (data['t']) {
      case 'hello':
        deviceName = data['name']?.toString() ?? 'PC';
        connected = true;
        AppLogger.instance.ok(_tag, 'connected', 'host=$connectedHost device=$deviceName');
        _helloWait?.complete();
        notifyListeners();

      case 'config':
        _applyStreamParamsFromWire(data);
        final prevMode = mode;
        final newMode = ConnectMode.normalize(data['mode']?.toString());
        final modeChanged = newMode != prevMode;
        if (modeChanged) {
          AppLogger.instance.info(_tag, 'mode changed', '$prevMode -> $newMode');
          mode = newMode;
          notifyListeners();
          try {
            await _onModeTransition(prevMode, newMode);
          } catch (e) {
            AppLogger.instance.warn(_tag, 'mode transition warning', '$e');
          }
        }
        _syncClipboardPoll();

        final stream = data['stream'];
        if (isStreamingMode && stream is Map) {
          await _startOrUpdateNativeStream(Map<String, dynamic>.from(stream));
        } else if (!isStreamingMode && textureId != null) {
          await _stopNativeStream();
        }
        notifyListeners();

      case 'stream_params':
        _applyStreamParamsFromWire(data);
        notifyListeners();

      case 'share_windows':
        if (mode == ConnectMode.share) {
          final list = (data['windows'] as List?) ?? const [];
          await InputBridge.updateShareWindows(list);
        }

      case 'cross':
        final to = data['to']?.toString() ?? 'pc';
        if (to == 'tablet') {
          InputBridge.showOverlay();
        } else {
          InputBridge.hideOverlay();
        }

      case 'vmouse':
        InputBridge.showCursor(
          (data['x'] as num?)?.toDouble() ?? 0.0,
          (data['y'] as num?)?.toDouble() ?? 0.0,
        );

      case 'vclick':
        if (data['down'] == true) {
          final btn = (data['btn'] as num?)?.toInt() ?? 0;
          if (btn == 2) {
            final ok = await InputBridge.navAction('back');
            if (!ok) ws.sendJson({'t': 'inject_fallback', 'kind': 'nav', 'action': 'back'});
          } else if (btn == 1) {
            final ok = await InputBridge.navAction('home');
            if (!ok) ws.sendJson({'t': 'inject_fallback', 'kind': 'nav', 'action': 'home'});
          } else {
            final x = (data['x'] as num?)?.toDouble() ?? 0.0;
            final y = (data['y'] as num?)?.toDouble() ?? 0.0;
            final ok = await InputBridge.press(x, y);
            if (!ok) ws.sendJson({'t': 'inject_fallback', 'kind': 'tap', 'x': x, 'y': y});
          }
        }

      case 'vlongpress':
        final x = (data['x'] as num?)?.toDouble() ?? 0.0;
        final y = (data['y'] as num?)?.toDouble() ?? 0.0;
        final dur = (data['durationMs'] as num?)?.toInt() ?? 600;
        final ok = await InputBridge.longPress(x, y, durationMs: dur);
        if (!ok) {
          ws.sendJson({'t': 'inject_fallback', 'kind': 'longpress', 'x': x, 'y': y, 'durationMs': dur});
        }

      case 'vdrag':
        final x0 = (data['x0'] as num?)?.toDouble() ?? 0.0;
        final y0 = (data['y0'] as num?)?.toDouble() ?? 0.0;
        final x1 = (data['x1'] as num?)?.toDouble() ?? 0.0;
        final y1 = (data['y1'] as num?)?.toDouble() ?? 0.0;
        final dur = (data['durationMs'] as num?)?.toInt() ?? 160;
        final ok = await InputBridge.drag(
          x0,
          y0,
          x1,
          y1,
          points: data['points'] as List<dynamic>?,
          durationMs: dur,
        );
        if (!ok) {
          ws.sendJson({
            't': 'inject_fallback',
            'kind': 'drag',
            'x0': x0,
            'y0': y0,
            'x1': x1,
            'y1': y1,
            'durationMs': dur,
          });
        }

      case 'vwheel':
        if (data.containsKey('x') && data.containsKey('y')) {
          InputBridge.scrollAt(
            (data['x'] as num?)?.toDouble() ?? 0.5,
            (data['y'] as num?)?.toDouble() ?? 0.5,
            (data['dx'] as num?)?.toDouble() ?? 0.0,
            (data['dy'] as num?)?.toDouble() ?? 0.0,
          );
        } else {
          InputBridge.scroll((data['dy'] as num?)?.toInt() ?? 0);
        }

      case 'vnav':
        final action = data['action']?.toString() ?? '';
        if (action.isNotEmpty) {
          final ok = await InputBridge.navAction(action);
          if (!ok) ws.sendJson({'t': 'inject_fallback', 'kind': 'nav', 'action': action});
        }

      case 'phone_cast':
        final action = data['action']?.toString() ?? '';
        if (action == 'start') {
          await InputBridge.startPhoneCast(
            bitrateMbps: (data['bitrateMbps'] as num?)?.toInt() ?? 8,
            maxFps: (data['maxFps'] as num?)?.toInt() ?? 60,
            maxSize: (data['maxSize'] as num?)?.toInt() ?? 1920,
          );
        } else if (action == 'stop') {
          phoneCastRunning = false;
          await InputBridge.stopPhoneCast();
          notifyListeners();
        }

      case 'vkey':
        final text = data['text']?.toString() ?? '';
        final name = data['name']?.toString() ?? '';
        if (text.isNotEmpty) {
          InputBridge.imeCommit(text);
        } else if (name.isNotEmpty) {
          InputBridge.imeSpecialKey(name);
        }

      case 'clipboard':
        if (mode != ConnectMode.closed) {
          final text = data['text']?.toString() ?? '';
          final hash = data['hash']?.toString() ?? '';
          if (text.isNotEmpty && hash != _lastClipHash) {
            _lastClipHash = hash;
            await InputBridge.setClipboard(text, hash: hash);
            ws.sendJson({'t': 'clipboard_ack', 'hash': hash, 'seq': data['seq'] ?? 0});
          }
        }

      case 'moonlight_pin_result':
        if (data['ok'] == true) {
          moonlightPin = null;
          AppLogger.instance.ok(_tag, 'Moonlight paired', 'PIN approved by PC');
          notifyListeners();
        }

      case 'error':
        lastError = data['msg']?.toString();
        AppLogger.instance.warn(_tag, 'server error', lastError ?? '');
        notifyListeners();
    }
  }

  void _applyStreamParamsFromWire(Map<String, dynamic> data) {
    if (data['protocol'] is String) protocol = data['protocol'] as String;
    if (data['codec'] is String) codec = data['codec'] as String;
    if (data['fps'] is num) fps = (data['fps'] as num).toInt();
    if (data['bitrateKbps'] is num) bitrateKbps = (data['bitrateKbps'] as num).toInt();
    if (data['resolutionTier'] is String) {
      resolutionTier = data['resolutionTier'] as String;
    }
    if (data['scale'] is num) scale = (data['scale'] as num).toDouble();
    if (data['imeMode'] is String) imeMode = data['imeMode'] as String;
    if (data['phoneMirrorSource'] is String) {
      phoneMirrorSource = data['phoneMirrorSource'] as String;
    }
    if (data['rdpPort'] is num) rdpPort = (data['rdpPort'] as num).toInt();
    if (data['moonlightHttpPort'] is num) {
      moonlightHttpPort = (data['moonlightHttpPort'] as num).toInt();
    }
    if (data['moonlightHttpsPort'] is num) {
      moonlightHttpsPort = (data['moonlightHttpsPort'] as num).toInt();
    }
  }

  Future<void> _onModeTransition(String prev, String next) async {
    if (prev == ConnectMode.phoneMirror && next != ConnectMode.phoneMirror) {
      phoneCastRunning = false;
      await InputBridge.stopPhoneCast();
    }
    if (prev == ConnectMode.share && next != ConnectMode.share) {
      await InputBridge.hideCursor();
      await InputBridge.clearShareWindows();
      await InputBridge.stopForegroundService();
    }
    if ((prev == ConnectMode.pcMirror || prev == ConnectMode.extend) &&
        next != ConnectMode.pcMirror &&
        next != ConnectMode.extend) {
      await _stopNativeStream();
    }
    if (next == ConnectMode.share) {
      // Keep Share Mode alive in background (overlays + rotation + clipboard)
      await InputBridge.startForegroundService();
    }
  }

  Future<void> _startOrUpdateNativeStream(Map<String, dynamic> spec) async {
    final proto = spec['protocol']?.toString() ?? protocol;
    final w = (spec['w'] as num?)?.toInt() ?? 1920;
    final h = (spec['h'] as num?)?.toInt() ?? 1080;
    final prevSpec = _activeStreamSpec;

    // If RDP stream is already running on the same host/port and only rotated/resized,
    // resize in-place cleanly (or restart if protocol/port changed)!
    final sameSession = textureId != null &&
        prevSpec != null &&
        prevSpec['protocol'] == proto &&
        prevSpec['port'] == spec['port'];

    videoW = w;
    videoH = h;
    _activeStreamSpec = spec;
    streamError = null;
    if (sameSession && proto == 'rdp') {
      // Do NOT call surfaceTexture.setDefaultBufferSize() or clear streamReady while
      // AMediaCodec owns the Surface — EGFX ResetGraphics reconfigures the hardware
      // decoder in-place without blacking out the portrait/landscape frame!
      AppLogger.instance.info(_tag, 'RDP resize in-place (EGFX)', '${w}x$h');
      notifyListeners();
      return;
    }

    streamReady = false;

    streamStage = proto == 'moonlight' ? '连接 Moonlight…' : '连接 RDP…';
    notifyListeners();
    try {
      final params = <String, dynamic>{
        ...spec,
        'protocol': proto,
        'host': connectedHost,
        'w': w,
        'h': h,
        'fps': (spec['fps'] as num?)?.toInt() ?? fps,
        'bitrateKbps': (spec['bitrateKbps'] as num?)?.toInt() ?? bitrateKbps,
        'codec': spec['codec']?.toString() ?? codec,
      };
      final id = await InputBridge.startStream(params);
      textureId = id;
      if (id == null) {
        streamError = '启动 $proto 串流引擎失败';
      }
    } catch (e) {
      textureId = null;
      streamError = '$e';
    }
    notifyListeners();
  }

  Future<void> _stopNativeStream() async {
    _activeStreamSpec = null;
    textureId = null;
    streamReady = false;
    liveFps = 0;
    videoW = null;
    videoH = null;
    streamError = null;
    streamStage = '';
    await InputBridge.stopStream();
  }

  Future<void> _cleanupLocalMode() async {
    _stopClipboardPoll();
    phoneCastRunning = false;
    await InputBridge.stopPhoneCast();
    await _stopNativeStream();
    await InputBridge.hideCursor();
    await InputBridge.clearShareWindows();
    await InputBridge.stopForegroundService();
  }

  Future<void> requestMode(String newMode) async {
    if (!connected) return;
    final normalized = ConnectMode.normalize(newMode);
    if (normalized == mode) return;
    await ws.sendJson({'t': 'mode', 'mode': normalized});
  }

  Future<void> pushStreamParams({
    String? newProtocol,
    String? newCodec,
    int? newFps,
    int? newBitrateKbps,
    String? newResolutionTier,
    double? newScale,
    String? newImeMode,
    String? newPhoneMirrorSource,
  }) async {
    if (newProtocol != null) protocol = newProtocol;
    if (newCodec != null) codec = newCodec;
    if (newFps != null) fps = newFps;
    if (newBitrateKbps != null) bitrateKbps = newBitrateKbps;
    if (newResolutionTier != null) resolutionTier = newResolutionTier;
    if (newScale != null) scale = newScale;
    if (newImeMode != null) imeMode = newImeMode;
    if (newPhoneMirrorSource != null) phoneMirrorSource = newPhoneMirrorSource;
    notifyListeners();
    if (connected) {
      await ws.sendJson({
        't': 'stream_params',
        'protocol': protocol,
        'codec': codec,
        'fps': fps,
        'bitrateKbps': bitrateKbps,
        'resolutionTier': resolutionTier,
        'scale': scale,
        'imeMode': imeMode,
        'phoneMirrorSource': phoneMirrorSource,
      });
    }
  }

  Future<void> triggerNativeAppCast() async {
    if (!connected) return;
    await pushStreamParams(newPhoneMirrorSource: 'android_cast');
    if (mode != ConnectMode.phoneMirror) {
      await requestMode(ConnectMode.phoneMirror);
    } else {
      await ws.sendJson({'t': 'phone_cast_request', 'source': 'android_cast'});
    }
  }

  Future<void> connect(String uri, {Duration? timeout}) async {
    AppLogger.instance.info(_tag, 'connect start', 'uri=$uri');
    lastError = null;
    _helloWait = Completer<void>();
    try {
      final parsed = Uri.tryParse(uri);
      connectedHost = (parsed?.host.isNotEmpty == true) ? parsed!.host : '127.0.0.1';
      await ws.connect(uri, timeout: timeout);
    } catch (e) {
      _helloWait = null;
      connected = false;
      AppLogger.instance.error(_tag, 'connect failed', '$e');
      rethrow;
    }

    // Send real physical display resolution & rotation immediately in hello!
    final metrics = await InputBridge.getDisplayMetrics();
    bindStreams();
    await ws.sendJson({
      't': 'hello',
      'name': 'Android',
      'model': 'android',
      'w': metrics['w'],
      'h': metrics['h'],
      'rotation': metrics['rotation'],
    });

    try {
      await _helloWait!.future.timeout(const Duration(seconds: 5));
    } on TimeoutException {
      _helloWait = null;
      AppLogger.instance.error(_tag, 'handshake timeout', uri);
      rethrow;
    }
    _helloWait = null;
    _syncClipboardPoll();
  }

  Future<void> disconnect() async {
    if (connected && mode != ConnectMode.closed) {
      await ws.sendJson({'t': 'mode', 'mode': ConnectMode.closed});
    }
    await _cleanupLocalMode();
    await ws.disconnect();
    connected = false;
    mode = ConnectMode.closed;
    notifyListeners();
  }

  // ---- Global Bidirectional Clipboard Sync (active in all modes != closed) ----
  void _syncClipboardPoll() {
    if (connected && mode != ConnectMode.closed) {
      _clipboardPoll ??=
          Timer.periodic(const Duration(seconds: 2), (_) => _pollClipboardOnce());
    } else {
      _stopClipboardPoll();
    }
  }

  void _stopClipboardPoll() {
    _clipboardPoll?.cancel();
    _clipboardPoll = null;
  }

  Future<void> _pollClipboardOnce() async {
    if (!connected || mode == ConnectMode.closed) return;
    final clip = await InputBridge.getClipboard();
    final text = clip['text'] ?? '';
    final hash = clip['hash'] ?? '';
    if (text.isNotEmpty && hash.isNotEmpty && hash != _lastClipHash) {
      _lastClipHash = hash;
      _clipSeq++;
      ws.sendJson({'t': 'clipboard', 'text': text, 'hash': hash, 'seq': _clipSeq});
    }
  }
}

final session = Session();

class RootScreen extends StatefulWidget {
  const RootScreen({super.key});

  @override
  State<RootScreen> createState() => _RootScreenState();
}

class _RootScreenState extends State<RootScreen> {
  int _tabIndex = 0;

  @override
  Widget build(BuildContext context) {
    return ListenableBuilder(
      listenable: session,
      builder: (context, _) {
        // PC Mirror & Extend: jump straight into full-screen streaming page
        // (zero floating window / overlay permission required!)
        if (session.connected && session.isStreamingMode) {
          return const VideoScreen();
        }
        return Scaffold(
          body: IndexedStack(
            index: _tabIndex,
            children: const [
              ConnectionScreen(),
              SettingsScreen(),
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
                icon: Icon(Icons.tune_outlined),
                selectedIcon: Icon(Icons.tune),
                label: '设置',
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
