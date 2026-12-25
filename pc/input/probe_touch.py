"""Probe: find why InjectTouchInput fails with error 87 on this machine.

Touches are injected briefly at the center of the primary screen — a
few down+up pairs, harmless. Reports return value + GetLastError for
several TOUCH_INFO mask/field variants and a POINTER_PEN_INFO variant.
Run: python probe_touch.py
"""
import ctypes
import sys
from ctypes import (Structure, Union, c_void_p, c_long, c_ulong, byref,
                    sizeof, wintypes)

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
shcore = ctypes.WinDLL("shcore", use_last_error=True)


def set_dpi_aware():
    try:
        shcore.SetProcessDpiAwareness(2)  # PER_MONITOR_AWARE
    except Exception:
        user32.SetProcessDPIAware()


class POINT(Structure):
    _fields_ = [("x", c_long), ("y", c_long)]


class POINTER_INFO(Structure):
    _fields_ = [
        ("pointerType", wintypes.DWORD), ("pointerId", wintypes.UINT),
        ("frameId", wintypes.DWORD), ("pointerFlags", wintypes.DWORD),
        ("sourceDevice", c_void_p), ("hwndTarget", wintypes.HWND),
        ("ptPixelLocation", POINT), ("ptHimetricLocation", POINT),
        ("ptPixelLocationRaw", POINT), ("ptHimetricLocationRaw", POINT),
        ("dwTime", wintypes.DWORD), ("historyCount", wintypes.UINT),
        ("performanceCount", wintypes.UINT), ("ButtonChangeType", wintypes.DWORD),
        ("dwKeyMods", wintypes.DWORD), ("pRect", c_void_p),
    ]


class TOUCH_INFO(Structure):
    # EXACT layout from winuser.h (MS Learn, updated 2024):
    # POINTER_INFO, touchFlags, touchMask, rcContact, rcContactRaw,
    # orientation, pressure  -> sizeof == 144
    _fields_ = [
        ("pointerInfo", POINTER_INFO),
        ("touchFlags", wintypes.UINT),
        ("touchMask", wintypes.UINT),
        ("contactAreaLeft", wintypes.UINT),
        ("contactAreaTop", wintypes.UINT),
        ("contactAreaRight", wintypes.UINT),
        ("contactAreaBottom", wintypes.UINT),
        ("contactAreaRawLeft", wintypes.UINT),
        ("contactAreaRawTop", wintypes.UINT),
        ("contactAreaRawRight", wintypes.UINT),
        ("contactAreaRawBottom", wintypes.UINT),
        ("orientation", wintypes.UINT),
        ("pressure", wintypes.UINT),
    ]


class POINTER_PEN_INFO(Structure):
    _fields_ = [
        ("pointerInfo", POINTER_INFO),
        ("penFlags", wintypes.UINT),
        ("penStatus", wintypes.UINT),
        ("pressure", wintypes.UINT),
        ("rotation", wintypes.UINT),
        ("tiltX", wintypes.UINT),
        ("tiltY", wintypes.UINT),
    ]


PT_TOUCH, PT_PEN = 2, 3
TOUCH_MASK_CONTACTAREA = 0x4
TOUCH_MASK_ORIENTATION = 0x8
TOUCH_MASK_PRESSURE = 0x10
POINTER_FLAG_UPDATE = 0x1
POINTER_FLAG_DOWN = 0x2
POINTER_FLAG_UP = 0x4
POINTER_FLAG_INCONTACT = 0x10000
POINTER_FLAG_INRANGE = 0x20000
PEN_FLAG_PRESSURE = 0x1
PEN_STATUS_PRESSURE = 0x1

MAX_CONTACTS = 16


def make_touch(frame, pid, x, y, mask=0, area=None, orientation=0,
               pressure=0, flags=0x2 | 0x10000 | 0x20000):
    ti = TOUCH_INFO()
    ti.pointerInfo.pointerType = PT_TOUCH
    ti.pointerInfo.pointerId = pid
    ti.pointerInfo.frameId = frame
    ti.pointerInfo.historyCount = 1
    ti.pointerInfo.ptPixelLocation.x = x
    ti.pointerInfo.ptPixelLocation.y = y
    ti.pointerInfo.pointerFlags = flags
    ti.touchMask = mask
    if area:
        ti.contactAreaLeft, ti.contactAreaTop = area[0], area[1]
        ti.contactAreaRight, ti.contactAreaBottom = area[2], area[3]
    ti.orientation = orientation
    ti.pressure = pressure
    return ti


def make_pen(frame, pid, x, y, pressure=512):
    ppi = POINTER_PEN_INFO()
    ppi.pointerInfo.pointerType = PT_PEN
    ppi.pointerInfo.pointerId = pid
    ppi.pointerInfo.frameId = frame
    ppi.pointerInfo.historyCount = 1
    ppi.pointerInfo.ptPixelLocation.x = x
    ppi.pointerInfo.ptPixelLocation.y = y
    ppi.penFlags = PEN_FLAG_PRESSURE
    ppi.penStatus = PEN_STATUS_PRESSURE
    ppi.pressure = pressure
    return ppi


def try_inject(arr, count, label):
    kernel32.SetLastError(0)
    ok = user32.InjectTouchInput(count, byref(arr))
    err = ctypes.get_last_error()
    print(f"  {label:38s} -> {'OK' if ok else 'FAIL'}({count}) "
          f"GetLastError={err}")
    return ok


def main():
    set_dpi_aware()
    for mode in (0, 1, 2):
        kernel32.SetLastError(0)
        ok = user32.InitializeTouchInjection(16, mode)
        print(f"InitializeTouchInjection(16, mode={mode}) = "
              f"{'ok' if ok else 'FAIL err=' + str(ctypes.get_last_error())}")
        if not ok:
            continue
        a = make_touch(1, 1, 100, 100)
        kernel32.SetLastError(0)
        r = user32.InjectTouchInput(1, byref(a))
        e = ctypes.get_last_error()
        print(f"  mode={mode} bare touch DOWN -> "
              f"{'OK' if r else 'FAIL err=' + str(e)}")
        if r:
            up = make_touch(2, 1, 100, 100, flags=0x4)
            kernel32.SetLastError(0)
            r2 = user32.InjectTouchInput(1, byref(up))
            print(f"  mode={mode} UP -> {'OK' if r2 else 'FAIL err=' + str(ctypes.get_last_error())}")
    return 0

    # A: bare touch, no mask (the safest baseline)
    a = make_touch(1, 1, cx, cy)
    try_inject(a, 1, "A bare TOUCH_INFO (mask=0)")

    # B: pressure mask with a value
    b = make_touch(2, 2, cx, cy, mask=TOUCH_MASK_PRESSURE, pressure=512)
    try_inject(b, 1, "B +TOUCH_MASK_PRESSURE pressure=512")

    # C: contact area mask (left,top,right,bottom)
    c = make_touch(3, 3, cx, cy, mask=TOUCH_MASK_CONTACTAREA,
                   area=(cx - 16, cy - 16, cx + 16, cy + 16))
    try_inject(c, 1, "C +TOUCH_MASK_CONTACTAREA 32x32")

    # D: pressure + contact area together
    d = make_touch(4, 4, cx, cy, mask=TOUCH_MASK_PRESSURE | TOUCH_MASK_CONTACTAREA,
                   area=(cx - 16, cy - 16, cx + 16, cy + 16), pressure=512)
    try_inject(d, 1, "D pressure+contactarea")

    # E: orientation mask (proves 87 is not about extra masks)
    e = make_touch(5, 5, cx, cy, mask=TOUCH_MASK_ORIENTATION, orientation=0)
    try_inject(e, 1, "E +TOUCH_MASK_ORIENTATION")

    # F: pen via TOUCH_INFO (pointerType=PT_PEN) + pressure mask
    f = TOUCH_INFO()
    f.pointerInfo.pointerType = 3  # PT_PEN
    f.pointerInfo.pointerId = 6
    f.pointerInfo.frameId = 6
    f.pointerInfo.historyCount = 1
    f.pointerInfo.ptPixelLocation.x = cx
    f.pointerInfo.ptPixelLocation.y = cy
    f.pointerInfo.pointerFlags = 0x2 | 0x10000 | 0x20000  # DOWN|INCONTACT|INRANGE
    f.touchMask = 0x4  # TOUCH_MASK_PRESSURE
    f.pressure = 512
    try_inject(f, 1, "F PT_PEN via TOUCH_INFO pressure=512")

    # H: real tap — DOWN then UP sequence (two injections, same pointerId)
    down = make_touch(9, 9, cx, cy)
    kernel32.SetLastError(0)
    ok1 = user32.InjectTouchInput(1, byref(down))
    e1 = ctypes.get_last_error()
    up = make_touch(10, 9, cx, cy, flags=0x4)  # UP
    kernel32.SetLastError(0)
    ok2 = user32.InjectTouchInput(1, byref(up))
    e2 = ctypes.get_last_error()
    print(f"  H tap  DOWN -> {'OK' if ok1 else 'FAIL'} err={e1} | "
          f"UP -> {'OK' if ok2 else 'FAIL'} err={e2}")

    # G: out-of-screen coordinate (control: this SHOULD fail with 87)
    g = make_touch(7, 7, vw * 2, vh * 2)
    try_inject(g, 1, "G coord outside virtual screen")
    return 0


if __name__ == "__main__":
    sys.exit(main())