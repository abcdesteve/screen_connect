# ScreenConnect 架构说明

ScreenConnect 采用 **控制面与数据面分离** 的双端架构：WebSocket (`:8765`) 负责低开销信令、输入、剪贴板与共享悬浮窗；主画面串流交给成熟的 **RDP (AVC420 硬件 H.264)**、**Moonlight (`moonlight-common-c`)** 与 **`scrcpy` / Android `MediaProjection`** 引擎。

---

## 1. 系统总览

```text
┌───────────────────────── Windows 11 宿主 (pc/) ─────────────────────────┐
│ UI 层 (PySide6 + qfluentwidgets)                                        │
│  ├─ ConnPage     : 5 模式切换 + 联动协议选择 + 显示器/ADB/VDD 控制       │
│  ├─ StatsPage    : FPS / 延迟 + 鼠标/键盘/触控/笔/剪贴板速率与累计统计    │
│  ├─ SettingsPage : RDP/Moonlight/手机镜像参数、编码、帧率、码率、IME      │
│  └─ PhoneMirrorWindow : 置顶手机画面 + scrcpy/选应用切换 + 三大金刚键    │
│                                                                         │
│ 控制面 & 协同服务                                                        │
│  ├─ WsServer (:8765)       : JSON 信令 + SSP1 上行视频 + SSW1 悬浮窗流   │
│  ├─ ClipboardSyncManager   : SHA-256 去重 / 防回声 / ACK / 补传          │
│  ├─ ShareController        : 虚拟屏边缘鼠标穿越 + 焦点跟随 + 双 IME 路由 │
│  ├─ ShareWindowTracker     : 追踪跨入 VDD 的 Win 窗口，裁切露出区推 JPEG │
│  └─ PenInjector            : Win11 PT_TOUCH/PT_PEN + 非管理员兼容回退    │
│                                                                         │
│ 主串流引擎 & 虚拟屏                                                      │
│  ├─ RdpHostManager -> tools/screenconnect-rdp-server.exe (Rust)         │
│  │    └─ DXGI Desktop Duplication -> Windows Media Foundation H.264 MFT │
│  │       -> MS-RDPEGFX AVC420 (60 FPS 硬件编码，单屏/VDD 裁剪，热缩放)   │
│  ├─ MoonlightHostManager -> Sunshine / Apollo 托管、配置同步与 PIN 配对  │
│  ├─ ScrcpyHost -> tools/scrcpy-server (ADB forward + PyAV 解码 + 注入)   │
│  └─ VirtualDisplaySession -> Parsec VDD 驱动 IOCTL + 保活 + 原地 4 向旋转│
└────────────────── USB (adb reverse) / WiFi / RNDIS ─────────────────────┘
                                    │
┌─────────────────────── Android 12+ 客户端 (mobile/) ────────────────────┐
│ Flutter Material 3 UI (mobile/lib/)                                     │
│  ├─ ConnectionScreen : 设备连接、5 模式同步、启动无障碍权限检测提醒      │
│  ├─ VideoScreen      : 全屏等比显示 (BoxFit.contain)、零开销触控/笔回传  │
│  ├─ SettingsScreen   : 双协议/编解码/码率/帧率/IME 参数双向同步          │
│  └─ LogsScreen       : 实时运行日志面板                                  │
│                                                                         │
│ 原生引擎 (Kotlin + Rust JNI + C/C++ JNI，全部 16 KB 页对齐)              │
│  ├─ StreamEngineManager : 统一调度 RDP 与 Moonlight，输出到 Flutter纹理  │
│  │   ├─ RdpClientEngine -> libsc_rdp_client.so (Rust ironrdp +          │
│  │   │     libmediandk AMediaCodec 零拷贝硬解至 SurfaceTexture)          │
│  │   └─ MoonlightEngine -> libsc_moonlight.so (官方 moonlight-common-c  │
│  │         + 纯 C AES/SHA/RSA，不依赖 OpenSSL 4KB 预编译库)              │
│  ├─ PhoneCastService    : Android 14+ MediaProjection 单应用/整屏投屏    │
│  ├─ OrientationMonitor  : DisplayListener 前/后台旋转监听 -> 同步 VDD    │
│  ├─ ShareOverlayManager : TYPE_APPLICATION_OVERLAY 多窗口裁切展示与触控  │
│  ├─ PenStylusPlugin     : MotionEvent 压感/倾角/旋转/侧键采集            │
│  ├─ MyAccessibilityService + ScreenConnectIme : 焦点感知、手势与文本注入 │
│  └─ ClipboardHelper     : 双向剪贴板监听与回写                           │
└─────────────────────────────────────────────────────────────────────────┘
```

---

## 2. 关键数据流与运行逻辑

### 2.1 RDP 高帧率硬件串流链路（`pc_mirror` / `extend`）
1. `pc/rdp_server` 启动后在专用 COM/D3D11/MF 工作线程中执行 **DXGI Desktop Duplication** 抓帧，精确裁剪目标物理屏或 Parsec VDD 虚拟屏区域（不锁 Windows 桌面，Win11 家庭版/专业版通用）。
2. 帧数据在 GPU/NV12 管线内由 **Windows Media Foundation H.264 硬件编码器（Intel QSV / NVENC / AMF，失败自动回退软编）** 实时编码，按目标 `fps` 与 `bitrate_kbps` 封装为 **MS-RDPEGFX AVC420** PDU 推送（实测 60+ FPS）。
3. 当 `extend` 模式收到安卓 `rotate` 事件时，PC 原地旋转 Parsec VDD 并通过 stdin JSON 指令热更新 `screenconnect-rdp-server.exe` 的捕获矩形与编码分辨率（触发 EGFX `GraphicsResize`），无需断开重连。
4. 安卓端 `libsc_rdp_client.so` 解析 AVC420 NAL 单元并直接送入 NDK `AMediaCodec`，硬件解码零拷贝渲染到 Flutter `SurfaceTexture`；若远端未协商 EGFX，则自动回退标准位图帧渲染。

### 2.2 手机镜像双源链路（`phone_mirror`）
- **`scrcpy` 模式**：`ScrcpyHost` 推送 `tools/scrcpy-server` 到 `/data/local/tmp/scrcpy-server.jar`，经 `adb forward` 读取原始 H.264 流并用 PyAV 实时解码；注意 FFmpeg 32 字节行对齐在非 16 整除宽度（如 `858x1920`）下会产生非连续步长，`PhoneMirrorWindow._on_frame_bg` 会先通过 `np.ascontiguousarray` 规整内存再构建 `QImage`。
- **安卓标准投屏（选应用）模式**：PC 发送 `{"t":"phone_cast_cmd","action":"start"}`，安卓拉起系统授权框（Android 14+ 默认提供「共享单个应用」与「共享整个屏幕」），`PhoneCastService` 硬件编码 H.264 Annex-B 并封装 `SSP1` 二进制头经 WS 上传，`PhoneMirrorWindow._AndroidCastDecoder` 实时解码显示，反向操控通过无障碍服务执行点击/滑动/滚轮/导航与 IME 文本提交。

### 2.3 输入注入与非管理员兼容（`pc/input/injector.py`）
- 优先使用 Win11 `CreateSyntheticPointerDevice` 分别注册 `PT_TOUCH`（手指）与 `PT_PEN`（手写笔 Windows Ink）。
- 非管理员进程调用 `CreateSyntheticPointerDevice` 会返回 `ERROR_ACCESS_DENIED (5)`；此时自动回退至传统 `InitializeTouchInjection` + `InjectTouchInput`。
- **Win32 API 关键约束**：`InjectTouchInput` 路径下严禁设置 `frameId`、`POINTER_FLAG_PRIMARY`、`POINTER_FLAG_CONFIDENCE` 以及 `ptPixelLocationRaw` 等 Raw 字段（否则返回 `ERROR_INVALID_PARAMETER (87)`），且手指按下/移动/抬起必须遵循 `DOWN|INRANGE|INCONTACT` → `UPDATE|INRANGE|INCONTACT` → `UP` 严格状态机。

### 2.4 共享模式鼠标穿越与跨屏悬浮窗（`share`）
- `ShareController` 挂载 `MouseMonitor`（`WH_MOUSE_LL`），因 `mouse` 库的 `ButtonEvent` 不带坐标，统一使用 DPI 感知的 `GetCursorPos()` 获取真实物理坐标，并辅以 60 Hz 兜底轮询确保边缘穿越稳定触发。
- `ShareWindowTracker` 周期扫描与 Parsec VDD 矩形相交的顶层可见窗口（自动过滤 `WS_EX_TRANSPARENT` 透明穿透层），裁切虚拟屏一侧的露出矩形并推送 `share_windows` 布局 + `SSW1` 增量 JPEG 帧，由安卓 `ShareOverlayManager` 渲染并回传触控操作。

---

## 3. 目录结构

```text
screen_connect/
├── pc/                              # Windows 11 宿主 (Python 3.12 + PySide6)
│   ├── main.py                      # 入口（DPI 感知 -> 日志 -> Fluent UI + 托盘）
│   ├── config.py                    # 配置持久化 (~/.screenconnect/config.json)
│   ├── models.py                    # Mode / StreamProtocol / RdpBackend / TouchEvent
│   ├── adb.py                       # ADB 查找、设备列表、多端口 reverse/forward、无线连接
│   ├── clipboard_sync.py            # 全模式双向剪贴板同步管理器
│   ├── logging_util.py              # 控制台 + 轮转文件日志 (pc/logs/pc.log)
│   ├── tray.py                      # 系统托盘图标与菜单
│   ├── capture/
│   │   └── dxgi_capture.py          # Win32 物理/虚拟显示器枚举 (enum_monitors)
│   ├── input/
│   │   ├── injector.py              # PT_TOUCH / PT_PEN / 键鼠 Win32 注入器
│   │   ├── mouse_capture.py         # 全局低级鼠标钩子
│   │   └── keyboard_capture.py      # 全局低级键盘钩子
│   ├── streaming/
│   │   ├── rdp_host.py              # RDP 宿主管理（IronRDP / FreeRDP Shadow / Windows RDP）
│   │   ├── moonlight_host.py        # Sunshine / Apollo 宿主管理、便携版下载与 PIN 配对
│   │   └── scrcpy_host.py           # scrcpy-server 进程管理、H.264 解码与控制注入
│   ├── transport/
│   │   ├── server.py                # WebSocket 服务端 (:8765)
│   │   └── discovery.py             # mDNS / Zeroconf 服务广播
│   ├── ui/
│   │   ├── main_window.py           # 主窗口、5 模式状态机、事件分发与统计聚合
│   │   ├── phone_mirror_window.py   # 手机镜像置顶窗口（scrcpy + Android Cast + 三大金刚键）
│   │   ├── share_controller.py      # 共享模式鼠标穿透、键盘转发与悬浮窗协调
│   │   ├── share_window_tracker.py  # 跨屏 Windows 窗口追踪、裁切与帧推送
│   │   ├── ime_proxy.py             # Windows 主屏可见 IME 代理输入条
│   │   └── pages/                   # conn_page.py / stats_page.py / settings_page.py
│   ├── virtual_display/             # Parsec VDD IOCTL 封装、驱动安装、模式与旋转控制
│   ├── rdp_server/                  # 内置 Rust ironrdp-server 源码 (DXGI + MF H.264 EGFX)
│   └── tests/test_core.py           # PC 核心单测
├── mobile/                          # Android 12+ 客户端 (Flutter + Kotlin + Rust + C)
│   ├── lib/                         # Dart UI、Session 状态机、WS 客户端与输入桥
│   └── android/app/src/main/
│       ├── kotlin/com/screenconnect/client/  # 原生引擎、悬浮窗、投屏、旋转、无障碍、IME
│       ├── rust/sc_rdp_client/               # Rust ironrdp + NDK AMediaCodec JNI 客户端
│       └── cpp/                              # 官方 moonlight-common-c + 纯 C 密码学 JNI
├── tools/                           # 预编译服务端、scrcpy-server、Parsec VDD 安装包
└── docs/                            # 协议规范与真机运行手册
```
