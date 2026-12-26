import 'dart:async';

import 'package:flutter/services.dart';

import 'app_logger.dart';

/// Native bridges between Dart and Kotlin/C/Rust Android engines:
///  - `screenconnect/stream` & `screenconnect/stream_events`: RDP + Moonlight dual-protocol streaming
///  - `screenconnect/share_overlay`: Share Mode floating PC windows (`TYPE_APPLICATION_OVERLAY`)
///  - `screenconnect/orientation`: background-safe display metrics & auto-rotation sync
///  - `screenconnect/pen`: Stylus (pressure/tilt/orientation/barrel) & touch -> PC Windows Ink
///  - `screenconnect/inject`, `screenconnect/ime`, `screenconnect/focus`: Share Mode cursor, IME, focus
///  - `screenconnect/clipboard`: deduplicated bidirectional clipboard
///  - `screenconnect/service`: Foreground service keeping Share Mode alive in background
class InputBridge {
  static const _tag = 'BRIDGE';

  static const _penChannel = EventChannel('screenconnect/pen');
  static const _streamChannel = MethodChannel('screenconnect/stream');
  static const _streamEvents = EventChannel('screenconnect/stream_events');
  static const _shareOverlayChannel = MethodChannel('screenconnect/share_overlay');
  static const _orientationChannel = MethodChannel('screenconnect/orientation');
  static const _clipboardChannel = MethodChannel('screenconnect/clipboard');
  static const _focusChannel = MethodChannel('screenconnect/focus');
  static const _serviceChannel = MethodChannel('screenconnect/service');
  static const _injectChannel = MethodChannel('screenconnect/inject');
  static const _imeChannel = MethodChannel('screenconnect/ime');
  static const _phoneCastChannel = MethodChannel('screenconnect/phone_cast');
  static const _phoneCastFrames = EventChannel('screenconnect/phone_cast_frames');
  static const _vdChannel = MethodChannel('screenconnect/vd');
  static const _nativeLogChannel = MethodChannel('screenconnect/native_log');

  static StreamSubscription<String>? _penSub;
  static StreamSubscription<dynamic>? _streamSub;
  static StreamSubscription<dynamic>? _phoneCastSub;

  // ---- Stylus / Touch Stream ----
  static Stream<String> get penStream =>
      _penChannel.receiveBroadcastStream().map((e) => e.toString());

  static void bindPenStream(void Function(String json) onEvent) {
    _penSub?.cancel();
    _penSub = penStream.listen(
      onEvent,
      onError: (Object e) {
        AppLogger.instance.error(_tag, 'penStream error', '${e.runtimeType}: $e');
      },
    );
  }

  // ---- Dual-Protocol Streaming (RDP / Moonlight) ----
  static void bindStreamEvents(void Function(Map<String, dynamic> ev) onEvent) {
    _streamSub?.cancel();
    _streamSub = _streamEvents.receiveBroadcastStream().listen(
      (dynamic raw) {
        if (raw is Map) {
          onEvent(Map<String, dynamic>.from(raw));
        }
      },
      onError: (Object e) {
        AppLogger.instance.error(_tag, 'streamEvents error', '$e');
      },
    );
  }

  static Future<Map<String, dynamic>> streamStatus() async {
    try {
      final raw = await _streamChannel.invokeMethod('status');
      if (raw is Map) return Map<String, dynamic>.from(raw);
    } catch (_) {}
    return {'rdpLoaded': false, 'moonlightLoaded': false, 'activeProtocol': ''};
  }

  static Future<int?> startStream(Map<String, dynamic> params) async {
    try {
      final id = await _streamChannel.invokeMethod('start', params);
      if (id is int && id >= 0) return id;
      return null;
    } catch (e) {
      AppLogger.instance.error(_tag, 'stream.start failed', '$e');
      rethrow;
    }
  }

  static Future<void> resizeStream(int w, int h) async {
    try {
      await _streamChannel.invokeMethod('resize', {'w': w, 'h': h});
    } catch (_) {}
  }

  static Future<void> stopStream() async {
    try {
      await _streamChannel.invokeMethod('stop');
    } catch (_) {}
  }

  // ---- Display Metrics & Background-Safe Rotation ----
  static Future<Map<String, int>> getDisplayMetrics() async {
    try {
      final r = await _orientationChannel.invokeMethod('getMetrics');
      if (r is Map) {
        return {
          'w': (r['w'] as num?)?.toInt() ?? 1920,
          'h': (r['h'] as num?)?.toInt() ?? 1080,
          'rotation': (r['rotation'] as num?)?.toInt() ?? 0,
        };
      }
    } catch (_) {}
    return {'w': 1920, 'h': 1080, 'rotation': 0};
  }

  static void bindOrientationChannel(void Function(int w, int h, int rotation) onChanged) {
    _orientationChannel.setMethodCallHandler((MethodCall call) async {
      if (call.method == 'changed' && call.arguments is Map) {
        final args = call.arguments as Map;
        final w = (args['w'] as num?)?.toInt() ?? 0;
        final h = (args['h'] as num?)?.toInt() ?? 0;
        final rot = (args['rotation'] as num?)?.toInt() ?? 0;
        if (w > 0 && h > 0) onChanged(w, h, rot);
      }
    });
  }

  // ---- Share Mode Floating PC Windows ----
  static void bindShareOverlayInput(void Function(Map<String, dynamic> ev) onInput) {
    _shareOverlayChannel.setMethodCallHandler((MethodCall call) async {
      if (call.method == 'input' && call.arguments is Map) {
        onInput(Map<String, dynamic>.from(call.arguments as Map));
      }
    });
  }

  static Future<void> updateShareWindows(List<dynamic> windows) async {
    try {
      await _shareOverlayChannel.invokeMethod('updateWindows', windows);
    } catch (e) {
      AppLogger.instance.warn('SHARE', 'updateWindows failed', '$e');
    }
  }

  static Future<void> pushShareWindowFrame(int windowId, Uint8List jpegBytes) async {
    try {
      await _shareOverlayChannel.invokeMethod('pushFrame', {
        'id': windowId,
        'bytes': jpegBytes,
      });
    } catch (_) {}
  }

  static Future<void> clearShareWindows() async {
    try {
      await _shareOverlayChannel.invokeMethod('clearAll');
    } catch (_) {}
  }

  // ---- Foreground Service (Share Mode background persistence) ----
  static Future<void> startForegroundService() async {
    try {
      await _serviceChannel.invokeMethod('start');
    } catch (_) {}
  }

  static Future<void> stopForegroundService() async {
    try {
      await _serviceChannel.invokeMethod('stop');
    } catch (_) {}
  }

  // ---- Android Input Focus & Live Text Detection ----
  static void bindFocusChannel(void Function(bool editable, String text) onFocus) {
    _focusChannel.setMethodCallHandler((MethodCall call) async {
      if (call.method == 'changed' && call.arguments is Map) {
        final args = call.arguments as Map;
        onFocus(args['editable'] == true, args['text']?.toString() ?? '');
      }
    });
  }

  // ---- Bidirectional Clipboard ----
  static void bindClipboardChannel(void Function(String text, String hash) onChanged) {
    _clipboardChannel.setMethodCallHandler((MethodCall call) async {
      if (call.method == 'changed' && call.arguments is Map) {
        final m = call.arguments as Map;
        final text = m['text']?.toString() ?? '';
        final hash = m['hash']?.toString() ?? '';
        if (text.isNotEmpty) onChanged(text, hash);
      }
    });
  }

  static Future<Map<String, String>> getClipboard() async {
    try {
      final r = await _clipboardChannel.invokeMethod('get');
      if (r is Map) {
        return {
          'text': r['text']?.toString() ?? '',
          'hash': r['hash']?.toString() ?? '',
        };
      }
    } catch (_) {}
    return {'text': '', 'hash': ''};
  }

  static Future<void> setClipboard(String text, {String hash = ''}) async {
    try {
      await _clipboardChannel.invokeMethod('set', {'text': text, 'hash': hash});
    } catch (_) {}
  }

  // ---- Share Mode PC -> Android Cursor / Gesture / IME Injection ----
  static DateTime _lastInjectWarn = DateTime.fromMillisecondsSinceEpoch(0);

  static void _warnInjectOnce(String msg) {
    final now = DateTime.now();
    if (now.difference(_lastInjectWarn).inSeconds >= 3) {
      _lastInjectWarn = now;
      AppLogger.instance.warn(_tag, 'inject', msg);
    }
  }

  static Future<void> showCursor(double x, double y) async {
    final ok = await _invoke(_injectChannel, 'showCursor', {'x': x, 'y': y});
    if (ok == false) {
      _warnInjectOnce('光标未显示：无障碍服务未绑定且未开启悬浮窗权限（请在系统设置中重新开关 ScreenConnect 无障碍）');
    }
  }

  static Future<void> hideCursor() => _invoke(_injectChannel, 'hideCursor');

  static Future<void> showOverlay() => _invoke(_injectChannel, 'showOverlay');

  static Future<void> hideOverlay() => _invoke(_injectChannel, 'hideCursor');

  static Future<bool> press(double x, double y) async {
    final ok = await _invoke(_injectChannel, 'tap', {'x': x, 'y': y}) == true;
    if (!ok) {
      _warnInjectOnce('点击未通过无障碍生效（已尝试 ADB 回退；无线模式请重新开关无障碍）');
    }
    return ok;
  }

  static Future<bool> longPress(double x, double y, {int durationMs = 600}) async {
    final ok = await _invoke(_injectChannel, 'longPress', {
      'x': x,
      'y': y,
      'durationMs': durationMs,
    }) == true;
    if (!ok) {
      _warnInjectOnce('长按未通过无障碍生效（已尝试 ADB 回退；无线模式请重新开关无障碍）');
    }
    return ok;
  }

  static Future<bool> drag(
    double x0,
    double y0,
    double x1,
    double y1, {
    List<dynamic>? points,
    int durationMs = 160,
  }) async {
    final ok = await _invoke(_injectChannel, 'drag', {
      'x0': x0,
      'y0': y0,
      'x1': x1,
      'y1': y1,
      'durationMs': durationMs,
      if (points != null && points.length >= 2) 'points': points,
    }) == true;
    if (!ok) {
      _warnInjectOnce('拖拽未通过无障碍生效（已尝试 ADB 回退；无线模式请重新开关无障碍）');
    }
    return ok;
  }

  static Future<void> scroll(int dy) =>
      _invoke(_injectChannel, 'scroll', {'dy': dy});

  static Future<void> scrollAt(double x, double y, double dx, double dy) =>
      _invoke(_injectChannel, 'scrollAt', {'x': x, 'y': y, 'dx': dx, 'dy': dy});

  static Future<bool> navAction(String action) async {
    return await _invoke(_injectChannel, 'nav', {'action': action}) == true;
  }

  // ---- Native Android Phone Cast (MediaProjection: Single-App / Full-Screen) ----
  static void bindPhoneCastFrames(void Function(Uint8List pkt) onFrame) {
    _phoneCastSub?.cancel();
    _phoneCastSub = _phoneCastFrames.receiveBroadcastStream().listen(
      (dynamic raw) {
        if (raw is Uint8List) {
          onFrame(raw);
        }
      },
      onError: (Object e) {
        AppLogger.instance.error(_tag, 'phoneCastFrames error', '$e');
      },
    );
  }

  static void bindPhoneCastState(void Function(Map<String, dynamic> ev) onState) {
    _phoneCastChannel.setMethodCallHandler((MethodCall call) async {
      if (call.method == 'state' && call.arguments is Map) {
        onState(Map<String, dynamic>.from(call.arguments as Map));
      }
    });
  }

  static Future<void> startPhoneCast({
    int bitrateMbps = 8,
    int maxFps = 60,
    int maxSize = 1920,
  }) async {
    await _invoke(_phoneCastChannel, 'start', {
      'bitrateMbps': bitrateMbps,
      'maxFps': maxFps,
      'maxSize': maxSize,
    });
  }

  static Future<void> stopPhoneCast() async {
    try {
      await _phoneCastChannel.invokeMethod('stop');
    } catch (_) {}
  }

  static Future<Map<String, bool>> checkPermissions() async {
    final r = await _invoke(_injectChannel, 'checkPermissions');
    return Map<String, bool>.from(r as Map);
  }

  static Future<void> openAccessibility() => _invoke(_injectChannel, 'openAccessibility');
  static Future<void> openOverlay() => _invoke(_injectChannel, 'openOverlay');
  static Future<void> openIme() => _invoke(_injectChannel, 'openIme');

  static void bindNativeLogs() {
    _nativeLogChannel.setMethodCallHandler((MethodCall call) async {
      if (call.method == 'log' && call.arguments is Map) {
        final args = call.arguments as Map;
        final level = args['level']?.toString() ?? 'info';
        final tag = args['tag']?.toString() ?? 'NATIVE';
        final title = args['title']?.toString() ?? '';
        final detail = args['detail']?.toString() ?? '';
        switch (level) {
          case 'error':
            AppLogger.instance.error(tag, title, detail);
          case 'warn':
            AppLogger.instance.warn(tag, title, detail);
          default:
            AppLogger.instance.info(tag, title, detail);
        }
      }
    });
  }

  // ---- Android Virtual Display inspection & offline force-close ----
  static Future<List<Map<String, dynamic>>> listVirtualDisplays() async {
    try {
      final raw = await _vdChannel.invokeMethod('list');
      if (raw is List) {
        return raw
            .whereType<Map>()
            .map((e) => Map<String, dynamic>.from(e))
            .toList();
      }
    } catch (_) {}
    return const [];
  }

  static Future<List<Map<String, dynamic>>> forceCloseVirtualDisplays() async {
    try {
      final raw = await _vdChannel.invokeMethod('forceClose');
      if (raw is List) {
        return raw
            .whereType<Map>()
            .map((e) => Map<String, dynamic>.from(e))
            .toList();
      }
    } catch (_) {}
    return const [];
  }

  static Future<void> imeCommit(String text) =>
      _invoke(_imeChannel, 'commit', {'text': text});

  static Future<void> imeSpecialKey(String name) =>
      _invoke(_imeChannel, 'specialKey', {'name': name});

  static Future<void> imeAction(int action) =>
      _invoke(_imeChannel, 'action', {'action': action});

  static Future<dynamic> _invoke(
    MethodChannel ch,
    String method, [
    Map<String, dynamic>? args,
  ]) async {
    try {
      return args == null
          ? await ch.invokeMethod(method)
          : await ch.invokeMethod(method, args);
    } catch (e) {
      AppLogger.instance.debug(_tag, '${ch.name}.$method failed', '$e');
      rethrow;
    }
  }
}
