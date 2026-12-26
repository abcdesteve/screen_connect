# Parsec VDD 虚拟屏模块说明（`pc/virtual_display/`）

拓展模式（`extend`）与共享模式（`share`）均依赖 Windows **Parsec Virtual Display Driver (VDD)** 创建与安卓设备分辨率一致的虚拟副屏；驱动仅需安装一次，之后创建、旋转与销毁均由 Python 直接通过 Win32 IOCTL 完成，无需管理员权限。

---

## 1. 驱动安装与 CLI

驱动安装包位于仓库 `tools/parsec-vdd-*.exe`（官方 Parsec 构建）。

- **GUI 方式（推荐）**：在 PC 主窗口「连接」页点击 **安装驱动** / **卸载驱动**（仅安装/卸载时触发一次 UAC，不联网）。
- **CLI 方式**：
  ```powershell
  cd pc
  .venv\Scripts\python.exe -m virtual_display info
  .venv\Scripts\python.exe -m virtual_display install
  .venv\Scripts\python.exe -m virtual_display uninstall
  .venv\Scripts\python.exe -m virtual_display create --width 2560 --height 1600 --hz 60
  ```

---

## 2. Python API（`VirtualDisplaySession`）

```python
from virtual_display import VirtualDisplaySession

session = VirtualDisplaySession(width=2560, height=1600, hz=60)
info = session.start()       # 建屏 + 放置在现有显示器最右侧 + 启动保活心跳
session.rotate(90)           # 随安卓自动旋转原地切换方向 (0 / 90 / 180 / 270)
session.stop()               # 倒序移除虚拟屏并停止保活线程
```

---

## 3. 模块结构

| 文件 | 职责 |
|---|---|
| `vdd.py` | Parsec VDD Core API 的 `ctypes` 封装：按接口 GUID `{00b41627-04C4-429E-A26E-0265CF50C8FA}` 打开设备句柄，执行 Overlapped `DeviceIoControl`（add `0x22E004` / remove `0x22A008` / keep-alive `0x22A00C` / version `0x22E010`）与 `SetupDi`/`CfgMgr32` 健康检查 |
| `device.py` | Win32 显示器枚举（`EnumDisplayDevicesW` 匹配 `PSCCDD0`）、分辨率与多屏坐标排布（`ChangeDisplaySettingsExW`）以及原地 4 向旋转（`DMDO_DEFAULT/90/180/270`） |
| `mode.py` | 自定义分辨率预设表读写（`HKLM\SOFTWARE\Parsec\vdd\<0..4>`，支持最多 5 个自定义槽位） |
| `manager.py` | 应用层生命周期管理 `VirtualDisplaySession`：横屏归一化建屏、自动贴靠最右侧显示器边缘、≤100 ms 心跳保活、旋转同步与退出清理 |
| `install.py` | 驱动状态检测、UAC 静默安装（`/S`）与 `pnputil` 卸载 |
| `cli.py` / `__main__.py` | `python -m virtual_display` 命令行工具 |

---

## 4. 关键实现细节

1. **≤100 ms 保活心跳**：Parsec VDD 驱动若超过 ~1 秒未收到 `IOCTL_UPDATE (0x22A00C)` 会自动拔除所有虚拟屏，由 `VirtualDisplaySession` 后台线程持续维持。
2. **竖屏归一化**：当安卓设备初始处于竖屏（`h > w`）时，`start()` 先按横屏尺寸 `(max(w,h), min(w,h))` 向驱动申请标准显示模式，避免非标准竖屏分辨率被系统拒绝，随后再按实际旋转角原地旋转。
3. **多显示器排布**：建屏后自动计算所有现有物理显示器的最大 `right` 坐标，将虚拟屏贴靠在虚拟桌面最右侧，防止与已有副屏重叠导致共享模式鼠标边界判定失效。
4. **倒序移除与异常清理**：退出或切换模式时按索引倒序调用 `remove`，避免在系统中残留幽灵虚拟显示器。
