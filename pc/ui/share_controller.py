"""Share-mode controller: tablet-sized Parsec VDD virtual display (no full stream),
cursor cross-over to Android, floating Windows app overlays for apps dragged onto
the virtual screen, Android input-focus detection + dual IME forwarding, and
in-place virtual display rotation when Android rotates!
"""
from __future__ import annotations

import ctypes
import logging

from adb import inject_android_keycode
from models import ImeMode
from virtual_display import VirtualDisplaySession
from .share_window_tracker import ShareWindowTracker

log = logging.getLogger("screenconnect.share")

user32 = ctypes.windll.user32
_VDD_HZ = 60

# Map Windows virtual key names -> Android KeyEvent keycodes (for ADB native IME)
_VK_TO_AKEYCODE: dict[str, int] = {
    "Enter": 66,
    "Backspace": 67,
    "Tab": 61,
    "Space": 62,
    "Escape": 111,
    "Delete": 112,
    "ArrowUp": 19,
    "ArrowDown": 20,
    "ArrowLeft": 21,
    "ArrowRight": 22,
    "Home": 122,
    "End": 123,
}


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_int), ("y", ctypes.c_int)]


class ShareController:
    """Share mode: owns tablet-sized VDD, routes cursor/keys, and tracks floating PC windows."""

    def __init__(self, host, monitor, settings, on_error=None,
                 on_ime_proxy_toggle=None, get_adb_serial=None) -> None:
        self._host = host
        self._monitor = monitor
        self._settings = settings
        self._on_error = on_error
        self._on_ime_proxy_toggle = on_ime_proxy_toggle
        self._get_adb_serial = get_adb_serial

        self._tablet_w = 0
        self._tablet_h = 0
        self._tablet_rotation = 0
        self._vdd: VirtualDisplaySession | None = None
        self._vdd_rect = (0, 0, 0, 0)
        self._vdd_monitor = -1
        self._on_tablet = False
        self._android_editable_focus = False
        self._cursor_x = 0.0
        self._cursor_y = 0.0
        self._tracker = ShareWindowTracker(
            host,
            fps=settings.share_window_fps,
            quality=settings.share_window_quality,
        )

    @property
    def is_live(self) -> bool:
        return self._vdd is not None

    @property
    def vdd_rect(self) -> tuple[int, int, int, int]:
        return self._vdd_rect

    def tablet_size(self) -> tuple[int, int]:
        return self._tablet_w, self._tablet_h

    def set_tablet_size(self, w: int, h: int, rotation: int = 0) -> None:
        if w > 0 and h > 0:
            self._tablet_w, self._tablet_h = w, h
            self._tablet_rotation = rotation

    # ---- virtual display lifecycle ------------------------------------------
    def enter(self, w: int, h: int, rotation: int = 0) -> bool:
        """Create tablet-sized Parsec VDD beside primary monitor and start floating window tracker."""
        if w <= 0 or h <= 0:
            w = self._tablet_w or self._settings.extend_w
            h = self._tablet_h or self._settings.extend_h
        if self._vdd is not None and (w, h) == (self._tablet_w, self._tablet_h):
            return True
        self._tablet_w, self._tablet_h = w, h
        self._tablet_rotation = rotation
        self._stop_session()

        x, y = self._placement()
        session = VirtualDisplaySession(width=w, height=h, hz=_VDD_HZ, x=x, y=y)
        try:
            dev = session.start()
        except Exception as exc:
            log.error("share: virtual display failed: %s", exc)
            self._vdd = None
            if self._on_error:
                self._on_error(f"共享模式创建虚拟屏失败：{exc}")
            return False

        self._vdd = session
        self._vdd_rect = (dev.x, dev.y, dev.width, dev.height)
        self._refresh_monitor_index()
        log.info("share: virtual display at (%s,%s) %sx%s (capture idx %s)",
                 dev.x, dev.y, dev.width, dev.height, self._vdd_monitor)
        # Start streaming any Windows apps dragged onto the virtual screen
        self._tracker.start(self._vdd_rect)
        self._sync_cross_state()
        return True

    def leave(self) -> None:
        if self._on_tablet:
            self._host.send_json({"t": "cross", "to": "pc"})
        self._tracker.stop()
        self._stop_session()
        self._on_tablet = False
        self._android_editable_focus = False
        if self._on_ime_proxy_toggle:
            self._on_ime_proxy_toggle(False)

    def reset(self) -> None:
        self.leave()
        self._tablet_w = self._tablet_h = self._tablet_rotation = 0

    # ---- rotation (in-place VDD rotation without flicker!) ------------------
    def on_rotate(self, w: int, h: int, rotation: int | None = None) -> None:
        """Android rotated -> synchronously rotate the Share Mode VDD in-place!"""
        if w <= 0 or h <= 0:
            return
        self._tablet_w, self._tablet_h = w, h
        if rotation is not None:
            self._tablet_rotation = rotation
        if self._vdd is None:
            return
        log.info("share: tablet rotated -> %sx%s (rot=%s)", w, h, rotation)
        updated = self._vdd.rotate(w, h, rotation)
        if updated is not None:
            self._vdd_rect = (updated.x, updated.y, updated.width, updated.height)
            self._refresh_monitor_index()
            self._tracker.update_vdd_rect(self._vdd_rect)
            self._sync_cross_state()
        else:
            # Fallback to recreate if driver rejected in-place rotation
            self.enter(w, h, rotation or 0)

    # ---- Android input focus + floating window reverse input ----------------
    def on_android_focus(self, editable: bool) -> None:
        """Android AccessibilityService reports whether an Android input field is focused."""
        self._android_editable_focus = editable
        self._update_ime_proxy()

    def on_share_window_input(self, data: dict) -> None:
        self._tracker.handle_android_input(data)

    # ---- PC mouse / keyboard routing ----------------------------------------
    def on_mouse(self, name: str, x: float, y: float, delta: int = 0) -> None:
        if self._vdd is None:
            return
        self._cursor_x, self._cursor_y = x, y
        pos = self._resolve(x, y)
        if pos is None:
            if self._on_tablet:
                self._on_tablet = False
                self._host.send_json({"t": "cross", "to": "pc"})
                self._update_ime_proxy()
            return

        # If a Windows app is covering this pixel on the VDD, let Windows handle
        # the cursor natively (and only penetrate to Android on empty VDD space!)
        if self._point_hits_vdd_window(x, y):
            if self._on_tablet:
                self._on_tablet = False
                self._host.send_json({"t": "cross", "to": "pc"})
                self._update_ime_proxy()
            return

        if not self._on_tablet:
            self._on_tablet = True
            self._host.send_json({"t": "cross", "to": "tablet"})
            self._update_ime_proxy()

        nx, ny = pos
        if name == "move":
            self._host.send_json({"t": "vmouse", "x": nx, "y": ny})
        elif name in ("ldown", "rdown", "mdown"):
            self._host.send_json({
                "t": "vclick", "x": nx, "y": ny, "down": True,
                "btn": {"ldown": 0, "rdown": 2, "mdown": 1}[name],
            })
        elif name in ("lup", "rup", "mup"):
            self._host.send_json({
                "t": "vclick", "x": nx, "y": ny, "down": False,
                "btn": {"lup": 0, "rup": 2, "mup": 1}[name],
            })
        elif name == "wheel":
            self._host.send_json({"t": "vwheel", "dy": delta})

    def on_key(self, name: str, text: str, down: bool) -> None:
        # Forward Windows keyboard when cursor is on Android OR Android has active text focus
        if not (self._on_tablet or self._android_editable_focus):
            return
        if self._settings.ime_mode == ImeMode.WINDOWS.value:
            # Windows IME Proxy bar handles Chinese composition & calls send_committed_text()
            return
        # Android IME mode: send via WebSocket (`vkey`) to ScreenConnectImeService;
        # for special keys without text, also inject native keycode if ADB is connected.
        if not text and name in _VK_TO_AKEYCODE:
            serial = self._get_adb_serial() if self._get_adb_serial else None
            if serial:
                inject_android_keycode(serial, _VK_TO_AKEYCODE[name])
                return
        self._host.send_json({"t": "vkey", "name": name, "text": text, "down": down})

    def send_committed_text(self, text: str) -> None:
        """Called by WindowsImeProxyWindow when Chinese/text is committed on PC primary monitor."""
        if text:
            self._host.send_json({"t": "vkey", "name": "", "text": text, "down": True})

    def send_special_key(self, name: str) -> None:
        serial = self._get_adb_serial() if self._get_adb_serial else None
        if serial and name in _VK_TO_AKEYCODE:
            inject_android_keycode(serial, _VK_TO_AKEYCODE[name])
            return
        self._host.send_json({"t": "vkey", "name": name, "text": "", "down": True})

    # ---- internals ----------------------------------------------------------
    def _update_ime_proxy(self) -> None:
        if not self._on_ime_proxy_toggle:
            return
        should_show = (
            self._vdd is not None
            and self._settings.ime_mode == ImeMode.WINDOWS.value
            and (self._on_tablet or self._android_editable_focus)
        )
        self._on_ime_proxy_toggle(should_show)

    def _point_hits_vdd_window(self, x: float, y: float) -> bool:
        with self._tracker._lock:
            for w in self._tracker._windows_by_id.values():
                if w.px <= x < w.px + w.pw and w.py <= y < w.py + w.ph:
                    return True
        return False

    def _resolve(self, x: float, y: float):
        ox, oy, w, h = self._vdd_rect
        if self._vdd is None or w <= 0 or h <= 0:
            return None
        if not (ox <= x < ox + w and oy <= y < oy + h):
            return None
        nx = min(1.0, max(0.0, (x - ox) / w))
        ny = min(1.0, max(0.0, (y - oy) / h))
        return nx, ny

    def _placement(self) -> tuple[int, int]:
        try:
            from virtual_display import device, vdd
            real = [
                d for d in device.list_displays()
                if d.attached and vdd.VDD_DISPLAY_ID not in d.device_id.upper()
            ]
            primary = next((d for d in real if d.primary), real[0] if real else None)
            if primary is not None:
                return (primary.x + primary.width, primary.y)
        except Exception as exc:
            log.debug("primary monitor lookup failed: %s", exc)
        return (0, 0)

    def _refresh_monitor_index(self) -> None:
        self._vdd_monitor = -1
        try:
            from capture.dxgi_capture import enum_monitors
            for i, m in enumerate(enum_monitors()):
                if m["rect"] == self._vdd_rect:
                    self._vdd_monitor = i
                    break
        except Exception as exc:
            log.warning("share: monitor lookup failed: %s", exc)

    def _sync_cross_state(self) -> None:
        pt = _POINT()
        if not user32.GetCursorPos(ctypes.byref(pt)):
            return
        if self._resolve(pt.x, pt.y) is not None and not self._point_hits_vdd_window(pt.x, pt.y):
            self._on_tablet = True
            self._host.send_json({"t": "cross", "to": "tablet"})
        else:
            self._on_tablet = False
        self._update_ime_proxy()

    def _stop_session(self) -> None:
        session, self._vdd = self._vdd, None
        self._vdd_rect = (0, 0, 0, 0)
        self._vdd_monitor = -1
        if session is not None:
            try:
                session.stop()
            except Exception as exc:
                log.error("share: virtual display removal failed: %s", exc)
