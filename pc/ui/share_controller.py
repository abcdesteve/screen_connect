"""Share-mode controller: tablet-sized Parsec VDD virtual display (no full stream),
cursor cross-over to Android, floating Windows app overlays for apps dragged onto
the virtual screen, Android input-focus detection + dual IME forwarding, and
in-place virtual display rotation when Android rotates!
"""
from __future__ import annotations

import ctypes
import logging
import threading
import time

from adb import inject_android_keycode, inject_android_swipe, inject_android_tap
from models import ImeMode
from virtual_display import VirtualDisplaySession
from .share_window_tracker import ShareWindowTracker

log = logging.getLogger("screenconnect.share")

user32 = ctypes.windll.user32
_VDD_HZ = 60

# Map Windows virtual key names -> Android KeyEvent keycodes (for native Android IME!)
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
    ",": 55,
    ".": 56,
    "-": 69,
    "=": 70,
    "[": 71,
    "]": 72,
    "\\": 73,
    ";": 74,
    "'": 75,
    "/": 76,
}
for _i, _ch in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ"):
    _VK_TO_AKEYCODE[f"Key{_ch}"] = 29 + _i  # KEYCODE_A = 29 .. KEYCODE_Z = 54
for _i in range(10):
    _VK_TO_AKEYCODE[f"Digit{_i}"] = 7 + _i  # KEYCODE_0 = 7 .. KEYCODE_9 = 16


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
        self._cursor_on_vdd = False
        self._android_editable_focus = False
        self._android_focus_text = ""
        self._cursor_x = 0.0
        self._cursor_y = 0.0
        self._left_down = False
        self._down_norm: tuple[float, float] = (0.0, 0.0)
        self._down_time: float = 0.0
        self._dragging = False
        self._drag_points: list[list[float]] = []
        self._last_hook_btn_ts: float = 0.0
        self._last_rect_refresh = 0.0
        self._poll_stop = threading.Event()
        self._poll_thread: threading.Thread | None = None
        self._mouse_lock = threading.Lock()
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
        self._start_cursor_poller()
        return True

    def leave(self) -> None:
        self._stop_cursor_poller()
        if self._on_tablet:
            self._host.send_json({"t": "cross", "to": "pc"})
        self._tracker.stop()
        self._stop_session()
        self._on_tablet = False
        self._cursor_on_vdd = False
        self._left_down = False
        self._dragging = False
        self._drag_points.clear()
        self._android_editable_focus = False
        self._android_focus_text = ""
        if self._on_ime_proxy_toggle:
            self._on_ime_proxy_toggle(False, "")

    def force_window_refresh(self) -> None:
        """Re-sync OS VDD rect and force ShareWindowTracker to re-send floating windows."""
        self._refresh_vdd_rect_from_os()
        self._tracker.force_refresh()

    def _start_cursor_poller(self) -> None:
        """60Hz GetCursorPos + GetAsyncKeyState safety poller so cursor crossover,
        clicks, drags, and OS VDD rect sync work reliably even when mouse is idle."""
        self._stop_cursor_poller()
        self._poll_stop.clear()

        def _poll() -> None:
            last_pt = (-99999, -99999)
            last_l = False
            last_r = False
            last_os_sync = time.monotonic() - 0.8  # first OS rect sync ~0.7s after enter()
            pt = _POINT()
            while not self._poll_stop.wait(0.016):
                if self._vdd is None:
                    break
                now_mono = time.monotonic()
                if now_mono - last_os_sync >= 1.5:
                    last_os_sync = now_mono
                    self._refresh_vdd_rect_from_os()
                if user32.GetCursorPos(ctypes.byref(pt)):
                    cur = (int(pt.x), int(pt.y))
                    if cur != last_pt:
                        last_pt = cur
                        self.on_mouse("move", cur[0], cur[1], 0)
                    l_now = bool(user32.GetAsyncKeyState(0x01) & 0x8000)
                    r_now = bool(user32.GetAsyncKeyState(0x02) & 0x8000)
                    # Only synthesize button transitions if WH_MOUSE_LL hasn't delivered one recently
                    hook_idle = (time.monotonic() - self._last_hook_btn_ts) > 0.08
                    if l_now != last_l:
                        last_l = l_now
                        if hook_idle:
                            self._on_mouse_internal("ldown" if l_now else "lup", cur[0], cur[1], 0)
                    if r_now != last_r:
                        last_r = r_now
                        if hook_idle and r_now:
                            self._on_mouse_internal("rdown", cur[0], cur[1], 0)

        self._poll_thread = threading.Thread(
            target=_poll, daemon=True, name="share-cursor-poll"
        )
        self._poll_thread.start()

    def _stop_cursor_poller(self) -> None:
        self._poll_stop.set()
        t, self._poll_thread = self._poll_thread, None
        if t is not None and t.is_alive():
            t.join(timeout=0.5)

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
    def on_android_focus(self, editable: bool, text: str = "") -> None:
        """Android AccessibilityService reports editable focus state and current field text."""
        self._android_editable_focus = editable
        self._android_focus_text = text if editable else ""
        self._update_ime_proxy()

    def on_share_window_input(self, data: dict) -> None:
        self._tracker.handle_android_input(data)

    def handle_inject_fallback(self, data: dict) -> None:
        """ADB shell fallback when Android's AccessibilityService is temporarily unbound."""
        serial = self._get_adb_serial() if self._get_adb_serial else None
        if not serial:
            return
        tw = self._tablet_w or self._vdd_rect[2] or 1080
        th = self._tablet_h or self._vdd_rect[3] or 1920
        kind = str(data.get("kind", ""))
        if kind == "tap":
            px = int(max(0.0, min(1.0, float(data.get("x", 0.0)))) * (tw - 1))
            py = int(max(0.0, min(1.0, float(data.get("y", 0.0)))) * (th - 1))
            inject_android_tap(serial, px, py)
        elif kind == "longpress":
            px = int(max(0.0, min(1.0, float(data.get("x", 0.0)))) * (tw - 1))
            py = int(max(0.0, min(1.0, float(data.get("y", 0.0)))) * (th - 1))
            dur = int(data.get("durationMs", 600))
            inject_android_swipe(serial, px, py, px, py, dur)
        elif kind == "drag":
            x0 = int(max(0.0, min(1.0, float(data.get("x0", 0.0)))) * (tw - 1))
            y0 = int(max(0.0, min(1.0, float(data.get("y0", 0.0)))) * (th - 1))
            x1 = int(max(0.0, min(1.0, float(data.get("x1", 0.0)))) * (tw - 1))
            y1 = int(max(0.0, min(1.0, float(data.get("y1", 0.0)))) * (th - 1))
            dur = int(data.get("durationMs", 200))
            inject_android_swipe(serial, x0, y0, x1, y1, dur)
        elif kind == "nav":
            kc = {"back": 4, "home": 3, "recents": 187}.get(str(data.get("action", "")))
            if kc is not None:
                inject_android_keycode(serial, kc)

    # ---- PC mouse / keyboard routing ----------------------------------------
    def on_mouse(self, name: str, x: float, y: float, delta: int = 0) -> None:
        if name in ("ldown", "lup", "rdown", "rup", "mdown", "mup"):
            self._last_hook_btn_ts = time.monotonic()
        self._on_mouse_internal(name, x, y, delta)

    def _on_mouse_internal(self, name: str, x: float, y: float, delta: int = 0) -> None:
        with self._mouse_lock:
            self._on_mouse_locked(name, x, y, delta)

    def _on_mouse_locked(self, name: str, x: float, y: float, delta: int = 0) -> None:
        if self._vdd is None:
            return
        self._cursor_x, self._cursor_y = x, y

        # Periodically sync actual OS VDD coordinates in case Windows moved/repositioned
        # the virtual monitor (e.g. multi-monitor topology shift or user Display Settings).
        now = time.monotonic()
        if now - self._last_rect_refresh >= 1.5:
            self._last_rect_refresh = now
            self._refresh_vdd_rect_from_os()

        pos = self._resolve(x, y)
        if pos is None:
            if self._on_tablet or self._cursor_on_vdd:
                self._on_tablet = False
                self._cursor_on_vdd = False
                self._left_down = False
                self._dragging = False
                self._drag_points.clear()
                log.info("share: cursor returned to PC (%.0f, %.0f)", x, y)
                self._host.send_json({"t": "cross", "to": "pc"})
                self._update_ime_proxy()
            return

        self._cursor_on_vdd = True
        # If a Windows app is covering this pixel on the VDD, let Windows handle
        # clicks/drags natively, BUT KEEP sending `vmouse` so Android's pointer
        # overlay remains visibly rendered on top of the floating Windows app!
        nx, ny = pos
        if self._point_hits_vdd_window(x, y):
            if self._on_tablet:
                self._on_tablet = False
                self._left_down = False
                self._dragging = False
                self._drag_points.clear()
                log.info("share: cursor entered Windows app on VDD (%.0f, %.0f) — keeping Android cursor visible", x, y)
                self._update_ime_proxy()
            if name == "move":
                self._host.send_json({"t": "vmouse", "x": nx, "y": ny})
            return

        if not self._on_tablet:
            self._on_tablet = True
            log.info("share: cursor crossed -> Android at (%.0f, %.0f) norm=(%.3f, %.3f) vdd=%s",
                     x, y, pos[0], pos[1], self._vdd_rect)
            self._host.send_json({"t": "cross", "to": "tablet"})
            self._update_ime_proxy()

        if name == "move":
            self._host.send_json({"t": "vmouse", "x": nx, "y": ny})
            if self._left_down:
                dx0 = nx - self._down_norm[0]
                dy0 = ny - self._down_norm[1]
                if not self._dragging and (abs(dx0) > 0.012 or abs(dy0) > 0.012):
                    self._dragging = True
                if self._drag_points:
                    lx, ly = self._drag_points[-1]
                    if (abs(nx - lx) > 0.008 or abs(ny - ly) > 0.008) and len(self._drag_points) < 30:
                        self._drag_points.append([round(nx, 4), round(ny, 4)])
        elif name == "ldown":
            self._left_down = True
            self._dragging = False
            self._down_norm = (nx, ny)
            self._down_time = time.monotonic()
            self._drag_points = [[round(nx, 4), round(ny, 4)]]
            self._host.send_json({"t": "vmouse", "x": nx, "y": ny})
        elif name == "lup":
            if self._left_down:
                dur_ms = int((time.monotonic() - self._down_time) * 1000)
                x0, y0 = self._down_norm
                pts = list(self._drag_points)
                was_dragging = self._dragging or abs(nx - x0) > 0.012 or abs(ny - y0) > 0.012
                self._left_down = False
                self._dragging = False
                self._drag_points.clear()
                if was_dragging:
                    end_pt = [round(nx, 4), round(ny, 4)]
                    if not pts or pts[-1] != end_pt:
                        pts.append(end_pt)
                    self._host.send_json({
                        "t": "vdrag",
                        "x0": x0, "y0": y0,
                        "x1": nx, "y1": ny,
                        "points": pts,
                        "durationMs": max(100, min(1200, dur_ms)),
                    })
                elif dur_ms >= 450:
                    self._host.send_json({
                        "t": "vlongpress",
                        "x": nx, "y": ny,
                        "durationMs": max(450, min(2000, dur_ms)),
                    })
                else:
                    self._host.send_json({
                        "t": "vclick", "x": nx, "y": ny, "down": True, "btn": 0,
                    })
        elif name == "rdown":
            self._host.send_json({"t": "vnav", "action": "back"})
        elif name == "mdown":
            self._host.send_json({"t": "vnav", "action": "home"})
        elif name == "wheel":
            self._host.send_json({"t": "vwheel", "dy": delta})

    def on_key(self, name: str, text: str, down: bool) -> None:
        # Forward Windows keyboard when cursor is on Android OR Android has active text focus
        if not (self._on_tablet or self._android_editable_focus):
            return
        if self._settings.ime_mode == ImeMode.WINDOWS.value:
            # Windows top-center IME bar handles composition & calls send_committed_text()
            return
        # Android IME mode: keep user's native Android keyboard (Gboard/Sogou/Baidu)!
        # Send real hardware Android KeyEvents via fast persistent ADB shell pipe so
        # Android's own pinyin IME composes natively; fall back to Accessibility text
        # injection over WebSocket when ADB is unavailable (WiFi-only).
        serial = self._get_adb_serial() if self._get_adb_serial else None
        kc = _VK_TO_AKEYCODE.get(name)
        if serial and kc is not None:
            if inject_android_keycode(serial, kc):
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
        # Show the top-center Windows IME bar ONLY when Windows IME mode is active
        # AND Android actually needs text input (soft keyboard open or EditText focused)!
        should_show = (
            self._vdd is not None
            and self._settings.ime_mode == ImeMode.WINDOWS.value
            and self._android_editable_focus
        )
        self._on_ime_proxy_toggle(should_show, self._android_focus_text)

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

    def _refresh_vdd_rect_from_os(self) -> None:
        if self._vdd is None:
            return
        try:
            from virtual_display import device
            dev = None
            if self._vdd.driver_index is not None:
                dev = device.find_vdd_display_by_driver_index(self._vdd.driver_index)
            if dev is None:
                attached = device.attached_vdd_displays()
                if attached:
                    dev = attached[0]
            if dev is not None and dev.width > 0 and dev.height > 0:
                new_rect = (dev.x, dev.y, dev.width, dev.height)
                if new_rect != self._vdd_rect:
                    log.info("share: VDD rect synced from OS %s -> %s", self._vdd_rect, new_rect)
                    self._vdd_rect = new_rect
                    self._tracker.update_vdd_rect(new_rect)
        except Exception:
            pass

    def _placement(self) -> tuple[int, int]:
        try:
            from virtual_display import device, vdd
            real = [
                d for d in device.list_displays()
                if d.attached
                and vdd.VDD_DISPLAY_ID not in d.device_id.upper()
                and "PARSEC" not in d.name.upper()
            ]
            if real:
                primary = next((d for d in real if d.primary), real[0])
                rightmost_x = max(d.x + d.width for d in real)
                return (rightmost_x, primary.y)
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
