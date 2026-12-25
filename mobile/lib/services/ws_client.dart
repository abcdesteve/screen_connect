import 'dart:async';
import 'dart:convert';
import 'dart:io' show SocketException, WebSocket;
import 'dart:typed_data' show Uint8List;

import 'app_logger.dart';

/// WebSocket link to the PC host (dart:io WebSocket: no external deps).
/// Binary frames (List<int>) arrive as video; Strings arrive as JSON.
class WsClient {
  static const _tag = 'WS';

  WebSocket? _socket;
  final _jsonController = StreamController<String>.broadcast();
  final _videoController = StreamController<Uint8List>.broadcast();
  final _closedController = StreamController<void>.broadcast();
  int _videoFrameCount = 0; // 视频帧只计数不记内容

  Stream<String> get jsonStream => _jsonController.stream;
  Stream<Uint8List> get videoStream => _videoController.stream;

  /// Fires once when the socket closes/dies (session uses it to update
  /// UI state: a mid-stream drop must also clear "connected", not just
  /// a failed initial connect).
  Stream<void> get closedStream => _closedController.stream;

  /// 已收到的视频帧计数(只计数,不记内容)
  int get videoFrameCount => _videoFrameCount;

  bool get isConnected =>
      _socket != null && _socket!.readyState == WebSocket.open;

  Future<void> connect(String uri, {Duration? timeout}) async {
    AppLogger.instance.info(_tag, 'connect start',
        'uri=$uri timeout=${timeout?.inMilliseconds ?? -1}ms');
    await disconnect();
    WebSocket socket;
    try {
      socket = timeout == null
          ? await WebSocket.connect(uri)
          : await WebSocket.connect(uri).timeout(timeout);
    } on SocketException catch (e, st) {
      // 完整记录 SocketException 的 message 与 osError address/port,
      // 便于从日志面板直接看出是哪一层(DNS/TCP/TLS)失败。
      AppLogger.instance.error(
        _tag,
        'connect failed (SocketException)',
        'message="${e.message}" osError=$e',
      );
      AppLogger.instance.debug(_tag, 'socketException stack', '${st.toString().split('\n').take(3).join(' | ')}');
      rethrow;
    } on TimeoutException catch (e) {
      AppLogger.instance.error(_tag, 'connect failed (timeout)',
          'uri=$uri ms=${e.duration?.inMilliseconds}');
      rethrow;
    } catch (e) {
      AppLogger.instance.error(_tag, 'connect failed', '${e.runtimeType}: $e');
      rethrow;
    }
    _socket = socket;
    AppLogger.instance.ok(_tag, 'connect ok', 'uri=$uri');
    socket.listen(
      (data) {
        if (data is List<int>) {
          _videoFrameCount++;
          if (_videoFrameCount % 30 == 1) {
            AppLogger.instance.debug(_tag, 'recv video',
                '#$_videoFrameCount ${data.length}B');
          }
          _videoController.add(Uint8List.fromList(data));
        } else if (data is String) {
          Object? decoded;
          try {
            decoded = jsonDecode(data);
          } catch (_) {
            decoded = null;
          }
          final type = decoded is Map ? decoded['t'] as String? : null;
          if (type == 'hello') {
            final name = decoded is Map ? decoded['name'] : null;
            AppLogger.instance.info(_tag, 'recv hello', 'name=$name');
          } else if (type == 'config') {
            final mode = decoded is Map ? decoded['mode'] : null;
            AppLogger.instance.info(_tag, 'recv config', 'mode=$mode');
          } else if (type == 'error') {
            final msg = decoded is Map ? decoded['message'] : null;
            AppLogger.instance.warn(_tag, 'recv error', 'message=$msg');
          } else {
            AppLogger.instance.debug(_tag, 'recv ${type ?? "json"}',
                '${data.length}B');
          }
          _jsonController.add(data);
        }
      },
      onDone: () {
        AppLogger.instance.warn(_tag, 'socket closed',
            'frames=$_videoFrameCount');
        // NB: never close() the broadcast controllers — they are bound
        // once for the app's lifetime. A closed controller makes every
        // later reconnect die with StateError on the first frame
        // (retry-after-drop flows, e.g. lock/unlock mid-mirror).
        _closedController.add(null);
      },
      onError: (Object e) {
        AppLogger.instance.error(_tag, 'socket error', '${e.runtimeType}: $e');
        // Route the error through closedStream (session handles it);
        // do not addError to the data controllers — their sole listener
        // has no error handler and would surface as an unhandled error.
        _closedController.addError(e);
      },
    );
  }

  Future<void> sendJson(Map<String, dynamic> msg) async {
    final s = _socket;
    final t = msg['t'];
    if (s != null && s.readyState == WebSocket.open) {
      s.add(jsonEncode(msg));
      AppLogger.instance.debug(_tag, 'send', 't=$t');
    } else {
      AppLogger.instance.warn(_tag, 'send dropped (not open)', 't=$t');
    }
  }

  void sendBinary(Uint8List data) {
    final s = _socket;
    if (s != null && s.readyState == WebSocket.open) {
      s.add(data);
    }
  }

  Future<void> disconnect() async {
    final s = _socket;
    _socket = null;
    if (s != null) {
      final closing = s.readyState == WebSocket.closing;
      await s.close();
      AppLogger.instance.info(_tag, 'disconnect',
          closing ? 'force (was already closing)' : 'clean');
    }
  }
}