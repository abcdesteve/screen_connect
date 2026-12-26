"""Windows physical & virtual monitor enumeration helpers.

Provides `enum_monitors()` returning all active display rects in physical
virtual-desktop coordinates (assuming the process is Per-Monitor DPI aware).
"""
from __future__ import annotations

import ctypes
import logging

log = logging.getLogger("screenconnect.capture")

user32 = ctypes.WinDLL("user32")


class MONITORINFOEXW(ctypes.Structure):
    """Win32 MONITORINFOEXW structure for `GetMonitorInfoW`."""

    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("rcMonitor", ctypes.c_long * 4),
        ("rcWork", ctypes.c_long * 4),
        ("dwFlags", ctypes.c_uint32),
        ("szDevice", ctypes.c_wchar * 32),
    ]


def enum_monitors() -> list[dict]:
    """Enumerate all active Windows monitors sorted top-to-bottom, left-to-right.

    Returns a list of `{"name": str, "rect": (x, y, w, h)}` dicts in virtual
    desktop physical pixels. Never raises on Win32 enumeration failures.
    """
    results: list[dict] = []

    monitor_enum_proc = ctypes.WINFUNCTYPE(
        ctypes.c_bool,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_long),
        ctypes.c_long,
    )

    def _cb(hmonitor, _hdc, _lprect, _data):
        info = MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(info)
        if user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
            rc = info.rcMonitor  # left, top, right, bottom
            w = rc[2] - rc[0]
            h = rc[3] - rc[1]
            if w > 0 and h > 0:
                results.append({
                    "name": info.szDevice,
                    "rect": (rc[0], rc[1], w, h),
                })
        return True

    try:
        user32.EnumDisplayMonitors(None, None, monitor_enum_proc(_cb), 0)
    except Exception as exc:
        log.warning("EnumDisplayMonitors failed: %s", exc)
    results.sort(key=lambda m: (m["rect"][1], m["rect"][0]))
    return results
