import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import '../../services/app_logger.dart';
import '../../services/input_bridge.dart';
import '../../services/net_discovery.dart';
import '../theme.dart';
import '../../main.dart' show ConnectMode, session;

/// 连接页含两个显式分离的路径:
///   1. USB  (adb reverse)  — PC 自动建立隧道,零配置
///   2. IP   (manual)       — 手动填写 PC 地址(WiFi / 网络共享)
class ConnectionScreen extends StatefulWidget {
  const ConnectionScreen({super.key});

  @override
  State<ConnectionScreen> createState() => _ConnectionScreenState();
}

class _ConnectionScreenState extends State<ConnectionScreen> {
  final _ipController = TextEditingController(text: 'ws://192.168.42.129:8765');
  final _usbStatus = ValueNotifier<String>('未搜索');
  final _permState = <String, bool?>{};
  bool _checking = false;

  @override
  void initState() {
    super.initState();
    // 回到连接页:释放视频页的一次性自动旋转,方向重新交还用户。
    SystemChrome.setPreferredOrientations(const [
      DeviceOrientation.portraitUp,
      DeviceOrientation.portraitDown,
      DeviceOrientation.landscapeLeft,
      DeviceOrientation.landscapeRight,
    ]);
    // USB 路径:打开即开始探测;PC 端需已运行并设置好 adb reverse。
    _usbConnect();
    // 断开(视频页回到本页)时重置 USB 状态并重新探测,保持旧行为:
    // 连接页每次回到都自动搜索一次。
    session.addListener(_onSessionChanged);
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
    session.removeListener(_onSessionChanged);
    _ipController.dispose();
    _usbStatus.dispose();
    super.dispose();
  }

  // ---- path 1: USB (adb reverse) -------------------------------------------
  Future<void> _usbConnect() async {
    if (session.connected || _usbStatus.value == '搜索中…') return;
    _usbStatus.value = '搜索中…';
    // 逐个尝试可达的候选地址,直到某个完成握手
    // (先 adb reverse,再接口网关)。
    final ips = await reachableIps();
    for (final ip in ips) {
      try {
        await session.connect('ws://$ip:8765',
            timeout: const Duration(seconds: 4));
        if (session.connected) {
          _usbStatus.value = '已连接 · $ip';
          return;
        }
      } catch (_) {
        // 候选在 WS 层失败;尝试下一个
      }
    }
    _usbStatus.value = ips.isEmpty ? '未找到 PC' : '连接失败: ${ips.join(", ")}';
  }

  // ---- path 2: IP (manual) ---------------------------------------------------
  Future<void> _ipConnect() async {
    final uri = _ipController.text.trim();
    if (uri.isEmpty) return;
    FocusScope.of(context).unfocus();
    try {
      await session.connect(uri, timeout: const Duration(seconds: 5));
      if (!session.connected) {
        _usbStatus.value = 'IP 连接失败';
      }
    } catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text('连接失败: $e')),
        );
      }
    }
  }

  Future<void> _checkPermissions() async {
    setState(() => _checking = true);
    try {
      final r = await InputBridge.checkPermissions();
      _permState['accessibility'] = r['accessibility'];
      _permState['overlay'] = r['overlay'];
      _permState['imeEnabled'] = r['imeEnabled'];
    } on PlatformException catch (e) {
      _permState['accessibility'] = _permState['overlay'] =
          _permState['imeEnabled'] = false;
      debugPrint('checkPermissions failed: ${e.message}');
    }
    if (mounted) setState(() => _checking = false);
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: const Text('ScreenConnect'),
        actions: [
          IconButton(
            tooltip: '检查权限',
            icon: const Icon(Icons.shield_outlined),
            onPressed: _checking ? null : _checkPermissions,
          ),
        ],
      ),
      // 监听 session,使 connected/mode 变化(由 PC 推送)能重建此页 ——
      // 仅连接卡片无法反映它们。
      body: ListenableBuilder(
        listenable: session,
        builder: (context, _) {
          return ListView(
            padding: const EdgeInsets.all(16),
            children: [
              if (session.connected)
                _ConnectedBanner(name: session.deviceName),
              _UsbCard(
                status: _usbStatus,
                onConnect: _usbConnect,
              ),
              const SizedBox(height: 16),
              _IpCard(
                controller: _ipController,
                onConnect: _ipConnect,
              ),
              const SizedBox(height: 16),
              _ModeCard(),
              const SizedBox(height: 16),
              _PermissionsCard(
                state: _permState,
                checking: _checking,
              ),
            ],
          );
        },
      ),
    );
  }
}

class _ConnectedBanner extends StatelessWidget {
  const _ConnectedBanner({required this.name});
  final String name;

  @override
  Widget build(BuildContext context) {
    return Card(
      elevation: 0,
      color: Theme.of(context).colorScheme.primaryContainer,
      shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
      child: Padding(
        padding: const EdgeInsets.all(12),
        child: Row(
          children: [
            const Icon(Icons.check_circle, color: Colors.green),
            const SizedBox(width: 8),
            Text('已连接 · $name',
                style: Theme.of(context).textTheme.titleMedium),
          ],
        ),
      ),
    );
  }
}

/// Path 1: USB via adb reverse. The PC app keeps a reverse tunnel alive, so
/// the tablet only needs to probe its own loopback 127.0.0.1:8765.
class _UsbCard extends StatelessWidget {
  const _UsbCard({required this.status, required this.onConnect});

  final ValueNotifier<String> status;
  final VoidCallback onConnect;

  @override
  Widget build(BuildContext context) {
    return Card(
      shape: RoundedRectangleBorder(
        borderRadius: BorderRadius.circular(12),
        side: BorderSide(
          color: Theme.of(context).colorScheme.outlineVariant,
        ),
      ),
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                const Icon(Icons.usb_outlined, size: 20),
                const SizedBox(width: 8),
                const Text('USB 连接（adb reverse）',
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
                        color: text.startsWith('已连接')
                            ? Colors.green
                            : (text == '未找到 PC'
                                ? Colors.orange
                                : Colors.red),
                      ),
                    const SizedBox(width: 6),
                    Expanded(
                      child: Text(
                        text,
                        overflow: TextOverflow.ellipsis,
                        maxLines: 2,
                      ),
                    ),
                    TextButton(
                      onPressed: searching ? null : onConnect,
                      child: const Text('重试'),
                    ),
                  ],
                );
              },
            ),
            const SizedBox(height: 8),
            Text(
              '无需任何网络配置：PC 端会自动建立 adb reverse 隧道，'
              '本应用搜索 PC 的 127.0.0.1:8765。'
              '如果一直“未找到 PC”，确认 PC 端应用已打开、'
              '平板 USB 调试已授权。',
              style: Theme.of(context).textTheme.bodySmall,
            ),
          ],
        ),
      ),
    );
  }
}

/// Path 2: manual IP entry (WiFi or USB tethering).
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
        side: BorderSide(
          color: Theme.of(context).colorScheme.outlineVariant,
        ),
      ),
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                const Icon(Icons.dns_outlined, size: 20),
                const SizedBox(width: 8),
                const Text('IP 手动连接',
                    style: TextStyle(fontWeight: FontWeight.w600)),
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
            Row(
              children: [
                Expanded(
                  child: FilledButton.icon(
                    onPressed: connected ? null : onConnect,
                    icon: const Icon(Icons.link),
                    label: const Text('连接'),
                  ),
                ),
              ],
            ),
            const SizedBox(height: 8),
            Text(
              '适用场景：WiFi 直连（平板与 PC 同路由器）或 USB 网络共享。'
              'PC 端“连接”页会显示本机监听地址，抄到这里即可。',
              style: Theme.of(context).textTheme.bodySmall,
            ),
          ],
        ),
      ),
    );
  }
}

/// 模式值。与 main.dart 的 ConnectMode 常量一一对应。
/// 'closed' = 关闭:通知 PC 停掉所有模式(暂停投屏/清理虚拟屏),
/// 本地不再期望视频流,等同"什么都不做"。
enum ModeValue { closed, share, mirror, extend }

/// 模式卡:展示当前模式,并允许平板主动向 PC 请求切换。
/// 共享 = 平板作为副屏输入主机;镜像/拓展 = PC 推送视频流。
class _ModeCard extends StatefulWidget {
  const _ModeCard();

  @override
  State<_ModeCard> createState() => _ModeCardState();
}

class _ModeCardState extends State<_ModeCard> {
  Future<void> _select(ModeValue value) async {
    final target = value.name; // share | mirror | extend | closed
    if (target == session.mode) return;
    final previous = session.mode;
    AppLogger.instance.info('UI', 'mode switch requested', '$previous -> $target');
    // 乐观更新:立即本地切换,视觉即时响应
    session.mode = target;
    session.notifyListeners();
    // 通知 PC;失败(未连接/发送时连接已断)则回滚本地状态并提示
    if (!session.connected ||
        !session.ws.isConnected ||
        !await _sendMode(target) ||
        !session.ws.isConnected) {
      session.mode = previous;
      session.notifyListeners();
      _snack('模式切换发送失败,已回滚');
      return;
    }
    AppLogger.instance.ok('UI', 'mode switch sent', '$previous -> $target');
  }

  /// 通过已连接的 WebSocket 发送 {'t':'mode','mode':...},
  /// 返回 false 表示 socket 已不可用(消息被丢弃)。
  Future<bool> _sendMode(String mode) async {
    await session.ws.sendJson({'t': 'mode', 'mode': mode});
    return session.ws.isConnected;
  }

  void _snack(String msg) {
    if (!mounted) return;
    ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text(msg)));
  }

  @override
  Widget build(BuildContext context) {
    final mode = session.mode;
    return Card(
      elevation: 0,
      shape: RoundedRectangleBorder(
        borderRadius: BorderRadius.circular(12),
        side: BorderSide(
          color: Theme.of(context).colorScheme.outlineVariant,
        ),
      ),
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            const Text('连接模式'),
            const SizedBox(height: 4),
            Text(
              session.connected
                  ? '当前模式由 PC 下发;点击可向 PC 请求切换'
                  : '未连接:切换仅本地生效,连接后生效',
              style: Theme.of(context).textTheme.bodySmall,
            ),
            const SizedBox(height: 12),
            SegmentedButton<ModeValue>(
              segments: const [
                ButtonSegment(
                    value: ModeValue.closed,
                    label: Text('关闭'),
                    icon: Icon(Icons.power_settings_new)),
                ButtonSegment(
                    value: ModeValue.share,
                    label: Text('共享'),
                    icon: Icon(Icons.devices)),
                ButtonSegment(
                    value: ModeValue.mirror,
                    label: Text('镜像'),
                    icon: Icon(Icons.monitor_outlined)),
                ButtonSegment(
                    value: ModeValue.extend,
                    label: Text('拓展'),
                    icon: Icon(Icons.expand)),
              ],
              selected: {_modeOf(mode)},
              showSelectedIcon: false,
              onSelectionChanged: (s) => _select(s.first),
            ),
          ],
        ),
      ),
    );
  }

  ModeValue _modeOf(String mode) => switch (mode) {
        ConnectMode.mirror => ModeValue.mirror,
        ConnectMode.extend => ModeValue.extend,
        ConnectMode.closed => ModeValue.closed,
        _ => ModeValue.share,
      };
}

class _PermissionsCard extends StatelessWidget {
  const _PermissionsCard({required this.state, required this.checking});

  final Map<String, bool?> state;
  final bool checking;

  @override
  Widget build(BuildContext context) {
    final items = <(String, IconData, bool?, VoidCallback)>[
      ('无障碍服务', Icons.accessibility_new, state['accessibility'],
          () => InputBridge.openAccessibility()),
      ('显示在其他应用上层', Icons.layers, state['overlay'],
          () => InputBridge.openOverlay()),
      ('输入法已启用', Icons.keyboard, state['imeEnabled'],
          () => InputBridge.openIme()),
    ];
    return Card(
      elevation: 0,
      shape: RoundedRectangleBorder(
        borderRadius: BorderRadius.circular(12),
        side: BorderSide(
          color: Theme.of(context).colorScheme.outlineVariant,
        ),
      ),
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                const Text('共享模式权限（仅共享模式需要）'),
                const Spacer(),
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
                leading: Icon(icon,
                    color: ok == true ? Colors.green : Colors.grey),
                title: Text(name),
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