# ScreenConnect —— 安卓平板作 Win11 副屏（有线）

功能对标华为多屏协同：安卓平板作为 Windows 电脑的扩展副屏。
支持 **共享 / 镜像 / 拓展** 三种模式，支持安卓手写笔（HarmonyOS 4.2 MPencil2，蓝牙连平板）
转换为 Windows Ink 虚拟手写笔。

- Windows 端：Python 3.12（项目内 venv）+ PySide6 + qfluentwidgets（Fluent 风格）
- Android 端：Flutter（Dart 核心，薄 Kotlin 平台壳：平台通道/MediaCodec/纹理）+ Material Design
- 传输：USB 有线。**主方案：USB 网络共享(RNDIS) 直连**；adb reverse 备用（PC 端自动建立）
- 编码：**PC 端捕获并编码（HEVC）**，平板端 MediaCodec 硬件解码 —— 平板无需任何录屏授权

## 1. 总体架构

```
┌──────────────────── Windows 11 (Python 3.12) ─────────────────┐
│  UI 层    PySide6 + qfluentwidgets (Fluent)                   │
│  服务端   WsServer：WebSocket :8765，平板拨入（唯一入口）        │
│  画面     DXGI 采集 -> HEVC 编码 -> 二进制帧下发                │
│  输入     WH_MOUSE_LL/键盘钩子 + SendInput + InjectTouchInput  │
│           (PT_PEN / PT_TOUCH + POINTER_PEN_INFO = Windows Ink) │
└─────────────────────────── USB (RNDIS) ───────────────────────┘
        PC 开服务端；平板经 RNDIS IP 或 adb reverse(127.0.0.1) 拨入
┌────────────────────── Android 平板 (Flutter) ──────────────────┐
│  传输层   WebSocket 客户端（自动发现：网关 IP / RNDIS 网段探测）  │
│  解码层   MediaCodec HEVC 硬解 -> SurfaceTexture（Flutter Texture）│
│  输入层   应用自身全屏窗口 MotionEvent（压力/倾斜/笔型）          │
│          → 平台通道 → JSON → PC                                 │
│  日志层   AppLogger（环形缓冲 + Stream）-> 连接页底部日志面板     │
└────────────────────────────────────────────────────────────────┘
```

### 数据流

- **画面（PC → 平板）**：PC DXGI 捕获（主屏 或 虚拟显示器）→ FFmpeg HEVC 编码 →
  WebSocket 二进制帧（16 字节头 + Annex-B）→ 平板 MediaCodec 硬解 → Flutter Texture 渲染。
  **平板端零录屏授权**（不需要 MediaProjection）。
- **键鼠（平板 → PC）**：共享模式下 PC 鼠标越过屏幕边缘即切焦点（ShareController），
  平板 MotionEvent → JSON → SendInput 注入 Windows；镜像/拓展模式下平板触摸直接注入
  虚拟显示器（InjectTouchInput PT_PEN/PT_TOUCH）。
- **手写笔（平板 → PC）**：MotionEvent（toolType=PEN、AXIS_PRESSURE 0–1、AXIS_TILT 弧度、
  AXIS_ORIENTATION）→ JSON → `InjectTouchInput(PT_PEN)` + `POINTER_PEN_INFO`
  （pressure 0–1024、tilt ±90°、硬件转换 ToolType）→ Windows Ink 识别为真实手写笔。
  MPencil2 蓝牙连平板，系统合成 MotionEvent，走同一条链路。
- **PC → 平板手写笔**：Windows Ink 笔迹无法导出到普通进程（系统限制），v1 不做，已知限制。

### 三种模式

| 模式 | 实现 | 说明 |
|---|---|---|
| 共享 | SecondaryWindow 停靠副屏右缘占焦点，不投屏 | 鼠标越界切换 PC/平板焦点，可只共用键鼠 |
| 镜像 | 捕获主屏 | 平板显示主屏画面 |
| 拓展 | 虚拟显示器延伸主屏，捕获虚拟屏 | 标准扩展桌面（VirtualDisplayTaker，Win11） |

### 连接流程

1. 数据线连接，平板开启「USB 网络共享」（一次性系统设置）
2. PC 启动应用即监听 `ws://0.0.0.0:8765`，并轮询 adb 自动建立 reverse 隧道
3. 安卓 App 启动后自动探测候选 IP（网关地址 / RNDIS 网段）逐个尝试 `ws://<ip>:8765`
4. 备用：App 内手动填 `ws://<平板IP>:8765`

握手协议：平板发 hello → PC 回 `{"t":"hello"}` 确认 → 平板进入 connected。
（此前平板一直显示连接失败即因 PC 不回 hello，已修复；旧 APK 需重新构建。）

## 2. 目录结构

```
screen_connect/
├── ARCHITECTURE.md
├── README.md
├── TASKS.md
├── docs/PROTOCOL.md              # 帧格式、消息协议
│   docs/RUNBOOK.md               # 真机运行步骤
├── pc/                           # Windows 端（Python 3.12 扁平布局 + .venv）
│   ├── main.py                   # 入口
│   ├── config.py models.py       # 设置 / 协议模型
│   ├── adb.py                    # adb reverse 隧道管理
│   ├── ui/                       # Fluent 主窗口 + pages/ + ShareController
│   ├── transport/server.py       # WsServer（平板连接入口）
│   ├── capture/ encode/ stream/  # 采集 / 编码 / 画面泵
│   ├── input/                    # 钩子采集 + SendInput/InjectTouchInput 注入
│   └── display/                  # SecondaryWindow（共享模式）
└── mobile/                       # Flutter 工程根（安卓端，lib/ 与平台目录同级）
    ├── lib/
    │   ├── main.dart             # Session 状态机
    │   ├── services/             # ws_client / input_bridge / net_discovery / app_logger
    │   └── ui/screens/           # connection_screen（含日志面板）/ video_screen
    └── app/  gradle/  ...        # 平台目录（内置 Kotlin，无 KGP）
```

## 3. 已知限制

- PC → 平板手写笔：Windows Ink 无法导出，v1 不做
- 平板 USB 网络共享需在系统设置手动开启（一次性）
- HarmonyOS 4.2（MatePad Air 11.5）按 Android 12(API 31) 适配；MotionEvent 笔数据、
  MediaCodec 均为标准 Android API，兼容
- MPencil2 蓝牙连接平板，采集走标准 Android 手写笔 API（MotionEvent toolType=PEN）
- 独占全屏游戏（flip model 除外）DXGI 捕获可能黑屏，列为已知限制