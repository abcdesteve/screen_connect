# 虚拟屏方案：Parsec VDD（Windows 端 · 拓展模式）

> 方案：PC 端虚拟出来一块屏幕（Parsec VDD 虚拟显示器驱动）→ 平板连接时**捕获这块虚拟屏**
> 流到平板（平板=虚拟副屏）。驱动安装一次，屏幕随应用创建/移除。

## 首次使用

驱动安装包放在项目 `tools\` 目录（任意版本，通配匹配，取最新版）：

```
tools\
  parsec-vdd-0.45.0.0.exe     # 驱动安装器（官方 Parsec 构建，GPLv3）
```

两种安装方式（都只有一次需要管理员）：

1. **GUI（推荐）**：连接页新增「虚拟屏驱动」卡片，手动点 **安装驱动** / **卸载驱动**
   （UAC 授权 → 静默安装；状态实时刷新：未安装/已安装 vX.Y）
2. **CLI**：
   ```powershell
   cd pc
   .venv\Scripts\python.exe -m virtual_display install     # UAC → 静默安装
   .venv\Scripts\python.exe -m virtual_display uninstall   # pnputil 卸载
   .venv\Scripts\python.exe -m virtual_display info        # 查看状态
   ```

之后**创建/移除屏幕全部在代码里完成**，不需要管理员、不需要 GUI：

```python
from virtual_display import VirtualDisplaySession

session = VirtualDisplaySession(width=2800, height=1840, hz=60)
session.start()   # 建屏 + 设模式 + keep-alive 线程
# ... 应用运行 ...
session.stop()    # 移除虚拟屏（倒序 remove + 停 ping）
```

或 CLI（创建后 Ctrl+C 移除）：

```powershell
python -m virtual_display create --width 2800 --height 1840 --hz 60
```

## 模块结构（pc/virtual_display/）

| 文件 | 职责 |
|---|---|
| `vdd.py` | Core API 的 ctypes 薄封装：SetupDi 按 GUID {00b41627-…} 找设备路径 → CreateFile（overlapped）→ overlapped DeviceIoControl（add / remove / update keep-alive / version）+ SetupDi/CfgMgr32 健康检查 |
| `device.py` | Win32 显示 API：枚举 \\.\DISPLAYn（含 DeviceID 供匹配 PSCCDD0）、位置/分辨率（ChangeDisplaySettingsEx） |
| `mode.py` | 驱动自定义预设注册表 `HKLM\SOFTWARE\Parsec\vdd\<0..4>`，每槽三个 REG_DWORD（w/h/hz），需在 add 之前写入 |
| `manager.py` | **应用代码入口**：`VirtualDisplaySession.start()/stop()`——创建/keep-alive/移除全在 Python 里 |
| `install.py` | 驱动检测（`detect()`：installed/version/installer 路径）/ 安装（exe `/S` + UAC）/ 卸载（pnputil）；**只在按钮点击时调用，不自动触发** |
| `cli.py` / `__main__.py` | `python -m virtual_display install/uninstall/info/create/remove` |

## API 事实（实现所依，逆向自官方文档）

`python -m virtual_display create --width 2800 --height 1840 --hz 60 --x 2560 --y 0` 会创建虚拟显示器并 keep-alive。

驱动规格（逆向后实现要点）：

- 驱动安装：一次性，管理员。设备 `Root\Parsec\VDA`，设备类 `{4D36E968-E325-11CE-BFC1-08002BE10318}`，
  接口 GUID `{00b41627-04C4-429E-A26E-0265CF50C8FA}`。
- 句柄：`SetupDiGetClassDevsA(接口 GUID)` → 设备接口路径 → `CreateFileA(GENERIC_READ|WRITE,
  OPEN_EXISTING, FILE_FLAG_OVERLAPPED|WRITE_THROUGH|NO_BUFFERING)`。
- IOCTL（32 字节零填充输入缓冲；overlapped DeviceIoControl）：
  - `0x22E004` add —— 输出 DWORD = 显示器索引（add **不带模式参数**）
  - `0x22A008` remove —— 输入偏移 1：uint32 LE 索引
  - `0x22A00C` keep-alive —— **必须每 ≤100ms 一次**，否则驱动 ~1 秒后拔掉所有屏
  - `0x22E010` version —— 输出 `major<<16|minor`
- 模式：add 后显示在驱动预设（默认 1920×1080@60），分辨率/位置用 device.py 改。
  自定义模式最多 5 个预设槽（注册表 `HKLM\SOFTWARE\Parsec\vdd\<0..4>`，w/h/hz REG_DWORD）。
- keep-alive 等细节：处理 suspend 时先 remove 再关句柄；remove 按索引倒序；
  EnumDisplayDevices 只认调用方窗口站的显示器（枚举用 SetupDi 类驱动）。

## 已确认/待确认

- [x] 驱动安装：GUI 卡片「安装/卸载」按钮（用户手动触发，UAC 自提权，不联网）+ CLI install/uninstall
- [x] vdd.py / device.py / manager.py / install.py / cli.py 按权威 API 实现，语法+导入+CLI `--help` 实测通过
- [x] 死代码清理（子 agent 审计）：删 `tools/vdd_install.ps1`、`pc/temp.py`、
      `device.display_by_name/display_bounds/as_dict/CDS_TEST`、`vdd` 死常量与模块级包装、
      CLI 与 Session 的重复逻辑（cmd_create 现走 VirtualDisplaySession）
- [x] `display/` 包核实为**在用**（共享模式焦点窗口，main_window.py 导入），保留
- [ ] `tools/ParsecVDisplay.exe` 删除失败——被进程占用，用户关闭后手动删
- [ ] 真机 smoke：卡片点「安装驱动」→ 状态变绿 → `create` → 任务栏出现新屏
- [ ] 与 dxgi_capture 的「拓展」模式接线（main_window.set_mode 里 start/stop session，
      pump 捕获 virtual display 的 monitor index）