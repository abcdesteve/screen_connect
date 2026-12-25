import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import '../../main.dart' show ConnectMode, session;

/// Full-screen video surface (mirror / extend modes).
/// The decoded HEVC frames are a Flutter Texture owned by the native
/// MediaCodecService; we only display it here.
///
/// The texture id is read from the session at build time — the decoder
/// is re-created on lock/unlock and resume, which swaps the id while
/// this screen stays mounted.
class VideoScreen extends StatefulWidget {
  const VideoScreen({super.key});

  @override
  State<VideoScreen> createState() => _VideoScreenState();
}

class _VideoScreenState extends State<VideoScreen> {
  bool _oriented = false;

  @override
  void initState() {
    super.initState();
    // 'config' may arrive a moment after the screen is built, so also
    // react to session notifications until the orientation applied once.
    session.addListener(_onSessionChanged);
    _autoOrient();
  }

  @override
  void dispose() {
    session.removeListener(_onSessionChanged);
    super.dispose();
  }

  void _onSessionChanged() => _autoOrient();

  /// Auto-rotate once to match the stream aspect (landscape stream ->
  /// landscape, portrait stream -> portrait), then release to all
  /// orientations so the user can rotate freely afterwards.
  Future<void> _autoOrient() async {
    if (_oriented) return;
    final w = session.videoW;
    final h = session.videoH;
    if (w == null || h == null) return;
    _oriented = true;
    final landscape = w > h;
    await SystemChrome.setPreferredOrientations([
      if (landscape) ...[
        DeviceOrientation.landscapeLeft,
        DeviceOrientation.landscapeRight,
      ] else ...[
        DeviceOrientation.portraitUp,
        DeviceOrientation.portraitDown,
      ],
    ]);
    // Wait for the rotation animation, then allow free rotation.
    await Future<void>.delayed(const Duration(milliseconds: 700));
    if (!mounted) return;
    SystemChrome.setPreferredOrientations(const [
      DeviceOrientation.portraitUp,
      DeviceOrientation.portraitDown,
      DeviceOrientation.landscapeLeft,
      DeviceOrientation.landscapeRight,
    ]);
  }

  @override
  Widget build(BuildContext context) {
    return PopScope(
      canPop: false,
      onPopInvokedWithResult: (didPop, _) {
        if (didPop) return;
        // 先向 PC 发送 mode='closed' 再断链: disconnect() 会关闭 ws,
        // 'closed' 必须在 socket 还开着时送达,PC 才能停掉所有模式
        // (否则背滑后 PC 端模式还活着,重连又回到原模式,无法退出)。
        // disconnect() 本身会把本地 mode 复位为 share。
        if (session.mode != ConnectMode.closed) {
          session.ws.sendJson({'t': 'mode', 'mode': ConnectMode.closed});
        }
        // System back: tear down the session (mode + overlay + decoder +
        // socket) and fall back to the connection page.
        session.disconnect();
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
                final id = int.tryParse(session.textureIdStr ?? '');
                if (id == null || w == null || h == null) {
                  return const Center(
                    child: CircularProgressIndicator(color: Colors.white),
                  );
                }
                // Aspect-fit: scale uniformly to fill maximally without
                // stretching; mismatched areas stay as black bars.
                return Center(
                  child: FittedBox(
                    fit: BoxFit.contain,
                    child: SizedBox(
                      width: w.toDouble(),
                      height: h.toDouble(),
                      child: Texture(textureId: id),
                    ),
                  ),
                );
              },
            ),
            if (session.decoderError != null)
              Positioned(
                left: 12,
                right: 12,
                bottom: 12,
                child: SafeArea(
                  child: Card(
                    color: const Color(0xFFB00020),
                    child: Padding(
                      padding: const EdgeInsets.all(12),
                      child: Row(
                        children: [
                          const Icon(Icons.warning_amber_rounded,
                              color: Colors.white, size: 20),
                          const SizedBox(width: 8),
                          Expanded(
                            child: Text(
                              '视频解码失败：${session.decoderError}',
                              style: const TextStyle(color: Colors.white),
                            ),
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