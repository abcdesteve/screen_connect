"""Composite the system mouse cursor onto a captured BGRA frame.

Needed on capture paths that do not contain the hardware cursor:
GDI BitBlt (the gdigrab fallback) never includes it.  DXGI Desktop
Duplication frames already carry the DWM-composed cursor, so the DXGI
path must NOT call this (it would draw a second cursor).

Implementation: GetCursorInfo -> GetIconInfo (hotspot) -> DrawIconEx
(DI_NORMAL) into a 32bpp memory-DC DIB -> GetDIBits -> alpha blend in
numpy.  The rasterized cursor is cached per cursor handle.
"""
from __future__ import annotations

import ctypes
import logging

import numpy as np

log = logging.getLogger("screenconnect.capture")

user32 = ctypes.WinDLL("user32")
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

CURSOR_SHOWING = 0x00000001
DI_NORMAL = 0x0003
DIB_RGB_COLORS = 0


class CURSORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("hCursor", ctypes.c_void_p),
        ("ptScreenCoords", ctypes.c_long * 2),
    ]


class ICONINFO(ctypes.Structure):
    _fields_ = [
        ("fIcon", ctypes.c_int32),
        ("xHotspot", ctypes.c_uint32),
        ("yHotspot", ctypes.c_uint32),
        ("hbmMask", ctypes.c_void_p),
        ("hbmColor", ctypes.c_void_p),
    ]


class BITMAP(ctypes.Structure):
    _fields_ = [
        ("bmType", ctypes.c_int32),
        ("bmWidth", ctypes.c_int32),
        ("bmHeight", ctypes.c_int32),
        ("bmWidthBytes", ctypes.c_int32),
        ("bmPlanes", ctypes.c_uint16),
        ("bmBitsPixel", ctypes.c_uint16),
        ("bmBits", ctypes.c_void_p),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.c_uint32),
        ("biWidth", ctypes.c_int32),
        ("biHeight", ctypes.c_int32),
        ("biPlanes", ctypes.c_uint16),
        ("biBitCount", ctypes.c_uint16),
        ("biCompression", ctypes.c_uint32),
        ("biSizeImage", ctypes.c_uint32),
        ("biXPelsPerMeter", ctypes.c_int32),
        ("biYPelsPerMeter", ctypes.c_int32),
        ("biClrUsed", ctypes.c_uint32),
        ("biClrImportant", ctypes.c_uint32),
    ]


_cache: dict[int, tuple[np.ndarray, int, int]] = {}


def _rasterize_cursor(hcursor) -> tuple[np.ndarray, int, int] | None:
    """Return (bgra (h,w,4) uint8, xhotspot, yhotspot) for hcursor."""
    try:
        ii = ICONINFO()
        if not user32.GetIconInfo(hcursor, ctypes.byref(ii)):
            return None
        w = h = 0
        if ii.hbmColor:
            bm = BITMAP()
            bm.bmType = 0
            if gdi32.GetObjectW(ii.hbmColor, ctypes.sizeof(bm),
                               ctypes.byref(bm)):
                w, h = bm.bmWidth, bm.bmHeight
        elif ii.hbmMask:
            bm = BITMAP()
            if gdi32.GetObjectW(ii.hbmMask, ctypes.sizeof(bm),
                               ctypes.byref(bm)):
                # monochrome cursor: mask is 2x the height
                w, h = bm.bmWidth, bm.bmHeight // 2
        if w <= 0 or h <= 0:
            if ii.hbmMask:
                gdi32.DeleteObject(ii.hbmMask)
            if ii.hbmColor:
                gdi32.DeleteObject(ii.hbmColor)
            return None
        # 32bpp top-down DIB, zeroed -> undrawn pixels stay transparent
        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(bmi)
        bmi.biWidth = w
        bmi.biHeight = -h
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0
        buf = (ctypes.c_ubyte * (w * h * 4))()
        bits = ctypes.cast(buf, ctypes.c_void_p)
        hdc_screen = user32.GetDC(None)
        hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
        hbm = gdi32.CreateDIBSection(hdc_mem, ctypes.byref(bmi), 0,
                                     ctypes.byref(bits), None, 0)
        if not hbm:
            gdi32.DeleteDC(hdc_mem)
            user32.ReleaseDC(None, hdc_screen)
            return None
        gdi32.SelectObject(hdc_mem, hbm)
        gdi32.DrawIconEx(hdc_mem, 0, 0, hcursor, w, h, 0, None,
                         DI_NORMAL)
        gdi32.GetDIBits(hdc_mem, hbm, 0, h, buf, ctypes.byref(bmi),
                        DIB_RGB_COLORS)
        cur = np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 4).copy()
        gdi32.DeleteObject(hbm)
        gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(None, hdc_screen)
        if ii.hbmMask:
            gdi32.DeleteObject(ii.hbmMask)
        if ii.hbmColor:
            gdi32.DeleteObject(ii.hbmColor)
        return cur, int(ii.xHotspot), int(ii.yHotspot)
    except Exception as exc:  # pragma: no cover - best effort only
        log.debug("cursor rasterize failed: %s", exc)
        return None


def composite_cursor(arr: np.ndarray, ox: int = 0, oy: int = 0) -> None:
    """Draw the visible system cursor into an in-place BGRA frame.

    arr: (h, w, 4) uint8 BGRA covering the virtual-desktop rect
    (ox, oy, w, h).  Call this at native resolution; if the caller
    subsamples/downscales the frame afterwards, the cursor scales with
    the rest of the image.
    """
    try:
        ci = CURSORINFO()
        ci.cbSize = ctypes.sizeof(CURSORINFO)
        if not user32.GetCursorInfo(ctypes.byref(ci)):
            return
        if not (ci.flags & CURSOR_SHOWING):
            return
        hcursor = ci.hCursor
        cached = _cache.get(hcursor) if hcursor else None
        if cached is None:
            cached = _rasterize_cursor(hcursor)
            if cached is None:
                return
            if hcursor is not None:
                _cache[hcursor] = cached
                if len(_cache) > 8:
                    _cache.pop(next(iter(_cache)))
        cur, xhot, yhot = cached
        px, py = ci.ptScreenCoords
        fx = int(px) - int(ox) - xhot
        fy = int(py) - int(oy) - yhot
        ch, cw = cur.shape[:2]
        x0 = max(0, fx)
        y0 = max(0, fy)
        x1 = min(arr.shape[1], fx + cw)
        y1 = min(arr.shape[0], fy + ch)
        if x0 >= x1 or y0 >= y1:
            return
        sub = cur[y0 - fy:y1 - fy, x0 - fx:x1 - fx]
        alpha = sub[..., 3:4].astype(np.float32) / 255.0
        roi = arr[y0:y1, x0:x1, :3].astype(np.float32)
        arr[y0:y1, x0:x1, :3] = (roi * (1.0 - alpha)
                                 + sub[..., :3] * alpha).astype(np.uint8)
    except Exception as exc:  # pragma: no cover - never break capture
        log.debug("cursor composite failed: %s", exc)