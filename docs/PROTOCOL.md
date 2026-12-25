# ScreenConnect 传输与控制协议 v3（双串流协议 + 五模式）

控制通道使用 WebSocket（PC 为服务端，默认端口 `:8765`，支持有线 `adb reverse` 与无线局域网直连）；
音视频主串流全面采用成熟协议引擎，避免自研压制的高延迟：

- **电脑 → 安卓（电脑镜像 `pc_mirror` / 拓展 `extend`）**：**RDP 与 Moonlight 双协议**，可在双端设置页自由切换并实时同步：
  - **RDP 协议**：PC 端内置 Rust `ironrdp-server`（支持 Win11 家庭版与专业版、不锁屏、支持单屏与 Parsec VDD 虚拟屏、支持旋转时动态改分辨率），同时兼容 FreeRDP Shadow (`wfreerdp-shadow-cli`) 与 Windows 原生 RDP (`:3389`)；安卓端使用 Rust `ironrdp` 原生 JNI (`libsc_rdp_client.so`) 直出 Flutter Texture。支持 `adb reverse tcp:3390 tcp:3390` 单线有线连接。
  - **Moonlight 协议**：PC 端管理 Sunshine / Apollo 宿主（自动配置目标显示器 `output_name`、编码格式、帧率、码率及 PIN 配对）；安卓端内置编译官方 **`moonlight-common-c`** (`libsc_moonlight.so`) + Android 硬件 `MediaCodec` 解码。
- **安卓 → 电脑（手机镜像 `phone_mirror`）**：PC 端集成官方 **`scrcpy-server`**，在置顶 PySide6 窗口中实时渲染安卓整屏，底部常驻「返回 / 主页 / 多任务」三大金刚键（无视安卓当前导航模式）。
- **共享模式（`share`）**：PC 端创建与安卓同分辨率的 Parsec VDD 虚拟屏（不推全屏流），鼠标移入虚拟屏空白区即穿透操控安卓；**拖入或跨在物理屏与虚拟屏交界处的 Windows 应用窗口**，由 PC 裁切仅露出虚拟屏的部分，推送布局与增量帧（二进制魔数 `0x53535731`），安卓端通过系统悬浮窗（`TYPE_APPLICATION_OVERLAY`）在对应位置多窗口悬浮展示并回传触控操作。

---

## 1. 五种协同模式（双端首页双向同步）

| mode | 名称 | PC 端行为 | 安卓端行为 |
|---|---|---|---|
| `closed` | 关闭 | 停止所有串流/虚拟屏/剪贴板，保持 WS 连接 | 回到首页，释放串流引擎/悬浮窗/前台服务 |
| `phone_mirror` | 手机镜像 | 启动 `scrcpy-server`，打开置顶窗口 + 底部三大金刚键 | 保持连接与剪贴板同步 |
| `pc_mirror` | 电脑镜像 | 按 ComboBox 所选显示器启动 RDP/Moonlight 串流 | 直接进入全屏串流页（`BoxFit.contain` 等比适应，无需悬浮窗权限），支持手写笔/触控回传与自动旋转 |
| `extend` | 拓展 | 创建与安卓同分辨率的 Parsec VDD 虚拟屏并启动 RDP/Moonlight 串流；**收到 `rotate` 同步原地旋转虚拟屏** | 直接进入全屏串流页，自由 4 向自动旋转，支持手写笔/触控回传 |
| `share` | 共享 | 创建同分辨率 Parsec VDD（不推全屏流）；鼠标穿透；追踪跨入虚拟屏的 Win 窗口并裁切推流；支持双 IME；**收到 `rotate` 同步原地旋转虚拟屏** | 后台前台服务保活；显示虚拟光标与悬浮 Win 窗口；无障碍检测输入框焦点；后台监听旋转上报 |

---

## 2. 控制通道 JSON 消息（`:8765`）

### 安卓 → PC
- `hello`: `{"t":"hello","name":"Android","model":"android","w":2560,"h":1600,"rotation":0}`
- `mode`: `{"t":"mode","mode":"closed|phone_mirror|pc_mirror|extend|share"}`
- `rotate`: `{"t":"rotate","w":1600,"h":2560,"rotation":90}`（前台/后台旋转均触发；拓展与共享模式同步旋转 VDD）
- `stream_params`: `{"t":"stream_params","protocol":"rdp|moonlight","codec":"hevc|h264|av1","fps":60,"bitrateKbps":12000,"scale":1.0,"imeMode":"android|windows"}`
- `input`: 手写笔（压力/倾斜/旋转/侧键）与多点触控批量事件（`pc_mirror` / `extend` 映射到 Windows Ink `InjectTouchInput`）
- `focus`: `{"t":"focus","editable":true}`（共享模式安卓输入框焦点通知）
- `share_win_input`: `{"t":"share_win_input","id":12345,"type":"down|move|up|wheel","x":0.5,"y":0.5,"button":1}`
- `clipboard` / `clipboard_ack`: 携带 SHA-256 短哈希与递增序号，防死循环、去重、补传（除 `closed` 外全模式启用）
- `moonlight_pin`: `{"t":"moonlight_pin","pin":"1234","name":"ScreenConnect-Android"}`

### PC → 安卓
- `hello`: 握手回执
- `config`: `{"t":"config","mode":"...","protocol":"...","stream":{...}}`（同步模式、串流参数与 RDP/Moonlight 连接详情）
- `stream_params`: 串流参数变更推送
- `share_windows`: `{"t":"share_windows","windows":[{"id":123,"title":"...","x":0.1,"y":0.2,"w":0.5,"h":0.6,"z":0}]}`
- `cross` / `vmouse` / `vclick` / `vwheel` / `vkey`: 共享模式键鼠穿透与 IME 文本注入
- `clipboard` / `clipboard_ack`: 双向剪贴板同步与确认

### 二进制帧（共享模式悬浮窗）
- 20 字节小端头：`magic=0x53535731 ("SSW1")` (u32) + `window_id` (u64) + `z_order` (u32) + `payload_len` (u32) + JPEG 数据。
