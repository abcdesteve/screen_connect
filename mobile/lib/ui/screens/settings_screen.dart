import 'package:flutter/material.dart';

import '../../main.dart' show session;
import '../../services/input_bridge.dart';

/// Streaming parameters settings screen (synchronized bidirectionally with PC).
class SettingsScreen extends StatefulWidget {
  const SettingsScreen({super.key});

  @override
  State<SettingsScreen> createState() => _SettingsScreenState();
}

class _SettingsScreenState extends State<SettingsScreen> {
  Map<String, dynamic> _nativeStatus = const {};

  @override
  void initState() {
    super.initState();
    _loadStatus();
  }

  Future<void> _loadStatus() async {
    final s = await InputBridge.streamStatus();
    if (mounted) setState(() => _nativeStatus = s);
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(title: const Text('串流参数设置')),
      body: ListenableBuilder(
        listenable: session,
        builder: (context, _) {
          final rdpOk = _nativeStatus['rdpLoaded'] == true;
          final mlOk = _nativeStatus['moonlightLoaded'] == true;
          final isRunning = session.connected && session.mode != 'closed';
          final isMoonlightRunning = isRunning && session.protocol == 'moonlight';
          return ListView(
            padding: const EdgeInsets.all(16),
            children: [
              if (isRunning) ...[
                Card(
                  elevation: 0,
                  color: Theme.of(context).colorScheme.secondaryContainer,
                  shape: RoundedRectangleBorder(
                    borderRadius: BorderRadius.circular(12),
                  ),
                  child: Padding(
                    padding: const EdgeInsets.all(12),
                    child: Row(
                      children: [
                        Icon(
                          Icons.lock_outline,
                          size: 18,
                          color: Theme.of(context).colorScheme.onSecondaryContainer,
                        ),
                        const SizedBox(width: 8),
                        Expanded(
                          child: Text(
                            '当前正在运行（${session.mode}）：协议、编码格式与投屏源已锁定，请先切回「关闭」模式再修改。',
                            style: TextStyle(
                              fontSize: 12.5,
                              color: Theme.of(context).colorScheme.onSecondaryContainer,
                            ),
                          ),
                        ),
                      ],
                    ),
                  ),
                ),
                const SizedBox(height: 12),
              ],
              Card(
                elevation: 0,
                shape: RoundedRectangleBorder(
                  borderRadius: BorderRadius.circular(12),
                  side: BorderSide(color: Theme.of(context).colorScheme.outlineVariant),
                ),
                child: Padding(
                  padding: const EdgeInsets.all(16),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text('串流协议（RDP / Moonlight 双协议）',
                          style: Theme.of(context).textTheme.titleMedium),
                      const SizedBox(height: 10),
                      SegmentedButton<String>(
                        segments: const [
                          ButtonSegment(value: 'rdp', label: Text('RDP (IronRDP/FreeRDP)')),
                          ButtonSegment(value: 'moonlight', label: Text('Moonlight')),
                        ],
                        selected: {session.protocol},
                        onSelectionChanged: isRunning
                            ? null
                            : (s) => session.pushStreamParams(newProtocol: s.first),
                      ),
                      const SizedBox(height: 10),
                      Text(
                        '原生引擎状态：RDP(${rdpOk ? "已加载" : "未加载"}) · '
                        'Moonlight(${mlOk ? "已加载" : "未加载"})',
                        style: Theme.of(context).textTheme.bodySmall,
                      ),
                      if (session.moonlightPin != null) ...[
                        const SizedBox(height: 8),
                        Chip(
                          avatar: const Icon(Icons.pin),
                          label: Text('Moonlight 配对 PIN: ${session.moonlightPin}'),
                        ),
                      ],
                    ],
                  ),
                ),
              ),
              const SizedBox(height: 16),
              Card(
                elevation: 0,
                shape: RoundedRectangleBorder(
                  borderRadius: BorderRadius.circular(12),
                  side: BorderSide(color: Theme.of(context).colorScheme.outlineVariant),
                ),
                child: Padding(
                  padding: const EdgeInsets.all(16),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text('画质与帧率（修改后同步至 PC）',
                          style: Theme.of(context).textTheme.titleMedium),
                      const SizedBox(height: 12),
                      Row(
                        children: [
                          const Text('编码格式'),
                          const Spacer(),
                          DropdownButton<String>(
                            value: session.protocol == 'rdp'
                                ? 'h264'
                                : (['hevc', 'h264', 'av1'].contains(session.codec)
                                    ? session.codec
                                    : 'hevc'),
                            items: const [
                              DropdownMenuItem(value: 'hevc', child: Text('HEVC (H.265)')),
                              DropdownMenuItem(value: 'h264', child: Text('H.264 (AVC)')),
                              DropdownMenuItem(value: 'av1', child: Text('AV1')),
                            ],
                            onChanged: (isRunning || session.protocol == 'rdp')
                                ? null
                                : (v) {
                                    if (v != null) session.pushStreamParams(newCodec: v);
                                  },
                          ),
                        ],
                      ),
                      if (session.protocol == 'rdp')
                        Padding(
                          padding: const EdgeInsets.only(bottom: 4),
                          child: Text(
                            '当前为 RDP 协议：MS-RDPEGFX 规范固定使用 H.264 硬件编码；如需 H.265/AV1 请切至 Moonlight。',
                            style: Theme.of(context).textTheme.bodySmall,
                          ),
                        ),
                      const SizedBox(height: 8),
                      Row(
                        children: [
                          const Text('分辨率档位'),
                          const Spacer(),
                          DropdownButton<String>(
                            value: const [
                              'native',
                              '360p',
                              '540p',
                              '720p',
                              '1080p',
                              '1440p',
                              '2160p',
                            ].contains(session.resolutionTier)
                                ? session.resolutionTier
                                : 'native',
                            items: const [
                              DropdownMenuItem(value: 'native', child: Text('原生分辨率')),
                              DropdownMenuItem(value: '360p', child: Text('360p')),
                              DropdownMenuItem(value: '540p', child: Text('540p')),
                              DropdownMenuItem(value: '720p', child: Text('720p')),
                              DropdownMenuItem(value: '1080p', child: Text('1080p')),
                              DropdownMenuItem(value: '1440p', child: Text('1440p (2K)')),
                              DropdownMenuItem(value: '2160p', child: Text('2160p (4K)')),
                            ],
                            onChanged: isMoonlightRunning
                                ? null
                                : (v) {
                                    if (v != null) {
                                      session.pushStreamParams(newResolutionTier: v);
                                    }
                                  },
                          ),
                        ],
                      ),
                      const SizedBox(height: 8),
                      Text('码率: ${(session.bitrateKbps / 1000).toStringAsFixed(1)} Mbps'),
                      Slider(
                        min: 1.0,
                        max: 80.0,
                        divisions: 79,
                        value: (session.bitrateKbps / 1000.0).clamp(1.0, 80.0),
                        label: '${(session.bitrateKbps / 1000).toStringAsFixed(0)} Mbps',
                        onChanged: isMoonlightRunning
                            ? null
                            : (v) => session.pushStreamParams(
                                newBitrateKbps: (v * 1000).round()),
                      ),
                      Text('目标帧率: ${session.fps} FPS'),
                      Slider(
                        min: 15,
                        max: 120,
                        divisions: 7,
                        value: session.fps.toDouble().clamp(15, 120),
                        label: '${session.fps} FPS',
                        onChanged: isMoonlightRunning
                            ? null
                            : (v) => session.pushStreamParams(newFps: v.round()),
                      ),
                    ],
                  ),
                ),
              ),
              const SizedBox(height: 16),
              Card(
                elevation: 0,
                shape: RoundedRectangleBorder(
                  borderRadius: BorderRadius.circular(12),
                  side: BorderSide(color: Theme.of(context).colorScheme.outlineVariant),
                ),
                child: Padding(
                  padding: const EdgeInsets.all(16),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text('共享模式输入法 (IME)',
                          style: Theme.of(context).textTheme.titleMedium),
                      const SizedBox(height: 10),
                      SegmentedButton<String>(
                        segments: const [
                          ButtonSegment(value: 'android', label: Text('安卓端 IME (推荐)')),
                          ButtonSegment(value: 'windows', label: Text('Win 端可见候选条')),
                        ],
                        selected: {session.imeMode},
                        onSelectionChanged: (s) =>
                            session.pushStreamParams(newImeMode: s.first),
                      ),
                    ],
                  ),
                ),
              ),
              const SizedBox(height: 16),
              Card(
                elevation: 0,
                shape: RoundedRectangleBorder(
                  borderRadius: BorderRadius.circular(12),
                  side: BorderSide(color: Theme.of(context).colorScheme.outlineVariant),
                ),
                child: Padding(
                  padding: const EdgeInsets.all(16),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text('手机镜像投屏方式',
                          style: Theme.of(context).textTheme.titleMedium),
                      const SizedBox(height: 6),
                      Text(
                        '同时兼容 scrcpy（ADB 整屏免弹窗）与安卓原生投屏（Android 14+ 支持选择单个应用 / 无线免 ADB）',
                        style: Theme.of(context).textTheme.bodySmall,
                      ),
                      const SizedBox(height: 10),
                      SegmentedButton<String>(
                        segments: const [
                          ButtonSegment(value: 'auto', label: Text('自动')),
                          ButtonSegment(value: 'scrcpy', label: Text('scrcpy')),
                          ButtonSegment(value: 'android_cast', label: Text('选应用/原生')),
                        ],
                        selected: {session.phoneMirrorSource},
                        onSelectionChanged: isRunning
                            ? null
                            : (s) => session.pushStreamParams(
                                newPhoneMirrorSource: s.first),
                      ),
                    ],
                  ),
                ),
              ),
            ],
          );
        },
      ),
    );
  }
}
