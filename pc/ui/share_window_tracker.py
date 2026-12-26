"""Share Mode Floating Window Tracker & Streamer.

Monitors all visible top-level Windows windows overlapping the Parsec VDD
virtual screen. When a Windows app is dragged onto (or straddles the border of)
the virtual screen:
  1. Computes ONLY the clipped intersection rectangle lying inside the VDD.
  2. Captures that window via PrintWindow(PW_RENDERFULLCONTENT) (with GDI VDD
     fallback) and crops strictly to the protruding portion.
  3. Sends normalized window geometry (`share_windows`) + binary JPEG frames
     (`MAGIC_WIN = 0x53535731`) to Android, where Android renders each window
     in its own native floating overlay (`TYPE_APPLICATION_OVERLAY`) at the
     exact matching position!
  4. Handles touch/click/drag events arriving from Android overlays and injects
     them directly into the target Windows app at the corresponding virtual
     desktop coordinates.
"""
from __future__ import annotations

import ctypes
import hashlib
import io
import logging
import struct
import threading
import time
from ctypes import wintypes

from PIL import Image

from input.injector import send_mouse_button, send_mouse_motion, send_mouse_wheel
from models import ShareWindowRect

log = logging.getLogger("screenconnect.share.windows")

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)

DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000
PW_RENDERFULLCONTENT = 0x00000002
SRCCOPY = 0x00CC0020
BI_RGB = 0
DIB_RGB_COLORS = 0

MAGIC_SHARE_WIN = 0x53535731  # "SSW1"
_WIN_HDR = struct.Struct("<IQII")  # magic(4), hwnd(8), z(4), payload_len(4) = 20 bytes

_IGNORED_CLASSES = frozenset({
    "Progman",
    "WorkerW",
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
    "Windows.UI.Core.CoreWindow",
    "NotifyIconOverflowWindow",
    "TaskListThumbnailWnd",
})


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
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


def _get_window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    rc = RECT()
    hr = dwmapi.DwmGetWindowAttribute(
        wintypes.HWND(hwnd),
        DWMWA_EXTENDED_FRAME_BOUNDS,
        ctypes.byref(rc),
        ctypes.sizeof(rc),
    )
    if hr != 0:
        if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rc)):
            return None
    w = rc.right - rc.left
    h = rc.bottom - rc.top
    if w <= 8 or h <= 8:
        return None
    return (rc.left, rc.top, rc.right, rc.bottom)


def _is_cloaked(hwnd: int) -> bool:
    cloaked = ctypes.c_int(0)
    hr = dwmapi.DwmGetWindowAttribute(
        wintypes.HWND(hwnd),
        DWMWA_CLOAKED,
        ctypes.byref(cloaked),
        ctypes.sizeof(cloaked),
    )
    return hr == 0 and cloaked.value != 0


def _window_text(hwnd: int) -> str:
    n = user32.GetWindowTextLengthW(wintypes.HWND(hwnd))
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(wintypes.HWND(hwnd), buf, n + 1)
    return buf.value


def _class_name(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(128)
    user32.GetClassNameW(wintypes.HWND(hwnd), buf, 128)
    return buf.value


def enumerate_vdd_windows(
    vdd_rect: tuple[int, int, int, int],
    exclude_pid: int = 0,
) -> list[ShareWindowRect]:
    """Return all visible top-level windows intersecting `vdd_rect=(vx,vy,vw,vh)`,
    ordered bottom-to-top (z_order=0 is bottom, higher z_order is on top)."""
    vx, vy, vw, vh = vdd_rect
    if vw <= 0 or vh <= 0:
        return []
    vx2, vy2 = vx + vw, vy + vh

    raw: list[ShareWindowRect] = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return True
        exstyle = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        # Skip tool windows and click-through layered overlays, NOT regular desktop windows
        if (exstyle & WS_EX_TOOLWINDOW) or (
            (exstyle & WS_EX_LAYERED) and (exstyle & WS_EX_TRANSPARENT)
        ):
            return True
        if _is_cloaked(hwnd):
            return True
        cls = _class_name(hwnd)
        if cls in _IGNORED_CLASSES:
            return True
        if exclude_pid:
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value == exclude_pid:
                return True
        rc = _get_window_rect(hwnd)
        if rc is None:
            return True
        x0, y0, x1, y1 = rc
        # Compute exact clipped intersection with VDD
        ix0 = max(x0, vx)
        iy0 = max(y0, vy)
        ix1 = min(x1, vx2)
        iy1 = min(y1, vy2)
        iw = ix1 - ix0
        ih = iy1 - iy0
        if iw < 16 or ih < 16:
            return True
        title = _window_text(hwnd)
        if not title:
            return True
        raw.append(
            ShareWindowRect(
                hwnd=int(hwnd),
                title=title[:64],
                nx=round((ix0 - vx) / vw, 4),
                ny=round((iy0 - vy) / vh, 4),
                nw=round(iw / vw, 4),
                nh=round(ih / vh, 4),
                px=ix0,
                py=iy0,
                pw=iw,
                ph=ih,
                win_x=x0,
                win_y=y0,
                win_w=x1 - x0,
                win_h=y1 - y0,
                z_order=0,
            )
        )
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    # EnumWindows yields top-most first; reverse so z_order=0 is bottommost
    raw.reverse()
    for z, win in enumerate(raw):
        win.z_order = z
    return raw


def capture_window_clip_jpeg(win: ShareWindowRect, quality: int = 75,
                             max_dim: int = 1280) -> bytes | None:
    """Capture ONLY the VDD-protruding slice of `win` as JPEG bytes."""
    w, h = win.win_w, win.win_h
    if w <= 0 or h <= 0 or win.pw <= 0 or win.ph <= 0:
        return None

    hdc_screen = user32.GetDC(None)
    hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
    bmi = BITMAPINFOHEADER()
    bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.biWidth = w
    bmi.biHeight = -h
    bmi.biPlanes = 1
    bmi.biBitCount = 32
    bmi.biCompression = BI_RGB
    bits = ctypes.c_void_p()
    hbm = gdi32.CreateDIBSection(
        hdc_mem, ctypes.byref(bmi), DIB_RGB_COLORS, ctypes.byref(bits), None, 0
    )
    if not hbm:
        gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(None, hdc_screen)
        return None

    old = gdi32.SelectObject(hdc_mem, hbm)
    try:
        ok = user32.PrintWindow(wintypes.HWND(win.hwnd), hdc_mem, PW_RENDERFULLCONTENT)
        if not ok:
            # Fallback: BitBlt directly from the virtual desktop clipped rect
            gdi32.BitBlt(
                hdc_mem,
                win.px - win.win_x,
                win.py - win.win_y,
                win.pw,
                win.ph,
                hdc_screen,
                win.px,
                win.py,
                SRCCOPY,
            )
        raw = ctypes.string_at(bits, w * h * 4)
        img = Image.frombuffer("RGBA", (w, h), raw, "raw", "BGRA", 0, 1)
        crop_x = max(0, win.px - win.win_x)
        crop_y = max(0, win.py - win.win_y)
        crop_x2 = min(w, crop_x + win.pw)
        crop_y2 = min(h, crop_y + win.ph)
        if crop_x2 <= crop_x or crop_y2 <= crop_y:
            return None
        cropped = img.crop((crop_x, crop_y, crop_x2, crop_y2)).convert("RGB")
        if max(cropped.width, cropped.height) > max_dim:
            cropped.thumbnail((max_dim, max_dim), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        cropped.save(buf, format="JPEG", quality=quality, optimize=False)
        return buf.getvalue()
    except Exception as exc:
        log.debug("capture_window_clip_jpeg(%s) failed: %s", win.title, exc)
        return None
    finally:
        gdi32.SelectObject(hdc_mem, old)
        gdi32.DeleteObject(hbm)
        gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(None, hdc_screen)


class ShareWindowTracker:
    """Background worker streaming VDD-overlapping PC windows to Android overlays."""

    def __init__(self, host, fps: int = 24, quality: int = 75) -> None:
        self._host = host
        self._fps = max(5, min(60, fps))
        self._quality = max(35, min(95, quality))
        self._lock = threading.Lock()
        self._vdd_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._windows_by_id: dict[int, ShareWindowRect] = {}
        self._last_layout_sig: str = ""
        self._last_frame_hash: dict[int, str] = {}
        self._own_pid = ctypes.windll.kernel32.GetCurrentProcessId()

    def start(self, vdd_rect: tuple[int, int, int, int]) -> None:
        self.update_vdd_rect(vdd_rect)
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._last_layout_sig = ""
        self._last_frame_hash.clear()
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="share-window-tracker"
        )
        self._thread.start()
        log.info("ShareWindowTracker started for VDD rect %s", vdd_rect)

    def update_vdd_rect(self, vdd_rect: tuple[int, int, int, int]) -> None:
        with self._lock:
            self._vdd_rect = vdd_rect
            self._last_layout_sig = ""  # force layout refresh on rotation/resize
            self._last_frame_hash.clear()

    def force_refresh(self) -> None:
        """Re-send current floating window list and frames (e.g. right after Android enters share mode)."""
        with self._lock:
            self._last_layout_sig = ""
            self._last_frame_hash.clear()

    def stop(self) -> None:
        self._stop.set()
        t, self._thread = self._thread, None
        if t is not None:
            t.join(timeout=1.5)
        with self._lock:
            self._windows_by_id.clear()
            self._last_frame_hash.clear()
        # Tell Android to dismiss all floating PC window overlays
        self._host.send_json({"t": "share_windows", "windows": []})

    def handle_android_input(self, data: dict) -> None:
        """Forward touch/click/drag/scroll from an Android floating PC overlay back into Windows."""
        wid = int(data.get("id", 0))
        with self._lock:
            win = self._windows_by_id.get(wid)
        if win is None:
            return
        nx = float(data.get("x", 0.5))
        ny = float(data.get("y", 0.5))
        px = win.px + nx * win.pw
        py = win.py + ny * win.ph
        etype = data.get("type", "")
        btn = int(data.get("button", 1))
        if etype == "down":
            try:
                user32.SetForegroundWindow(wintypes.HWND(win.hwnd))
            except Exception:
                pass
            send_mouse_button(px, py, btn, True)
        elif etype == "move":
            send_mouse_motion(px, py)
        elif etype == "up":
            send_mouse_button(px, py, btn, False)
        elif etype == "wheel":
            send_mouse_wheel(int(data.get("dy", 0)))

    def _run(self) -> None:
        interval = 1.0 / self._fps
        while not self._stop.wait(interval):
            with self._lock:
                rect = self._vdd_rect
            if rect[2] <= 0 or rect[3] <= 0:
                continue

            wins = enumerate_vdd_windows(rect, exclude_pid=self._own_pid)
            with self._lock:
                self._windows_by_id = {w.hwnd: w for w in wins}

            payload = [
                {
                    "id": w.hwnd,
                    "title": w.title,
                    "x": w.nx,
                    "y": w.ny,
                    "w": w.nw,
                    "h": w.nh,
                    "z": w.z_order,
                }
                for w in wins
            ]
            sig = repr(payload)
            if sig != self._last_layout_sig:
                prev_empty = not self._last_layout_sig or self._last_layout_sig == "[]"
                self._last_layout_sig = sig
                if wins or not prev_empty:
                    log.info(
                        "share_windows updated (%d): %s (vdd=%s)",
                        len(wins),
                        [(w.title[:24], w.nx, w.ny, w.nw, w.nh) for w in wins[:4]],
                        rect,
                    )
                self._host.send_json({"t": "share_windows", "windows": payload})
                # Prune hashes of closed/departed windows
                live_ids = {w.hwnd for w in wins}
                for stale in [k for k in self._last_frame_hash if k not in live_ids]:
                    del self._last_frame_hash[stale]

            for w in wins:
                if self._stop.is_set():
                    break
                jpeg = capture_window_clip_jpeg(w, quality=self._quality)
                if not jpeg:
                    continue
                h = hashlib.md5(jpeg).hexdigest()
                if self._last_frame_hash.get(w.hwnd) == h:
                    continue
                self._last_frame_hash[w.hwnd] = h
                hdr = _WIN_HDR.pack(MAGIC_SHARE_WIN, w.hwnd & 0xFFFFFFFFFFFFFFFF, w.z_order, len(jpeg))
                self._host.send_video(hdr + jpeg)
