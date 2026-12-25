"""Input injection into Windows: mouse/keyboard (SendInput),
touch/pen (InjectTouchInput with PT_PEN / PT_TOUCH + POINTER_PEN_INFO).

All coordinates are VIRTUAL-SCREEN physical pixels (DPI-aware; see
set_dpi_aware, called from main()).
"""
from __future__ import annotations

import ctypes
import logging
import threading
import time
from ctypes import (Structure, Union, c_void_p, c_ulong, c_long, byref,
                    sizeof, wintypes)

log = logging.getLogger("screenconnect.input.injector")

user32 = ctypes.WinDLL("user32", use_last_error=True)
shcore = ctypes.WinDLL("shcore", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

# ---------------- injection window (feedback-loop guard) ----------------
# The mouse/keyboard listeners (input/mouse_capture.py, input/
# keyboard_capture.py) filter events during this window: SendInput makes
# the OS re-deliver the events to low-level hooks, and neither boppreh
# lib nor our own capture exposes an INJECTED flag we could check. A
# short window after each injection is "we did that", so we skip it.
_INJECT_LAST = 0.0
_INJECT_GUARD_WINDOW = 0.15  # s
_inject_lock = threading.Lock()


def is_injecting() -> bool:
    """True while recent SendInput output may still be circulating."""
    with _inject_lock:
        return (time.monotonic() - _INJECT_LAST) < _INJECT_GUARD_WINDOW


def _mark_injected() -> None:
    with _inject_lock:
        global _INJECT_LAST
        _INJECT_LAST = time.monotonic()

# ---------------- DPI ----------------
def set_dpi_aware() -> None:
    try:
        shcore.SetProcessDpiAwareness(2)  # PER_MONITOR_AWARE
    except Exception:
        user32.SetProcessDPIAware()


# ---------------- SendInput ----------------
class MOUSEINPUT(Structure):
    _fields_ = [("dx", c_long), ("dy", c_long), ("mouseData", c_ulong),
                ("dwFlags", c_ulong), ("time", c_ulong), ("dwExtraInfo", c_void_p)]


class KEYBDINPUT(Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", c_void_p)]


class HARDWAREINPUT(Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD),
                ("wParamH", wintypes.WORD)]


class _INPUTUNION(Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]

INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0002, 0x0004
MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP = 0x0008, 0x0010
MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP = 0x0020, 0x0040
MOUSEEVENTF_WHEEL = 0x0800
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_SCANCODE = 0x0008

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
    """Holds modifier state so repeated taps don't leave keys stuck."""

    def __init__(self) -> None:
        self._held: dict[int, bool] = {}
        self._lock = threading.Lock()

    def sync_mods(self, down: bool, mods: list[str] | None) -> None:
        for mod in (mods or []):
            vk = MOD_VKS.get(mod)
            if vk is None:
                continue
            should = down
            with self._lock:
                was = self._held.get(vk, False)
            if was != should:
                _send_key(vk, scan=None, down=should)

    def reset(self) -> None:
        with self._lock:
            for vk, was in list(self._held.items()):
                if was:
                    _send_key(vk, scan=None, down=False)
            self._held.clear()


_KEYS = _KeyLock()


def _send_key(vk: int, scan: int | None, down: bool) -> None:
    _mark_injected()
    flags = 0 if down else KEYEVENTF_KEYUP
    ki = KEYBDINPUT(wVk=vk, wScan=scan or 0, dwFlags=flags, time=0,
                    dwExtraInfo=None)
    inp = INPUT(type=INPUT_KEYBOARD, u=_INPUTUNION(ki=ki))
    user32.SendInput(1, byref(inp), sizeof(INPUT))


def send_key(name: str, text: str, down: bool, mods: list[str] | None) -> None:
    _KEYS.sync_mods(down, mods)
    if text and down:
        for ch in text:
            _send_unicode(ch, down=True)
        if name == "Enter":
            _send_key(VK_NAMES["Enter"], scan=None, down=True)
        return
    vk = VK_NAMES.get(name)
    if vk is not None:
        scan = user32.MapVirtualKeyW(vk, 0)
        _send_key(vk, scan=scan, down=down)


def _send_unicode(ch: str, down: bool) -> None:
    _mark_injected()
    flags = 0 if down else KEYEVENTF_KEYUP
    ki = KEYBDINPUT(wVk=0, wScan=ord(ch),
                   dwFlags=KEYEVENTF_UNICODE | flags, time=0, dwExtraInfo=None)
    inp = INPUT(type=INPUT_KEYBOARD, u=_INPUTUNION(ki=ki))
    user32.SendInput(1, byref(inp), sizeof(INPUT))


# ---------------- mouse ----------------
def _virtual_screen() -> tuple[int, int, int, int]:
    return (user32.GetSystemMetrics(76), user32.GetSystemMetrics(77),  # left, top
            user32.GetSystemMetrics(78), user32.GetSystemMetrics(79))  # w, h


def _to_abs(x: float, y: float) -> tuple[int, int]:
    """Virtual-screen physical pixel (x, y) -> SendInput absolute units.

    MOUSEEVENTF_ABSOLUTE normalizes against the virtual screen for a
    DPI-aware process, and the virtual screen can start at a negative
    origin (monitors left of/above the primary), so the origin must be
    subtracted before scaling, not assumed to be (0, 0).
    """
    left, top, vw, vh = _virtual_screen()
    if vw <= 0 or vh <= 0:
        return 0, 0
    nx = int((x - left) * 65535 / vw)
    ny = int((y - top) * 65535 / vh)
    return nx, ny


def _send_mouse_input(inp: INPUT) -> None:
    """One SendInput; check the accepted count (0 on failure) and log the
    Win32 error instead of failing silently."""
    _mark_injected()
    sent = user32.SendInput(1, byref(inp), sizeof(INPUT))
    if sent != 1:
        log.error("SendInput failed: %d/1 accepted (GetLastError=%d)",
                  sent, ctypes.get_last_error())


def send_mouse_motion(x: float, y: float) -> None:
    nx, ny = _to_abs(x, y)
    mi = MOUSEINPUT(dx=nx, dy=ny, mouseData=0,
                    dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE,
                    time=0, dwExtraInfo=None)
    _send_mouse_input(INPUT(type=INPUT_MOUSE, u=_INPUTUNION(mi=mi)))


_BUTTON_FLAGS = {
    1: (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    2: (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
    4: (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
}


def send_mouse_button(x: float, y: float, buttons: int, down: bool) -> None:
    inputs = [_mouse_move_input(x, y)]
    for bit, (down_flag, up_flag) in _BUTTON_FLAGS.items():
        if buttons & bit:
            inputs.append(INPUT(type=INPUT_MOUSE, u=_INPUTUNION(mi=MOUSEINPUT(
                dx=0, dy=0, mouseData=0,
                dwFlags=down_flag if down else up_flag,
                time=0, dwExtraInfo=None))))
    _send_mouse_inputs(inputs)


def send_mouse_wheel(dy: int) -> None:
    mi = MOUSEINPUT(dx=0, dy=0, mouseData=abs(dy) << 16,
                    dwFlags=MOUSEEVENTF_WHEEL, time=0, dwExtraInfo=None)
    _send_mouse_input(INPUT(type=INPUT_MOUSE, u=_INPUTUNION(mi=mi)))


# ---------------- touch / pen ----------------
class POINT(Structure):
    _fields_ = [("x", c_long), ("y", c_long)]


class POINTER_INFO(Structure):
    """Exact winuser.h layout (the swapped/older orders produce contacts
    at (0,0) or ERROR_INVALID_PARAMETER): pointerType, pointerId, frameId,
    pointerFlags, sourceDevice, hwndTarget, ptPixelLocationRaw,
    ptPixelLocation, ptHimetricLocationRaw, ptHimetricLocation, dwTime,
    historyCount, performanceCount, ButtonChangeType, dwKeyMods, pRect."""
    _fields_ = [
        ("pointerType", wintypes.DWORD), ("pointerId", wintypes.UINT),
        ("frameId", wintypes.DWORD), ("pointerFlags", wintypes.DWORD),
        ("sourceDevice", c_void_p), ("hwndTarget", wintypes.HWND),
        ("ptPixelLocationRaw", POINT), ("ptPixelLocation", POINT),
        ("ptHimetricLocationRaw", POINT), ("ptHimetricLocation", POINT),
        ("dwTime", wintypes.DWORD), ("historyCount", wintypes.UINT),
        ("performanceCount", wintypes.UINT), ("ButtonChangeType",
                                              wintypes.DWORD),
        ("dwKeyMods", wintypes.DWORD), ("pRect", c_void_p),
    ]


class POINTER_PEN_INFO(Structure):
    _fields_ = [
        ("pointerInfo", POINTER_INFO),
        ("penFlags", wintypes.UINT),
        ("penStatus", wintypes.UINT),
        ("pressure", wintypes.UINT),     # 0..1024
        ("rotation", wintypes.UINT),     # 0..359
        ("tiltX", wintypes.UINT),        # -90..90 stored unsigned
        ("tiltY", wintypes.UINT),
    ]


class TOUCH_INFO(Structure):
    """Finger contacts (PT_TOUCH) — exact winuser.h layout (9 fields).

    The order after POINTER_INFO matters: touchFlags, touchMask, rcContact,
    rcContactRaw, orientation, pressure. Windows indexes the array at
    sizeof(TOUCH_INFO); any misalignment yields ERROR_INVALID_PARAMETER (87)
    for the whole batch, so this layout must not change casually."""
    _fields_ = [
        ("pointerInfo", POINTER_INFO),
        ("touchFlags", wintypes.UINT),           # reserved, must be 0
        ("touchMask", wintypes.UINT),            # TOUCH_MASK_*
        ("contactAreaLeft", wintypes.UINT),
        ("contactAreaTop", wintypes.UINT),
        ("contactAreaRight", wintypes.UINT),
        ("contactAreaBottom", wintypes.UINT),
        ("contactAreaRawLeft", wintypes.UINT),
        ("contactAreaRawTop", wintypes.UINT),
        ("contactAreaRawRight", wintypes.UINT),
        ("contactAreaRawBottom", wintypes.UINT),
        ("orientation", wintypes.UINT),          # 0..35990 (hundredths)
        ("pressure", wintypes.UINT),             # 0..1024
    ]

PT_TOUCH = 2
PT_PEN = 3

TOUCH_MASK_NONE = 0x00000000
TOUCH_MASK_CONTACTAREA = 0x00000004
TOUCH_MASK_ORIENTATION = 0x00000008
TOUCH_MASK_PRESSURE = 0x00000010

POINTER_FLAG_UPDATE = 0x0001
POINTER_FLAG_DOWN = 0x0002
POINTER_FLAG_UP = 0x0004
POINTER_FLAG_CANCEL = 0x0010
POINTER_FLAG_INCONTACT = 0x00010000
POINTER_FLAG_INRANGE = 0x00020000  # pen hover

PEN_FLAG_PRESSURE = 0x00000001
PEN_FLAG_ROTATION = 0x00000002
PEN_FLAG_TILT_X = 0x00000004
PEN_FLAG_TILT_Y = 0x00000008
PEN_STATUS_PRESSURE = 0x00000001
PEN_STATUS_ROTATION = 0x00000002
PEN_STATUS_TILT_X = 0x00000004
PEN_STATUS_TILT_Y = 0x00000008


class PenInjector:
    """Injects pen/touch via InjectTouchInput (thread-safe: all calls from
    one dedicated thread).

    Tool routing:
      pen / eraser -> PT_PEN + POINTER_PEN_INFO (pressure, tilt, rotation)
      finger       -> PT_TOUCH + TOUCH_INFO (multitouch; Android pointer
                      ids are forwarded verbatim, so contacts stay stable)
      mouse        -> SendInput mouse (buttons bitmap 1/2/4), absolute
                      position on the virtual screen

    Pen barrel button (Android BUTTON_STYLUS_PRIMARY) carries no field in
    POINTER_PEN_INFO, so it is injected as right-button semantics (the
    contact itself stays a pen contact).

    NOTE: tool="eraser" is accepted and injected as a pen contact —
    InjectTouchInput cannot express true eraser semantics (no eraser flag
    exists in the public pointer structs). Android therefore reports the
    eraser end as tool="pen"; this branch exists for wire-protocol
    forward compatibility.
    """

    MAX_CONTACTS = 16   # InitializeTouchInjection capacity
    CHUNK = 16          # max pointers per single InjectTouchInput call

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._frame_id = 0
        self._touch_ready = False
        # per-pointer-id state for button diffing (mouse mask / pen barrel)
        self._mouse_buttons: dict[int, int] = {}
        self._pen_barrel: dict[int, int] = {}
        # InjectTouchInput degrades to mouse injection when the touch stack
        # rejects synthetic contacts (observed on some Windows builds where
        # every InjectTouchInput call fails with 87). Once tripped, all
        # touch/pen contacts become absolute mouse moves + left button, so
        # input keeps flowing; real multi-touch is lost but the app stays
        # usable — the same tradeoff Windows Tablet PC Input Services
        # fallbacks use.
        self._touch_failures = 0
        self._mouse_fallback = False
        # per-pointer-id left-button state for the degraded fallback path
        self._fallback_down: dict[int, bool] = {}
        if user32.InitializeTouchInjection(self.MAX_CONTACTS, 1):  # POINTER_FEEDBACK_DEFAULT
            self._touch_ready = True
        else:
            log.error("InitializeTouchInjection failed (GetLastError=%d): "
                      "touch/pen injection disabled", ctypes.get_last_error())
            self._mouse_fallback = True

    def inject(self, events: list) -> None:
        """events: list[TouchEvent] with physical-pixel coords already resolved.

        Pen and finger contacts travel through different pointer types
        (PT_PEN + POINTER_PEN_INFO vs PT_TOUCH + TOUCH_INFO), so the batch is
        split by tool: one InjectTouchInput call per non-empty group, sharing
        the same frame number, chunked to <= MAX_CONTACTS pointers per call
        (the protocol allows up to 32 events per message). Mouse-tool events
        go through SendInput instead. Unknown tools are skipped."""
        if not events:
            return
        pen_events, touch_events, mouse_events, ignored = _split_touch_events(events)
        if ignored:
            log.debug("skipping %d touch event(s) with unsupported tool", ignored)
        if not pen_events and not touch_events and not mouse_events:
            return
        with self._lock:
            self._frame_id += 1
            frame = self._frame_id
            if pen_events:
                self._inject_touch(pen_events, frame, PT_PEN,
                                   POINTER_PEN_INFO, _pen_info)
                self._emit_barrel(pen_events)
            if touch_events:
                self._inject_touch(touch_events, frame, PT_TOUCH,
                                   TOUCH_INFO, _touch_info)
            if mouse_events:
                self._emit_mouse(mouse_events)
        _reap_pointer_ids(events)

    # ---- internals ---------------------------------------------------------
    def _inject_touch(self, events: list, frame: int, pointer_type: int,
                      struct_type, info_fn) -> None:
        """Chunked InjectTouchInput: Windows accepts at most MAX_CONTACTS
        pointers per call, and oversized arrays fail with
        ERROR_INVALID_PARAMETER (87) — which would silently drop the whole
        batch if unchecked.

        When the touch stack rejects synthetic contacts (some Windows
        builds fail every call with 87), the batch is re-emitted as mouse
        input so the tablet keeps working; see _mouse_fallback_inject."""
        if not self._touch_ready:
            log.debug("touch injection unavailable "
                      "(InitializeTouchInjection failed)")
            return
        if self._mouse_fallback:
            self._mouse_fallback_inject(events)
            return
        for start in range(0, len(events), self.CHUNK):
            chunk = events[start:start + self.CHUNK]
            infos = [info_fn(frame, ev) for ev in chunk]
            arr = (struct_type * len(infos))(*infos)
            # Real error code: plain WinDLL functions never refresh
            # ctypes' cached last error, so the old log could print a
            # stale code from an unrelated earlier call. Rebind with
            # use_last_error=True and clear before the call.
            kernel32.SetLastError(0)
            sent = user32.InjectTouchInput(len(infos), byref(arr))
            if sent != len(infos):
                self._touch_failures += 1
                log.error("InjectTouchInput(type=%d) failed: %d/%d contacts "
                          "accepted (GetLastError=%d)", pointer_type, sent,
                          len(infos), ctypes.get_last_error())
                if self._touch_failures >= 3:
                    self._mouse_fallback = True
                    log.warning("touch injection rejected 3 consecutive "
                                "batches (last error 87); falling back to "
                                "mouse injection")
                # keep the batch alive: re-emit as mouse input
                self._mouse_fallback_inject(chunk)
        # touch stack accepted something this frame: the rejection streak
        # is over (a mid-session failure is transient; a persistent one
        # re-trips the threshold on the next frame)
        if self._touch_failures and any(ev.type != "cancel"
                                       for ev in events):
            self._touch_failures = 0

    def _mouse_fallback_inject(self, events: list) -> None:
        """Degraded injection: contacts become cursor move + left button.

        One pointer at a time (the first active contact drives the cursor);
        per-pointer left-button state keeps downs/ups paired so a lost UP
        never sticks the button down. Pressure/pen semantics are gone —
        this exists to keep the app usable when the touch stack is dead."""
        inputs: list[INPUT] = []
        for ev in events:
            t = getattr(ev, "type", "")
            prev_down = self._fallback_down.get(ev.id, False)
            if t == "down":
                self._fallback_down[ev.id] = True
                inputs.append(_mouse_move_input(ev.x, ev.y))
                inputs.append(INPUT(type=INPUT_MOUSE, u=_INPUTUNION(mi=MOUSEINPUT(
                    dx=0, dy=0, mouseData=0, dwFlags=MOUSEEVENTF_LEFTDOWN,
                    time=0, dwExtraInfo=None))))
            elif t == "move":
                if prev_down:
                    inputs.append(_mouse_move_input(ev.x, ev.y))
                elif not self._fallback_down:
                    # hover-like move without contact: still move the cursor
                    inputs.append(_mouse_move_input(ev.x, ev.y))
            elif t in ("up", "cancel"):
                if prev_down:
                    inputs.append(INPUT(type=INPUT_MOUSE, u=_INPUTUNION(mi=MOUSEINPUT(
                        dx=0, dy=0, mouseData=0, dwFlags=MOUSEEVENTF_LEFTUP,
                        time=0, dwExtraInfo=None))))
                self._fallback_down.pop(ev.id, None)
        if inputs:
            _send_mouse_inputs(inputs)

    def _emit_barrel(self, pen_events: list) -> None:
        """Pen barrel button -> right-button semantics. POINTER_PEN_INFO has
        no barrel field, so the button is injected as a mouse right button at
        the pen tip; state is diffed per pointer id so press/release pairs are
        emitted exactly once."""
        for ev in pen_events:
            if ev.type in ("up", "cancel"):
                want = 0
            else:
                want = 2 if (getattr(ev, "buttons", 0) & 2) else 0
            prev = self._pen_barrel.get(ev.id, 0)
            if want == prev:
                continue
            self._pen_barrel[ev.id] = want
            self._send_mouse_inputs(
                _mouse_button_inputs(ev.x, ev.y, [(2, want != 0)]))

    def _emit_mouse(self, mouse_events: list) -> None:
        """tool=mouse: cursor move + button bitmap (1/2/4) via SendInput.
        Transitions are diffed per pointer id; a pure move still moves the
        cursor; cancel releases everything."""
        for ev in mouse_events:
            buttons = 0 if ev.type == "cancel" else getattr(ev, "buttons", 0)
            trans = _mouse_transitions(ev.id, buttons)
            if trans:
                self._send_mouse_inputs(
                    _mouse_button_inputs(ev.x, ev.y, trans))
            elif ev.type != "up":
                self._send_mouse_inputs([_mouse_move_input(ev.x, ev.y)])

    @staticmethod
    def _flags(ev) -> int:
        t = getattr(ev, "type", "")
        if t == "down":
            return (POINTER_FLAG_DOWN | POINTER_FLAG_INRANGE |
                    POINTER_FLAG_INCONTACT)
        if t == "move":
            return (POINTER_FLAG_UPDATE | POINTER_FLAG_INCONTACT)
        if t == "up":
            return POINTER_FLAG_UP
        if t == "cancel":
            return POINTER_FLAG_CANCEL
        if t == "hover":
            # pen above the surface: position update, no contact
            return (POINTER_FLAG_UPDATE | POINTER_FLAG_INRANGE)
        return POINTER_FLAG_UPDATE


def _mouse_transitions(pid: int, buttons: int) -> list[tuple[int, bool]]:
    """Diff a button mask against the last known state for this pointer id.

    Returns [(bit, down), ...] downs before ups; empty when unchanged."""
    prev = _MOUSE_BUTTON_STATE.get(pid, 0)
    set_bits = buttons & ~prev
    clear_bits = prev & ~buttons
    _MOUSE_BUTTON_STATE[pid] = buttons
    return ([(bit, True) for bit in (1, 2, 4) if set_bits & bit]
            + [(bit, False) for bit in (1, 2, 4) if clear_bits & bit])


# pointer id -> last button mask (module-level: shared across PenInjector
# instances; single injector exists per app anyway)
_MOUSE_BUTTON_STATE: dict[int, int] = {}


def _mouse_move_input(x: float, y: float) -> INPUT:
    nx, ny = _to_abs(x, y)
    return INPUT(type=INPUT_MOUSE, u=_INPUTUNION(mi=MOUSEINPUT(
        dx=nx, dy=ny, mouseData=0,
        dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE,
        time=0, dwExtraInfo=None)))


def _mouse_button_inputs(x: float, y: float,
                         transitions: list[tuple[int, bool]]) -> list[INPUT]:
    """Cursor move followed by button down/up transitions (one batch)."""
    inputs = [_mouse_move_input(x, y)]
    for bit, down in transitions:
        flag = _BUTTON_FLAGS[bit][0 if down else 1]
        inputs.append(INPUT(type=INPUT_MOUSE, u=_INPUTUNION(mi=MOUSEINPUT(
            dx=0, dy=0, mouseData=0, dwFlags=flag,
            time=0, dwExtraInfo=None))))
    return inputs


def _send_mouse_inputs(inputs: list[INPUT]) -> None:
    """One SendInput for a whole mouse batch; check the accepted count and
    log the Win32 error instead of failing silently."""
    if not inputs:
        return
    _mark_injected()
    arr = (INPUT * len(inputs))(*inputs)
    sent = user32.SendInput(len(inputs), byref(arr), sizeof(INPUT))
    if sent != len(inputs):
        log.error("SendInput failed: %d/%d mouse inputs accepted "
                  "(GetLastError=%d)", sent, len(inputs),
                  ctypes.get_last_error())


def _split_touch_events(events: list) -> tuple[list, list, list, int]:
    """(pen, finger, mouse, ignored) partition so pen/finger contacts get
    their own InjectTouchInput array (pointer types must not be mixed in
    one call) and mouse-tool events are routed to SendInput. tool="eraser"
    is accepted as pen — see PenInjector docstring for the limitation."""
    pen, touch, mouse, ignored = [], [], [], 0
    for ev in events:
        tool = getattr(ev, "tool", None)
        if tool in ("pen", "eraser"):
            pen.append(ev)
        elif tool == "finger":
            touch.append(ev)
        elif tool == "mouse":
            mouse.append(ev)
        else:
            ignored += 1
    return pen, touch, mouse, ignored


def _pointer_info(frame: int, ev, pointer_type: int) -> POINTER_INFO:
    pi = POINTER_INFO()
    pi.pointerType = pointer_type
    pi.pointerId = _win_pointer_id(ev.id)
    pi.frameId = frame
    pi.pointerFlags = PenInjector._flags(ev)
    # Windows reads ptPixelLocationRaw or ptPixelLocation depending on the
    # caller; set both so the contact lands at the right spot either way.
    pi.ptPixelLocationRaw.x = pi.ptPixelLocation.x = int(ev.x)
    pi.ptPixelLocationRaw.y = pi.ptPixelLocation.y = int(ev.y)
    pi.dwTime = 0
    pi.historyCount = 1
    pi.performanceCount = 0
    return pi


# Android pointer ids start at 0; Windows tracks contacts by pointerId, and
# id 0 is not guaranteed to be accepted by every touch stack. Map android
# ids to non-zero win ids (1 upward), injective per active contact, evicted
# when no active contact references the id anymore.
_pointer_id_lock = threading.Lock()
_pointer_id_map: dict[int, int] = {}


def _win_pointer_id(android_id: int) -> int:
    with _pointer_id_lock:
        wid = _pointer_id_map.get(android_id)
        if wid is None:
            wid = 1 + (max(_pointer_id_map.values(), default=0))
            _pointer_id_map[android_id] = wid
        return wid


def _reap_pointer_ids(events: list) -> None:
    """Drop win-id mappings whose android id has no active contact."""
    active = {ev.id for ev in events
             if getattr(ev, "type", "") not in ("up", "cancel")}
    with _pointer_id_lock:
        for aid in [a for a in _pointer_id_map if a not in active]:
            del _pointer_id_map[aid]


def _pen_info(frame: int, ev) -> POINTER_PEN_INFO:
    """PT_PEN pointer: pressure + signed tilt + barrel rotation."""
    pressure = max(0, min(1024, int(getattr(ev, "pressure", 0.0) * 1024)))
    tilt_x = max(-90, min(90, int(getattr(ev, "tilt_x", 0.0))))
    tilt_y = max(-90, min(90, int(getattr(ev, "tilt_y", 0.0))))
    rotation = max(0, min(359, int(getattr(ev, "orientation", 0.0))))
    ppi = POINTER_PEN_INFO()
    ppi.pointerInfo = _pointer_info(frame, ev, PT_PEN)
    ppi.penFlags = (PEN_FLAG_PRESSURE | PEN_FLAG_TILT_X | PEN_FLAG_TILT_Y |
                    PEN_FLAG_ROTATION)
    ppi.penStatus = (PEN_STATUS_PRESSURE | PEN_STATUS_TILT_X |
                     PEN_STATUS_TILT_Y | PEN_STATUS_ROTATION)
    ppi.pressure = pressure
    ppi.tiltX = tilt_x  # stored unsigned; negative values keep their sign
    ppi.tiltY = tilt_y
    ppi.rotation = rotation
    return ppi


def _touch_info(frame: int, ev) -> TOUCH_INFO:
    """PT_TOUCH finger contact.

    Contact area (finger size) is requested when the tablet reports a size:
    real finger rectangles make hit-testing behave (e.g. precise selection);
    a missing size degrades gracefully to a point contact (touchMask=0).

    Mask rules (all violations yield ERROR_INVALID_PARAMETER 87 for the
    whole batch):
      - ACCESSIBILITY (size/rotation only) must never be set via injection
        (reserved for the system), so rcContact is always full-physical
        rcContactRaw-like pixels: we report identical values.
      - pressure 0 with TOUCH_MASK_PRESSURE is valid for touch (unlike pen);
        a genuine finger press reports > 0, so set the mask whenever
        pressure > 0 AND orientation > 0 implies ORENTATION mask etc.
      - orientation mask only when a real (non-zero) angle is reported.
    """
    pressure = max(0, min(1024, int(getattr(ev, "pressure", 0.0) * 1024)))
    orientation = int(getattr(ev, "orientation", 0.0))
    if orientation < 0:
        orientation = 0
    size = getattr(ev, "size", None)  # (width, height) physical px, optional
    ti = TOUCH_INFO()
    ti.pointerInfo = _pointer_info(frame, ev, PT_TOUCH)
    mask = 0
    if size and size[0] > 0 and size[1] > 0:
        l, t = int(size[0]), int(size[1])
        r, b = l, t
        ti.contactAreaLeft = int(max(0, int(getattr(ev, "x", 0)) - l // 2))
        ti.contactAreaTop = int(max(0, int(getattr(ev, "y", 0)) - t // 2))
        ti.contactAreaRight = int(min(0xFFFFFFFF, int(getattr(ev, "x", 0)) + r // 2))
        ti.contactAreaBottom = int(min(0xFFFFFFFF, int(getattr(ev, "y", 0)) + b // 2))
        # raw == logical for injected contacts (no system scaling)
        ti.contactAreaRawLeft = ti.contactAreaLeft
        ti.contactAreaRawTop = ti.contactAreaTop
        ti.contactAreaRawRight = ti.contactAreaRight
        ti.contactAreaRawBottom = ti.contactAreaBottom
        mask |= TOUCH_MASK_CONTACTAREA
    if pressure > 0:
        ti.pressure = pressure
        mask |= TOUCH_MASK_PRESSURE
    if 0 < orientation < 36000:
        ti.orientation = orientation * 100  # hundredths of a degree
        mask |= TOUCH_MASK_ORIENTATION
    ti.touchMask = mask
    return ti


def _self_check() -> None:
    """Offline sanity check: builds structures from synthetic events and
    verifies grouping, type/flags and clamping. Never calls InjectTouchInput,
    so it is safe to run in CI."""
    from types import SimpleNamespace as NS

    def ev(tool: str, etype: str, pressure=0.5, tilt_x=0.0,
           tilt_y=0.0, orientation=0.0) -> NS:
        return NS(id=7, type=etype, tool=tool, x=12.5, y=34.5, pressure=pressure,
                  tilt_x=tilt_x, tilt_y=tilt_y, orientation=orientation,
                  buttons=0)

    # grouping: pen / finger / mouse / unknown
    pen, touch, mouse, ignored = _split_touch_events(
        [ev("pen", "down"), ev("finger", "down"), ev("mouse", "move"),
         ev("eraser", "down"), ev("weird", "down")])
    assert len(pen) == 2 and len(touch) == 1 and len(mouse) == 1 \
        and ignored == 1, (pen, touch, mouse, ignored)
    assert pen[1].tool == "eraser"   # eraser rides the pen batch

    # mouse button transitions (diff per pointer id)
    _MOUSE_BUTTON_STATE.clear()
    assert _mouse_transitions(3, 0) == []
    assert _mouse_transitions(3, 5) == [(1, True), (4, True)]
    assert _mouse_transitions(3, 6) == [(2, True), (1, False)]
    assert _mouse_transitions(3, 0) == [(2, False), (4, False)]
    assert _mouse_transitions(3, 0) == []          # idempotent on repeat
    assert _mouse_transitions(4, 2) == [(2, True)]  # state is per pointer id

    # mouse INPUT batch: move first, then downs, then ups
    inputs = _mouse_button_inputs(10.0, 20.0, [(2, True), (1, False)])
    assert inputs[0].u.mi.dwFlags & MOUSEEVENTF_ABSOLUTE
    assert inputs[1].u.mi.dwFlags == MOUSEEVENTF_RIGHTDOWN
    assert inputs[2].u.mi.dwFlags == MOUSEEVENTF_LEFTUP

    # absolute normalization stays inside the virtual screen
    left, top, vw, vh = _virtual_screen()
    x, y = _to_abs(0.0, 0.0)
    assert (x, y) == (0, 0)
    if vw > 0 and vh > 0:
        assert _to_abs(float(vw), float(vh)) == (65535, 65535)

    # chunking: protocol allows 32 events per message, Windows accepts 16
    assert PenInjector.CHUNK == 16 and PenInjector.MAX_CONTACTS == 16

    # pen structure (android ids are remapped to non-zero win ids)
    _pointer_id_map.clear()
    ppi = _pen_info(42, ev("pen", "down", pressure=0.6, tilt_x=-45.0,
                           tilt_y=30.0, orientation=359.9))
    assert ppi.pointerInfo.pointerType == PT_PEN
    assert ppi.pointerInfo.pointerId == 1 and ppi.pointerInfo.frameId == 42
    assert _pointer_info(43, ev("pen", "move"), PT_PEN).pointerId == 1  # stable
    other = _pointer_info(43, NS(id=9, type="move", tool="pen",
                                x=1, y=2, pressure=0, tilt_x=0,
                                tilt_y=0, orientation=0, buttons=0),
                          PT_PEN)
    assert other.pointerId == 2  # second contact gets id 2
    assert ppi.pointerInfo.pointerFlags == (POINTER_FLAG_DOWN |
                                            POINTER_FLAG_INRANGE |
                                            POINTER_FLAG_INCONTACT)
    assert ppi.pressure == 614
    assert ppi.tiltX == (-45 & 0xFFFFFFFF) and ppi.tiltY == 30  # sign kept
    assert ppi.rotation == 359                            # clamped 0..359
    assert ppi.penFlags == (PEN_FLAG_PRESSURE | PEN_FLAG_TILT_X |
                            PEN_FLAG_TILT_Y | PEN_FLAG_ROTATION)
    assert ppi.penStatus == (PEN_STATUS_PRESSURE | PEN_STATUS_TILT_X |
                             PEN_STATUS_TILT_Y | PEN_STATUS_ROTATION)

    # hover flags
    hover = ev("pen", "hover", pressure=0.0)
    assert PenInjector._flags(hover) == (POINTER_FLAG_UPDATE | POINTER_FLAG_INRANGE)
    hpi = _pointer_info(1, hover, PT_PEN)
    assert hpi.pointerFlags == (POINTER_FLAG_UPDATE | POINTER_FLAG_INRANGE)

    # touch structure
    ti = _touch_info(99, ev("finger", "move", pressure=0.75))
    assert ti.pointerInfo.pointerType == PT_TOUCH
    assert ti.touchMask == TOUCH_MASK_PRESSURE
    assert ti.pressure == 768
    assert ti.pointerInfo.pointerFlags == (POINTER_FLAG_UPDATE |
                                           POINTER_FLAG_INCONTACT)

    # down carries INRANGE too (pointer starts in range of the digitizer)
    down_ev = ev("finger", "down")
    assert PenInjector._flags(down_ev) == (POINTER_FLAG_DOWN |
                                           POINTER_FLAG_INRANGE |
                                           POINTER_FLAG_INCONTACT)

    # sized finger: contact area + pressure + orientation masks
    sized = NS(id=8, type="down", tool="finger", x=100, y=200,
               pressure=0.5, orientation=45.0, size=(20, 30),
               buttons=0, tilt_x=0.0, tilt_y=0.0)
    ti2 = _touch_info(1, sized)
    assert ti2.touchMask == (TOUCH_MASK_CONTACTAREA | TOUCH_MASK_PRESSURE |
                             TOUCH_MASK_ORIENTATION)
    assert ti2.contactAreaLeft == 90 and ti2.contactAreaTop == 185
    assert ti2.contactAreaRight == 110 and ti2.contactAreaBottom == 215
    assert ti2.contactAreaRawLeft == ti2.contactAreaLeft  # raw == logical
    assert ti2.pressure == 512
    assert ti2.orientation == 4500  # hundredths of a degree
    assert ti2.touchFlags == 0
    # unsized finger: no contact-area mask, point contact only
    bare = _touch_info(1, ev("finger", "down", pressure=0.25))
    assert bare.touchMask == TOUCH_MASK_PRESSURE

    # clamping extremes
    hi = _pen_info(1, ev("pen", "down", pressure=1.5, tilt_x=120.0,
                         tilt_y=-120.0, orientation=400.0))
    assert (hi.pressure, hi.tiltX, hi.tiltY & 0xFFFFFFFF,
            hi.rotation) == (1024, 90, (-90 & 0xFFFFFFFF), 359)
    lo = _touch_info(1, ev("finger", "down", pressure=-1.0))
    assert lo.pressure == 0

    # layout sanity: both structs share the leading POINTER_INFO bytes
    assert sizeof(TOUCH_INFO) == 144, sizeof(TOUCH_INFO)
    assert TOUCH_INFO.touchFlags.offset == sizeof(POINTER_INFO)
    assert TOUCH_INFO.touchMask.offset == sizeof(POINTER_INFO) + 4
    assert TOUCH_INFO.pressure.offset == sizeof(TOUCH_INFO) - 4

    print("injector._self_check: ok")