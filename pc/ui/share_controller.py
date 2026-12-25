"""Share-mode controller: the tablet screen IS a VDD virtual display.

A virtual display with the tablet's resolution is created beside the
primary monitor; the Android screen maps onto it 1:1 (same resolution, so
normalized 0..1 coordinates line up pixel for pixel).

Semantics:
  * the physical cursor entering the virtual display's rectangle binds
    focus to the tablet ({'t':'cross','to':'tablet'} -> tablet shows its
    overlay); leaving the rectangle releases focus ({'t':'cross','to':'pc'});
  * while inside, mouse/keyboard events are forwarded to the tablet as
    normalized virtual input (vmouse/vclick/vwheel/vkey); outside, the PC
    keeps the events and behaves normally;
  * clipboard changes sync both ways ({'t':'clipboard','text':...}).
"""
from __future__ import annotations

import ctypes
import logging
import threading

from virtual_display import VirtualDisplaySession

log = logging.getLogger("screenconnect.share")

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
_VDD_HZ = 60        # virtual display refresh for the share screen
_CLIP_POLL = 0.5    # s between clipboard sequence checks


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_int), ("y", ctypes.c_int)]


# ---- win32 clipboard prototypes (64-bit safe) -------------------------------
kernel32.GlobalAlloc.restype = ctypes.c_void_p
kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
kernel32.GlobalFree.restype = ctypes.c_void_p
kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
kernel32.GlobalSize.restype = ctypes.c_size_t
kernel32.GlobalSize.argtypes = [ctypes.c_void_p]
user32.GetClipboardSequenceNumber.restype = ctypes.c_uint
user32.OpenClipboard.restype = ctypes.c_bool
user32.OpenClipboard.argtypes = [ctypes.c_void_p]
user32.CloseClipboard.restype = ctypes.c_bool
user32.EmptyClipboard.restype = ctypes.c_bool
user32.SetClipboardData.restype = ctypes.c_void_p
user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
user32.GetClipboardData.restype = ctypes.c_void_p
user32.GetClipboardData.argtypes = [ctypes.c_uint]
user32.IsClipboardFormatAvailable.restype = ctypes.c_bool
user32.IsClipboardFormatAvailable.argtypes = [ctypes.c_uint]


def _write_clipboard(text: str) -> bool:
    try:
        import win32clipboard
        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardText(text,
                                            win32clipboard.CF_UNICODETEXT)
        finally:
            win32clipboard.CloseClipboard()
        return True
    except Exception:
        pass
    return _write_clipboard_ctypes(text)


def _write_clipboard_ctypes(text: str) -> bool:
    """ctypes fallback: allocate a moveable global and hand it over."""
    data = text.encode("utf-16-le") + b"\x00\x00"
    h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
    if not h_mem:
        return False
    p_mem = kernel32.GlobalLock(h_mem)
    if not p_mem:
        kernel32.GlobalFree(h_mem)
        return False
    try:
        ctypes.memmove(p_mem, data, len(data))
    finally:
        kernel32.GlobalUnlock(h_mem)
    if not user32.OpenClipboard(None):
        kernel32.GlobalFree(h_mem)
        return False
    try:
        user32.EmptyClipboard()
        if not user32.SetClipboardData(CF_UNICODETEXT, h_mem):
            kernel32.GlobalFree(h_mem)
            return False
    finally:
        user32.CloseClipboard()
    return True  # ownership handed to the clipboard; do NOT free it


def _read_clipboard() -> str | None:
    try:
        import win32clipboard
        win32clipboard.OpenClipboard()
        try:
            if win32clipboard.IsClipboardFormatAvailable(
                    win32clipboard.CF_UNICODETEXT):
                return win32clipboard.GetClipboardData(
                    win32clipboard.CF_UNICODETEXT)
        finally:
            win32clipboard.CloseClipboard()
    except Exception:
        pass
    return _read_clipboard_ctypes()


def _read_clipboard_ctypes() -> str | None:
    if not user32.OpenClipboard(None):
        return None
    try:
        if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return None
        h = user32.GetClipboardData(CF_UNICODETEXT)
        if not h:
            return None
        p = kernel32.GlobalLock(h)
        if not p:
            return None
        try:
            raw = ctypes.string_at(p, kernel32.GlobalSize(h))
        finally:
            kernel32.GlobalUnlock(h)  # must be paired with GlobalLock
        return raw.decode("utf-16-le", "ignore").rstrip("\x00") or None
    finally:
        user32.CloseClipboard()


class ShareController:
    """Share mode: owns the tablet-sized VDD and routes input/clipboard."""

    def __init__(self, host, monitor, settings,
                 on_error=None) -> None:
        """on_error: callable(str) invoked when a user-visible failure
        happened (e.g. declined elevation) so the UI can show a message."""
        self._host = host
        self._monitor = monitor
        self._settings = settings
        self._on_error = on_error
        self._tablet_w = 0
        self._tablet_h = 0
        self._vdd: VirtualDisplaySession | None = None
        # virtual display geometry (x, y, w, h); (0,0,0,0) when absent
        self._vdd_rect = (0, 0, 0, 0)
        self._vdd_monitor = -1  # index into enum_monitors(), -1 = not found
        self._on_tablet = False
        self._cursor_x = 0
        self._cursor_y = 0
        # PC -> tablet clipboard sync
        self._clip_thread: threading.Thread | None = None
        self._clip_stop = threading.Event()
        self._clip_seq = 0
        # last text received FROM the tablet (avoids echoing our own write)
        self._clip_last_from_tablet: str | None = None

    # ---- virtual display lifecycle ------------------------------------------
    @property
    def is_live(self) -> bool:
        return self._vdd is not None

    def tablet_size(self) -> tuple[int, int]:
        """Last reported tablet resolution (0,0) when unknown."""
        return self._tablet_w, self._tablet_h

    def enter(self, w: int, h: int) -> bool:
        """Create the tablet-sized VDD beside the primary monitor.

        Mirrors _enter_extend()'s flow: session creation with WxH -> start()
        -> resolve the capture monitor index. No registry preset is needed:
        the driver's built-in mode list covers tablet resolutions.
        Returns False when the display could not be created.
        """
        if not w or not h:
            return False
        if self._vdd is not None and (w, h) == (self._tablet_w, self._tablet_h):
            return True  # already live at this size
        self._tablet_w, self._tablet_h = w, h
        self._stop_session()  # tear down a stale/different session first
        x, y = self._placement()
        session = VirtualDisplaySession(width=w, height=h, hz=_VDD_HZ,
                                        x=x, y=y)
        try:
            dev = session.start()
        except Exception as exc:  # driver missing / admin needed / timeout
            log.error("share: virtual display failed: %s", exc)
            self._vdd = None
            return False
        self._vdd = session
        self._vdd_rect = (dev.x, dev.y, dev.width, dev.height)
        # find the capture index whose rect IS the virtual display
        # (enum_monitors is left-most first; don't guess the position)
        self._vdd_monitor = -1
        try:
            from capture.dxgi_capture import enum_monitors
            for i, m in enumerate(enum_monitors()):
                if m["rect"] == self._vdd_rect:
                    self._vdd_monitor = i
                    break
        except Exception as exc:
            log.warning("share: monitor lookup failed: %s", exc)
        log.info("share: virtual display at (%s,%s) %sx%s (capture idx %s)",
                 dev.x, dev.y, dev.width, dev.height, self._vdd_monitor)
        self.set_clipboard_watcher()
        self._sync_cross_state()  # cursor may already sit inside the rect
        return True

    def leave(self) -> None:
        """Leave share mode: drop the VDD and the clipboard watcher."""
        if self._on_tablet:
            # tell the tablet to hide its overlay again
            self._host.send_json({"t": "cross", "to": "pc"})
        self._stop_clipboard_watcher()
        self._stop_session()
        self._on_tablet = False
        self._clip_last_from_tablet = None

    def reset(self) -> None:
        """Tablet went away: forget sizes/geometry (leave if live)."""
        self.leave()
        self._tablet_w = self._tablet_h = 0

    def set_tablet_size(self, w: int, h: int) -> None:
        """Remember the tablet size; main_window calls enter() afterwards."""
        self._tablet_w, self._tablet_h = w, h

    # ---- geometry --------------------------------------------------------------
    def _resolve(self, x: float, y: float):
        """Physical point -> normalized 0..1 over the virtual display.

        Returns None when the point is outside the virtual display
        rectangle (the PC then keeps the event locally).
        """
        ox, oy, w, h = self._vdd_rect
        if self._vdd is None or w <= 0 or h <= 0:
            return None
        if not (ox <= x < ox + w and oy <= y < oy + h):
            return None
        nx = min(1.0, max(0.0, (x - ox) / w))
        ny = min(1.0, max(0.0, (y - oy) / h))
        return nx, ny

    def _placement(self) -> tuple[int, int]:
        """(x, y) beside the primary monitor so the VDD rect cannot collide
        with an existing display."""
        try:
            from virtual_display import device
            disp = next((d for d in device.list_displays()
                         if d.attached and d.width and d.height), None)
            if disp is not None:
                return (disp.x + disp.width, disp.y)
        except Exception as exc:
            log.debug("primary monitor lookup failed: %s", exc)
        return (0, 0)

    # ---- wire to the monitor callbacks ----------------------------------------
    def on_mouse(self, name: str, x: float, y: float, delta: int = 0) -> None:
        if self._vdd is None:
            return
        self._cursor_x, self._cursor_y = x, y
        pos = self._resolve(x, y)
        if pos is None:
            if self._on_tablet:
                self._on_tablet = False
                self._host.send_json({"t": "cross", "to": "pc"})
            return  # outside the virtual display: the PC handles it
        if not self._on_tablet:
            self._on_tablet = True
            self._host.send_json({"t": "cross", "to": "tablet"})
        nx, ny = pos
        if name == "move":
            self._host.send_json({"t": "vmouse", "x": nx, "y": ny})
        elif name in ("ldown", "rdown", "mdown"):
            self._host.send_json({"t": "vclick", "x": nx, "y": ny,
                                  "down": True,
                                  "btn": {"ldown": 0, "rdown": 2,
                                          "mdown": 1}[name]})
        elif name in ("lup", "rup", "mup"):
            self._host.send_json({"t": "vclick", "down": False,
                                  "btn": {"lup": 0, "rup": 2, "mup": 1}[name]})
        elif name == "wheel":
            self._host.send_json({"t": "vwheel", "dy": delta})

    def on_key(self, name: str, text: str, down: bool) -> None:
        if not self._on_tablet:
            return
        self._host.send_json({"t": "vkey", "name": name, "text": text,
                              "down": down})

    # ---- tablet -> PC new messages ----------------------------------------------
    def on_rotate(self, w: int, h: int) -> None:
        """Tablet rotated: rebuild the virtual display at the new size."""
        if w <= 0 or h <= 0:
            return
        self._tablet_w, self._tablet_h = w, h
        if self._vdd is None:
            return  # not sharing right now; size is picked up on enter()
        log.info("share: tablet rotated -> %sx%s", w, h)
        self.enter(w, h)

    def on_clipboard(self, text: str) -> None:
        """Android clipboard change -> write it into the local clipboard.

        Empty text is IGNORED (baseline only): Android 10+ background reads
        return "" for permission reasons, so an empty report is ambiguous
        (genuine clear vs background-read failure) and must not wipe the
        PC clipboard.
        """
        self._clip_last_from_tablet = text or None
        if not text:
            return
        if not _write_clipboard(text):
            log.warning("share: local clipboard write failed")

    # ---- PC -> tablet clipboard sync --------------------------------------------
    def set_clipboard_watcher(self) -> None:
        """Start (idempotent) the PC -> tablet clipboard sync watcher.

        Polls GetClipboardSequenceNumber(); on change reads
        CF_UNICODETEXT and forwards {'t':'clipboard','text':...}.
        """
        if self._clip_thread is not None and self._clip_thread.is_alive():
            return
        self._clip_stop.clear()
        self._clip_seq = user32.GetClipboardSequenceNumber()
        self._clip_thread = threading.Thread(
            target=self._clip_loop, daemon=True,
            name="share-clipboard-watcher")
        self._clip_thread.start()

    def _stop_clipboard_watcher(self) -> None:
        self._clip_stop.set()
        thread, self._clip_thread = self._clip_thread, None
        if thread is not None:
            thread.join(timeout=1.0)

    def _clip_loop(self) -> None:
        while not self._clip_stop.wait(_CLIP_POLL):
            seq = user32.GetClipboardSequenceNumber()
            if seq == self._clip_seq:
                continue
            self._clip_seq = seq
            text = _read_clipboard()
            if text and text != self._clip_last_from_tablet:
                self._host.send_json({"t": "clipboard", "text": text})

    # ---- internals ------------------------------------------------------------
    def _sync_cross_state(self) -> None:
        """Re-evaluate focus from the CURRENT cursor position (no event)."""
        pt = _POINT()
        if not user32.GetCursorPos(ctypes.byref(pt)):
            return
        if self._resolve(pt.x, pt.y) is not None:
            self._on_tablet = True
            self._host.send_json({"t": "cross", "to": "tablet"})
        else:
            self._on_tablet = False

    def _stop_session(self) -> None:
        session, self._vdd = self._vdd, None
        self._vdd_rect = (0, 0, 0, 0)
        self._vdd_monitor = -1
        if session is not None:
            try:
                session.stop()  # unplug + release handle
            except Exception as exc:
                log.error("share: virtual display removal failed: %s", exc)