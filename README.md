# ScreenConnect

Windows 11 ↔ Android 12+ 多屏协同工具（对标华为多屏协同），采用 **RDP + Moonlight 双协议** 与 **scrcpy-server** 成熟串流引擎。

## 核心特性

- **五种模式（双端首页实时同步）**
  - **关闭**：停止串流与虚拟屏，保持控制连接
  - **手机镜像**：将安卓整屏投射至 Win11 置顶窗口，底部常驻安卓三大金刚键（返回 / 主页 / 多任务）
  - **电脑镜像**：PC 端 `ComboBox` 选屏，通过 RDP 或 Moonlight 串流至安卓全屏等比显示（不拉伸、无需悬浮窗权限）
  - **拓展**：Parsec VDD 创建与安卓同分辨率的虚拟副屏；**支持安卓 4 向自动旋转并同步原地旋转虚拟屏**
  - **共享**：Parsec VDD 虚拟屏不推全屏流；鼠标滑入虚拟屏穿透操控安卓；**拖入/跨屏的 Windows 应用自动裁切虚拟屏一侧露出部分并在安卓对应位置悬浮展示**；同样支持后台自动旋转同步虚拟屏
- **成熟双串流协议**：可在双端设置页自由切换 **RDP（内置 IronRDP / FreeRDP Shadow / Windows 原生 RDP）** 与 **Moonlight（Sunshine/Apollo + 官方 `moonlight-common-c`）**，并调整编码、帧率、码率等参数
- **全模式双向剪贴板**：除关闭模式外全程启用，带 SHA-256 去重、防死循环与补传
- **共享模式焦点检测与中文 IME**：支持安卓端 IME（推荐）与 Windows 端主屏可见输入条双方案
- **手写笔穿透 Windows Ink**：电脑镜像与拓展模式下将安卓手写笔（压感 / 倾角 / 旋转 / 侧键）映射为 Windows 原生触控笔
- **有线 / 无线双通道**：自动维护 `adb reverse` 多端口隧道（控制 + RDP + Moonlight），同时支持 WiFi / USB 网络共享直连

## 快速运行

### Windows 端
```powershell
cd pc
uv venv --python 3.12 .venv
uv pip install --python .venv\Scripts\python.exe -e .
.venv\Scripts\python.exe main.py
```

### Android 端
```bash
cd mobile
flutter pub get
flutter build apk --debug
```

## 文档
- [ARCHITECTURE.md](ARCHITECTURE.md)
- [docs/PROTOCOL.md](docs/PROTOCOL.md)
- [tools/VIRTUAL_DISPLAY.md](tools/VIRTUAL_DISPLAY.md)
