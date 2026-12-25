r"""Display enumeration, placement and resolution via the Win32 display API.

Used to inspect the virtual desktop (including the newly created virtual
display) and to move / resize displays. Everything here is best-effort: a
failure is logged and the caller keeps whatever state it can read.

Notes
-----
- Display indices come from EnumDisplayDevices (\\.\DISPLAY1, ...).
- Position/resolution changes go through ChangeDisplaySettingsEx with a
  DEVMODE carrying dmPosition + dmPels* fields. VDD display identification
  needs a second per-device query (EnumDisplayDevicesW(device, 0, ...)
  with EDD_GET_DEVICE_INTERFACE_NAME) because adapter-level enumeration
  does not expose monitor-level DeviceIDs (MONITOR\PSCCDD0\...).
- A VDD monitor's driver index is derived from its UID in the device
  instance id: index = UID - 0x100 (UID257 -> 1), exactly like
  ParsecVDisplay's Display.DisplayIndex. This is what IOCTL_REMOVE
  needs, and it lets us unplug monitors the driver's own bookkeeping
  has forgotten (leftovers from crashed sessions).
- Topology APIs (SetDisplayConfig) are NOT used: they are rejected
  (0x57) on some Windows 11 24H2 machines.
"""

from __future__ import annotations

import ctypes
import logging
import time
from dataclasses import dataclass

log = logging.getLogger("screenconnect.virtual_display.device")

user32 = ctypes.WinDLL("user32", use_last_error=True)
cfgmgr32 = ctypes.WinDLL("cfgmgr32", use_last_error=True)
setupapi = ctypes.WinDLL("setupapi", use_last_error=True)

DIGCF_PRESENT = 0x00000002

ENUM_CURRENT_SETTINGS = -1
EDD_GET_DEVICE_INTERFACE_NAME = 0x00000001
CDS_UPDATEREGISTRY = 0x00000001
CDS_NORESET = 0x10000000
DM_POSITION = 0x00000020
DM_PELSWIDTH = 0x00080000
DM_PELSHEIGHT = 0x00100000
DM_DISPLAYFREQUENCY = 0x00400000
DM_DISPLAYORIENTATION = 0x00000080


class DISPLAY_DEVICEW(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("DeviceName", ctypes.c_wchar * 32),
        ("DeviceString", ctypes.c_wchar * 128),
        ("StateFlags", ctypes.c_uint32),
        ("DeviceID", ctypes.c_wchar * 128),
        ("DeviceKey", ctypes.c_wchar * 128),
    ]


class DEVMODEW(ctypes.Structure):
    _fields_ = [
        ("dmDeviceName", ctypes.c_wchar * 32),
        ("dmSpecVersion", ctypes.c_uint16),
        ("dmDriverVersion", ctypes.c_uint16),
        ("dmSize", ctypes.c_uint16),
        ("dmDriverExtra", ctypes.c_uint16),
        ("dmFields", ctypes.c_uint32),
        ("dmPosition", ctypes.c_long * 2),
        ("dmDisplayOrientation", ctypes.c_uint32),
        ("dmDisplayFixedOutput", ctypes.c_uint32),
        ("dmColor", ctypes.c_int16),
        ("dmDuplex", ctypes.c_int16),
        ("dmYResolution", ctypes.c_int16),
        ("dmTTOption", ctypes.c_int16),
        ("dmCollate", ctypes.c_int16),
        ("dmFormName", ctypes.c_wchar * 32),
        ("dmLogPixels", ctypes.c_uint16),
        ("dmBitsPerPel", ctypes.c_uint32),
        ("dmPelsWidth", ctypes.c_uint32),
        ("dmPelsHeight", ctypes.c_uint32),
        ("dmDisplayFlags", ctypes.c_uint32),
        ("dmDisplayFrequency", ctypes.c_uint32),
        ("dmICMMethod", ctypes.c_uint32),
        ("dmICMIntent", ctypes.c_uint32),
        ("dmMediaType", ctypes.c_uint32),
        ("dmDitherType", ctypes.c_uint32),
        ("dmReserved1", ctypes.c_uint32),
        ("dmReserved2", ctypes.c_uint32),
        ("dmPanningWidth", ctypes.c_uint32),
        ("dmPanningHeight", ctypes.c_uint32),
    ]


DISPLAY_DEVICE_ATTACHED = 0x00000002
DISPLAY_DEVICE_PRIMARY_DEVICE = 0x00000004
DISPLAY_DEVICE_ATTACHED_TO_DESKTOP = 0x00000001
DISPLAY_DEVICE_MIRRORING_DRIVER = 0x00000008


@dataclass
class DisplayInfo:
    index: int
    device: str          # \\.\DISPLAYn
    name: str            # DeviceString, e.g. "Parsec Virtual Display Adapter"
    device_id: str = ""  # e.g. MONITOR\PSCCDD0\... (identifies the VDD monitor)
    attached: bool = False
    primary: bool = False
    mirroring: bool = False
    x: int = 0
    y: int = 0
    width: int = 0
    height: int = 0
    hz: int = 0
    bits: int = 0
    orientation: int = 0


def _device_path(index: int) -> str:
    return f"\\\\.\\DISPLAY{index + 1}"


def list_displays() -> list[DisplayInfo]:
    """Enumerate all display devices with their current desktop mode."""
    devices: list[DISPLAY_DEVICEW] = []
    i = 0
    while True:
        dd = DISPLAY_DEVICEW()
        dd.cb = ctypes.sizeof(dd)
        if not user32.EnumDisplayDevicesW(None, i, ctypes.byref(dd), 0):
            break
        devices.append(dd)
        i += 1
        if i > 32:
            break

    result: list[DisplayInfo] = []
    for idx, dd in enumerate(devices):
        attached = bool(dd.StateFlags & DISPLAY_DEVICE_ATTACHED_TO_DESKTOP)
        # For each attached device, read its current mode.
        info = DisplayInfo(
            index=idx,
            device=dd.DeviceName,
            name=dd.DeviceString,
            device_id=dd.DeviceID,
            attached=attached,
            primary=bool(dd.StateFlags & DISPLAY_DEVICE_PRIMARY_DEVICE),
            mirroring=bool(dd.StateFlags & DISPLAY_DEVICE_MIRRORING_DRIVER),
        )
        if attached:
            dm = DEVMODEW()
            dm.dmSize = ctypes.sizeof(dm)
            if user32.EnumDisplaySettingsExW(
                    dd.DeviceName, ENUM_CURRENT_SETTINGS, ctypes.byref(dm), 0):
                info.x, info.y = dm.dmPosition[0], dm.dmPosition[1]
                info.width = dm.dmPelsWidth
                info.height = dm.dmPelsHeight
                info.hz = dm.dmDisplayFrequency
                info.bits = dm.dmBitsPerPel
                info.orientation = dm.dmDisplayOrientation
        result.append(info)
    result.sort(key=lambda d: (d.y, d.x))
    return result


def find_vdd_display() -> DisplayInfo | None:
    """Return the display whose device id carries the VDD monitor id
    ('PSCCDD0'), i.e. the virtual display just added via the IOCTL layer;
    None if it is not yet visible to the OS."""
    from . import vdd
    for d in list_displays():
        if vdd.VDD_DISPLAY_ID in d.device_id.upper():
            return d
    return None


def find_vdd_display_by_driver_index(
        driver_index: int,
) -> DisplayInfo | None:
    """The VDD-attached display whose driver index (from its monitor
    device id) matches. Used right after add_display() to locate the
    display we just created even when other VDD monitors are attached."""
    for d in attached_vdd_displays():
        if parse_vdd_monitor_uid(d.device_id) == driver_index:
            return d
    return None


def attached_vdd_displays() -> list[DisplayInfo]:
    """List VDD-attached display devices.

    Two-level lookup like ParsecVDisplay's Display.GetAllDisplays:
    adapter-level enumeration cannot see monitor-level DeviceIDs, so ask
    per device: EnumDisplayDevicesW(device, 0, ..., EDD_GET_DEVICE_INTERFACE_NAME)
    returns \\?\\DISPLAY#PSCCDD0#...&UID####{...} for a virtual display
    attached to it. Also catches leftover monitors whose driver-side slot
    was already unplugged (crash residue) as long as Windows still has
    them attached to the desktop."""
    from . import vdd
    out = []
    for d in list_displays():
        if not d.attached:
            continue  # phantom adapter: monitor interface survives the
                      # unplug but it is no longer on the desktop
        dd = DISPLAY_DEVICEW()
        dd.cb = ctypes.sizeof(dd)
        if user32.EnumDisplayDevicesW(d.device, 0, ctypes.byref(dd),
                                      EDD_GET_DEVICE_INTERFACE_NAME):
            if vdd.VDD_DISPLAY_ID in dd.DeviceID.upper():
                # keep the monitor-level interface path on the display
                # (DISPLAY#PSCCDD0#...&UID257#{...}): it carries the
                # UID needed to derive the IOCTL remove index
                d.device_id = dd.DeviceID
                out.append(d)
        else:
            log.debug("EnumDisplayDevices(%s) failed", d.device)
    return out


def parse_vdd_monitor_uid(device_id: str) -> int:
    """Driver index of a VDD monitor from its device id.

    ParsecVDisplay: DisplayIndex = Address - 0x100 where Address is the
    UID parsed out of the device interface path
    (\\?\\DISPLAY#PSCCDD0#...&UID257#{...} -> 257 -> index 1)."""
    uid = 0
    i = device_id.upper().find("UID")
    if i >= 0:
        j = i + 3
        while j < len(device_id) and device_id[j].isdigit():
            uid = uid * 10 + int(device_id[j])
            j += 1
    return uid - 0x100 if uid else -1


def list_vdd_monitors() -> list[str]:
    """Instance ids of every VDD monitor Windows can see, attached or not.

    GDI two-level query first; SetupDi tree scan as fallback
    (ParsecVDisplay's Display.GetAllDisplays): under RDP the session's
    EnumDisplayDevices is blind to the console session's VDD monitors,
    but the PnP device tree walk still finds them."""
    out = set()
    for d in attached_vdd_displays():
        out.add(_instance_id_from_path(d.device_id))
    out.update(_setupdi_vdd_monitors())
    return sorted(out)


def _instance_id_from_path(interface_path: str) -> str:
    """\\?\\DISPLAY#PSCCDD0#...&UID257#{...} -> DISPLAY\\PSCCDD0\\...&UID257
    (ParsecVDisplay's TryParseInstanceId)."""
    if not interface_path:
        return ""
    start = 4 if interface_path.startswith("\\\\?\\") else 0
    end = interface_path.find("#{", start)
    if end < 0:
        end = len(interface_path)
    return interface_path[start:end].replace("#", "\\").upper()


def _setupdi_vdd_monitors() -> list[str]:
    """Instance ids of PSCCDD0 monitors via the PnP device tree.

    SetupDiGetClassDevsA(monitor class, DIGCF_PRESENT) + CM_Get_Device_IDA
    — the RDP-blind GDI enumeration's fallback from ParsecVDisplay's
    Display.GetAllDisplays. Also sees monitors whose GDI entry vanished
    but which are still wired into the tree."""
    from . import vdd
    out: list[str] = []
    guid = vdd._guid("{4d36e96e-e325-11ce-bfc1-08002be10318}")
    setupapi.SetupDiGetClassDevsA.restype = ctypes.c_void_p
    setupapi.SetupDiGetClassDevsA.argtypes = [
        ctypes.POINTER(vdd.GUID), ctypes.c_char_p, ctypes.c_void_p,
        ctypes.c_uint32]
    hdev = setupapi.SetupDiGetClassDevsA(ctypes.byref(guid), None, None,
                                         DIGCF_PRESENT)
    if not hdev or hdev == ctypes.c_void_p(-1).value:
        return out
    try:
        class SP_DEVINFO_DATA(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint32),
                        ("ClassGuid", vdd.GUID),
                        ("DevInst", ctypes.c_uint32),
                        ("Reserved", ctypes.c_void_p)]
        dev = SP_DEVINFO_DATA()
        dev.cbSize = ctypes.sizeof(dev)
        setupapi.SetupDiEnumDeviceInfo.restype = ctypes.c_int
        setupapi.SetupDiEnumDeviceInfo.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32,
            ctypes.POINTER(SP_DEVINFO_DATA)]
        setupapi.SetupDiDestroyDeviceInfoList.restype = ctypes.c_int
        setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
        cfgmgr32.CM_Get_Device_IDA.restype = ctypes.c_uint32
        cfgmgr32.CM_Get_Device_IDA.argtypes = [
            ctypes.c_uint32, ctypes.c_char_p, ctypes.c_int, ctypes.c_uint32]
        i = 0
        while setupapi.SetupDiEnumDeviceInfo(hdev, i, ctypes.byref(dev)):
            buf = ctypes.create_string_buffer(512)
            if cfgmgr32.CM_Get_Device_IDA(dev.DevInst, buf, len(buf), 0) \
                    == 0:
                inst = buf.value.decode(errors="replace")
                if vdd.VDD_DISPLAY_ID in inst.upper():
                    out.append(inst)
            i += 1
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(hdev)
    return out


def detach_all_vdd() -> int:
    """Detach every attached VDD virtual display from the desktop (best effort).

    Called on force-close / startup cleanup. The driver unplugs its own
    displays when the handle is lost, but the monitor can stay attached
    in the OS display config; a plain CDS reset per VDD display is the
    simple, driver-agnostic way to drop it. Topology APIs
    (SetDisplayConfig) are deliberately NOT used: they are rejected
    (0x57) on some Windows 11 24H2 machines regardless of flags."""
    count = 0
    CDS_RESET = 0x40000000
    for d in attached_vdd_displays():
        res = user32.ChangeDisplaySettingsExW(d.device, None, None,
                                              CDS_RESET, None)
        if res == 0:
            count += 1
            log.info("Detached leftover virtual display %s", d.device)
        else:
            log.warning("Could not detach leftover virtual display %s "
                        "(ChangeDisplaySettingsEx=%d)", d.device, res)
    return count


def supported_modes(device_name: str) -> list[tuple[int, int, int]]:
    """[(w, h, hz)] the display's driver supports (best effort)."""
    out = []
    dm = DEVMODEW()
    dm.dmSize = ctypes.sizeof(dm)
    i = 0
    while user32.EnumDisplaySettingsExW(device_name, i, ctypes.byref(dm), 0):
        out.append((dm.dmPelsWidth, dm.dmPelsHeight, dm.dmDisplayFrequency))
        i += 1
        if i > 256:
            break
    return out


def nearest_supported_mode(modes: list[tuple[int, int, int]],
                           width: int, height: int,
                           hz: int | None = None) -> tuple[int, int, int] | None:
    """Closest driver-supported mode for (width, height[, hz]).

    The VDD driver's mode list is fixed (2560x1600 is NOT in it on many
    builds), so an unsupported target must degrade to the nearest mode
    instead of failing. Preference order: exact resolution, then aspect
    ratio, then a mode at least as large as the target (the captured
    content must fit — downscaling to a smaller mode crops), then the
    closest refresh rate. None when the list is empty."""
    if not modes:
        return None

    def key(m):
        mw, mh, mhz = m
        exact = (mw, mh) == (width, height)
        aspect = abs(mw / mh - width / height) if mh else 0.0
        # a mode smaller than the target forces cropping: rank it last
        # within its aspect class
        deficit = max(0, width * height - mw * mh)
        return (0 if exact else 1, aspect, deficit,
                abs((mhz or 0) - (hz or 0)))

    return min(modes, key=key)


def set_mode(index: int, width: int, height: int, hz: int | None = None,
             x: int | None = None, y: int | None = None,
             orientation: int = 0,
             device_name: str | None = None) -> bool:
    """Move/resize display `index` (0-based). Returns True on DISP_CHANGE_SUCCESSFUL.

    Two-step internally: first the resolution/frequency alone, then the
    position. Setting position and resolution in ONE CDS call fails with
    -1 (DISP_CHANGE_FAILED) on this machine's VDD/leftover-display mixes;
    position-only changes are far more reliable.

    x/y are virtual-desktop coordinates. None keeps the current position.
    device_name (e.g. the real \\\\.\\DISPLAYn from EnumDisplayDevices) takes
    precedence over the index-derived path: the adapter index does not
    always match the OS device name (VDD shows up as an unexpected
    \\\\.\\DISPLAYn)."""
    dev = device_name or _device_path(index)
    dm = DEVMODEW()
    dm.dmSize = ctypes.sizeof(dm)
    # Right after attach EnumDisplaySettingsEx can transiently fail
    # ("Cannot read current mode"): the mode store for the new display
    # lags a moment behind the attach. Retry before declaring failure
    # (the reference implementation polls up to 20x100ms for this).
    for attempt in range(8):
        if user32.EnumDisplaySettingsExW(dev, ENUM_CURRENT_SETTINGS,
                                          ctypes.byref(dm), 0):
            break
        if attempt == 7:
            log.warning("Cannot read current mode of %s", dev)
            return False
        time.sleep(0.25)

    # step 1: resolution + frequency (position untouched).
    # dmFields must be RESET to 0 first: EnumDisplaySettingsEx returns a
    # fully-populated dmFields (position/bits/flags...), and OR-ing our
    # bits onto it re-commits a pile of stale fields — the reference
    # implementation (Display.cs) zeroes it and sets only the targets.
    dm.dmFields = 0
    dm.dmFields |= DM_PELSWIDTH | DM_PELSHEIGHT | DM_DISPLAYORIENTATION
    dm.dmPelsWidth = width
    dm.dmPelsHeight = height
    dm.dmDisplayOrientation = orientation
    if hz:
        dm.dmFields |= DM_DISPLAYFREQUENCY
        dm.dmDisplayFrequency = hz

    # Retry chain with DIFFERENT flags: CDS_UPDATEREGISTRY alone is known
    # to fail on freshly attached VDD displays; fall back to a pure live
    # apply, then to NORESET staging + one atomic commit.
    res = user32.ChangeDisplaySettingsExW(dev, ctypes.byref(dm), None,
                                          CDS_UPDATEREGISTRY, None)
    if res != 0:
        log.warning("ChangeDisplaySettingsEx(%s) CDS_UPDATEREGISTRY "
                    "res=%d (mode %dx%d@%sHz); retrying other flags",
                    dev, res, width, height, hz or "cur")
        res = user32.ChangeDisplaySettingsExW(dev, ctypes.byref(dm), None,
                                              0, None)
    if res != 0:
        log.warning("ChangeDisplaySettingsEx(%s) live apply res=%d; "
                    "trying NORESET staging", dev, res)
        user32.ChangeDisplaySettingsExW(dev, ctypes.byref(dm), None,
                                        CDS_UPDATEREGISTRY | CDS_NORESET,
                                        None)
        res = user32.ChangeDisplaySettingsExW(None, None, None, 0, None)
    if res != 0:
        log.error("ChangeDisplaySettingsEx(%s) failed: %d (mode %dx%d@%sHz); "
                  "supported: %s", dev, res, width, height, hz or "cur",
                  supported_modes(dev)[:8])
        return False
    log.info("Display %s mode -> %dx%d @%sHz", dev, width, height,
             hz or "cur")

    # A freshly attached display can report success while the mode store
    # lags: poll until the requested mode is really current before moving
    # on (a position call on a half-switched mode is where -1 comes from).
    deadline = time.monotonic() + 2.0
    landed = False
    while time.monotonic() < deadline:
        cur = DEVMODEW()
        cur.dmSize = ctypes.sizeof(cur)
        if user32.EnumDisplaySettingsExW(dev, ENUM_CURRENT_SETTINGS,
                                         ctypes.byref(cur), 0):
            if (cur.dmPelsWidth, cur.dmPelsHeight) == (width, height):
                landed = True
                break
        time.sleep(0.25)
    if not landed:
        log.warning("mode %dx%d on %s reported success but current mode "
                    "did not settle — position step may be unreliable",
                    width, height, dev)

    # step 2: position alone (reference impl keeps it in its own CDS
    # with dmFields = DM_POSITION only).
    if x is not None and y is not None:
        dm2 = DEVMODEW()
        dm2.dmSize = ctypes.sizeof(dm2)
        if user32.EnumDisplaySettingsExW(dev, ENUM_CURRENT_SETTINGS,
                                         ctypes.byref(dm2), 0):
            dm2.dmFields = DM_POSITION
            dm2.dmPosition[0] = x
            dm2.dmPosition[1] = y
            res2 = user32.ChangeDisplaySettingsExW(dev, ctypes.byref(dm2),
                                                   None,
                                                   CDS_UPDATEREGISTRY, None)
            if res2 != 0:
                log.warning("position change of %s to (%s,%s) failed: %d "
                            "(display may sit at the driver default spot)",
                            dev, x, y, res2)
            else:
                log.info("Display %s position -> (%s,%s)", dev, x, y)
        else:
            log.warning("position change skipped: cannot re-read mode of %s",
                        dev)
    return True


def rotate_display(device_name: str, orientation: int,
                   x: int | None = None, y: int | None = None) -> bool:
    """Rotate an attached display IN-PLACE via ChangeDisplaySettingsExW.

    orientation: 0=DMDO_DEFAULT (0°), 1=DMDO_90 (90°),
                 2=DMDO_180 (180°), 3=DMDO_270 (270°).
    Windows requires swapping dmPelsWidth and dmPelsHeight whenever toggling
    between landscape (0/2) and portrait (1/3) orientations.
    """
    orientation = orientation % 4
    dm = DEVMODEW()
    dm.dmSize = ctypes.sizeof(dm)
    if not user32.EnumDisplaySettingsExW(device_name, ENUM_CURRENT_SETTINGS,
                                         ctypes.byref(dm), 0):
        log.warning("rotate_display: cannot read current mode of %s", device_name)
        return False

    cur_orient = dm.dmDisplayOrientation % 4
    cur_portrait = cur_orient in (1, 3)
    want_portrait = orientation in (1, 3)

    target_w = dm.dmPelsWidth
    target_h = dm.dmPelsHeight
    if cur_portrait != want_portrait:
        target_w, target_h = target_h, target_w

    dm.dmFields = DM_PELSWIDTH | DM_PELSHEIGHT | DM_DISPLAYORIENTATION
    dm.dmPelsWidth = target_w
    dm.dmPelsHeight = target_h
    dm.dmDisplayOrientation = orientation

    res = user32.ChangeDisplaySettingsExW(device_name, ctypes.byref(dm), None,
                                          CDS_UPDATEREGISTRY, None)
    if res != 0:
        res = user32.ChangeDisplaySettingsExW(device_name, ctypes.byref(dm), None,
                                              0, None)
    if res != 0:
        user32.ChangeDisplaySettingsExW(device_name, ctypes.byref(dm), None,
                                        CDS_UPDATEREGISTRY | CDS_NORESET, None)
        res = user32.ChangeDisplaySettingsExW(None, None, None, 0, None)

    if res != 0:
        log.error("rotate_display(%s -> orient=%d %dx%d) failed: %d",
                  device_name, orientation, target_w, target_h, res)
        return False

    log.info("Display %s rotated -> orient=%d (%dx%d)",
             device_name, orientation, target_w, target_h)

    # Re-anchor position beside primary monitor if requested
    if x is not None and y is not None:
        dm2 = DEVMODEW()
        dm2.dmSize = ctypes.sizeof(dm2)
        if user32.EnumDisplaySettingsExW(device_name, ENUM_CURRENT_SETTINGS,
                                         ctypes.byref(dm2), 0):
            dm2.dmFields = DM_POSITION
            dm2.dmPosition[0] = x
            dm2.dmPosition[1] = y
            user32.ChangeDisplaySettingsExW(device_name, ctypes.byref(dm2),
                                            None, CDS_UPDATEREGISTRY, None)
    return True