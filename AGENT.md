# AGENT.md — 项目背景与协作维护指南

> 本文件供后续参与开发的协作者或 AI 助手快速理解项目当前状态、硬性约束与验证标准。历史重构需求（五模式、RDP/Moonlight 双协议、Parsec VDD 旋转、共享悬浮窗、双源手机镜像、16 KB 对齐、统计页与无障碍检测）均已完成并合入 `main`。

---

## 1. 当前系统核心事实

- **技术栈**：
  - Windows 11 宿主（`pc/`）：Python 3.12 + PySide6 + `qfluentwidgets` + 内置 Rust `ironrdp-server`（`pc/rdp_server/` -> `tools/screenconnect-rdp-server.exe`）。
  - Android 12+ 客户端（`mobile/`）：Flutter + Material 3 + Kotlin + Rust JNI（`mobile/android/app/src/main/rust/sc_rdp_client/` -> `libsc_rdp_client.so`）+ C JNI（`mobile/android/app/src/main/cpp/` -> `libsc_moonlight.so`）。
- **核心串流与控制链路**：
  - `pc_mirror` / `extend`：RDP（DXGI + Windows Media Foundation H.264 MFT + MS-RDPEGFX AVC420，60+ FPS；Android NDK `AMediaCodec` 零拷贝解码）或 Moonlight（Sunshine/Apollo + `moonlight-common-c`）。
  - `phone_mirror`：`scrcpy-server` 与 Android 14+ 原生 `MediaProjection` 单应用/整屏投屏双源可切。
  - `share`：Parsec VDD 虚拟屏（不推全屏流）+ `ShareController` 鼠标穿透 + `ShareWindowTracker` 跨屏窗口裁切推流 (`SSW1`) + `ShareOverlayManager` 悬浮窗 + 双方案中文 IME。
  - 控制面：`pc/transport/server.py` WebSocket `:8765`，全模式（非 `closed`）启用 `ClipboardSyncManager`。

---

## 2. 不可违背的工程约束

1. **Android 16 KB 页大小对齐**：
   - 严禁引入 4 KB 对齐的预编译 `.so`（如旧版 OpenSSL `libcrypto.so`/`libssl.so`）。
   - 修改 C/C++/Rust 原生代码后，必须执行 `zipalign -c -P 16 -v 4` 与 `llvm-readelf -l` 验证所有 `.so` 的 `LOAD` 段对齐为 `0x4000`。
2. **Win32 非管理员触控注入兼容性（`pc/input/injector.py`）**：
   - `CreateSyntheticPointerDevice` 在非管理员下返回 `ERROR_ACCESS_DENIED (5)` 属正常现象，必须保留 `InitializeTouchInjection` + `InjectTouchInput` 回退路径。
   - `InjectTouchInput` 回退路径**绝对不要**填充 `frameId`、`POINTER_FLAG_PRIMARY`、`POINTER_FLAG_CONFIDENCE` 或 `Raw` 坐标字段（否则稳定报 `GetLastError=87`）。
3. **PyAV / FFmpeg 帧步长对齐（`pc/ui/phone_mirror_window.py`）**：
   - 构造 `QImage` 前必须对 numpy RGB 数组执行 `np.ascontiguousarray(rgb)` 并显式传入 `int(rgb_c.strides[0])`，避免奇数或非 16 对齐分辨率（如 `858x1920`）触发 `BufferError` 导致黑屏。
4. **Parsec VDD 限制与行为（`pc/virtual_display/`）**：
   - 必须保持 ≤100 ms 的 `IOCTL_UPDATE` 保活心跳；建屏时若遇到竖屏尺寸需先按横屏建屏再旋转；多屏模式下优先放置在虚拟桌面最右侧避免坐标重叠。
5. **第三方上游目录勿随意改动**：
   - `parsec-vdd-main/` 与 `mobile/android/app/src/main/cpp/moonlight-common-c/` 属于上游参考/依赖源码，不要修改其上游文档。

---

## 3. 提交前必须通过的验证

1. **PC Python**：
   ```powershell
   pc\.venv\Scripts\python.exe -m py_compile pc\main.py pc\ui\main_window.py pc\transport\server.py pc\capture\dxgi_capture.py pc\streaming\moonlight_host.py pc\streaming\rdp_host.py pc\streaming\scrcpy_host.py pc\input\injector.py pc\input\keyboard_capture.py
   pc\.venv\Scripts\python.exe pc\tests\test_core.py
   ```
2. **PC Rust RDP 服务端**（仅改动 `pc/rdp_server/` 时）：
   ```powershell
   cd pc\rdp_server
   cargo build --release
   Copy-Item -Force target\release\screenconnect-rdp-server.exe ..\..\tools\screenconnect-rdp-server.exe
   ```
   确认 0 warning 并冒烟测试 `--port 13390` TCP 监听正常。
3. **Android 客户端**（改动 `mobile/` 时）：
   ```powershell
   cd mobile
   flutter analyze
   flutter build apk --debug --target-platform android-arm64
   zipalign -c -P 16 -v 4 build\app\outputs\flutter-apk\app-debug.apk
   ```
4. **提交规范**：每次完成一组需求并验证通过后，整理为单个简洁 commit 推送至 `origin/main`。
