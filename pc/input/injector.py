"""Input injection into Windows:
  - Finger multi-touch -> Win11 native touchscreen (`CreateSyntheticPointerDevice(PT_TOUCH)`
    + `InjectSyntheticPointerInput`, with `InitializeTouchInjection` + `InjectTouchInput` fallback)
  - Stylus (pressure / tiltX / tiltY / rotation / barrel / eraser / hover) ->
    Win11 native Windows Ink pen (`CreateSyntheticPointerDevice(PT_PEN)` +
    `InjectSyntheticPointerInput`)
  - Mouse & Keyboard -> `SendInput`

All coordinates are VIRTUAL-SCREEN physical pixels (Per-Monitor DPI aware).
"""
from __future__ import annotations

import ctypes
import logging
import os
import subprocess
import sys
import threading
import time
from ctypes import (
    Structure,
    Union,
    byref,
    c_int32,
    c_long,
    c_uint32,
    c_uint64,
    c_ulong,
    c_void_p,
    sizeof,
    wintypes,
)

log = logging.getLogger("screenconnect.input.injector")

user32 = ctypes.WinDLL("user32", use_last_error=True)
shcore = ctypes.WinDLL("shcore", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

# ---------------- injection window (feedback-loop guard) ----------------
_INJECT_LAST = 0.0
_INJECT_GUARD_WINDOW = 0.15  # s
_inject_lock = threading.Lock()


def is_injecting() -> bool:
    with _inject_lock:
        return (time.monotonic() - _INJECT_LAST) < _INJECT_GUARD_WINDOW


def _mark_injected() -> None:
    with _inject_lock:
        global _INJECT_LAST
        _INJECT_LAST = time.monotonic()


# ---------------- DPI & Elevation ----------------
def is_admin() -> bool:
    """Return True if the current Windows process runs with Administrator privileges."""
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_as_admin() -> bool:
    """Trigger Windows UAC to relaunch the current Python script as Administrator."""
    try:
        script = os.path.abspath(sys.argv[0])
        params = subprocess.list2cmdline([script, *sys.argv[1:]])
        cwd = os.getcwd()
        ret = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", sys.executable, params, cwd, 1
        )
        return int(ret) > 32
    except Exception as exc:
        log.error("relaunch_as_admin failed: %s", exc)
        return False


def set_dpi_aware() -> None:
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        user32.SetProcessDpiAwarenessContext(c_void_p(-4))
        return
    except Exception:
        pass
    try:
        shcore.SetProcessDpiAwareness(2)  # PER_MONITOR_AWARE
    except Exception:
        user32.SetProcessDPIAware()


# ---------------- SendInput (mouse + keyboard) ----------------
class MOUSEINPUT(Structure):
    _fields_ = [
        ("dx", c_long),
        ("dy", c_long),
        ("mouseData", c_ulong),
        ("dwFlags", c_ulong),
        ("time", c_ulong),
        ("dwExtraInfo", c_void_p),
    ]


class KEYBDINPUT(Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", c_void_p),
    ]


class HARDWAREINPUT(Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUTUNION(Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0002, 0x0004
MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP = 0x0008, 0x0010
MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP = 0x0020, 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

VK_NAMES: dict[str, int] = {
    "KeyA": 0x41, "KeyB": 0x42, "KeyC": 0x43, "KeyD": 0x44, "KeyE": 0x45,
    "KeyF": 0x46, "KeyG": 0x47, "KeyH": 0x48, "KeyI": 0x49, "KeyJ": 0x4A,
    "KeyK": 0x4B, "KeyL": 0x4C, "KeyM": 0x4D, "KeyN": 0x4E, "KeyO": 0x4F,
    "KeyP": 0x50, "KeyQ": 0x51, "KeyR": 0x52, "KeyS": 0x53, "KeyT": 0x54,
    "KeyU": 0x55, "KeyV": 0x56, "KeyW": 0x57, "KeyX": 0x58, "KeyY": 0x59,
    "KeyZ": 0x5A, "Digit1": 0x31, "Digit2": 0x32, "Digit3": 0x33,
    "Digit4": 0x34, "Digit5": 0x35, "Digit6": 0x36, "Digit7": 0x37,
    "Digit8": 0x38, "Digit9": 0x39, "Digit0": 0x30,
    "Space": 0x20, "Enter": 0x0D, "Tab": 0x09, "Backspace": 0x08,
    "Escape": 0x1B, "ShiftLeft": 0xA0, "ShiftRight": 0xA1,
    "ControlLeft": 0xA2, "ControlRight": 0xA3,
    "AltLeft": 0xA4, "AltRight": 0xA5, "MetaLeft": 0x5B, "MetaRight": 0x5C,
    "ArrowUp": 0x26, "ArrowDown": 0x28, "ArrowLeft": 0x25, "ArrowRight": 0x27,
    "Delete": 0x2E, "Home": 0x24, "End": 0x23, "Insert": 0x2D,
    "PageUp": 0x21, "PageDown": 0x22, "CapsLock": 0x14, "F1": 0x70,
}
MOD_VKS = {"ctrl": 0xA2, "shift": 0xA0, "alt": 0xA4, "meta": 0x5B}


class _KeyLock:
    def __init__(self) -> None:
        self._held: dict[int, bool] = {}
        self._lock = threading.Lock()

    def sync_mods(self, down: bool, mods: list[str] | None) -> None:
        for mod in (mods or []):
            vk = MOD_VKS.get(mod)
            if vk is None:
                continue
            with self._lock:
                was = self._held.get(vk, False)
                if was != down:
                    self._held[vk] = down
                    _send_key(vk, scan=None, down=down)


_KEYS = _KeyLock()


def _send_key(vk: int, scan: int | None, down: bool) -> None:
    _mark_injected()
    flags = 0 if down else KEYEVENTF_KEYUP
    ki = KEYBDINPUT(wVk=vk, wScan=scan or 0, dwFlags=flags, time=0, dwExtraInfo=None)
    inp = INPUT(type=INPUT_KEYBOARD, u=_INPUTUNION(ki=ki))
    user32.SendInput(1, byref(inp), sizeof(INPUT))


def send_key(name: str, text: str, down: bool, mods: list[str] | None) -> None:
    _KEYS.sync_mods(down, mods)
    if text and down:
        for ch in text:
            _send_unicode(ch, down=True)
            _send_unicode(ch, down=False)
        if name == "Enter":
            _send_key(VK_NAMES["Enter"], scan=None, down=True)
            _send_key(VK_NAMES["Enter"], scan=None, down=False)
        return
    vk = VK_NAMES.get(name)
    if vk is not None:
        scan = user32.MapVirtualKeyW(vk, 0)
        _send_key(vk, scan=scan, down=down)


def _send_unicode(ch: str, down: bool) -> None:
    _mark_injected()
    flags = 0 if down else KEYEVENTF_KEYUP
    ki = KEYBDINPUT(wVk=0, wScan=ord(ch), dwFlags=KEYEVENTF_UNICODE | flags, time=0, dwExtraInfo=None)
    inp = INPUT(type=INPUT_KEYBOARD, u=_INPUTUNION(ki=ki))
    user32.SendInput(1, byref(inp), sizeof(INPUT))


# ---------------- mouse ----------------
def _virtual_screen() -> tuple[int, int, int, int]:
    return (
        user32.GetSystemMetrics(76),
        user32.GetSystemMetrics(77),
        user32.GetSystemMetrics(78),
        user32.GetSystemMetrics(79),
    )


def _to_abs(x: float, y: float) -> tuple[int, int]:
    left, top, vw, vh = _virtual_screen()
    if vw <= 0 or vh <= 0:
        return 0, 0
    nx = int(max(0, min(65535, (x - left) * 65535 / vw)))
    ny = int(max(0, min(65535, (y - top) * 65535 / vh)))
    return nx, ny


def _mouse_move_input(x: float, y: float) -> INPUT:
    nx, ny = _to_abs(x, y)
    return INPUT(
        type=INPUT_MOUSE,
        u=_INPUTUNION(
            mi=MOUSEINPUT(
                dx=nx,
                dy=ny,
                mouseData=0,
                dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
                time=0,
                dwExtraInfo=None,
            )
        ),
    )


_BUTTON_FLAGS = {
    1: (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    2: (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
    4: (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
}


def _send_mouse_inputs(inputs: list[INPUT]) -> None:
    if not inputs:
        return
    _mark_injected()
    arr = (INPUT * len(inputs))(*inputs)
    sent = user32.SendInput(len(inputs), byref(arr), sizeof(INPUT))
    if sent != len(inputs):
        log.error("SendInput failed: %d/%d accepted (err=%d)",
                  sent, len(inputs), ctypes.get_last_error())


def send_mouse_motion(x: float, y: float) -> None:
    _send_mouse_inputs([_mouse_move_input(x, y)])


def send_mouse_button(x: float, y: float, buttons: int, down: bool) -> None:
    inputs = [_mouse_move_input(x, y)]
    for bit, (down_flag, up_flag) in _BUTTON_FLAGS.items():
        if buttons & bit:
            inputs.append(
                INPUT(
                    type=INPUT_MOUSE,
                    u=_INPUTUNION(
                        mi=MOUSEINPUT(
                            dx=0,
                            dy=0,
                            mouseData=0,
                            dwFlags=down_flag if down else up_flag,
                            time=0,
                            dwExtraInfo=None,
                        )
                    ),
                )
            )
    _send_mouse_inputs(inputs)


def send_mouse_wheel(dy: int) -> None:
    wheel_val = (dy * 120) & 0xFFFFFFFF
    mi = MOUSEINPUT(dx=0, dy=0, mouseData=wheel_val, dwFlags=MOUSEEVENTF_WHEEL, time=0, dwExtraInfo=None)
    _send_mouse_inputs([INPUT(type=INPUT_MOUSE, u=_INPUTUNION(mi=mi))])


# ---------------- Official winuser.h Touch & Pen Structures ----------------
class POINT(Structure):
    _fields_ = [("x", c_long), ("y", c_long)]


class RECT(Structure):
    _fields_ = [
        ("left", c_long),
        ("top", c_long),
        ("right", c_long),
        ("bottom", c_long),
    ]


class POINTER_INFO(Structure):
    """Exact 64-bit winuser.h POINTER_INFO layout (96 bytes on x64)."""
    _fields_ = [
        ("pointerType", c_uint32),
        ("pointerId", c_uint32),
        ("frameId", c_uint32),
        ("pointerFlags", c_uint32),
        ("sourceDevice", c_void_p),
        ("hwndTarget", wintypes.HWND),
        ("ptPixelLocation", POINT),
        ("ptHimetricLocation", POINT),
        ("ptPixelLocationRaw", POINT),
        ("ptHimetricLocationRaw", POINT),
        ("dwTime", c_uint32),
        ("historyCount", c_uint32),
        ("InputData", c_int32),
        ("dwKeyMods", c_uint32),
        ("PerformanceCount", c_uint64),
        ("ButtonChangeType", c_int32),
    ]


class POINTER_TOUCH_INFO(Structure):
    """Exact 64-bit winuser.h POINTER_TOUCH_INFO layout (144 bytes on x64)."""
    _fields_ = [
        ("pointerInfo", POINTER_INFO),
        ("touchFlags", c_uint32),
        ("touchMask", c_uint32),
        ("rcContact", RECT),
        ("rcContactRaw", RECT),
        ("orientation", c_uint32),  # 0..359 degrees
        ("pressure", c_uint32),     # 0..1024
    ]


class POINTER_PEN_INFO(Structure):
    """Exact 64-bit winuser.h POINTER_PEN_INFO layout (120 bytes on x64)."""
    _fields_ = [
        ("pointerInfo", POINTER_INFO),
        ("penFlags", c_uint32),
        ("penMask", c_uint32),
        ("pressure", c_uint32),     # 0..1024
        ("rotation", c_uint32),     # 0..359
        ("tiltX", c_int32),         # -90..90 signed
        ("tiltY", c_int32),         # -90..90 signed
    ]


class _POINTER_TYPE_UNION(Union):
    _fields_ = [
        ("touchInfo", POINTER_TOUCH_INFO),
        ("penInfo", POINTER_PEN_INFO),
    ]


class POINTER_TYPE_INFO(Structure):
    """winuser.h POINTER_TYPE_INFO for InjectSyntheticPointerInput."""
    _fields_ = [
        ("type", c_uint32),
        ("u", _POINTER_TYPE_UNION),
    ]


# Pointer types (winuser.h)
PT_TOUCH = 2
PT_PEN = 3

# Pointer feedback (winuser.h)
POINTER_FEEDBACK_DEFAULT = 1

# Pointer flags (EXACT winuser.h bit values!)
POINTER_FLAG_NONE = 0x00000000
POINTER_FLAG_NEW = 0x00000001
POINTER_FLAG_INRANGE = 0x00000002
POINTER_FLAG_INCONTACT = 0x00000004
POINTER_FLAG_FIRSTBUTTON = 0x00000010
POINTER_FLAG_SECONDBUTTON = 0x00000020
POINTER_FLAG_PRIMARY = 0x00002000
POINTER_FLAG_CONFIDENCE = 0x00004000
POINTER_FLAG_CANCELED = 0x00008000
POINTER_FLAG_DOWN = 0x00010000
POINTER_FLAG_UPDATE = 0x00020000
POINTER_FLAG_UP = 0x00040000

# Touch mask (winuser.h)
TOUCH_MASK_NONE = 0x00000000
TOUCH_MASK_CONTACTAREA = 0x00000001
TOUCH_MASK_ORIENTATION = 0x00000002
TOUCH_MASK_PRESSURE = 0x00000004

# Pen flags & masks (winuser.h)
PEN_FLAG_NONE = 0x00000000
PEN_FLAG_BARREL = 0x00000001
PEN_FLAG_INVERTED = 0x00000002
PEN_FLAG_ERASER = 0x00000004

PEN_MASK_NONE = 0x00000000
PEN_MASK_PRESSURE = 0x00000001
PEN_MASK_ROTATION = 0x00000002
PEN_MASK_TILT_X = 0x00000004
PEN_MASK_TILT_Y = 0x00000008

# Bind Win32 prototypes with exact types
user32.InitializeTouchInjection.restype = wintypes.BOOL
user32.InitializeTouchInjection.argtypes = [c_uint32, c_uint32]
user32.InjectTouchInput.restype = wintypes.BOOL
user32.InjectTouchInput.argtypes = [c_uint32, c_void_p]

_HAS_SYNTHETIC = hasattr(user32, "CreateSyntheticPointerDevice") and hasattr(
    user32, "InjectSyntheticPointerInput"
)
if _HAS_SYNTHETIC:
    user32.CreateSyntheticPointerDevice.restype = c_void_p
    user32.CreateSyntheticPointerDevice.argtypes = [c_uint32, c_uint32, c_uint32]
    user32.InjectSyntheticPointerInput.restype = wintypes.BOOL
    user32.InjectSyntheticPointerInput.argtypes = [c_void_p, c_void_p, c_uint32]
    user32.DestroySyntheticPointerDevice.restype = None
    user32.DestroySyntheticPointerDevice.argtypes = [c_void_p]


def _clamp_to_virtual_screen(x: float, y: float) -> tuple[int, int]:
    left, top, vw, vh = _virtual_screen()
    if vw <= 0 or vh <= 0:
        return int(x), int(y)
    px = max(left, min(left + vw - 1, int(round(x))))
    py = max(top, min(top + vh - 1, int(round(y))))
    return px, py


def _build_touch_info(
    frame: int,
    ev,
    win_id: int,
    state_type: str,
    is_primary: bool,
    *,
    legacy: bool = False,
) -> POINTER_TOUCH_INFO:
    px, py = _clamp_to_virtual_screen(ev.x, ev.y)
    ti = POINTER_TOUCH_INFO()
    pi = ti.pointerInfo
    pi.pointerType = PT_TOUCH
    pi.pointerId = win_id
    pi.ptPixelLocation.x = px
    pi.ptPixelLocation.y = py

    # CRITICAL MSDN rule for InjectTouchInput (legacy non-admin API):
    #   - frameId, ptPixelLocationRaw, rcContactRaw MUST be 0
    #   - POINTER_FLAG_PRIMARY and POINTER_FLAG_CONFIDENCE are FORBIDDEN (err=87)!
    # Only InjectSyntheticPointerInput allows frameId / PRIMARY / CONFIDENCE / Raw.
    if legacy:
        if state_type == "down":
            flags = POINTER_FLAG_DOWN | POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT
        elif state_type == "move":
            flags = POINTER_FLAG_UPDATE | POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT
        elif state_type == "up":
            flags = POINTER_FLAG_UP
        elif state_type == "cancel":
            flags = POINTER_FLAG_UP | POINTER_FLAG_CANCELED
        else:
            flags = POINTER_FLAG_UPDATE | POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT
    else:
        pi.frameId = frame
        pi.ptPixelLocationRaw.x = px
        pi.ptPixelLocationRaw.y = py
        flags = POINTER_FLAG_CONFIDENCE
        if is_primary:
            flags |= POINTER_FLAG_PRIMARY
        if state_type == "down":
            flags |= POINTER_FLAG_DOWN | POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT
        elif state_type == "move":
            flags |= POINTER_FLAG_UPDATE | POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT
        elif state_type == "up":
            flags |= POINTER_FLAG_UP
        elif state_type == "cancel":
            flags |= POINTER_FLAG_UP | POINTER_FLAG_CANCELED
        else:
            flags |= POINTER_FLAG_UPDATE | POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT
    pi.pointerFlags = flags

    # Contact rectangle MUST enclose (px, py)
    size = getattr(ev, "size", None)
    half_w = max(2, int(size[0] / 2)) if (size and size[0] > 0) else 4
    half_h = max(2, int(size[1] / 2)) if (size and size[1] > 0) else 4
    ti.rcContact = RECT(px - half_w, py - half_h, px + half_w, py + half_h)
    if not legacy:
        ti.rcContactRaw = RECT(px - half_w, py - half_h, px + half_w, py + half_h)
    ti.touchMask = TOUCH_MASK_CONTACTAREA

    pressure = max(0, min(1024, int(getattr(ev, "pressure", 0.0) * 1024)))
    if pressure > 0:
        ti.pressure = pressure
        ti.touchMask |= TOUCH_MASK_PRESSURE

    orient = int(getattr(ev, "orientation", 0.0)) % 360
    ti.orientation = orient
    ti.touchMask |= TOUCH_MASK_ORIENTATION
    return ti


def _build_pen_info(frame: int, ev, win_id: int) -> POINTER_PEN_INFO:
    px, py = _clamp_to_virtual_screen(ev.x, ev.y)
    ppi = POINTER_PEN_INFO()
    pi = ppi.pointerInfo
    pi.pointerType = PT_PEN
    pi.pointerId = win_id
    pi.frameId = frame
    pi.ptPixelLocation.x = pi.ptPixelLocationRaw.x = px
    pi.ptPixelLocation.y = pi.ptPixelLocationRaw.y = py

    t = getattr(ev, "type", "move")
    if t == "down":
        pi.pointerFlags = POINTER_FLAG_DOWN | POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT
    elif t == "move":
        pi.pointerFlags = POINTER_FLAG_UPDATE | POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT
    elif t == "up":
        pi.pointerFlags = POINTER_FLAG_UP | POINTER_FLAG_INRANGE
    elif t == "cancel":
        pi.pointerFlags = POINTER_FLAG_UP | POINTER_FLAG_CANCELED
    elif t == "hover":
        pi.pointerFlags = POINTER_FLAG_UPDATE | POINTER_FLAG_INRANGE
    else:
        pi.pointerFlags = POINTER_FLAG_UPDATE | POINTER_FLAG_INRANGE

    pen_flags = PEN_FLAG_NONE
    if getattr(ev, "buttons", 0) & 2:
        pen_flags |= PEN_FLAG_BARREL
    if getattr(ev, "tool", "") == "eraser":
        pen_flags |= PEN_FLAG_ERASER | PEN_FLAG_INVERTED
    ppi.penFlags = pen_flags

    ppi.penMask = PEN_MASK_PRESSURE | PEN_MASK_ROTATION | PEN_MASK_TILT_X | PEN_MASK_TILT_Y
    ppi.pressure = max(0, min(1024, int(getattr(ev, "pressure", 0.0) * 1024)))
    ppi.rotation = max(0, min(359, int(getattr(ev, "orientation", 0.0)) % 360))
    ppi.tiltX = max(-90, min(90, int(round(getattr(ev, "tilt_x", 0.0)))))
    ppi.tiltY = max(-90, min(90, int(round(getattr(ev, "tilt_y", 0.0)))))
    return ppi


class PenInjector:
    """Native Windows 11 Touchscreen (PT_TOUCH) & Windows Ink Pen (PT_PEN) injector.

    Uses Win10 1809+/Win11 `CreateSyntheticPointerDevice` + `InjectSyntheticPointerInput`
    for BOTH true multi-touch screen input (finger) AND true Windows Ink stylus (pen/eraser),
    with `InitializeTouchInjection` + `InjectTouchInput` fallback for finger touch.
    """

    MAX_CONTACTS = 10

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._frame_id = 0
        self._touch_dev: int | None = None
        self._pen_dev: int | None = None
        self._legacy_touch_ok = False
        # Active finger state machine: android_id -> (win_id, last_ev)
        self._active_fingers: dict[int, tuple[int, object]] = {}
        self._next_win_id = 1
        self._pen_down = False
        self._mouse_buttons: dict[int, int] = {}
        self._last_uipi_warn = 0.0

        if _HAS_SYNTHETIC:
            h_touch = user32.CreateSyntheticPointerDevice(
                PT_TOUCH, self.MAX_CONTACTS, POINTER_FEEDBACK_DEFAULT
            )
            if h_touch:
                self._touch_dev = h_touch
                log.info("Native Windows synthetic touchscreen device created (PT_TOUCH)")
            else:
                err = ctypes.get_last_error()
                log.info(
                    "CreateSyntheticPointerDevice(PT_TOUCH) unavailable (err=%d, normal without UIAccess/Admin); "
                    "using native InitializeTouchInjection",
                    err,
                )

            h_pen = user32.CreateSyntheticPointerDevice(
                PT_PEN, 1, POINTER_FEEDBACK_DEFAULT
            )
            if h_pen:
                self._pen_dev = h_pen
                log.info("Native Windows Ink synthetic pen device created (PT_PEN)")
            else:
                err = ctypes.get_last_error()
                log.info(
                    "CreateSyntheticPointerDevice(PT_PEN) unavailable (err=%d); "
                    "stylus will fall back to touch injection",
                    err,
                )

        if self._touch_dev is None:
            if user32.InitializeTouchInjection(self.MAX_CONTACTS, POINTER_FEEDBACK_DEFAULT):
                self._legacy_touch_ok = True
                log.info("Legacy InitializeTouchInjection ready (PT_TOUCH)")
            else:
                log.error("InitializeTouchInjection failed (err=%d)", ctypes.get_last_error())

    def close(self) -> None:
        with self._lock:
            if _HAS_SYNTHETIC:
                if self._touch_dev:
                    user32.DestroySyntheticPointerDevice(self._touch_dev)
                    self._touch_dev = None
                if self._pen_dev:
                    user32.DestroySyntheticPointerDevice(self._pen_dev)
                    self._pen_dev = None

    def inject(self, events: list) -> None:
        if not events:
            return
        pen_events, touch_events, mouse_events = [], [], []
        for ev in events:
            tool = getattr(ev, "tool", "")
            if tool in ("pen", "eraser"):
                pen_events.append(ev)
            elif tool in ("finger", "touch"):
                touch_events.append(ev)
            elif tool == "mouse":
                mouse_events.append(ev)

        with self._lock:
            self._frame_id += 1
            frame = self._frame_id
            if touch_events:
                self._inject_fingers(touch_events, frame)
            if pen_events:
                self._inject_pen(pen_events, frame)
            if mouse_events:
                self._inject_mouse(mouse_events)

    # ---- Finger Multi-Touch (Windows Native Touchscreen) --------------------
    def _alloc_win_id(self) -> int:
        used = {wid for wid, _ in self._active_fingers.values()}
        for _ in range(32):
            cand = self._next_win_id
            self._next_win_id = (self._next_win_id % self.MAX_CONTACTS) + 1
            if cand not in used:
                return cand
        return 1

    def _inject_fingers(self, events: list, frame: int) -> None:
        """Reconcile incoming finger events with currently active contacts so
        every Windows touch frame contains a valid, state-consistent contact set."""
        frame_states: dict[int, tuple[int, object, str]] = {}

        # First carry forward existing active contacts as 'move'
        for aid, (wid, prev_ev) in self._active_fingers.items():
            frame_states[aid] = (wid, prev_ev, "move")

        to_remove: list[int] = []
        for ev in events:
            aid = ev.id
            t = getattr(ev, "type", "move")
            if t == "down":
                if aid in self._active_fingers:
                    # Already down -> treat as move to avoid ERROR_INVALID_PARAMETER (87)
                    wid, _ = self._active_fingers[aid]
                    self._active_fingers[aid] = (wid, ev)
                    frame_states[aid] = (wid, ev, "move")
                else:
                    if len(self._active_fingers) >= self.MAX_CONTACTS:
                        continue
                    wid = self._alloc_win_id()
                    self._active_fingers[aid] = (wid, ev)
                    frame_states[aid] = (wid, ev, "down")
            elif t == "move":
                if aid in self._active_fingers:
                    wid, _ = self._active_fingers[aid]
                    self._active_fingers[aid] = (wid, ev)
                    frame_states[aid] = (wid, ev, "move")
                else:
                    # Missed initial down -> synthesize down cleanly
                    if len(self._active_fingers) >= self.MAX_CONTACTS:
                        continue
                    wid = self._alloc_win_id()
                    self._active_fingers[aid] = (wid, ev)
                    frame_states[aid] = (wid, ev, "down")
            elif t in ("up", "cancel"):
                if aid in self._active_fingers:
                    wid, _ = self._active_fingers[aid]
                    frame_states[aid] = (wid, ev, t)
                    to_remove.append(aid)

        if not frame_states:
            return

        # Build Win32 POINTER_TOUCH_INFO structs for all contacts in this frame
        ordered = list(frame_states.values())[: self.MAX_CONTACTS]
        primary_wid = ordered[0][0]
        use_legacy = self._touch_dev is None
        touch_infos = [
            _build_touch_info(frame, ev, wid, st, wid == primary_wid, legacy=use_legacy)
            for wid, ev, st in ordered
        ]

        _mark_injected()
        ok = False
        if self._touch_dev is not None:
            ptis = (POINTER_TYPE_INFO * len(touch_infos))()
            for i, ti in enumerate(touch_infos):
                ptis[i].type = PT_TOUCH
                ptis[i].u.touchInfo = ti
            kernel32.SetLastError(0)
            ok = bool(user32.InjectSyntheticPointerInput(self._touch_dev, byref(ptis), len(touch_infos)))
            if not ok:
                err = ctypes.get_last_error()
                log.warning("InjectSyntheticPointerInput(PT_TOUCH) failed (n=%d, err=%d)",
                            len(touch_infos), err)
                # Reset tracked contacts on state desync so next touch starts clean
                self._active_fingers.clear()
        elif self._legacy_touch_ok:
            arr = (POINTER_TOUCH_INFO * len(touch_infos))(*touch_infos)
            kernel32.SetLastError(0)
            ok = bool(user32.InjectTouchInput(len(touch_infos), byref(arr)))
            if not ok:
                err = ctypes.get_last_error()
                if err == 5:
                    now = time.monotonic()
                    if now - self._last_uipi_warn >= 5.0:
                        self._last_uipi_warn = now
                        log.warning(
                            "InjectTouchInput(PT_TOUCH) blocked by Windows UIPI (err=5): "
                            "run ScreenConnect as Administrator for global/background touch injection"
                        )
                else:
                    log.warning("InjectTouchInput(PT_TOUCH) failed (n=%d, err=%d)",
                                len(touch_infos), err)
                self._active_fingers.clear()

        for aid in to_remove:
            self._active_fingers.pop(aid, None)

    # ---- Stylus (Windows Ink PT_PEN) ----------------------------------------
    def _inject_pen(self, events: list, frame: int) -> None:
        if self._pen_dev is None:
            # Fallback to touch injection if synthetic pen device unavailable
            self._inject_fingers(events, frame)
            return

        for ev in events:
            t = getattr(ev, "type", "move")
            # Normalize pen state transitions so Windows never rejects out-of-order states
            if t == "down" and self._pen_down:
                t = "move"
            elif t == "move" and not self._pen_down:
                t = "down"
            elif t in ("up", "cancel") and not self._pen_down:
                continue

            if t == "down":
                self._pen_down = True
            elif t in ("up", "cancel"):
                self._pen_down = False

            ev_copy = type("_Ev", (), {
                "x": ev.x,
                "y": ev.y,
                "type": t,
                "tool": getattr(ev, "tool", "pen"),
                "pressure": getattr(ev, "pressure", 0.0),
                "tilt_x": getattr(ev, "tilt_x", 0.0),
                "tilt_y": getattr(ev, "tilt_y", 0.0),
                "orientation": getattr(ev, "orientation", 0.0),
                "buttons": getattr(ev, "buttons", 0),
            })()

            pti = POINTER_TYPE_INFO()
            pti.type = PT_PEN
            pti.u.penInfo = _build_pen_info(frame, ev_copy, win_id=1)

            _mark_injected()
            kernel32.SetLastError(0)
            if not user32.InjectSyntheticPointerInput(self._pen_dev, byref(pti), 1):
                err = ctypes.get_last_error()
                log.warning("InjectSyntheticPointerInput(PT_PEN, type=%s) failed (err=%d)", t, err)
                self._pen_down = False

    # ---- Mouse (tool="mouse") -----------------------------------------------
    def _inject_mouse(self, mouse_events: list) -> None:
        for ev in mouse_events:
            buttons = 0 if ev.type == "cancel" else getattr(ev, "buttons", 0)
            prev = self._mouse_buttons.get(ev.id, 0)
            set_bits = buttons & ~prev
            clear_bits = prev & ~buttons
            self._mouse_buttons[ev.id] = buttons
            transitions = (
                [(b, True) for b in (1, 2, 4) if set_bits & b]
                + [(b, False) for b in (1, 2, 4) if clear_bits & b]
            )
            if transitions:
                inputs = [_mouse_move_input(ev.x, ev.y)]
                for bit, down in transitions:
                    flag = _BUTTON_FLAGS[bit][0 if down else 1]
                    inputs.append(
                        INPUT(
                            type=INPUT_MOUSE,
                            u=_INPUTUNION(
                                mi=MOUSEINPUT(dx=0, dy=0, mouseData=0, dwFlags=flag, time=0, dwExtraInfo=None)
                            ),
                        )
                    )
                _send_mouse_inputs(inputs)
            elif ev.type != "up":
                _send_mouse_inputs([_mouse_move_input(ev.x, ev.y)])


def _self_check() -> None:
    """Offline structural & constant sanity check against winuser.h."""
    from types import SimpleNamespace as NS

    assert sizeof(POINTER_INFO) == 96, sizeof(POINTER_INFO)
    assert sizeof(POINTER_TOUCH_INFO) == 144, sizeof(POINTER_TOUCH_INFO)
    assert sizeof(POINTER_PEN_INFO) == 120, sizeof(POINTER_PEN_INFO)
    assert POINTER_FLAG_DOWN == 0x00010000
    assert POINTER_FLAG_UPDATE == 0x00020000
    assert POINTER_FLAG_UP == 0x00040000
    assert POINTER_FLAG_INRANGE == 0x00000002
    assert POINTER_FLAG_INCONTACT == 0x00000004

    ev_touch = NS(id=0, type="down", tool="finger", x=100, y=200, pressure=0.5, orientation=45.0, size=(20, 20))
    ti = _build_touch_info(1, ev_touch, 1, "down", True)
    assert ti.pointerInfo.pointerType == PT_TOUCH
    assert ti.pointerInfo.pointerFlags & POINTER_FLAG_DOWN
    assert ti.pointerInfo.pointerFlags & POINTER_FLAG_INCONTACT
    assert ti.rcContact.left <= ti.pointerInfo.ptPixelLocation.x <= ti.rcContact.right

    ev_pen = NS(id=0, type="down", tool="pen", x=100, y=200, pressure=0.6, tilt_x=-30.0, tilt_y=15.0, orientation=90.0, buttons=2)
    pi = _build_pen_info(1, ev_pen, 1)
    assert pi.pointerInfo.pointerType == PT_PEN
    assert pi.penFlags & PEN_FLAG_BARREL
    assert pi.tiltX == -30 and pi.tiltY == 15
    assert pi.pressure == 614
    print("injector._self_check: ok")
