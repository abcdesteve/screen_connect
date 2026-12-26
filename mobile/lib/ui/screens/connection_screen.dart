import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import '../../main.dart' show ConnectMode, session;
import '../../services/app_logger.dart';
import '../../services/input_bridge.dart';
import '../../services/net_discovery.dart';

/// Home screen: USB (adb reverse) + Wireless IP + 5-Mode bidirectional selector + Share permissions.
class ConnectionScreen extends StatefulWidget {
  const ConnectionScreen({super.key});

  @override
  State<ConnectionScreen> createState() => _ConnectionScreenState();
}

class _ConnectionScreenState extends State<ConnectionScreen>
    with WidgetsBindingObserver {
  final _ipController = TextEditingController(text: 'ws://192.168.42.129:8765');
  final _usbStatus = ValueNotifier<String>('未搜索');
  final _permState = <String, bool?>{};
  bool _checking = false;
  bool _a11yDialogShown = false;
  bool _shareDialogOpen = false;
  String _lastMode = ConnectMode.closed;
  List<String> _shareUnavailable = const [];
  List<Map<String, dynamic>> _virtualDisplays = const [];
  bool _closingVd = false;

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    SystemChrome.setPreferredOrientations(const [
      DeviceOrientation.portraitUp,
      DeviceOrientation.portraitDown,
      DeviceOrientation.landscapeLeft,
      DeviceOrientation.landscapeRight,
    ]);
    _lastMode = session.mode;
    _usbConnect();
    session.addListener(_onSessionChanged);
    WidgetsBinding.instance.addPostFrameCallback((_) {
      _checkStartupAccessibility();
      _refreshVirtualDisplays();
    });
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.resumed) {
      _checkPermissions(promptIfMissing: false);
      _refreshVirtualDisplays();
    }
  }

  Future<void> _refreshVirtualDisplays() async {
    final list = await InputBridge.listVirtualDisplays();
    if (mounted) setState(() => _virtualDisplays = list);
  }

  Future<void> _forceCloseVirtualDisplays() async {
    if (_closingVd) return;
    setState(() => _closingVd = true);
    try {
      // 1. If connected to PC, also ask PC to stop scrcpy & pkill via ADB
      if (session.connected) {
        await session.ws.sendJson({'t': 'cleanup_android_vd'});
      }
      // 2. Trigger on-device watchdog kill switch (works completely offline even after unplugging!)
      final remaining = await InputBridge.forceCloseVirtualDisplays();
      if (!mounted) return;
      setState(() => _virtualDisplays = remaining);
      final msg = remaining.isEmpty
          ? '已强制关闭所有安卓虚拟屏，侧滑返回手势已恢复'
          : '仍检测到 ${remaining.length} 个旧版残留虚拟屏（若为旧版启动且已拔线，重插电脑或重启一次手机即可彻底清除）';
      ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text(msg)));
    } finally {
      if (mounted) setState(() => _closingVd = false);
    }
  }

  void _onSessionChanged() {
    final curMode = session.mode;
    if (curMode != _lastMode) {
      _lastMode = curMode;
      if (session.connected && curMode == ConnectMode.share) {
        WidgetsBinding.instance.addPostFrameCallback((_) {
          _checkSharePermissionsOnEnter();
        });
      } else if (curMode != ConnectMode.share && _shareUnavailable.isNotEmpty) {
        if (mounted) setState(() => _shareUnavailable = const []);
      }
    }
    if (session.connected) return;
    if (_usbStatus.value != '未搜索' && _usbStatus.value != '搜索中…') {
      _usbStatus.value = '未搜索';
      _usbConnect();
    }
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    session.removeListener(_onSessionChanged);
    _ipController.dispose();
    _usbStatus.dispose();
    super.dispose();
  }

  Future<void> _usbConnect() async {
    if (session.connected || _usbStatus.value == '搜索中…') return;
    _usbStatus.value = '搜索中…';
    final ips = await reachableIps();
    for (final ip in ips) {
      try {
        await session.connect('ws://$ip:8765', timeout: const Duration(seconds: 4));
        if (session.connected) {
          _usbStatus.value = '已连接 · $ip';
          return;
        }
      } catch (_) {}
    }
    _usbStatus.value = ips.isEmpty ? '未找到 PC' : '连接失败: ${ips.join(", ")}';
  }

  Future<void> _ipConnect() async {
    final uri = _ipController.text.trim();
    if (uri.isEmpty) return;
    FocusScope.of(context).unfocus();
    try {
      await session.connect(uri, timeout: const Duration(seconds: 5));
    } catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text('连接失败: $e')),
        );
      }
    }
  }

  Future<void> _checkStartupAccessibility() async {
    await _checkPermissions(promptIfMissing: true);
  }

  Future<List<({String title, String impact, VoidCallback open})>>
      _fetchMissingSharePermissions() async {
    bool a11yEnabled = false;
    bool a11yBound = false;
    bool overlay = false;
    bool imeEnabled = false;
    try {
      final r = await InputBridge.checkPermissions();
      a11yEnabled = r['accessibility'] == true;
      a11yBound = r['accessibilityBound'] == true;
      overlay = r['overlay'] == true;
      imeEnabled = r['imeEnabled'] == true;
      AppLogger.instance.info(
        'PERM',
        'checked',
        'a11y=$a11yEnabled bound=$a11yBound overlay=$overlay ime=$imeEnabled',
      );
    } catch (e) {
      AppLogger.instance.warn('PERM', 'checkPermissions failed', '$e');
    }

    _permState['accessibility'] = a11yEnabled;
    _permState['overlay'] = overlay;
    _permState['imeEnabled'] = imeEnabled;

    final missing = <({String title, String impact, VoidCallback open})>[];
    if (!a11yEnabled) {
      missing.add((
        title: '无障碍服务',
        impact: '鼠标虚拟光标、点击/长按/拖拽/滚轮操控安卓、右键返回及输入框焦点检测不可用',
        open: InputBridge.openAccessibility,
      ));
    } else if (!a11yBound) {
      missing.add((
        title: '无障碍服务（已开启但未绑定，请重新开关）',
        impact: '系统尚未绑定服务，请关闭再重新开启 ScreenConnect 无障碍',
        open: InputBridge.openAccessibility,
      ));
    }
    if (!overlay) {
      missing.add((
        title: '悬浮窗权限（显示在其他应用上层）',
        impact: '将 Windows 应用拖入安卓悬浮展示与反向触控不可用（部分机型光标也会受限）',
        open: InputBridge.openOverlay,
      ));
    }
    if (mounted && session.mode == ConnectMode.share) {
      setState(() {
        _shareUnavailable = missing.map((m) => '${m.title}：${m.impact}').toList();
      });
    }
    return missing;
  }

  Future<void> _checkSharePermissionsOnEnter() async {
    if (!mounted || _shareDialogOpen) return;
    final initialMissing = await _fetchMissingSharePermissions();
    if (!mounted || initialMissing.isEmpty) return;

    _shareDialogOpen = true;
    var currentMissing = initialMissing;
    try {
      final action = await showDialog<String>(
        context: context,
        barrierDismissible: false,
        builder: (ctx) => StatefulBuilder(
          builder: (ctx, setDlgState) => AlertDialog(
            icon: const Icon(Icons.shield_outlined, size: 32),
            title: const Text('共享模式权限检查'),
            content: SingleChildScrollView(
              child: Column(
                mainAxisSize: MainAxisSize.min,
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  const Text(
                    '切换到共享模式需要以下权限，否则对应功能将无法使用：',
                    style: TextStyle(fontSize: 13.5),
                  ),
                  const SizedBox(height: 12),
                  for (final item in currentMissing) ...[
                    Container(
                      margin: const EdgeInsets.only(bottom: 10),
                      padding: const EdgeInsets.all(10),
                      decoration: BoxDecoration(
                        borderRadius: BorderRadius.circular(8),
                        color: Theme.of(ctx)
                            .colorScheme
                            .surfaceContainerHighest
                            .withValues(alpha: 0.6),
                      ),
                      child: Row(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          Expanded(
                            child: Column(
                              crossAxisAlignment: CrossAxisAlignment.start,
                              children: [
                                Text(
                                  item.title,
                                  style: const TextStyle(
                                    fontWeight: FontWeight.w600,
                                    fontSize: 13.5,
                                  ),
                                ),
                                const SizedBox(height: 3),
                                Text(
                                  item.impact,
                                  style: Theme.of(ctx).textTheme.bodySmall,
                                ),
                              ],
                            ),
                          ),
                          const SizedBox(width: 8),
                          FilledButton.tonal(
                            onPressed: item.open,
                            child: const Text('去开启'),
                          ),
                        ],
                      ),
                    ),
                  ],
                ],
              ),
            ),
            actions: [
              TextButton(
                onPressed: () => Navigator.of(ctx).pop('skip'),
                child: const Text('跳过'),
              ),
              FilledButton(
                onPressed: () async {
                  final updated = await _fetchMissingSharePermissions();
                  if (!ctx.mounted) return;
                  if (updated.isEmpty) {
                    Navigator.of(ctx).pop('granted');
                  } else {
                    setDlgState(() => currentMissing = updated);
                  }
                },
                child: const Text('我已开启，重新检测'),
              ),
            ],
          ),
        ),
      );

      if (!mounted) return;
      if (action == 'granted') {
        setState(() => _shareUnavailable = const []);
        ScaffoldMessenger.of(context).showSnackBar(
          const SnackBar(content: Text('共享模式所需权限已全部开启')),
        );
      } else if (action == 'skip') {
        final stillMissing = await _fetchMissingSharePermissions();
        if (!mounted || stillMissing.isEmpty) return;
        await showDialog<void>(
          context: context,
          builder: (ctx) => AlertDialog(
            icon: const Icon(Icons.warning_amber_rounded,
                size: 32, color: Colors.orange),
            title: const Text('已跳过权限 — 部分功能不可用'),
            content: SingleChildScrollView(
              child: Column(
                mainAxisSize: MainAxisSize.min,
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  const Text('由于未开启以下权限，当前共享模式中对应功能不可用：'),
                  const SizedBox(height: 10),
                  for (final item in stillMissing)
                    Padding(
                      padding: const EdgeInsets.only(bottom: 8),
                      child: Text('• ${item.title}：\n  ${item.impact}'),
                    ),
                  const SizedBox(height: 4),
                  Text(
                    '你随时可以在首页底部的「共享模式权限」卡片中重新开启。',
                    style: Theme.of(ctx).textTheme.bodySmall,
                  ),
                ],
              ),
            ),
            actions: [
              FilledButton(
                onPressed: () => Navigator.of(ctx).pop(),
                child: const Text('我知道了'),
              ),
            ],
          ),
        );
      }
    } finally {
      _shareDialogOpen = false;
    }
  }

  Future<void> _checkPermissions({bool promptIfMissing = false}) async {
    setState(() => _checking = true);
    await _fetchMissingSharePermissions();
    if (!mounted) return;
    setState(() => _checking = false);

    if (promptIfMissing &&
        !_a11yDialogShown &&
        _permState['accessibility'] != true) {
      _a11yDialogShown = true;
      await showDialog<void>(
        context: context,
        builder: (ctx) => AlertDialog(
          icon: const Icon(Icons.accessibility_new, size: 32),
          title: const Text('未开启无障碍服务'),
          content: const Text(
            '检测到尚未开启 ScreenConnect 的无障碍服务。\n\n'
            '共享模式的鼠标流转/点击、输入框焦点检测以及安卓原生投屏反控均依赖无障碍权限，'
            '是否立即前往系统设置开启？',
          ),
          actions: [
            TextButton(
              onPressed: () => Navigator.of(ctx).pop(),
              child: const Text('暂不开启'),
            ),
            FilledButton(
              onPressed: () {
                Navigator.of(ctx).pop();
                InputBridge.openAccessibility();
              },
              child: const Text('前往开启'),
            ),
          ],
        ),
      );
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: const Text('ScreenConnect'),
        actions: [
          IconButton(
            tooltip: '检查共享权限',
            icon: const Icon(Icons.shield_outlined),
            onPressed: _checking ? null : _checkPermissions,
          ),
        ],
      ),
      body: ListenableBuilder(
        listenable: session,
        builder: (context, _) {
          return ListView(
            padding: const EdgeInsets.all(16),
            children: [
              if (session.connected)
                _ConnectedBanner(
                  name: session.deviceName,
                  protocol: session.protocol,
                  onDisconnect: () => session.disconnect(),
                ),
              const SizedBox(height: 12),
              _ModeCard(
                currentMode: session.mode,
                connected: session.connected,
                phoneCastRunning: session.phoneCastRunning,
              ),
              if (session.mode == ConnectMode.share &&
                  _shareUnavailable.isNotEmpty) ...[
                const SizedBox(height: 12),
                Card(
                  elevation: 0,
                  color: Theme.of(context).colorScheme.errorContainer,
                  shape: RoundedRectangleBorder(
                    borderRadius: BorderRadius.circular(12),
                  ),
                  child: Padding(
                    padding: const EdgeInsets.all(14),
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Row(
                          children: [
                            Icon(
                              Icons.warning_amber_rounded,
                              size: 20,
                              color: Theme.of(context)
                                  .colorScheme
                                  .onErrorContainer,
                            ),
                            const SizedBox(width: 8),
                            Expanded(
                              child: Text(
                                '共享模式部分功能当前不可用',
                                style: TextStyle(
                                  fontWeight: FontWeight.w600,
                                  color: Theme.of(context)
                                      .colorScheme
                                      .onErrorContainer,
                                ),
                              ),
                            ),
                            TextButton(
                              onPressed: _checkSharePermissionsOnEnter,
                              child: const Text('去开启'),
                            ),
                          ],
                        ),
                        const SizedBox(height: 6),
                        for (final line in _shareUnavailable)
                          Padding(
                            padding: const EdgeInsets.only(bottom: 4),
                            child: Text(
                              '• $line',
                              style: TextStyle(
                                fontSize: 12.5,
                                color: Theme.of(context)
                                    .colorScheme
                                    .onErrorContainer,
                              ),
                            ),
                          ),
                      ],
                    ),
                  ),
                ),
              ],
              const SizedBox(height: 16),
              _UsbCard(status: _usbStatus, onConnect: _usbConnect),
              const SizedBox(height: 16),
              _IpCard(controller: _ipController, onConnect: _ipConnect),
              const SizedBox(height: 16),
              _VirtualDisplayCard(
                displays: _virtualDisplays,
                busy: _closingVd,
                onRefresh: _refreshVirtualDisplays,
                onForceClose: _forceCloseVirtualDisplays,
              ),
              const SizedBox(height: 16),
              _PermissionsCard(state: _permState, checking: _checking),
            ],
          );
        },
      ),
    );
  }
}

class _ConnectedBanner extends StatelessWidget {
  const _ConnectedBanner({
    required this.name,
    required this.protocol,
    required this.onDisconnect,
  });

  final String name;
  final String protocol;
  final VoidCallback onDisconnect;

  @override
  Widget build(BuildContext context) {
    return Card(
      elevation: 0,
      color: Theme.of(context).colorScheme.primaryContainer,
      shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
      child: Padding(
        padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 10),
        child: Row(
          children: [
            const Icon(Icons.check_circle, color: Colors.green),
            const SizedBox(width: 8),
            Expanded(
              child: Text(
                '已连接 · $name (${protocol.toUpperCase()})',
                style: Theme.of(context).textTheme.titleSmall,
              ),
            ),
            TextButton(onPressed: onDisconnect, child: const Text('断开')),
          ],
        ),
      ),
    );
  }
}

class _ModeCard extends StatelessWidget {
  const _ModeCard({
    required this.currentMode,
    required this.connected,
    required this.phoneCastRunning,
  });

  final String currentMode;
  final bool connected;
  final bool phoneCastRunning;

  static const _modes = [
    (ConnectMode.closed, '关闭', Icons.power_settings_new),
    (ConnectMode.phoneMirror, '手机镜像', Icons.phone_android),
    (ConnectMode.pcMirror, '电脑镜像', Icons.desktop_windows),
    (ConnectMode.extend, '拓展', Icons.fit_screen),
    (ConnectMode.share, '共享', Icons.devices_other),
  ];

  @override
  Widget build(BuildContext context) {
    final current = currentMode;
    return Card(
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
            Text('协同模式（双端双向同步）',
                style: Theme.of(context).textTheme.titleMedium),
            const SizedBox(height: 4),
            Text(
              connected
                  ? '选择模式立即同步到 PC；旋转屏幕将自动同步拓展/共享虚拟屏'
                  : '请先通过 USB 或 WiFi 连接 PC',
              style: Theme.of(context).textTheme.bodySmall,
            ),
            const SizedBox(height: 12),
            SingleChildScrollView(
              scrollDirection: Axis.horizontal,
              child: SegmentedButton<String>(
                segments: [
                  for (final (value, label, icon) in _modes)
                    ButtonSegment<String>(
                      value: value,
                      label: Text(label),
                      icon: Icon(icon, size: 18),
                    ),
                ],
                selected: {current},
                showSelectedIcon: false,
                onSelectionChanged: connected
                    ? (s) {
                        final target = s.first;
                        AppLogger.instance.info('UI', 'request mode', target);
                        session.requestMode(target);
                      }
                    : null,
              ),
            ),
            if (connected && current == ConnectMode.phoneMirror) ...[
              const SizedBox(height: 12),
              Wrap(
                spacing: 8,
                runSpacing: 8,
                crossAxisAlignment: WrapCrossAlignment.center,
                children: [
                  FilledButton.tonalIcon(
                    onPressed: () => session.triggerNativeAppCast(),
                    icon: const Icon(Icons.apps, size: 18),
                    label: Text(phoneCastRunning ? '重新选择投屏应用' : '选择应用 / 原生投屏'),
                  ),
                  OutlinedButton.icon(
                    onPressed: () async {
                      await session.pushStreamParams(newPhoneMirrorSource: 'scrcpy');
                      await session.ws.sendJson({'t': 'phone_cast_request', 'source': 'scrcpy'});
                    },
                    icon: const Icon(Icons.usb, size: 18),
                    label: const Text('切到 scrcpy'),
                  ),
                ],
              ),
            ],
          ],
        ),
      ),
    );
  }
}

class _UsbCard extends StatelessWidget {
  const _UsbCard({required this.status, required this.onConnect});

  final ValueNotifier<String> status;
  final VoidCallback onConnect;

  @override
  Widget build(BuildContext context) {
    return Card(
      shape: RoundedRectangleBorder(
        borderRadius: BorderRadius.circular(12),
        side: BorderSide(color: Theme.of(context).colorScheme.outlineVariant),
      ),
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            const Row(
              children: [
                Icon(Icons.usb_outlined, size: 20),
                SizedBox(width: 8),
                Text('有线连接（adb reverse）',
                    style: TextStyle(fontWeight: FontWeight.w600)),
              ],
            ),
            const SizedBox(height: 8),
            ValueListenableBuilder<String>(
              valueListenable: status,
              builder: (context, text, _) {
                final searching = text == '搜索中…';
                return Row(
                  children: [
                    if (searching)
                      const SizedBox(
                        width: 14,
                        height: 14,
                        child: CircularProgressIndicator(strokeWidth: 2),
                      )
                    else
                      Icon(
                        text.startsWith('已连接')
                            ? Icons.check_circle
                            : Icons.error_outline,
                        size: 16,
                        color: text.startsWith('已连接') ? Colors.green : Colors.orange,
                      ),
                    const SizedBox(width: 6),
                    Expanded(child: Text(text, maxLines: 2, overflow: TextOverflow.ellipsis)),
                    TextButton(
                      onPressed: searching ? null : onConnect,
                      child: const Text('重试'),
                    ),
                  ],
                );
              },
            ),
          ],
        ),
      ),
    );
  }
}

class _IpCard extends StatelessWidget {
  const _IpCard({required this.controller, required this.onConnect});

  final TextEditingController controller;
  final VoidCallback onConnect;

  @override
  Widget build(BuildContext context) {
    final connected = session.connected;
    return Card(
      shape: RoundedRectangleBorder(
        borderRadius: BorderRadius.circular(12),
        side: BorderSide(color: Theme.of(context).colorScheme.outlineVariant),
      ),
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            const Row(
              children: [
                Icon(Icons.wifi, size: 20),
                SizedBox(width: 8),
                Text('无线 / IP 手动连接', style: TextStyle(fontWeight: FontWeight.w600)),
              ],
            ),
            const SizedBox(height: 8),
            TextField(
              controller: controller,
              decoration: const InputDecoration(
                labelText: 'PC 地址 (ws://IP:8765)',
                border: OutlineInputBorder(),
              ),
              readOnly: connected,
            ),
            const SizedBox(height: 12),
            SizedBox(
              width: double.infinity,
              child: FilledButton.icon(
                onPressed: connected ? null : onConnect,
                icon: const Icon(Icons.link),
                label: const Text('连接 PC'),
              ),
            ),
          ],
        ),
      ),
    );
  }
}

class _PermissionsCard extends StatelessWidget {
  const _PermissionsCard({required this.state, required this.checking});

  final Map<String, bool?> state;
  final bool checking;

  @override
  Widget build(BuildContext context) {
    final items = <(String, IconData, bool?, VoidCallback)>[
      ('无障碍服务（鼠标穿透、焦点检测与文字注入）', Icons.accessibility_new, state['accessibility'],
          () => InputBridge.openAccessibility()),
      ('悬浮窗权限（共享模式 Win 窗口悬浮展示）', Icons.layers, state['overlay'],
          () => InputBridge.openOverlay()),
      ('可选：激活备用输入法（正常使用请保持手机默认输入法）', Icons.keyboard, state['imeEnabled'],
          () => InputBridge.openIme()),
    ];
    return Card(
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
            Row(
              children: [
                const Expanded(child: Text('共享模式权限（电脑镜像/拓展无需开启）')),
                if (checking)
                  const SizedBox(
                    width: 16,
                    height: 16,
                    child: CircularProgressIndicator(strokeWidth: 2),
                  ),
              ],
            ),
            const SizedBox(height: 8),
            for (final (name, icon, ok, open) in items)
              ListTile(
                contentPadding: EdgeInsets.zero,
                leading: Icon(icon, color: ok == true ? Colors.green : Colors.grey),
                title: Text(name, style: const TextStyle(fontSize: 13.5)),
                trailing: ok == true
                    ? const Icon(Icons.check_circle, color: Colors.green)
                    : TextButton(onPressed: open, child: const Text('开启')),
              ),
          ],
        ),
      ),
    );
  }
}

class _VirtualDisplayCard extends StatelessWidget {
  const _VirtualDisplayCard({
    required this.displays,
    required this.busy,
    required this.onRefresh,
    required this.onForceClose,
  });

  final List<Map<String, dynamic>> displays;
  final bool busy;
  final VoidCallback onRefresh;
  final VoidCallback onForceClose;

  @override
  Widget build(BuildContext context) {
    final hasVd = displays.isNotEmpty;
    final cs = Theme.of(context).colorScheme;
    return Card(
      elevation: 0,
      color: hasVd ? cs.errorContainer.withValues(alpha: 0.45) : null,
      shape: RoundedRectangleBorder(
        borderRadius: BorderRadius.circular(12),
        side: BorderSide(color: hasVd ? cs.error : cs.outlineVariant),
      ),
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                Icon(
                  Icons.connected_tv,
                  size: 20,
                  color: hasVd ? cs.error : cs.primary,
                ),
                const SizedBox(width: 8),
                const Expanded(
                  child: Text(
                    '安卓虚拟屏管理（应用流转）',
                    style: TextStyle(fontWeight: FontWeight.w600),
                  ),
                ),
                IconButton(
                  tooltip: '刷新虚拟屏状态',
                  icon: const Icon(Icons.refresh, size: 18),
                  onPressed: busy ? null : onRefresh,
                ),
              ],
            ),
            const SizedBox(height: 6),
            Text(
              hasVd
                  ? '检测到 ${displays.length} 个活动虚拟屏：'
                      '${displays.map((d) => "${d['name']}(${d['w']}×${d['h']})").join("、")}'
                  : '当前无残留虚拟屏（手机侧滑返回手势正常）',
              style: Theme.of(context).textTheme.bodySmall,
            ),
            const SizedBox(height: 10),
            SizedBox(
              width: double.infinity,
              child: FilledButton.tonalIcon(
                onPressed: busy ? null : onForceClose,
                style: hasVd
                    ? FilledButton.styleFrom(
                        backgroundColor: cs.error,
                        foregroundColor: cs.onError,
                      )
                    : null,
                icon: busy
                    ? const SizedBox(
                        width: 16,
                        height: 16,
                        child: CircularProgressIndicator(strokeWidth: 2),
                      )
                    : const Icon(Icons.power_settings_new, size: 18),
                label: Text(busy ? '正在强制关闭虚拟屏…' : '强制关闭安卓虚拟屏（恢复侧滑手势）'),
              ),
            ),
          ],
        ),
      ),
    );
  }
}
