import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import '../../main.dart' show ConnectMode, session;

/// Full-screen streaming surface for PC Mirror (`pc_mirror`) & Extend (`extend`).
///
/// Key guarantees:
///  - NEVER locks screen orientation: full 4-way auto-rotation stays enabled at all times!
///    In Extend mode, rotating Android triggers OrientationMonitor -> PC rotates Parsec VDD.
///  - Uses `BoxFit.contain` (aspect-fit) so the PC screen is NEVER stretched!
///  - Zero floating-window / overlay permissions required!
class VideoScreen extends StatefulWidget {
  const VideoScreen({super.key});

  @override
  State<VideoScreen> createState() => _VideoScreenState();
}

class _VideoScreenState extends State<VideoScreen> {
  bool _showHud = false;

  @override
  void initState() {
    super.initState();
    // Hide system bars for full-screen immersion, while keeping all 4 orientations unlocked!
    SystemChrome.setEnabledSystemUIMode(SystemUiMode.immersiveSticky);
    SystemChrome.setPreferredOrientations(const [
      DeviceOrientation.portraitUp,
      DeviceOrientation.portraitDown,
      DeviceOrientation.landscapeLeft,
      DeviceOrientation.landscapeRight,
    ]);
  }

  @override
  void dispose() {
    SystemChrome.setEnabledSystemUIMode(SystemUiMode.edgeToEdge);
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return PopScope(
      canPop: false,
      onPopInvokedWithResult: (didPop, _) {
        if (didPop) return;
        session.requestMode(ConnectMode.closed);
      },
      child: Scaffold(
        backgroundColor: Colors.black,
        body: Stack(
          fit: StackFit.expand,
          children: [
            ListenableBuilder(
              listenable: session,
              builder: (context, _) {
                final w = session.videoW;
                final h = session.videoH;
                final id = session.textureId;
                final ready = id != null && w != null && h != null;
                return Stack(
                  fit: StackFit.expand,
                  children: [
                    if (ready)
                      Center(
                        child: FittedBox(
                          fit: BoxFit.contain,
                          child: SizedBox(
                            width: w.toDouble(),
                            height: h.toDouble(),
                            child: Texture(textureId: id),
                          ),
                        ),
                      ),
                    if (!ready || !session.streamReady)
                      Center(
                        child: Column(
                          mainAxisSize: MainAxisSize.min,
                          children: [
                            const CircularProgressIndicator(color: Colors.white),
                            const SizedBox(height: 16),
                            Text(
                              session.streamStage.isNotEmpty
                                  ? session.streamStage
                                  : '正在连接 ${session.protocol.toUpperCase()} 串流…',
                              style: const TextStyle(color: Colors.white70),
                            ),
                          ],
                        ),
                      ),
                  ],
                );
              },
            ),
            // Subtle top-right HUD toggle pill to exit or inspect protocol/FPS
            Positioned(
              top: 12,
              right: 12,
              child: SafeArea(
                child: GestureDetector(
                  onTap: () => setState(() => _showHud = !_showHud),
                  child: Container(
                    padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 6),
                    decoration: BoxDecoration(
                      color: Colors.black54,
                      borderRadius: BorderRadius.circular(20),
                    ),
                    child: ListenableBuilder(
                      listenable: session,
                      builder: (context, _) => Row(
                        mainAxisSize: MainAxisSize.min,
                        children: [
                          Text(
                            '${session.protocol.toUpperCase()} · ${session.liveFps} FPS',
                            style: const TextStyle(color: Colors.white70, fontSize: 12),
                          ),
                          if (_showHud) ...[
                            const SizedBox(width: 8),
                            InkWell(
                              onTap: () => session.requestMode(ConnectMode.closed),
                              child: const Icon(Icons.close, color: Colors.white, size: 18),
                            ),
                          ],
                        ],
                      ),
                    ),
                  ),
                ),
              ),
            ),
            if (session.streamError != null)
              Positioned(
                left: 16,
                right: 16,
                bottom: 16,
                child: SafeArea(
                  child: Card(
                    color: const Color(0xFFB00020),
                    child: Padding(
                      padding: const EdgeInsets.all(12),
                      child: Row(
                        children: [
                          const Icon(Icons.warning_amber_rounded, color: Colors.white),
                          const SizedBox(width: 8),
                          Expanded(
                            child: Text(
                              '串流失败：${session.streamError}',
                              style: const TextStyle(color: Colors.white),
                            ),
                          ),
                          TextButton(
                            onPressed: () => session.requestMode(ConnectMode.closed),
                            child: const Text('返回', style: TextStyle(color: Colors.white)),
                          ),
                        ],
                      ),
                    ),
                  ),
                ),
              ),
          ],
        ),
      ),
    );
  }
}
