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
    _usbConnect();
    session.addListener(_onSessionChanged);
    WidgetsBinding.instance.addPostFrameCallback((_) {
      _checkStartupAccessibility();
    });
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.resumed) {
      _checkPermissions(promptIfMissing: false);
    }
  }

  void _onSessionChanged() {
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

  Future<void> _checkPermissions({bool promptIfMissing = false}) async {
    setState(() => _checking = true);
    try {
      final r = await InputBridge.checkPermissions();
      final a11yEnabled = r['accessibility'] == true;
      final a11yBound = r['accessibilityBound'] == true;
      _permState['accessibility'] = a11yEnabled && a11yBound;
      _permState['overlay'] = r['overlay'];
      _permState['imeEnabled'] = r['imeEnabled'];
    } catch (_) {
      _permState['accessibility'] =
          _permState['overlay'] = _permState['imeEnabled'] = false;
    }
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
              const _ModeCard(),
              const SizedBox(height: 16),
              _UsbCard(status: _usbStatus, onConnect: _usbConnect),
              const SizedBox(height: 16),
              _IpCard(controller: _ipController, onConnect: _ipConnect),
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
  const _ModeCard();

  static const _modes = [
    (ConnectMode.closed, '关闭', Icons.power_settings_new),
    (ConnectMode.phoneMirror, '手机镜像', Icons.phone_android),
    (ConnectMode.pcMirror, '电脑镜像', Icons.desktop_windows),
    (ConnectMode.extend, '拓展', Icons.fit_screen),
    (ConnectMode.share, '共享', Icons.devices_other),
  ];

  @override
  Widget build(BuildContext context) {
    final current = session.mode;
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
              session.connected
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
                onSelectionChanged: session.connected
                    ? (s) {
                        final target = s.first;
                        AppLogger.instance.info('UI', 'request mode', target);
                        session.requestMode(target);
                      }
                    : null,
              ),
            ),
            if (session.connected && current == ConnectMode.phoneMirror) ...[
              const SizedBox(height: 12),
              Wrap(
                spacing: 8,
                runSpacing: 8,
                crossAxisAlignment: WrapCrossAlignment.center,
                children: [
                  FilledButton.tonalIcon(
                    onPressed: () => session.triggerNativeAppCast(),
                    icon: const Icon(Icons.apps, size: 18),
                    label: Text(session.phoneCastRunning ? '重新选择投屏应用' : '选择应用 / 原生投屏'),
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
      ('无障碍服务（鼠标穿透与焦点检测）', Icons.accessibility_new, state['accessibility'],
          () => InputBridge.openAccessibility()),
      ('悬浮窗权限（共享模式 Win 窗口悬浮展示）', Icons.layers, state['overlay'],
          () => InputBridge.openOverlay()),
      ('输入法（共享模式 PC 键盘直输）', Icons.keyboard, state['imeEnabled'],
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
