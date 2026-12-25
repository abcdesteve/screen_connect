import ctypes
from ctypes import byref, sizeof, wintypes, c_long

u = ctypes.WinDLL("user32", use_last_error=True)

class RECT(ctypes.Structure):
    _fields_ = [("left", c_long), ("top", c_long),
                ("right", c_long), ("bottom", c_long)]

class MONITORINFOEX(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT),
                ("rcWork", RECT), ("dwFlags", wintypes.DWORD),
                ("szDevice", wintypes.WCHAR * 32)]

def cb(hm, hdc, lprc, data):
    mi = MONITORINFOEX()
    mi.cbSize = sizeof(mi)
    u.GetMonitorInfoW(hm, byref(mi))
    print("  {:22s} primary={} rect=({},{},{},{})".format(
        mi.szDevice, bool(mi.dwFlags & 1),
        mi.rcMonitor.left, mi.rcMonitor.top,
        mi.rcMonitor.right, mi.rcMonitor.bottom))
    return True

print("monitors:")
u.EnumDisplayMonitors(None, None,
                      ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR,
                                         wintypes.HDC,
                                         ctypes.POINTER(RECT), wintypes.LPARAM)(cb),
                      0)

h = u.MonitorFromPoint(wintypes.POINT(100, 100), 2)
mi = MONITORINFOEX()
mi.cbSize = sizeof(mi)
u.GetMonitorInfoW(h, byref(mi))
print("(100,100) is on:", mi.szDevice)