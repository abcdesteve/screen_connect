import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import '../../services/app_logger.dart';

class LogScreen extends StatefulWidget {
  const LogScreen({super.key});

  @override
  State<LogScreen> createState() => _LogScreenState();
}

class _LogScreenState extends State<LogScreen> {
  StreamSubscription<LogEntry>? _sub;
  final ScrollController _scroll = ScrollController();
  bool _autoScroll = true;
  LogLevel? _filter;

  @override
  void initState() {
    super.initState();
    _sub = AppLogger.instance.stream.listen((_) {
      if (!mounted) return;
      setState(() {});
      if (_autoScroll && _scroll.hasClients) {
        WidgetsBinding.instance.addPostFrameCallback((_) {
          if (_scroll.hasClients) {
            _scroll.jumpTo(_scroll.position.maxScrollExtent);
          }
        });
      }
    });
  }

  @override
  void dispose() {
    _sub?.cancel();
    _scroll.dispose();
    super.dispose();
  }

  Color _levelColor(LogLevel level, ColorScheme cs) => switch (level) {
        LogLevel.debug => cs.onSurfaceVariant,
        LogLevel.info => cs.primary,
        LogLevel.ok => Colors.green,
        LogLevel.warn => Colors.orange,
        LogLevel.error => cs.error,
      };

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    final all = AppLogger.instance.entries;
    final visible =
        _filter == null ? all : all.where((e) => e.level == _filter).toList();

    return Scaffold(
      appBar: AppBar(
        title: const Text('运行日志'),
        actions: [
          IconButton(
            tooltip: _autoScroll ? '关闭自动滚动' : '开启自动滚动',
            icon: Icon(
                _autoScroll ? Icons.vertical_align_bottom : Icons.pause_circle),
            onPressed: () => setState(() => _autoScroll = !_autoScroll),
          ),
          IconButton(
            tooltip: '复制全部日志',
            icon: const Icon(Icons.copy_all),
            onPressed: () {
              final text = visible.map((e) => e.format()).join('\n');
              Clipboard.setData(ClipboardData(text: text));
              ScaffoldMessenger.of(context).showSnackBar(
                SnackBar(content: Text('已复制 ${visible.length} 条日志')),
              );
            },
          ),
          IconButton(
            tooltip: '清空',
            icon: const Icon(Icons.delete_outline),
            onPressed: () {
              AppLogger.instance.clear();
              setState(() {});
            },
          ),
        ],
      ),
      body: Column(
        children: [
          SingleChildScrollView(
            scrollDirection: Axis.horizontal,
            padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 6),
            child: Row(
              children: [
                FilterChip(
                  label: const Text('全部'),
                  selected: _filter == null,
                  onSelected: (_) => setState(() => _filter = null),
                ),
                const SizedBox(width: 6),
                for (final lvl in LogLevel.values) ...[
                  FilterChip(
                    label: Text(lvl.name.toUpperCase()),
                    selected: _filter == lvl,
                    onSelected: (_) => setState(
                        () => _filter = _filter == lvl ? null : lvl),
                  ),
                  const SizedBox(width: 6),
                ],
              ],
            ),
          ),
          const Divider(height: 1),
          Expanded(
            child: ListView.builder(
              controller: _scroll,
              padding: const EdgeInsets.all(8),
              itemCount: visible.length,
              itemBuilder: (context, idx) {
                final e = visible[idx];
                return Padding(
                  padding: const EdgeInsets.symmetric(vertical: 2),
                  child: SelectableText(
                    e.format(),
                    style: TextStyle(
                      fontFamily: 'monospace',
                      fontSize: 11.5,
                      color: _levelColor(e.level, cs),
                    ),
                  ),
                );
              },
            ),
          ),
        ],
      ),
    );
  }
}
