# 传输协议 v2（PC ↔ Android 平板）

WebSocket：**PC 为服务端**（`websockets` asyncio，默认端口 8765），**平板主动连接 PC**；
PC 只做发现（广播/候选地址），连接由平板发起。二进制帧 = 视频；文本帧 = JSON 控制消息。

## 1. 连接建立（握手双方各发一次 hello）

1. 平板 → PC：`{"t":"hello","name":"...","model":"...","android":31,"w":2560,"h":1600}`
   （w/h 为平板自身分辨率；share 模式用它建同分辨率虚拟屏）
2. PC → 平板：`{"t":"hello","name":"PC","model":"windows","w":..,"h":..}`（回声 w/h，
   平板收到后才认为 connected —— 握手闩锁）
3. PC → 平板：`{"t":"config","mode":"mirror|extend|share","monitor":0,
   "w":1920,"h":1080,"fps":60,"bitrateKbps":8000,"preset":"medium|fast|ultrafast"}`
   （w/h 是 **PC 实际采集尺寸**，解码器必须等它初始化，不能用 hello 的回声值）
4. PC → 平板：`{"t":"start"}` 后开始推流（仅 mirror/extend；share 不推流）

重连：平板侧指数退避 1s→30s；重连后 hello/config/start 全部重发。

## 2. 二进制视频帧（仅 PC → 平板，mirror/extend）

16 字节头（大端）+ HEVC Annex B access unit：

```
偏移  类型    字段
0     u32    magic = 0x53534331 ("SCC1")
4     u32    timestamp_ms（相对流开始的毫秒）
8     u32    codec = 1（HEVC）
12    u32    payload_len
16    bytes  HEVC Annex B 数据
```

非法 magic → 立即断开并上报错误。视频帧可丢弃（解码器自行处理）。

## 3. JSON 消息（`{"t":"<type>", ...}`）

### 平板 → PC

| 消息 | 频率 | 说明 |
|---|---|---|
| `hello` | 连接时一次 | 见握手 |
| `input` | 触控/笔事件（批量，最多 32 个/批） | mirror/extend 才有；share 下平板输入留在本地 |
| `key` | 键盘按下/抬起 | 同上 |
| `wheel` | 滚轮 | 同上 |
| `stats` | 约 2s 一次 | `{"fps":58,"rtt":16,"decodeQueue":2,"drop":0}`，驱动 PC 码率自适应 |
| `pong` | 响应 ping | |
| `error` | 出错时 | `{"code":1,"msg":"..."}` |
| `mode` | 切换模式时 | 平板发起的模式切换，PC 跟随（双向同步） |
| `rotate` | 旋转后一次 | `{"w":w,"h":h}` 新分辨率（w/h 已交换）；share 下 PC 重建虚拟屏 |
| `clipboard` | 变化时 | `{"text":"..."}` 安卓剪贴板变化（PC 侧忽略空文本） |

`input` 事件字段：
- `id`：pointer id（同一笔/指的 down→up 一致）
- `type`：down / up / move / cancel / hover
- `tool`：pen / finger / mouse
- `x`,`y`：归一化 0..1，相对当前渲染画面区域
- `pressure`：0..1（pen/finger）
- `tiltX`,`tiltY`：角度 -90..90（Android 弧度 × 180/π）
- `orientation`：弧度，笔身旋转
- `buttons`：鼠标按键位（1 左 2 右 4 中），tool=mouse 时有效

### PC → 平板

| 消息 | 频率 | 说明 |
|---|---|---|
| `hello`（握手回复） | 连接时一次 | 见握手 |
| `config` | 连接后、start 前；模式/参数变化时 | 见握手 |
| `start` / `stop` | 推流开关 | |
| `ping` | 30s 一次 | 5s 无 pong 判断线 |
| `quality` | 码率自适应时 | `{"bitrateKbps":6000}` |
| `clipboard` | PC 剪贴板变化时 | `{"text":"..."}`（安卓写入本机剪贴板） |
| `cross` | 光标跨入/离开虚拟屏（share） | `{"to":"tablet"\|"pc"}` |
| `vmouse` | 光标在虚拟屏内移动（share） | `{"x":0..1,"y":0..1}` |
| `vclick` | 虚拟屏内按键（share） | `{"button":1\|2\|4,"down":true,"x":..,"y":..}` |
| `vwheel` | 虚拟屏内滚轮（share） | `{"dy":-1}` |
| `vkey` | 虚拟屏内键盘（share） | `{"text":"a","key":"KeyA","down":true,"mods":["ctrl"]}`；text 非空走 IME commit |
| `error` | 出错时 | |

## 4. 模式语义（两端共享，双向可切换）

| mode | PC 侧行为 | 平板侧行为 |
|---|---|---|
| mirror | 捕获所选显示器 HEVC 推流；平板触控注入主屏 | 全屏渲染主屏画面 + 触控/键鼠转发 |
| extend | 创建虚拟显示器并捕获之 HEVC 推流；触控注入虚拟屏 | 全屏渲染虚拟屏画面 + 触控/键鼠转发 |
| share | 建与安卓同分辨率的 VDD 虚拟屏（不推流）；鼠标进入虚拟屏→转发操控安卓，键盘转发；剪贴板双向同步；`rotate` → 重建虚拟屏 | 后台运行；`cross/vmouse/vclick/vwheel/vkey` 注入；`rotate` 上报新分辨率；剪贴板 2s 轮询上报 |

模式切换两条路径：平板发 `mode` → PC 跟随；PC 发 `config.mode` → 平板跟随。

## 5. 坐标系

- `x,y` 归一化 0..1。mirror/extend：平板渲染区 → PC 显示器像素；share：虚拟屏局部坐标/尺寸（虚拟屏与安卓 1:1）。
- 注入时 PC 加 DPI 缩放换算（GetDpiForMonitor）后映射物理像素。
- 压力：Android 0..1 → Windows `POINTER_PEN_INFO.pressure` 0..1024；tilt：弧度 → 角度（±90）。

## 6. 可靠性

- JSON 按 TCP 序到达；视频帧可丢弃。
- 断线重连：指数退避 1s 起、30s 上限（平板侧）。
- 错误码：1=配置错误，2=内部错误，3=媒体错误。