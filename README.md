# screenconnect

安卓平板作 Windows 11 副屏（USB 有线）—— 功能对标华为多屏协同，用数据线把平板变成电脑的扩展屏/镜像屏，并支持手写笔穿透。

## 功能

- **三种模式**
  - **共享**：平板作为 PC 右缘的常驻面板，键鼠共处（鼠标越过屏幕边缘即切换焦点）
  - **镜像**：平板实时显示 PC 主屏画面
  - **拓展**：安装 Parsec VDD 虚拟显示器后，平板成为标准 Windows 扩展桌面的一块屏（驱动由程序自动管理，无需手动运行 parsecvdd.exe）
- **手写笔穿透**：MPencil2（HarmonyOS 4.2，直连平板）书写 → Windows Ink，Windows 端识别为真实手写笔，压力/倾斜/旋转均已映射
- **触控回传**：平板触摸在镜像/拓展模式直接注入虚拟屏
- **零录屏授权**：PC 端 DXGI 采集 + HEVC 硬件编码，平板端 MediaCodec 硬解，画面无需任何安卓录屏权限
- **双端日志面板**：连接页底部实时日志，联调期可直接看到握手/编解码/输入事件

## 快速开始

### Windows 端

```powershell
# 依赖已装在项目 venv，直接运行
pc\.venv\Scripts\python.exe pc\main.py
```

- 启动后监听 `ws://0.0.0.0:8765`，平板即连入入口
- 若 adb 设备在侧，PC 自动建立 adb reverse 隧道作回退
- 拓展模式创建虚拟屏直接使用驱动内置分辨率（如 1920x1080@60），全程无需管理员权限、不会出现 UAC 弹窗

### Android 端

```bash
cd mobile
flutter pub get
# 手动填 ws://<PC的IP>:8765 直连，或开启 USB 网络共享后自动发现
flutter run
```

## 文档导航

| 文档 | 内容 |
|---|---|
| [ARCHITECTURE.md](ARCHITECTURE.md) | 总体架构、数据流、三种模式、目录结构、已知限制 |
| [docs/PROTOCOL.md](docs/PROTOCOL.md) | WebSocket 帧格式与 JSON 消息协议 |
| [docs/RUNBOOK.md](docs/RUNBOOK.md) | 真机联调运行步骤与排障 |
| [tools/VIRTUAL_DISPLAY.md](tools/VIRTUAL_DISPLAY.md) | Parsec VDD 虚拟显示器驱动的安装、配置与故障排查 |
| [TASKS.md](TASKS.md) | 任务进度与遗留事项 |

## 技术栈

- Windows 端：Python 3.12（项目内 `.venv`）+ PySide6 + qfluentwidgets + FFmpeg（HEVC/NVENC/Lossless）+ Win32（WH_MOUSE_LL / SendInput / InjectTouchInput / DXGI）
- Android 端：Flutter + Material Design，核心在 `lib/`，平台能力走 Kotlin 平台通道（MediaCodec 硬解、MotionEvent 采集）
- 传输：USB 网络共享（RNDIS）直连为主，adb reverse 回退