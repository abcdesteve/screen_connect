import ctypes
from ctypes import Structure, Union, c_void_p, c_long, byref, sizeof, wintypes

u = ctypes.WinDLL("user32", use_last_error=True)
k = ctypes.WinDLL("kernel32", use_last_error=True)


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


def test(label, tid=0, fid=0, flags=0x2 | 0x10000 | 0x20000):
    t = TOUCH_INFO()
    t.pointerInfo.pointerType = 2  # PT_TOUCH
    t.pointerInfo.pointerId = tid
    t.pointerInfo.frameId = fid
    t.pointerInfo.pointerFlags = flags
    t.pointerInfo.ptPixelLocation.x = 640
    t.pointerInfo.ptPixelLocation.y = 480
    k.SetLastError(0)
    r = u.InjectTouchInput(1, byref(t))
    e = ctypes.get_last_error()
    print(f"  {label:44s} -> {'OK' if r else 'FAIL err=' + str(e)}")
    return r


r = u.InitializeTouchInjection(10, 1)
print("InitializeTouchInjection(10, 1) =", r)
test("sample-faithful: tid=0 fid=0 flags=DOWN|INRANGE|INCONTACT")
test("tid=0 fid=0 flags=DOWN only")
test("tid=0 fid=1")
# PT_PEN faithful
t = TOUCH_INFO()
t.pointerInfo.pointerType = 3  # PT_PEN
t.pointerInfo.pointerId = 0
t.pointerInfo.frameId = 0
t.pointerInfo.pointerFlags = 0x2 | 0x10000 | 0x20000
t.pointerInfo.ptPixelLocation.x = 640
t.pointerInfo.ptPixelLocation.y = 480
t.touchMask = 0x4  # pressure
t.pressure = 512
k.SetLastError(0)
r = u.InjectTouchInput(1, byref(t))
print(f"  {'PT_PEN via TOUCH_INFO pressure=512':44s} -> "
      f"{'OK' if r else 'FAIL err=' + str(ctypes.get_last_error())}")