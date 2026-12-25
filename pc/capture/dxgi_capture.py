"""Screen capture of the whole virtual desktop (all monitors).

Primary path: windows-capture (DXGI Desktop Duplication) if installed.
Fallback: FFmpeg gdigrab (software, always available).

Emits raw BGRA numpy frames via on_frame(arr, w, h) callback.
"""
from __future__ import annotations

import ctypes
import logging
import threading

import numpy as np

from .cursor_composite import composite_cursor

log = logging.getLogger("screenconnect.capture")

user32 = ctypes.WinDLL("user32")

MARGIN = 2  # keep a 2px border so DWM borders are not clipped


class MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("rcMonitor", ctypes.c_long * 4),
        ("rcWork", ctypes.c_long * 4),
        ("dwFlags", ctypes.c_uint32),
        ("szDevice", ctypes.c_wchar * 32),
    ]


def _enum_monitors() -> list[dict]:
    """List monitors left-to-right: [{name, rect:(x,y,w,h)}], rect in virtual coords."""
    results: list[dict] = []

    MONITORENUMPROC = ctypes.WINFUNCTYPE(
        ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_long), ctypes.c_long)

    def _cb(hmonitor, hdc, lprect, data):
        info = MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(info)
        if user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
            rc = info.rcMonitor  # c_long * 4: left, top, right, bottom
            results.append({
                "name": info.szDevice,
                "rect": (rc[0], rc[1], rc[2] - rc[0], rc[3] - rc[1]),
            })
        return True

    user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(_cb), 0)
    results.sort(key=lambda m: (m["rect"][1], m["rect"][0]))
    return results


enum_monitors = _enum_monitors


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


class DesktopGrabber(threading.Thread):
    def __init__(self, on_frame, target_fps: int = 60, scale: float = 1.0,
                 monitor: int = -1) -> None:
        """monitor: -1 = whole virtual desktop, >=0 = index into
        enumerate_monitors() (left-most first)."""
        super().__init__(daemon=True, name="desktop-grabber")
        self._on_frame = on_frame
        self._fps = target_fps
        self._scale = max(0.25, min(1.0, scale))
        self._monitor = monitor
        self._stop_evt = threading.Event()
        self._cursor_warned = False
        self._crop_warned = False
        self.width = user32.GetSystemMetrics(78)   # SM_CXVIRTUALSCREEN
        self.height = user32.GetSystemMetrics(79)  # SM_CYVIRTUALSCREEN
        self._ox = 0
        self._oy = 0
        if monitor >= 0:
            rect = enum_monitors()[monitor]["rect"]
            self._ox, self._oy = rect[0], rect[1]
            self.width, self.height = rect[2], rect[3]

    def run(self) -> None:
        try:
            self._run_dxgi()
        except Exception as exc:
            log.warning("DXGI capture unavailable (%s); using gdigrab", exc)
            self._run_gdigrab()

    def stop(self) -> None:
        self._stop_evt.set()

    # ---- path 1: windows-capture (DXGI Desktop Duplication) -------------
    # windows_capture >= 2.0 exposes a pull-style DxgiDuplicationSession
    # (the old Capture/Frame callback API is gone).  We capture the whole
    # virtual desktop and crop to the requested monitor rect, so we are
    # immune to monitor-index ordering changes (SortMonitors, hotplug,
    # virtual-display creation order, ...).
    def _run_dxgi(self) -> None:
        from windows_capture import DxgiDuplicationSession

        session = DxgiDuplicationSession(None)  # whole virtual desktop
        ox, oy, w, h = self._ox, self._oy, self.width, self.height
        log.info("dxgi capture: virtual desktop session started")
        try:
            while not self._stop_evt.is_set():
                try:
                    frame = session.acquire_frame(16)
                except Exception as exc:
                    log.debug("dxgi acquire_frame error: %s", exc)
                    self._stop_evt.wait(0.05)
                    continue
                if frame is None:
                    self._stop_evt.wait(0.005)
                    continue
                try:
                    arr = np.asarray(frame.to_numpy())  # BGRA, full desktop
                    # The DDA frame covers the whole virtual desktop in
                    # PHYSICAL pixels while our crop rect comes from
                    # EnumDisplayMonitors. If the display is still
                    # applying its mode the two disagree: warn once
                    # (black extend traces back to this mismatch).
                    if ox or oy or arr.shape[1] != w or arr.shape[0] != h:
                        ch, cw = h, w
                        if arr.shape[0] >= ch and arr.shape[1] >= cw:
                            arr = arr[oy:oy + ch, ox:ox + cw]
                        else:
                            # source smaller than requested crop
                            if not self._crop_warned:
                                self._crop_warned = True
                                log.warning(
                                    "DDA frame %dx%d smaller than monitor "
                                    "crop %dx%d@(%d,%d) (mode still "
                                    "applying?); streaming mis-sized "
                                    "frames until it settles",
                                    arr.shape[1], arr.shape[0], cw, ch,
                                    ox, oy)
                            arr = arr[:ch, :cw]
                    if self._scale < 1.0:
                        import cv2
                        arr = cv2.resize(arr, None, fx=self._scale,
                                         fy=self._scale,
                                         interpolation=cv2.INTER_AREA)
                    self._on_frame(arr, arr.shape[1], arr.shape[0])
                except Exception as exc:
                    log.debug("dxgi frame error: %s", exc)
                finally:
                    del frame
        finally:
            try:
                session.stop()
            except Exception:
                pass

    # ---- path 2: GDI BitBlt (pure ctypes, no external binary) ----------------
    def _run_gdigrab(self) -> None:
        gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        SRCCOPY = 0x00CC0020
        w, h = self.width, self.height
        ox, oy = self._ox, self._oy
        hdc_screen = user32.GetDC(None)
        hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = w
        bmi.biHeight = -h  # top-down
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0
        bits = ctypes.c_void_p()
        hbm = gdi32.CreateDIBSection(hdc_mem, ctypes.byref(bmi), 0,
                                     ctypes.byref(bits), None, 0)
        gdi32.SelectObject(hdc_mem, hbm)
        step = max(1, round(1.0 / max(0.25, self._scale)))
        try:
            while not self._stop_evt.is_set():
                gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc_screen, ox, oy, SRCCOPY)
                raw = ctypes.string_at(bits, w * h * 4)
                arr = np.frombuffer(raw, dtype=np.uint8).reshape(h, w, 4)
                # GDI BitBlt never contains the hardware cursor: draw it.
                # Never let a cursor-draw failure kill the frame loop -
                # that used to leave extend mode black forever.
                try:
                    composite_cursor(arr, ox, oy)
                except Exception as exc:
                    if not self._cursor_warned:
                        self._cursor_warned = True
                        log.warning("cursor composite failed (%s); "
                                    "frames continue without cursor", exc)
                if step > 1:
                    arr = arr[::step, ::step]
                self._on_frame(arr, arr.shape[1], arr.shape[0])
                self._stop_evt.wait(1.0 / max(1, self._fps))
        finally:
            gdi32.DeleteObject(hbm)
            gdi32.DeleteDC(hdc_mem)
            user32.ReleaseDC(None, hdc_screen)