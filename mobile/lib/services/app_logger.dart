import 'dart:async';
import 'dart:collection';
import 'package:flutter/foundation.dart';

enum LogLevel { debug, info, ok, warn, error }

class LogEntry {
  LogEntry({
    required this.time,
    required this.level,
    required this.tag,
    required this.title,
    this.detail = '',
  });

  final DateTime time;
  final LogLevel level;
  final String tag;
  final String title;
  final String detail;

  String format() {
    final ts =
        '${time.hour.toString().padLeft(2, '0')}:'
        '${time.minute.toString().padLeft(2, '0')}:'
        '${time.second.toString().padLeft(2, '0')}.'
        '${time.millisecond.toString().padLeft(3, '0')}';
    final lvl = level.name.toUpperCase().padRight(5);
    return detail.isEmpty
        ? '$ts [$lvl][$tag] $title'
        : '$ts [$lvl][$tag] $title — $detail';
  }
}

/// Ring-buffered application logger feeding the LogScreen UI.
class AppLogger {
  AppLogger._();
  static final AppLogger instance = AppLogger._();

  static const int maxEntries = 600;
  final ListQueue<LogEntry> _entries = ListQueue<LogEntry>(maxEntries);
  final StreamController<LogEntry> _controller =
      StreamController<LogEntry>.broadcast();

  List<LogEntry> get entries => _entries.toList(growable: false);
  Stream<LogEntry> get stream => _controller.stream;

  void _add(LogLevel level, String tag, String title, [String detail = '']) {
    final entry = LogEntry(
      time: DateTime.now(),
      level: level,
      tag: tag,
      title: title,
      detail: detail,
    );
    if (_entries.length >= maxEntries) {
      _entries.removeFirst();
    }
    _entries.addLast(entry);
    _controller.add(entry);
    debugPrint(entry.format());
  }

  void debug(String tag, String title, [String detail = '']) =>
      _add(LogLevel.debug, tag, title, detail);

  void info(String tag, String title, [String detail = '']) =>
      _add(LogLevel.info, tag, title, detail);

  void ok(String tag, String title, [String detail = '']) =>
      _add(LogLevel.ok, tag, title, detail);

  void warn(String tag, String title, [String detail = '']) =>
      _add(LogLevel.warn, tag, title, detail);

  void error(String tag, String title, [String detail = '']) =>
      _add(LogLevel.error, tag, title, detail);

  void clear() {
    _entries.clear();
    _controller.add(
      LogEntry(
        time: DateTime.now(),
        level: LogLevel.info,
        tag: 'LOG',
        title: '日志已清空',
      ),
    );
  }
}
