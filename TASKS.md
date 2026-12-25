# 任务清单

- [x] **T0 环境**：ACL 修复、uv venv 3.12、PySide6/qfluentwidgets/av/websockets/pywin32 入项目 venv
- [x] **T1 架构与协议**：ARCHITECTURE.md、docs/PROTOCOL.md（二进制帧头 0x53534331 + Annex-B；JSON 消息）
- [x] **T2 PC 通信层**：transport/server.py（WS 服务端 8765，平板拨入）+ adb.py（reverse 隧道）
- [x] **T3 PC 输入层**：mouse_capture（WH_MOUSE_LL）、keyboard_capture、injector（SendInput + PT_PEN InjectTouchInput）
- [x] **T4 PC 画面链路**：capture（DXGI/gdigrab）、encode（NVENC/libx265）、stream/pump（分帧+封头）
- [x] **T5 PC UI**：Fluent 主窗口（连接页含三模式段选、统计页、设置页）+ SecondaryWindow（共享焦点）
- [x] **T6 安卓壳**：MainActivity.kt（PenStylusPlugin MotionEvent → EventChannel；MediaCodecService Flutter 插件）
- [x] **T7 安卓 Dart**：ws_client、input_bridge、main（Session 状态机）、connection_screen、video_screen、theme
- [x] **T8 P1 联调准备**：握手修复（PC 回 hello 回执，m01838）、安卓平台目录迁移（内置 Kotlin，嵌套 android/android 已消除）、双端日志层
- [ ] **T9 P2 画面链路联调**：镜像/拓展模式解码渲染验证（待用户真机）
- [ ] **T10 P3 手写笔联调**：MPencil2 → Windows Ink（压力/倾斜）
- [ ] **T11 P4 UI 打磨**：设置持久化、自动发现优化、错误提示
- [ ] **T12 P5 真机验收**：两套安卓设备（12/17）回归
- [x] **T13 代码卫生**：安卓端命名统一、死代码清理、日志面板；PC端死包/死代码删除、HostServer→WsServer、页面拆分、pyproject 入口修正

## 阻塞/待办说明

- 连接排障：握手修复已在服务端脚本验证通过（HANDSHAKE-OK）；**用户需重新构建 APK**（旧 APK 早于修复，
  且现在带日志面板可定位）。若仍失败：读连接页底部日志面板的 `connect failed` 行（含异常类型与 URI）。
- `mobile/android/local.properties` 的 `flutter.sdk` 需指向本机 Flutter 路径（整理时已随工程移入 mobile/，确认值正确即可）。
- windows-capture（可选依赖）：`uv pip install windows-capture` 后走 DXGI 免 CPU 拷贝，否则自动走 gdigrab。