# 真机运行手册（RUNBOOK）

## P1：键鼠共享（先做这个）

1. **PC 端**：
   ```powershell
   cd D:\Projects\XX\AI\playground\screen_connect\pc
   .venv\Scripts\python.exe -m screenconnect.main
   ```
   - 应出现 Fluent 主窗口（连接/统计/设置三页）。
   - 在「连接」页点「连接平板」→ 控制台出现 `host ws listening on :8765`。
   - 模式保持「共享」。

2. **平板端**：
   ```powershell
   cd D:\Projects\XX\AI\playground\screen_connect\android
   flutter create . --platforms=android --project-name screenconnect
   flutter pub get
   flutter build apk --debug
   adb install build\app\outputs\flutter-apk\app-debug.apk
   ```
   - 打开 App → 地址填 `192.168.42.1`（PC 的 RNDIS 地址）→ 连接。
   - 检查 PC 端是否显示「已连接」InfoBar。

3. **联调**：
   - 在平板 App 界面滑动 → PC 光标应跟随移动。
   - 平板上拖动 SecondaryWindow 覆盖区域（PC 端可拖动那个黑色小窗到平板物理位置对应的屏幕区域）→ 点击 = 左键。
   - PC 日志（`pc/logs/pc.log`）里应能看到 input 事件流（若没有，加 `-D screenconnect=DEBUG`）。
   - 把现象/日志贴回来，我在下一轮修。

## P2：画面链路（镜像/拓展）

1. PC 端切「镜像」或「拓展」→ 平板自动进入 VideoScreen。
2. 若黑屏：依次检查——NVENC 是否可用（`ffmpeg -encoders | findstr nvenc`）、
   `pc/logs/pc.log` 的 encoder 行、`gdigrab` 是否回退、`av` 解码测试。
3. 在平板上调用「共享」开关验证三模式来回切换。

## P3：手写笔

1. MPencil2 与平板蓝牙配对。
2. 镜像模式下用笔在平板上画 → PC 上应出现 Windows Ink 笔迹
   （在画图 / OneNote 里验证压力与倾斜）。
3. 抓 `adb logcat | findstr MediaCodecService` 看帧是否持续渲染。

## 常见坑

- 平板连不上：确认 PC「USB 网络共享」已开启，路由共享后 PC = 192.168.42.1。
- 平板 App 找不到网络：安卓 17 需在 App 内手动填 IP（RNDIS 网段自动发现后续再加）。
- PC 光标不动：先在平板上滑动看 PC log 是否收到 input；再看 SecondaryWindow 位置是否覆盖你拖动屏幕的目标区域。