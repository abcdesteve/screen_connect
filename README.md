# ScreenConnect

Windows 11 ↔ Android 12+ 多屏协同工具（对标华为多屏协同），采用 **RDP（DXGI + MS-RDPEGFX AVC420 硬件 H.264）**、**Moonlight（Sunshine/Apollo + `moonlight-common-c`）** 与 **双源手机投屏（`scrcpy` + Android 14+ 原生单应用投屏）**。

---

## 核心特性

### 1. 五种协同模式（双端首页实时同步）
- **关闭（`closed`）**：停止串流、虚拟屏与悬浮窗，保持控制连接。
- **手机镜像（`phone_mirror`）**：将安卓画面投射至 Windows 置顶窗口，底部常驻三大金刚键（返回 / 主页 / 多任务），支持双源即时切换：
  - **`scrcpy`**：通过 ADB 启动内置 `scrcpy-server` 抓取安卓整屏并回传触控、滚轮与键盘。
  - **安卓标准投屏（选应用）**：调用 Android 14+ `MediaProjectionConfig.createConfigForUserChoice()`，允许仅共享单个应用或整屏，经硬件 `MediaCodec` 推流至 PC 窗口，并由无障碍服务回传点击/拖拽/滚轮/导航与输入。
- **电脑镜像（`pc_mirror`）**：PC 首页选择目标物理显示器，经 **RDP** 或 **Moonlight** 串流至安卓全屏等比展示（`BoxFit.contain`），手指触控映射为 Windows 触摸屏输入，手写笔压感/倾角/旋转/侧键映射为 Windows Ink。
- **拓展（`extend`）**：通过 Parsec VDD 创建与安卓同分辨率的虚拟副屏并串流；**支持安卓 4 向自动旋转，PC 端同步原地旋转虚拟屏并热更新串流分辨率**。
- **共享（`share`）**：创建同分辨率 Parsec VDD 虚拟屏（不推全屏流）；鼠标滑入虚拟屏空白区即穿透操控安卓；**拖入或跨过物理屏/虚拟屏边界的 Windows 应用会自动裁切虚拟屏一侧的露出区域，在安卓端对应位置创建多窗口悬浮窗展示并回传触控**；支持后台自动旋转同步虚拟屏与双方案中文输入法（安卓 IME / Windows 代理输入条）。

### 2. 首页联动协议切换与全量事件统计
- **首页快捷切换**：PC 首页在模式选择下方根据当前模式动态展示协议切换栏（电脑镜像/拓展：`RDP` ↔ `Moonlight`；手机镜像：`scrcpy` ↔ `安卓标准投屏 (选应用)`），修改后自动热切换并同步至安卓端。
- **实时统计页面**：监控视频 FPS、解码时延、分辨率，以及全模式下的 **鼠标 / 键盘 / 触控 / 手写笔 / 剪贴板** 实时频率与累计事件数。
- **全模式双向剪贴板**：除 `closed` 模式外全程启用，支持 SHA-256 去重、防回声死循环、ACK 确认与断线补传。
- **启动无障碍提醒**：安卓端启动时若未开启无障碍服务，自动弹窗引导前往系统设置一键开启。
- **有线 / 无线双通道**：自动维护 `adb reverse` 多端口隧道（控制 `:8765` + RDP `:3390` + Moonlight 端口），同时支持 WiFi / USB 网络共享直连；全部 Android 原生 `.so` 已满足 **16 KB 页大小对齐**（适配 Android 15+/17）。

---

## 快速开始

### Windows 端（Python 3.12）
```powershell
cd pc
uv venv --python 3.12 .venv
uv pip install --python .venv\Scripts\python.exe -e .
.venv\Scripts\python.exe main.py
```

### Android 端（Flutter 3.24+ / Android SDK CLI）
```powershell
cd mobile
flutter pub get
flutter build apk --debug --target-platform android-arm64
adb install -r build\app\outputs\flutter-apk\app-debug.apk
```

### 重编内置 Rust RDP 服务端（可选）
> 仓库 `tools/screenconnect-rdp-server.exe` 已预编译好，仅在修改 `pc/rdp_server/` 后需要重新编译：
```powershell
cd pc\rdp_server
cargo build --release
Copy-Item -Force target\release\screenconnect-rdp-server.exe ..\..\tools\screenconnect-rdp-server.exe
```

---

## 文档导航
- [架构说明 ARCHITECTURE.md](ARCHITECTURE.md)
- [通信与串流协议 docs/PROTOCOL.md](docs/PROTOCOL.md)
- [构建、真机联调与排障手册 docs/RUNBOOK.md](docs/RUNBOOK.md)
- [Parsec VDD 虚拟屏说明 tools/VIRTUAL_DISPLAY.md](tools/VIRTUAL_DISPLAY.md)
- [项目迭代与状态记录 TASKS.md](TASKS.md)
- [AI 协作与维护规范 AGENT.md](AGENT.md)
