r"""ctypes binding to the Parsec VDD driver (parsec-vdd Core API).

Faithful port of nomi-san/parsec-vdd's `core/parsec-vdd.h`:

- adapter handle discovered via SetupDi device-interface enumeration
  (GUID {00b41627-04c4-429e-a26e-0265cf50c8fa}) then CreateFile with
  FILE_FLAG_OVERLAPPED;
- overlapped DeviceIoControl: ignore synchronous return, wait with
  GetOverlappedResultEx(timeout), on failure CancelIoEx + blocking
  GetOverlappedResult;
- VddAddDisplay (returns index, no mode argument), VddRemoveDisplay
  (16-bit BIG-ENDIAN index at input offset 0, per core/parsec-vdd.h),
  VddUpdate keep-alive (must run every <=100 ms; driver unplugs all
  displays after ~1 s of silence), VddVersion (major<<16|minor).

No per-display mode control through IOCTLs. After adding a display, use
device.py (Win32 display API: EnumDisplaySettings / ChangeDisplaySettingsEx)
to set its resolution and virtual-desktop position. Custom modes (up to 5)
are registered machine-wide in HKLM\SOFTWARE\Parsec\vdd\<0..4> as
REG_DWORD w/h/hz (mode.py) before displays are added.
"""

from __future__ import annotations

import ctypes
import logging
import struct
import threading
import time

log = logging.getLogger("screenconnect.virtual_display.vdd")

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
cfgmgr32 = ctypes.WinDLL("cfgmgr32", use_last_error=True)

# ---- constants (verbatim from core/parsec-vdd.h) ---------------------------
VDD_ADAPTER_GUID = "{00b41627-04c4-429e-a26e-0265cf50c8fa}"
VDD_DISPLAY_ID = "PSCCDD0"
VDD_HARDWARE_ID = "Root\\Parsec\\VDA"
VDD_CLASS_GUID = "{4d36e968-e325-11ce-bfc1-08002be10318}"

VDD_IOCTL_ADD = 0x22E004        # in 32B / out 4B (index)   timeout 5000
VDD_IOCTL_REMOVE = 0x22A008     # in 32B (16-bit BE index at off 0) timeout 1000
VDD_IOCTL_UPDATE = 0x22A00C     # keep-alive ping           timeout 1000
VDD_IOCTL_VERSION = 0x22E010    # in 32B / out 4B (version)timeout 1000

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x00000080
FILE_FLAG_NO_BUFFERING = 0x20000000
FILE_FLAG_OVERLAPPED = 0x40000000
FILE_FLAG_WRITE_THROUGH = 0x80000000

DIGCF_PRESENT = 0x00000002
DIGCF_DEVICEINTERFACE = 0x00000010
SPDRP_HARDWAREID = 0x00000001
REG_SZ = 1
REG_MULTI_SZ = 7

# DeviceStatus enum (core/parsec-vdd.h)
DEVICE_OK = 0
DEVICE_INACCESSIBLE = 1
DEVICE_UNKNOWN = 2
DEVICE_UNKNOWN_PROBLEM = 3
DEVICE_DISABLED = 4
DEVICE_DRIVER_ERROR = 5
DEVICE_RESTART_REQUIRED = 6
DEVICE_DISABLED_SERVICE = 7
DEVICE_NOT_INSTALLED = 8


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_uint8 * 8),
    ]


class OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ("Internal", ctypes.c_void_p),
        ("InternalHigh", ctypes.c_void_p),
        ("Offset", ctypes.c_uint32),
        ("OffsetHigh", ctypes.c_uint32),
        ("hEvent", ctypes.c_void_p),
    ]


class SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint32), ("InterfaceClassGuid", GUID),
                ("Flags", ctypes.c_uint32), ("Reserved", ctypes.c_void_p)]


class SP_DEVINFO_DATA(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint32), ("ClassGuid", GUID),
                ("DevInst", ctypes.c_uint32), ("Reserved", ctypes.c_void_p)]


def _guid(s: str) -> GUID:
    s = s.strip("{}")
    parts = s.split("-")
    g = GUID()
    g.Data1 = int(parts[0], 16)
    g.Data2 = int(parts[1], 16)
    g.Data3 = int(parts[2], 16)
    g.Data4 = (ctypes.c_uint8 * 8)(
        *[int(parts[3][i:i + 2], 16) for i in range(0, len(parts[3]), 2)],
        *[int(parts[4][i:i + 2], 16) for i in range(0, len(parts[4]), 2)])
    return g


_ADAPTER_GUID = _guid(VDD_ADAPTER_GUID)
_CLASS_GUID = _guid(VDD_CLASS_GUID)

_KERNEL32_PROTOS = [
    (kernel32.CreateFileA, [ctypes.c_char_p, ctypes.c_uint32,
                            ctypes.c_uint32, ctypes.c_void_p,
                            ctypes.c_uint32, ctypes.c_uint32,
                            ctypes.c_void_p], ctypes.c_void_p),
    (kernel32.CloseHandle, [ctypes.c_void_p], None),
    (kernel32.DeviceIoControl, [ctypes.c_void_p, ctypes.c_uint32,
                                ctypes.c_void_p, ctypes.c_uint32,
                                ctypes.c_void_p, ctypes.c_uint32,
                                ctypes.c_void_p, ctypes.c_void_p], ctypes.c_int),
    (kernel32.CreateEventA, [ctypes.c_void_p, ctypes.c_int,
                             ctypes.c_int, ctypes.c_char_p], ctypes.c_void_p),
    (kernel32.GetOverlappedResultEx, [ctypes.c_void_p,
                                      ctypes.POINTER(OVERLAPPED),
                                      ctypes.POINTER(ctypes.c_uint32),
                                      ctypes.c_uint32, ctypes.c_int], ctypes.c_int),
    (kernel32.GetOverlappedResult, [ctypes.c_void_p,
                                    ctypes.POINTER(OVERLAPPED),
                                    ctypes.POINTER(ctypes.c_uint32),
                                    ctypes.c_int], ctypes.c_int),
    (kernel32.CancelIoEx, [ctypes.c_void_p, ctypes.c_void_p], ctypes.c_int),
]

_SETUPAPI_PROTOS = [
    (setupapi.SetupDiGetClassDevsA, [ctypes.POINTER(GUID),
                                     ctypes.c_char_p, ctypes.c_void_p,
                                     ctypes.c_uint32], ctypes.c_void_p),
    (setupapi.SetupDiEnumDeviceInterfaces, [ctypes.c_void_p,
                                            ctypes.POINTER(SP_DEVINFO_DATA),
                                            ctypes.POINTER(GUID),
                                            ctypes.c_uint32,
                                            ctypes.c_void_p], ctypes.c_int),
    (setupapi.SetupDiGetDeviceInterfaceDetailA, [ctypes.c_void_p,
                                                  ctypes.c_void_p,
                                                  ctypes.c_void_p,
                                                  ctypes.c_uint32,
                                                  ctypes.POINTER(ctypes.c_uint32),
                                                  ctypes.c_void_p], ctypes.c_int),
    (setupapi.SetupDiDestroyDeviceInfoList, [ctypes.c_void_p], ctypes.c_int),
    (setupapi.SetupDiEnumDeviceInfo, [ctypes.c_void_p, ctypes.c_uint32,
                                      ctypes.POINTER(SP_DEVINFO_DATA)], ctypes.c_int),
    (setupapi.SetupDiGetDeviceRegistryPropertyA, [ctypes.c_void_p,
                                                   ctypes.POINTER(SP_DEVINFO_DATA),
                                                   ctypes.c_uint32,
                                                   ctypes.c_void_p,
                                                   ctypes.c_void_p,
                                                   ctypes.c_uint32,
                                                   ctypes.c_void_p], ctypes.c_int),
]

_CFGMGR32_PROTOS = [
    (cfgmgr32.CM_Get_DevNode_Status, [ctypes.POINTER(ctypes.c_uint32),
                                      ctypes.POINTER(ctypes.c_uint32),
                                      ctypes.c_uint32, ctypes.c_uint32],
     ctypes.c_long),
]

for _fn, _args, _ret in (_KERNEL32_PROTOS + _SETUPAPI_PROTOS
                         + _CFGMGR32_PROTOS):
    _fn.restype = _ret
    _fn.argtypes = _args


_STATUS_NAMES = {
    DEVICE_OK: "OK",
    DEVICE_INACCESSIBLE: "INACCESSIBLE",
    DEVICE_UNKNOWN: "UNKNOWN",
    DEVICE_UNKNOWN_PROBLEM: "UNKNOWN_PROBLEM",
    DEVICE_DISABLED: "DISABLED",
    DEVICE_DRIVER_ERROR: "DRIVER_ERROR",
    DEVICE_RESTART_REQUIRED: "RESTART_REQUIRED",
    DEVICE_DISABLED_SERVICE: "DISABLED_SERVICE",
    DEVICE_NOT_INSTALLED: "NOT_INSTALLED",
}


def _probe_vdd_path(path: str) -> bool:
    """Transient open + VERSION ioctl: True if the driver answers."""
    h = kernel32.CreateFileA(
        path.encode(), GENERIC_READ | GENERIC_WRITE,
        FILE_SHARE_READ | FILE_SHARE_WRITE, None, OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL | FILE_FLAG_NO_BUFFERING
        | FILE_FLAG_OVERLAPPED | FILE_FLAG_WRITE_THROUGH, None)
    if not h or h in (0, -1) or h == ctypes.c_void_p(-1).value:
        return False
    try:
        out = ctypes.c_uint32(0)
        ov = OVERLAPPED()
        ov.hEvent = kernel32.CreateEventA(None, True, False, None)
        try:
            kernel32.DeviceIoControl(h, VDD_IOCTL_VERSION,
                                     ctypes.create_string_buffer(32), 32,
                                     ctypes.byref(out), 4, None, ctypes.byref(ov))
            n = ctypes.c_uint32(0)
            kernel32.GetOverlappedResultEx(h, ctypes.byref(ov),
                                           ctypes.byref(n), 1000, False)
        finally:
            kernel32.CloseHandle(ov.hEvent)
        return out.value != 0xFFFFFFFF
    finally:
        kernel32.CloseHandle(h)


def _reconstruct_vdd_paths() -> list[str]:
    """Fallback device paths when SetupDi detail enumeration fails.

    Some driver reinstall/Windows-update states leave the device interface
    registered in DeviceClasses while SetupDiGetDeviceInterfaceDetailA
    fails with 1784 (ERROR_NO_ASSOCIATED_SERVICE). The interface subkey
    names still carry the instance id (##?#ROOT#DISPLAY#0003#{guid}), from
    which a valid device path is rebuilt; ROOT#DISPLAY\\0000-0009 are
    tried as a last resort. Each candidate is verified with a transient
    open + VERSION ioctl before being trusted.
    """
    import winreg

    guidsuffix = VDD_ADAPTER_GUID  # already includes braces
    candidates: list[str] = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SYSTEM\CurrentControlSet\Control\DeviceClasses"
                            r"\{" + VDD_ADAPTER_GUID[1:-1] + "}") as key:
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(key, i)
                    i += 1
                except OSError:
                    break
                if sub.startswith("##?#") and sub.endswith(guidsuffix):
                    # ##?#ROOT#DISPLAY#0003#{guid} -> \\?\ROOT#DISPLAY#0003#{guid}
                    candidates.append("\\\\?\\" + sub[4:])
    except OSError:
        pass
    if not candidates:
        for n in range(10):
            candidates.append("\\\\?\\ROOT#DISPLAY#%04d%s" % (n, guidsuffix))
    return [p for p in candidates if _probe_vdd_path(p)]


def _enum_device_interface_path() -> str:
    """Enumerate the VDD adapter device interface (SetupDi, read-only).

    Returns the device path, or "" when no interface is present (driver
    missing / service not running / wrong driver version). When the
    SetupDi detail query is broken (ERROR_NO_ASSOCIATED_SERVICE after a
    driver reinstall), rebuild the path from the DeviceClasses registry
    entries and verify it against the driver.
    """
    hdev = setupapi.SetupDiGetClassDevsA(
        ctypes.byref(_ADAPTER_GUID), None, None,
        DIGCF_PRESENT | DIGCF_DEVICEINTERFACE)
    if not hdev or hdev == ctypes.c_void_p(-1).value:
        return ""
    try:
        iface = SP_DEVICE_INTERFACE_DATA()
        iface.cbSize = ctypes.sizeof(iface)
        if not setupapi.SetupDiEnumDeviceInterfaces(
                hdev, None, ctypes.byref(_ADAPTER_GUID), 0,
                ctypes.byref(iface)):
            return ""
        # first call to get required size
        req = ctypes.c_uint32(0)
        setupapi.SetupDiGetDeviceInterfaceDetailA(
            hdev, ctypes.byref(iface), None, 0, ctypes.byref(req), None)
        # layout: DWORD cbSize (4) + WCHAR DevicePath[]; req includes cbSize
        buf = ctypes.create_string_buffer(req.value + 16)
        (ctypes.c_uint32 * 1).from_buffer(buf, 0).value = 4
        pathp = (ctypes.c_wchar * (req.value // 2)).from_buffer(buf, 4)
        if setupapi.SetupDiGetDeviceInterfaceDetailA(
                hdev, ctypes.byref(iface), buf, req.value,
                ctypes.byref(req), None):
            return pathp.value
        # broken registration (1784): fall through to reconstruction
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(hdev)
    for path in _reconstruct_vdd_paths():
        log.info("VDD device interface reconstructed: %s", path)
        return path
    return ""


class VDD:
    """Driver wrapper: open handle, IOCTL, keep-alive, status health."""

    def __init__(self) -> None:
        self._handle: ctypes.c_void_p | None = None
        self._added: list[int] = []      # driver indices currently added
        self._lock = threading.Lock()

    # ---- handle management ------------------------------------------------
    def open(self) -> bool:
        """Discover the adapter device path and open it (async-capable)."""
        with self._lock:
            if self._handle not in (None, 0):
                return True
            path = self._find_device_path()
            if not path:
                log.error("Parsec VDD device interface not found "
                          "(driver installed?)")
                return False
            h = kernel32.CreateFileA(
                path.encode(), GENERIC_READ | GENERIC_WRITE,
                FILE_SHARE_READ | FILE_SHARE_WRITE, None, OPEN_EXISTING,
                FILE_ATTRIBUTE_NORMAL | FILE_FLAG_NO_BUFFERING
                | FILE_FLAG_OVERLAPPED | FILE_FLAG_WRITE_THROUGH, None)
            if not h or h in (0, -1) or h == ctypes.c_void_p(-1).value:
                log.error("CreateFile failed for %s", path)
                return False
            self._handle = h
            log.info("VDD handle open: %s", path)
            return True

    def close(self) -> None:
        """Close the driver handle — refused while any display we added is live.

        The driver unplugs displays when its last handle closes (VDD header:
        'displays are detached when the last handle to the adapter closes').
        A transient probe (open + VERSION + close) between two sessions must
        not unplug displays other sessions added: ParsecVDisplay's multi-
        process tests share one adapter handle for exactly this reason.
        """
        with self._lock:
            if self._added:
                return
            if self._handle not in (None, 0):
                kernel32.CloseHandle(self._handle)
                self._handle = None

    def _find_device_path(self) -> str:
        return _enum_device_interface_path()

    def _probe_version(self) -> str:
        """Open + VERSION ioctl + close (transient, read-only)."""
        if not self.open():
            return ""
        try:
            return self.version()
        finally:
            self.close()

    @property
    def handle(self) -> int:
        if self._handle in (None, 0):
            raise RuntimeError("VDD handle is closed; call open() first")
        return self._handle

    # ---- IOCTL core -------------------------------------------------------
    def _ioctl(self, code: int, payload: bytes | None = None,
               timeout_ms: int = 1000) -> int:
        """DeviceIoControl on overlapped I/O; returns -1 on failure.

        Ensures the handle is open first: callers like is_reachable()
        probe (open+version+close) and leave the singleton closed, so a
        later write op must re-open instead of raising
        "VDD handle is closed".
        """
        if not self.open():
            return -1
        inbuf = ctypes.create_string_buffer(32)
        if payload:
            inbuf[:len(payload)] = payload[:32]
        out = ctypes.c_uint32(0)
        ov = OVERLAPPED()
        ov.hEvent = kernel32.CreateEventA(None, True, False, None)
        if not ov.hEvent:
            return -1
        kernel32.DeviceIoControl(self.handle, code, inbuf, 32,
                                 ctypes.byref(out), 4, None, ctypes.byref(ov))
        n = ctypes.c_uint32(0)
        if not kernel32.GetOverlappedResultEx(self.handle, ctypes.byref(ov),
                                              ctypes.byref(n), timeout_ms, False):
            kernel32.CancelIoEx(self.handle, ctypes.byref(ov))
            kernel32.GetOverlappedResult(self.handle, ctypes.byref(ov),
                                         ctypes.byref(n), True)
            kernel32.CloseHandle(ov.hEvent)
            return -1
        kernel32.CloseHandle(ov.hEvent)
        return out.value

    # ---- public API (parsec-vdd.h parity) ---------------------------------
    def version(self) -> str:
        """Driver version as 'major.minor'; '' if unreachable."""
        v = self._ioctl(VDD_IOCTL_VERSION, timeout_ms=1000)
        if v == 0xFFFFFFFF:
            return ""
        return f"{(v >> 16) & 0xFFFF}.{v & 0xFFFF}"

    def add_display(self) -> int:
        """Add a virtual display on the next free slot. Returns index or -1.

        No mode argument: the display comes up on the driver's preset list
        (default 1920x1080@60); set its mode afterwards via device.py.
        """
        if not self._added:
            log.info("Adding virtual display (driver index TBD)...")
        idx = self._ioctl(VDD_IOCTL_ADD, timeout_ms=5000)
        if idx == 0xFFFFFFFF or idx is None:
            log.error("VDD_IOCTL_ADD failed")
            return -1
        self._added.append(idx)
        self._update()  # ping immediately (header: every op is followed by Update)
        log.info("Virtual display added at driver index %d", idx)
        return idx

    def remove_display(self, index: int) -> bool:
        """Remove by driver index. Returns False on failure.

        Payload per core/parsec-vdd.h (reference implementation):
        16-bit BIG-ENDIAN index at input offset 0 —
        "UINT16 indexData = ((index & 0xFF) << 8) | ((index >> 8) & 0xFF)"
        then VddUpdate. A 32-bit LE index at offset 1 only worked for
        index 0 (both byte orders encode 0 identically).
        """
        buf = ctypes.create_string_buffer(32)
        struct.pack_into(">H", buf, 0, index)
        ok = self._ioctl(VDD_IOCTL_REMOVE, buf, timeout_ms=1000) != 0xFFFFFFFF
        if ok and index in self._added:
            self._added.remove(index)
        if ok:
            self._update()
        return ok

    def remove_all(self) -> list[bool]:
        """Remove attached VDD displays found in ONE pass (see notes).

        Not just what this session added: enumerate attached VDD
        monitors (GDI two-level query + SetupDi tree — ParsecVDisplay's
        Display.GetAllDisplays) and remove each by its UID-derived
        driver index. A monitor still attached after a crashed session
        has no entry in this process's bookkeeping; only system
        enumeration finds it (CDS_RESET detaching fails on some
        machines - ParsecVDisplay proves the ioctl route works).

        Order note: ParsecVDisplay removes in reverse index order
        (Windows 10 Connectivity quirk). We enumerate per round inside
        force_remove_all, so order within a round does not matter -
        re-enumeration is the guarantee, not ordering."""
        try:
            from . import device
            indices = sorted({device.parse_vdd_monitor_uid(dev)
                              for dev in device.list_vdd_monitors()})
        except Exception:  # noqa: BLE001
            log.exception("enumerating attached VDD monitors failed")
            indices = sorted(self._added)
        log.info("removing VDD driver indices %s", indices)
        results = []
        for index in indices:
            if index < 0:
                continue
            results.append(self.remove_display(index))
            time.sleep(0.25)
        return results

    def keep_alive(self) -> bool:
        """Ping the driver; must be called every <=100 ms, else everything
        unplugs after ~1 s. False = driver gone."""
        return self._ioctl(VDD_IOCTL_UPDATE) != 0xFFFFFFFF

    def _update(self) -> bool:
        return self.keep_alive()

    def list_added(self) -> list[int]:
        return list(self._added)

    # ---- health -----------------------------------------------------------
    def status(self) -> int:
        """DeviceStatus enum value (0 = OK). Requires SetupDi + CfgMgr32."""
        hdev = setupapi.SetupDiGetClassDevsA(
            ctypes.byref(_CLASS_GUID), None, None, DIGCF_PRESENT)
        if not hdev or hdev == ctypes.c_void_p(-1).value:
            return DEVICE_INACCESSIBLE
        dev = SP_DEVINFO_DATA()
        dev.cbSize = ctypes.sizeof(dev)
        try:
            i = 0
            while setupapi.SetupDiEnumDeviceInfo(hdev, i, ctypes.byref(dev)):
                # hardware id property
                size = ctypes.c_uint32(0)
                setupapi.SetupDiGetDeviceRegistryPropertyA(
                    hdev, ctypes.byref(dev), SPDRP_HARDWAREID, None, None, 0,
                    ctypes.byref(size))
                if size.value == 0:
                    i += 1
                    continue
                buf = ctypes.create_string_buffer(size.value)
                ptype = ctypes.c_uint32(0)
                if setupapi.SetupDiGetDeviceRegistryPropertyA(
                        hdev, ctypes.byref(dev), SPDRP_HARDWAREID,
                        ctypes.byref(ptype), buf, size.value,
                        ctypes.byref(size)):
                    raw = buf.raw.split(b"\x00")[0].decode(errors="replace")
                    if raw == VDD_HARDWARE_ID:
                        flags = ctypes.c_uint32(0)
                        problem = ctypes.c_uint32(0)
                        ret = cfgmgr32.CM_Get_DevNode_Status(
                            ctypes.byref(flags), ctypes.byref(problem),
                            dev.DevInst, 0)
                        if ret != 0:
                            return DEVICE_UNKNOWN
                        flags = int(flags.value)
                        if flags & 0x00000200:  # DN_HAS_PROBLEM
                            return DEVICE_UNKNOWN_PROBLEM
                        if flags & 0x00000002:  # DN_DRIVER_LOADED
                            if flags & 0x00000008:  # DN_STARTED
                                return DEVICE_OK
                            return DEVICE_UNKNOWN
                        return DEVICE_UNKNOWN
                i += 1
        finally:
            setupapi.SetupDiDestroyDeviceInfoList(hdev)
        return DEVICE_NOT_INSTALLED


# module-level convenience instance (one driver per process)
_driver = VDD()


# ---- module API (used by cli.py / install.py) ------------------------------
def is_installed() -> bool | None:
    """True/False if the driver node exists; None if status could not be read."""
    st = _driver.status()
    return st not in (DEVICE_INACCESSIBLE,) and st < DEVICE_NOT_INSTALLED


def is_reachable() -> bool:
    """Open handle and query version; closes it again (transient check)."""
    if not _driver.open():
        return False
    try:
        return _driver.version() != ""
    finally:
        _driver.close()


def diagnose() -> dict:
    """Read-only VDD health snapshot for failure messages and UI cards.

    Checks (NO writes anywhere; registry is only read via list_presets):
      1. driver node present (SetupDi/CfgMgr32 status),
      2. adapter device interface ({00b41627-...} GUID) enumerable,
      3. driver version via the VERSION ioctl (transient handle),
      4. registry presets readable.

    Returns {'installed', 'status', 'status_name', 'device_interface',
             'interface_path', 'version', 'presets', 'recommendations'}
    with Chinese recommendation strings.
    """
    st = _driver.status()
    installed = st not in (DEVICE_INACCESSIBLE,) and st < DEVICE_NOT_INSTALLED
    path = _enum_device_interface_path()
    version = ""
    try:
        version = _driver._probe_version()
    except Exception:
        version = ""
    presets: list = []
    try:
        from . import mode  # local import: circular-free, read-only usage
        presets = mode.list_presets()
    except Exception:
        presets = []  # diagnostics must never raise

    recs: list[str] = []
    if not installed:
        recs.append("驱动节点不存在：请先安装 Parsec VDD 驱动"
                    "（连接页“驱动”卡片，或 python -m virtual_display install）")
        if st == DEVICE_NOT_INSTALLED:
            recs.append("设备管理器里没有 Root\\Parsec\\VDA：驱动包可能已被"
                        "卸载或安装失败")
    elif not path:
        recs.append("驱动已装但设备接口枚举为空（SetupDi 找不到 "
                    f"{VDD_ADAPTER_GUID}），可能原因：")
        recs.append("- preset 未注册成功：注册表 SOFTWARE\\Parsec\\vdd 为空"
                    "（写入 preset 需要管理员权限，驱动读不到自定义模式）")
        recs.append("- 权限不足：请以管理员身份运行 PC 程序后重试")
        recs.append("- 驱动版本不匹配：该版本驱动不注册此设备接口 GUID，"
                    "建议升级/重装最新版 parsec-vdd")
        recs.append("- 驱动服务未启动或需要重启：请重启系统后再试")
    elif not version:
        recs.append("驱动接口可枚举但打开句柄/版本查询失败：驱动服务可能"
                    "未启动（设备管理器检查 Root\\Parsec\\VDA 状态，"
                    "必要时重启）")
    if presets == [] and installed:
        recs.append("注册表 preset 读取为空：仅使用驱动内置模式时属正常；"
                    "若需要自定义分辨率，需管理员权限写入 preset")
    if not recs:
        recs.append("一切正常：驱动节点、设备接口与版本均可访问")

    return {
        "installed": installed,
        "status": st,
        "status_name": _STATUS_NAMES.get(st, str(st)),
        "device_interface": bool(path),
        "interface_path": path,
        "version": version,
        "presets": presets,
        "recommendations": recs,
    }


def add_display() -> int:
    """Add a display (mode must exist in the driver preset list)."""
    return _driver.add_display()


def remove_display(index: int) -> bool:
    return _driver.remove_display(index)


def force_remove_all() -> int:
    r"""Close every virtual display: driver-side, then OS-level.

    THE PITFALLS (learned the hard way — keep this list current):

    1. Adapter-level EnumDisplayDevices cannot see monitor-level
       DeviceIDs. A VDD monitor is only found at the SECOND level:
       EnumDisplayDevicesW(dev, 0, ..., EDD_GET_DEVICE_INTERFACE_NAME)
       returns \\?\DISPLAY#PSCCDD0#...&UID257#{...}.
    2. The ioctl remove index is derived from that UID, not from the
       display name: index = UID - 0x100 (UID257 -> 1). Display names
       like \\.\DISPLAY41 are meaningless to the driver.
    3. A single removal pass NEVER cleans leftovers. Two independent
       reasons:
       a. The OS renumbers display names when a monitor disappears
          (\\.\DISPLAY44 -> \\.\DISPLAY42, ...). An enumeration taken
          before the removals points at monitors that no longer exist,
          and the "left" monitors move into names already processed.
       b. IOCTL_REMOVE can return -1 (failure) while the removal
          actually lands, and can report success while the monitor
          stays. Its return value is not trustworthy; only
          re-enumeration tells the truth.
       => enumerate, remove, re-enumerate, repeat until nothing
       attached. That loop is the guarantee; ordering inside a round
       is irrelevant (ParsecVDisplay's reverse order fixes a Windows
       10 Connectivity quirk we do not have because of the loop).
    4. CDS_RESET (ChangeDisplaySettingsEx) detaching fails on some
       machines (-1 DISP_CHANGE_FAILED) for VDD monitors. The ioctl
       route is the reliable one; CDS_RESET here is only a safety net.
    5. Closing the handle after removals lets the driver's own
       keep-alive watchdog unplug any straggler live slot within
       ~1 s — but it does NOT clean OS display config whose driver
       slot is already dead. Only the enumerated ioctl removal does.
    6. Orphan leftovers (from crashed sessions) are invisible to this
       process's own bookkeeping (self._added) — system enumeration
       is the only way to find them.

    ParsecVDisplay reference (app/Vdd/Core.cs, app/Display.cs):
    RemoveDisplay = IOCTL_REMOVE (index byte at buffer offset 1,
    32-byte buffer) followed IMMEDIATELY by an Update keep-alive;
    DisplayIndex = Address - 0x100 from the device instance id.

    Returns the number of displays detached at the OS level (usually
    0 - the ioctls did the real work)."""
    from . import device
    # Dynamic loop, not a fixed number of rounds: re-enumeration is the
    # guarantee (Windows renames displays while they disappear, and the
    # ioctl's return value cannot be trusted), so we keep going as long
    # as displays are still attached. Two safety bounds instead of a
    # magic round count: per-round settle time (wait for the OS to
    # renumber/settle after removals) and a total budget so a machine
    # that keeps re-attaching never hangs the caller forever.
    TOTAL_BUDGET_S = 20.0   # hard wall-clock budget for the whole sweep
    MAX_ROUNDS = 20         # re-attach storms must not loop without end
    ROUND_SETTLE_S = 2.5    # how long one round may take to settle
    driver_removed = 0
    deadline = time.monotonic() + TOTAL_BUDGET_S
    round_no = 0
    while time.monotonic() < deadline:
        round_no += 1
        try:
            indices = sorted({device.parse_vdd_monitor_uid(dev)
                              for dev in device.list_vdd_monitors()})
        except Exception:  # noqa: BLE001
            log.exception("enumerating attached VDD monitors failed")
            break  # cannot tell state; looping blind is worse than stopping
        if not indices:
            break
        log.info("VDD cleanup round %d/%d: removing driver indices %s",
                 round_no, MAX_ROUNDS, indices)
        for index in indices:
            if index < 0:
                continue
            try:
                if _driver.remove_display(index):
                    driver_removed += 1
            except Exception:  # noqa: BLE001
                log.exception("remove_display(%d) failed", index)
            time.sleep(0.25)
        # Wait until the OS settles: nothing attached anymore, or the
        # round's settle window is over (re-attach storms show up here).
        settled = False
        settle_end = time.monotonic() + ROUND_SETTLE_S
        while time.monotonic() < settle_end:
            try:
                if not device.attached_vdd_displays():
                    settled = True
                    break
            except Exception:  # noqa: BLE001
                log.exception("attached VDD check failed")
                settled = True  # cannot verify; do not loop forever
                break
            time.sleep(0.2)
        if settled:
            break
        if round_no >= MAX_ROUNDS:
            log.warning("VDD cleanup stopped after %d rounds: displays "
                        "keep re-enumerating", round_no)
            break
    # Handle loss: watchdog cleans stragglers within ~1 s.
    _driver.close()
    detached = device.detach_all_vdd()
    if detached:
        log.info("OS-level detach swept %d leftover display(s)", detached)
    return driver_removed + detached


def keep_alive() -> bool:
    return _driver.keep_alive()


def list_displays() -> list[int]:
    return _driver.list_added()


KEEPALIVE_INTERVAL = 100  # ms - driver unplugs everything after ~1s of silence