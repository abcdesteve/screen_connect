import 'dart:async';
import 'dart:typed_data';

import 'package:flutter/services.dart';

import 'app_logger.dart';

/// Native bridges: MotionEvent stream (tablet -> PC) and PC -> Android
/// injection (overlay cursor, accessibility gestures, IME text).
class InputBridge {
  static const _tag = 'BRIDGE';

  static const _penChannel = EventChannel('screenconnect/pen');
  static const _mediaChannel = MethodChannel('screenconnect/media');
  static const _injectChannel = MethodChannel('screenconnect/inject');
  static const _imeChannel = MethodChannel('screenconnect/ime');

  static StreamSubscription<String>? _penSub;
  static int _feedCount = 0;

  /// Stream of raw JSON payloads ("events": [...]) from MotionEvents.
  static Stream<String> get penStream =>
      _penChannel.receiveBroadcastStream().map((e) => e.toString());

  static void bindPenStream(void Function(String json) onEvent) {
    _penSub?.cancel();
    _penSub = penStream.listen(
      onEvent,
      onError: (Object e) {
        AppLogger.instance.error(_tag, 'penStream error',
            '${e.runtimeType}: $e');
      },
    );
    AppLogger.instance.info(_tag, 'penStream bound');
  }

  // ---- PC -> Android injection (share mode) ------------------------------
  static Future<void> showCursor(double x, double y) =>
      _invoke('inject', 'showCursor', {'x': x, 'y': y});

  static Future<void> hideCursor() => _invoke('inject', 'hideCursor');

  static Future<void> tap(double x, double y) =>
      _invoke('inject', 'tap', {'x': x, 'y': y});

  static Future<void> drag(
          double x0, double y0, double x1, double y1) =>
      _invoke('inject', 'drag', {'x0': x0, 'y0': y0, 'x1': x1, 'y1': y1});

  static Future<void> scroll(int dy) =>
      _invoke('inject', 'scroll', {'dy': dy});

  /// Share-mode: PC cursor became a virtual cursor on the tablet.
  static Future<void> showOverlay() => _invoke('inject', 'showOverlay');

  static Future<void> hideOverlay() => _invoke('inject', 'hideCursor');

  static Future<void> press(double x, double y) =>
      _invoke('inject', 'tap', {'x': x, 'y': y});

  /// Share-mode permission status: {accessibility, overlay, imeEnabled}.
  static Future<Map<String, bool>> checkPermissions() async {
    final r = await _invoke('inject', 'checkPermissions');
    return Map<String, bool>.from(r as Map);
  }

  static Future<void> openAccessibility() =>
      _invoke('inject', 'openAccessibility');

  static Future<void> openOverlay() => _invoke('inject', 'openOverlay');

  static Future<void> openIme() => _invoke('inject', 'openIme');

  // ---- keyboard (PC -> Android), via IME commitText ------------------------
  static Future<void> imeCommit(String text) =>
      _invoke('ime', 'commit', {'text': text});

  static Future<void> imeAction(int action) =>
      _invoke('ime', 'action', {'action': action});

  // ---- video decoder (mirror/extend) ---------------------------------------
  /// [fps] configures the native decoder's low-latency flags + frame
  /// pacing (operating rate / synthesized presentation times).
  static Future<int?> initDecoder(int width, int height, {int fps = 60}) async {
    final Object? id = await _invoke('media', 'init',
        {'width': width, 'height': height, 'fps': fps});
    final ok = id is int;
    AppLogger.instance.info(_tag, 'media.init ok',
        'textureId=$id w=$width h=$height fps=$fps ${ok ? "" : "(FAILED: id=$id)"}');
    return ok ? id : null;
  }

  /// 喂一帧视频到 MediaCodec(只记计数不记内容)。
  static Future<void> feedFrame(Uint8List bytes) async {
    _feedCount++;
    if (_feedCount % 60 == 1) {
      AppLogger.instance.debug(_tag, 'feedFrame',
          '#$_feedCount ${bytes.length}B');
    }
    await _invoke('media', 'feed', {'bytes': bytes});
  }

  /// Ping the media channel: resolves to the live decoder texture id
  /// (native returns the active texture Long, or -1 when stopped), or
  /// null when the channel itself is unreachable.
  static Future<num?> pingMediaChannel() async {
    try {
      final r = await _mediaChannel.invokeMethod('ping');
      AppLogger.instance.debug(_tag, 'media.ping ok', '$r');
      return r is num ? r : null;
    } catch (e) {
      AppLogger.instance.error(_tag, 'media.ping failed',
          '${e.runtimeType}: $e');
      return null;
    }
  }

  /// Adopt the still-running native decoder (same call as init; the
  /// native side returns its live texture id instead of -1 when the
  /// decoder is alive with a dead SurfaceTexture).
  static Future<num?> restoreDecoder(int width, int height, {int fps = 60}) async {
    final r = await _invoke('media', 'init',
        {'width': width, 'height': height, 'fps': fps});
    // native 可能返回活纹理 id(num) 或 -1(无活解码器);后者归一为 null,
    // 让调用方走失败分支,而不是把 "-1" 当成纹理 id。
    final ok = r is num && r >= 0;
    AppLogger.instance.info(_tag, 'media.restore ok',
        'textureId=${r ?? "none"} w=$width h=$height fps=$fps ${ok ? "" : "(FAILED)"}');
    return ok ? r : null;
  }

  static Future<void> releaseDecoder() async {
    await _invoke('media', 'release');
    AppLogger.instance.info(_tag, 'media.release ok');
  }

  /// 统一 MethodChannel 调用出口:记录每个方法的调用结果与异常。
  static Future<dynamic> _invoke(
    String channel,
    String method,
    [Map<String, dynamic>? args]
  ) async {
    final ch = channel == 'media'
        ? _mediaChannel
        : channel == 'ime'
            ? _imeChannel
            : _injectChannel;
    try {
      final r = args == null
          ? await ch.invokeMethod(method)
          : await ch.invokeMethod(method, args);
      AppLogger.instance.debug(_tag, '$channel.$method ok', '$r');
      return r;
    } on PlatformException catch (e) {
      AppLogger.instance.error(_tag, '$channel.$method failed',
          'code=${e.code} message=${e.message} details=${e.details}');
      rethrow;
    } catch (e) {
      AppLogger.instance.error(_tag, '$channel.$method failed',
          '${e.runtimeType}: $e');
      rethrow;
    }
  }
}