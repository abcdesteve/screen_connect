# ScreenConnect 通信与串流协议规范（Protocol v3）

ScreenConnect 将 **控制信令（WebSocket `:8765`）** 与 **高带宽主画面串流（RDP / Moonlight / scrcpy）** 解耦；仅共享模式悬浮窗（`SSW1`）与 Android 14+ 原生单应用投屏（`SSP1`）复用 WebSocket 二进制帧。

---

## 1. 端口与传输通道

| 端口 | 协议 | 方向 | 用途 |
|---|---|---|---|
| `8765` | WebSocket (TCP) | Android → PC | 主控制信令、输入事件、剪贴板、旋转、`SSW1`/`SSP1` 二进制帧 |
| `3390` | RDP (TCP) | Android → PC | 内置 `screenconnect-rdp-server.exe`（DXGI + MS-RDPEGFX AVC420 H.264） |
| `3389` | RDP (TCP) | Android → PC | 可选 Windows 原生 TermService（仅专业版） |
| `47984 / 47989 / 47990 / 48010` | HTTPS/HTTP/RTSP | Android → PC | 可选 Moonlight (Sunshine / Apollo) 控制与串流 |
| `27183` | TCP (`adb forward`) | PC → Android | 手机镜像 `scrcpy-server` 视频与控制套接字 |

> 有线 USB 连接时，PC 端 `pc/adb.py` 自动维护 `adb reverse`（`8765`、`3390` 及 Moonlight TCP 端口），安卓端直接连接 `127.0.0.1` 即可零延迟穿透。

---

## 2. 五种协同模式定义

| `mode` 值 | 中文名 | PC 端行为 | 安卓端行为 |
|---|---|---|---|
| `closed` | 关闭 | 停止串流、VDD、剪贴板与手机镜像，保留 WS 连接 | 回到连接页，释放串流引擎、悬浮窗与前台服务 |
| `phone_mirror` | 手机镜像 | 打开置顶 `PhoneMirrorWindow`（支持 `scrcpy` 或 `android_cast` 双源） | `scrcpy` 下保持保活与剪贴板；`android_cast` 下拉起 `MediaProjection` 推流 `SSP1` |
| `pc_mirror` | 电脑镜像 | 按所选物理屏启动 RDP 或 Moonlight 服务端 | 进入全屏 `VideoScreen`（`BoxFit.contain`），回传触摸屏/Windows Ink 输入 |
| `extend` | 拓展 | 创建同分辨率 Parsec VDD 并启动 RDP/Moonlight；收到 `rotate` 同步原地旋转 VDD 并热更新分辨率 | 进入全屏 `VideoScreen`，支持 4 向自由自动旋转与触控/笔回传 |
| `share` | 共享 | 创建同分辨率 Parsec VDD（不推全屏流）；鼠标穿透；裁切跨入 VDD 的 Win 窗口推流 `SSW1`；同步 VDD 旋转 | 启动前台服务；绘制虚拟光标与 `TYPE_APPLICATION_OVERLAY` 悬浮窗；无障碍焦点感知与 IME 注入 |

---

## 3. 控制通道 JSON 消息（`:8765`）

所有文本帧均为 UTF-8 JSON 对象，通过字段 `"t"` 区分消息类型。

### 3.1 握手与模式/参数同步

- **`hello`（双向）**
  - Android → PC: `{"t":"hello","name":"Xiaomi Pad","model":"android","w":2560,"h":1600,"rotation":0}`
  - PC → Android: `{"t":"hello","name":"PC","model":"windows","w":2560,"h":1600,"protocolVersion":3}`
- **`mode`（Android → PC）**：`{"t":"mode","mode":"closed|phone_mirror|pc_mirror|extend|share"}`
- **`config`（PC → Android）**：下发当前生效模式、协议、帧率、码率及串流端点元数据：
  ```json
  {
    "t": "config",
    "mode": "pc_mirror",
    "protocol": "rdp",
    "fps": 60,
    "bitrateKbps": 12000,
    "codec": "h264",
    "scale": 1.0,
    "imeMode": "android",
    "phoneMirrorSource": "scrcpy",
    "stream": { "protocol": "rdp", "port": 3390, "w": 1920, "h": 1080, "fps": 60, "bitrateKbps": 12000 }
  }
  ```
- **`stream_params`（双向）**：热更新协议与画质参数（`protocol`、`codec`、`fps`、`bitrateKbps`、`scale`、`imeMode`、`phoneMirrorSource`）。
- **`rotate`（Android → PC）**：`{"t":"rotate","w":1600,"h":2560,"rotation":90}`（前台/后台均由 `OrientationMonitor` 上报）。
- **`stats`（Android → PC）**：`{"t":"stats","fps":59.8,"decodeMs":4.2,"w":1920,"h":1080}`。
- **`ping` / `pong`**：心跳保活。

### 3.2 输入与手写笔（Android → PC）

- **`input`**：批量触控与手写笔事件（归一化坐标 `0.0..1.0`）：
  ```json
  {
    "t": "input",
    "events": [
      {
        "id": 1, "type": "down|move|up|hover", "tool": "finger|pen|eraser",
        "x": 0.5, "y": 0.5, "pressure": 0.72,
        "tiltX": 12.0, "tiltY": -5.0, "orientation": 0.0,
        "buttons": 0, "size": [0.02, 0.02]
      }
    ]
  }
  ```
- **`key` / `wheel`**：安卓端软键盘或外接键鼠回传至 PC。

### 3.3 共享模式信令（`share`）

- **PC → Android**：
  - `cross`：`{"t":"cross","active":true,"x":0.02,"y":0.5}`（鼠标进入/离开安卓）
  - `vmouse`：`{"t":"vmouse","x":0.4,"y":0.6}`（虚拟光标位置）
  - `vclick` / `vdrag` / `vwheel` / `vnav`：触发无障碍点击、拖拽、滚动与系统导航（`back|home|recents`）
  - `vkey`：`{"t":"vkey","name":"Enter","text":""}`（键盘/IME 文本提交）
  - `share_windows`：跨屏 Windows 窗口归一化矩形与层级列表
- **Android → PC**：
  - `focus`：`{"t":"focus","editable":true}`（安卓输入框焦点状态变化）
  - `share_win_input`：`{"t":"share_win_input","id":12345,"type":"down|move|up|wheel","x":0.5,"y":0.5,"button":1}`

### 3.4 手机原生投屏与 Moonlight 配对

- **`phone_cast_cmd`（PC → Android）**：`{"t":"phone_cast_cmd","action":"start|stop","bitrateMbps":8,"maxFps":60,"maxSize":1920}`
- **`phone_cast_state`（Android → PC）**：`{"t":"phone_cast_state","state":"started|stopped|denied|error","w":1080,"h":2400,"msg":""}`
- **`phone_cast_request`（Android → PC）**：`{"t":"phone_cast_request","source":"scrcpy|android_cast"}`
- **`moonlight_pin`（Android → PC）**：`{"t":"moonlight_pin","pin":"1234","name":"ScreenConnect-Android"}`

### 3.5 全局双向剪贴板（非 `closed` 全模式）

- **`clipboard`（双向）**：`{"t":"clipboard","text":"...","hash":"<sha256前16位>","seq":42}`
- **`clipboard_ack`（双向）**：`{"t":"clipboard_ack","hash":"<sha256前16位>"}`

---

## 4. 二进制帧格式（Little-Endian）

### 4.1 共享模式悬浮窗帧（PC → Android，`SSW1`）
20 字节固定头 + JPEG 负载：
- `u32 magic` = `0x53535731` (`"SSW1"`)
- `u64 window_id`（Win32 HWND）
- `u32 z_order`
- `u32 payload_len`
- `u8[payload_len]`：裁切区域 JPEG 数据

### 4.2 安卓原生投屏视频帧（Android → PC，`SSP1`）
20 字节固定头 + H.264 Annex-B 负载：
- `u32 magic` = `0x53535031` (`"SSP1"`)
- `u32 flags`（bit 0 = codec config SPS/PPS，bit 1 = keyframe）
- `u32 width`
- `u32 height`
- `u32 payload_len`
- `u8[payload_len]`：H.264 Annex-B NAL 单元数据
