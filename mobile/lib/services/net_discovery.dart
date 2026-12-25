import 'dart:async';
import 'dart:io' show Socket;
import 'package:flutter/services.dart';

import 'app_logger.dart';

const _channel = MethodChannel('screenconnect/net');

/// Auto-discovery of the PC host over USB / WiFi.
///
/// Candidates come from native (loopback first — works when the PC set up
/// `adb reverse tcp:8765 tcp:8765`, then interface gateways for USB
/// tethering / WiFi), and each is probed concurrently: the first IP whose
/// port 8765 accepts a connection wins.
Future<List<String>> candidateIps() async {
  try {
    final list = await _channel.invokeMethod<List>('candidates');
    if (list != null) {
      final ips = list.cast<String>();
      AppLogger.instance.ok('NET', 'candidates from native', ips.join(', '));
      return ips;
    }
  } catch (e) {
    AppLogger.instance.warn('NET', 'candidates invoke failed, using fallback',
        '${e.runtimeType}: $e');
  }
  const fallback = ['127.0.0.1', '192.168.42.129'];
  AppLogger.instance.warn('NET', 'using fallback candidates', fallback.join(', '));
  return fallback;
}

/// All reachable candidate IPs (probed concurrently, order preserved).
/// The caller tries connecting to them one by one — the first one that
/// actually completes the WebSocket handshake wins.
Future<List<String>> reachableIps({
  Duration timeout = const Duration(milliseconds: 400),
}) async {
  final ips = await candidateIps();
  AppLogger.instance.info('NET', 'probing ${ips.length} candidates',
      'timeout=${timeout.inMilliseconds}ms');
  final futures = ips.map((ip) => _probe(ip, timeout)).toList();
  final found = <String>[];
  for (final f in futures) {
    final ip = await f;
    if (ip != null) {
      found.add(ip);
      AppLogger.instance.ok('NET', 'probe ok', ip);
    }
  }
  final unreachable = ips.where((ip) => !found.contains(ip)).toList();
  if (unreachable.isNotEmpty) {
    AppLogger.instance.warn('NET', 'probe failed',
        'unreachable: ${unreachable.join(", ")}');
  }
  AppLogger.instance.info('NET', 'probe done', 'reachable=${found.join(", ")}');
  return found;
}

Future<String?> _probe(String ip, Duration timeout) async {
  try {
    final s = await Socket.connect(ip, 8765, timeout: timeout);
    await s.close();
    return ip;
  } catch (e) {
    AppLogger.instance.debug('NET', 'probe fail', '$ip: ${e.runtimeType}: $e');
    return null;
  }
}