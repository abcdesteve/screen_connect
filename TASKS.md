# 项目进度与任务清单

## 已完成里程碑

- [x] **M1 基础框架与控制面**：Python 3.12 + PySide6 Fluent UI 主窗口、WebSocket 控制服务 (`:8765`)、ADB 多端口 `reverse`/`forward` 自动化、双端日志与配置持久化。
- [x] **M2 五种协同模式状态机**：完整实现 `closed` / `phone_mirror` / `pc_mirror` / `extend` / `share` 五模式双端实时同步与首页联动协议切换栏。
- [x] **M3 高性能 RDP 串流引擎（DXGI + MS-RDPEGFX AVC420）**：
  - PC 端内置 Rust `screenconnect-rdp-server.exe`（DXGI Desktop Duplication + Windows Media Foundation 硬件 H.264 编码器，实测 60+ FPS，支持真实码率控制与动态热缩放）。
  - Android 端 Rust `libsc_rdp_client.so`（`ironrdp` + NDK `AMediaCodec` 零拷贝渲染到 Flutter `SurfaceTexture`，兼容无 EGFX 场景位图回退）。
- [x] **M4 Moonlight 双协议支持**：PC 端自动管理 Sunshine / Apollo 宿主与 PIN 配对；Android 端基于官方 `moonlight-common-c` + 纯 C 密码学构建 `libsc_moonlight.so`，彻底移除 4 KB 未对齐 OpenSSL 预编译库，通过 Android 16 KB 页大小对齐校验。
- [x] **M5 双源手机镜像**：支持 `scrcpy-server`（含 32B 行步长对齐修复、无缓冲低延迟解码、底部常驻三大金刚键）与 Android 14+ 原生 `MediaProjection` 单应用/整屏投屏（`SSP1` 推流 + 无障碍反向操控）。
- [x] **M6 Parsec VDD 虚拟屏与 4 向自动旋转**：支持 UAC 驱动安装检测、横屏归一化建屏、多显示器最右侧自动排布、安卓前/后台 4 向旋转同步原地旋转虚拟屏。
- [x] **M7 共享模式与全局剪贴板**：支持鼠标滑入 VDD 穿透操控安卓（`GetCursorPos` + 60 Hz 兜底轮询）、跨屏 Windows 窗口裁切悬浮展示（`SSW1`）、双方案中文 IME、全模式 SHA-256 去重防回声双向剪贴板。
- [x] **M8 输入与体验修复**：
  - 修复非管理员权限下 `CreateSyntheticPointerDevice` (`err=5`) 回退 `InjectTouchInput` 时报 `err=87` 的问题，PC 镜像/拓展触控与手写笔均可用。
  - 统计页纳入剪贴板 / 鼠标 / 键盘 / 触控 / 手写笔实时频率与累计次数。
  - 安卓端启动时自动检测无障碍权限并弹窗引导开启。
- [x] **M9 代码清理与文档重构**：清除历史遗留死模块（`pc/encode`、`pc/stream`、`pc/display`、`cursor_composite`、`probe_*.py`、`MediaCodecService.kt`），清理 Rust 编译告警并重写全部项目文档。

---

## 后续可选增强（非阻塞）

- [ ] **真机多机型长时回归**：覆盖 Android 12 / 14 / 15 / 17 长时间串流稳定性、休眠唤醒恢复与不同手写笔型号压感曲线微调。
- [ ] **Moonlight 自动发现体验**：进一步简化 Sunshine 首次启用 WebUI 凭据与 PIN 自动配对交互。
- [ ] **Windows 打包发布**：使用 PyInstaller / Nuitka 打包绿色单目录版本，免去终端安装 Python 环境。
