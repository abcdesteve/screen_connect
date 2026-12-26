# 构建、真机联调与排障手册（RUNBOOK）

## 1. 环境准备

### Windows 端
- Python 3.12+（推荐使用 `uv`）
- 仓库已自带预编译二进制：
  - `tools/screenconnect-rdp-server.exe`（内置 Rust IronRDP 服务端）
  - `tools/scrcpy-server`（手机镜像服务端）
  - `tools/parsec-vdd-*.exe`（拓展/共享模式虚拟屏驱动安装包）

```powershell
cd pc
uv venv --python 3.12 .venv
uv pip install --python .venv\Scripts\python.exe -e .
.venv\Scripts\python.exe main.py
```

### Android 端（无 Android Studio 纯命令行构建）
需要安装 Flutter SDK、JDK 21、Android SDK（Platform 35/36 + Build-Tools + NDK 28）。

```powershell
$env:JAVA_HOME    = "D:\Dev\jdk-21"
$env:ANDROID_HOME = "D:\Dev\AndroidSDK"
# 如需走本地代理下载 Gradle 依赖：
$env:GRADLE_OPTS  = "-Dhttp.proxyHost=127.0.0.1 -Dhttp.proxyPort=7890 -Dhttps.proxyHost=127.0.0.1 -Dhttps.proxyPort=7890"

cd mobile
flutter pub get
flutter build apk --debug --target-platform android-arm64

# 校验 16 KB 页大小对齐（必须输出 Verification successful）
& "$env:ANDROID_HOME\build-tools\36.0.0\zipalign.exe" -c -P 16 -v 4 build\app\outputs\flutter-apk\app-debug.apk

adb install -r build\app\outputs\flutter-apk\app-debug.apk
```

---

## 2. 真机联调步骤

### 2.1 连接建立（推荐有线 USB）
1. 安卓开启 **开发者选项 → USB 调试**，数据线连接电脑。
2. 启动 PC 端 `.venv\Scripts\python.exe main.py`，在「连接」页点击 **启动服务**，看到检测到 ADB 设备并建立 `adb reverse` 隧道。
3. 打开手机端 ScreenConnect：
   - 若尚未开启无障碍服务，启动时会弹窗提醒，点击「去开启」授权（手机原生投屏反向控制与共享模式必备）。
   - 地址保持 `127.0.0.1`（有线 USB）或填入 PC 局域网 IP（无线 WiFi），点击连接。

### 2.2 分模式验证清单
1. **电脑镜像（`pc_mirror`）**：
   - 在 PC 首页模式栏选「电脑镜像」，协议栏选 `RDP`（默认免安装，60 FPS 硬件 H.264）或 `Moonlight`（需 Sunshine/Apollo）。
   - 验证安卓端全屏等比显示，用手指点击/拖拽直接控制 Windows 桌面，用手写笔在画图/OneNote 验证压感与倾斜。
2. **拓展模式（`extend`）**：
   - 首次使用在 PC 首页点击「安装驱动」安装 Parsec VDD（仅一次需要 UAC）。
   - 切至「拓展」，Windows 将出现同分辨率虚拟副屏；旋转手机/平板 90°/180°/270°，确认虚拟屏自动同步旋转且画面自适应刷新。
3. **手机镜像（`phone_mirror`）**：
   - 协议栏可切换 `scrcpy`（整屏低延迟）或 `安卓标准投屏 (选应用)`（Android 14+ 支持仅共享单个应用）。
   - 验证窗口内鼠标点击/拖拽/滚轮、键盘输入以及底部「返回 / 主页 / 多任务」三大金刚键。
4. **共享模式（`share`）**：
   - 安卓授予「悬浮窗权限」与「无障碍服务」。
   - 将鼠标移向虚拟屏所在边缘（默认在最右侧），光标穿透进入安卓屏幕；将 Windows 窗口拖过屏幕边缘进入虚拟屏，验证安卓端同步弹出对应裁切位置的悬浮窗。
5. **全局剪贴板与统计页**：
   - 在任意非关闭模式下双向复制文本，确认自动同步且无循环覆盖；在 PC「统计」页确认鼠标/键盘/触控/笔/剪贴板计数实时刷新。

---

## 3. 常见问题排障

| 现象 | 原因与排查方法 |
|---|---|
| 安装 APK 时提示 `16 KB` / `ELF 对齐检查失败` | 确认未向 `jniLibs` 放入 4 KB 预编译库，重新构建 `android-arm64` 并用 `zipalign -c -P 16 -v 4` 校验。 |
| PC 镜像触控无反应，日志含 `CreateSyntheticPointerDevice failed (err=5)` | 非管理员下属正常现象，程序会自动回退到 `Legacy InitializeTouchInjection ready (PT_TOUCH)`；查看日志确认无 `GetLastError=87`。 |
| 拓展/共享提示 `virtual display added but not visible to the OS` | 确认 Parsec VDD 驱动已安装且无残留幽灵设备；可运行 `pc\.venv\Scripts\python.exe -m virtual_display info` 检查状态，必要时重启电脑或重装驱动。 |
| 手机镜像 `scrcpy` 无法连接 | 检查 `adb devices` 是否为 `device`（未授权或离线会失败），确认 `tools/scrcpy-server` 存在，并查看 `pc/logs/pc.log`。 |
| 共享模式鼠标无法滑入安卓 | 在 Windows「显示设置」确认虚拟副屏位于主屏边缘且未错位，查看 `pc/logs/pc.log` 中 `ShareController` 边界坐标与 `EnumDisplayMonitors` 输出。 |
| RDP 帧率偏低 | 查看 `pc/logs/pc.log` 中 `screenconnect-rdp-server` 日志，确认 `Initialized Windows Media Foundation H.264 encoder` 已命中硬件 MFT（QSV/NVENC/AMF）且客户端启用了 EGFX AVC420。 |
