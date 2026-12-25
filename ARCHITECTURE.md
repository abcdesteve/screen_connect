# ScreenConnect 架构说明（Win11 ↔ Android 12+ 多屏协同）

ScreenConnect 是一款对标华为多屏协同的跨设备协作软件，支持 **Win11（Python + PySide6 + qfluentwidgets）** 与 **Android 12+（Flutter + Material 3 + Kotlin/C/Rust 原生引擎）** 双向协同。

## 1. 总体架构

```
┌──────────────────────── Windows 11 宿主 (pc/) ────────────────────────┐
│  UI 层        PySide6 + qfluentwidgets (5 模式 SegmentedWidget)       │
│  控制面       WsServer (:8765) — 模式/旋转/剪贴板/焦点/手写笔/悬浮窗   │
│  主串流协议   双协议可切换:                                            │
│               1) RDP: 内置 Rust ironrdp-server (:3390，免锁屏支持VDD)  │
│                  + 兼容 FreeRDP Shadow / Windows 原生 RDP (:3389)     │
│               2) Moonlight: Sunshine / Apollo 宿主自动管理与配对       │
│  手机镜像     集成官方 scrcpy-server -> 置顶窗口 + 底部安卓三大金刚键   │
│  虚拟屏       Parsec VDD (pc/virtual_display) — 原地旋转同步           │
│  共享模式     ShareWindowTracker 裁切跨入 VDD 的 Win 窗口推流          │
│               + 鼠标穿透 + Windows 可见主屏 IME 代理条                 │
│  剪贴板       ClipboardSyncManager (SHA-256 去重/防死循环/补传，全模式) │
└────────────────── 有线 (adb reverse) / 无线 (WiFi) ───────────────────┘
┌────────────────────── Android 12+ 端 (mobile/) ───────────────────────┐
│  UI 层        Flutter Material 3 (连接 / 设置 / 日志 + 全屏串流页)      │
│  双串流引擎   1) RDP: Rust ironrdp JNI (libsc_rdp_client.so) -> Surface│
│               2) Moonlight: 官方 moonlight-common-c JNI               │
│                  (libsc_moonlight.so) -> 硬件 MediaCodec -> Texture   │
│  自动旋转     OrientationMonitor (DisplayListener，前台/后台均生效)    │
│  共享悬浮窗   ShareOverlayManager (TYPE_APPLICATION_OVERLAY 多窗裁切)  │
│  输入与笔     PenStylusPlugin (压感/倾角/侧键 -> Windows Ink)          │
│               MyAccessibilityService (焦点检测/手势) + IME 实时注入     │
└───────────────────────────────────────────────────────────────────────┘
```

## 2. 五种协同模式

1. **关闭（`closed`）**：停止所有串流、虚拟屏与悬浮窗，保留控制连接。
2. **手机镜像（`phone_mirror`）**：PC 通过 `scrcpy-server` 捕获安卓全屏并在置顶窗口展示，底部常驻「返回 / 主页 / 多任务」三大金刚键。
3. **电脑镜像（`pc_mirror`）**：PC 端通过 `ComboBox` 选择屏幕，经 RDP 或 Moonlight 串流到安卓端；安卓端直接进入全屏适应比例视图（`BoxFit.contain`，不拉伸、无需悬浮窗权限），支持手写笔与触控回传 Windows Ink。
4. **拓展（`extend`）**：PC 创建与安卓同分辨率的 Parsec VDD 虚拟屏并串流；**安卓设备自由 4 向自动旋转，PC 同步原地旋转虚拟屏并刷新串流分辨率**。
5. **共享（`share`）**：PC 创建同分辨率 Parsec VDD（不推全屏流）；鼠标进入虚拟屏空白区穿透操控安卓；**拖入或卡在屏幕边缘的 Win 应用仅裁切虚拟屏露出部分并在安卓端对应位置创建悬浮窗展示**；支持多窗口与后台旋转同步；检测安卓输入框焦点转发键盘与中文输入。

## 3. 目录导航

- `pc/streaming/`：RDP 宿主管理（`rdp_host.py`）、Moonlight/Sunshine 管理（`moonlight_host.py`）、手机镜像（`scrcpy_host.py`）
- `pc/rdp_server/`：内置 Rust `ironrdp-server` 源码（编译至 `tools/screenconnect-rdp-server.exe`）
- `pc/ui/`：`main_window.py`、`phone_mirror_window.py`、`share_controller.py`、`share_window_tracker.py`、`ime_proxy.py`、`pages/`
- `pc/virtual_display/`：Parsec VDD 驱动控制与原地旋转（`device.py`、`manager.py`）
- `pc/clipboard_sync.py`：全局去重/防死循环/补传双向剪贴板
- `mobile/android/app/src/main/cpp/`：官方 `moonlight-common-c` 源码与 JNI 桥接
- `mobile/android/app/src/main/rust/sc_rdp_client/`：Android 端 Rust `ironrdp` 原生 JNI 客户端
- `mobile/android/app/src/main/kotlin/com/screenconnect/client/`：串流管理、共享悬浮窗、后台旋转监听、无障碍焦点检测与 IME
- `mobile/lib/`：Flutter 连接页、设置页、日志页、全屏自适应串流页
