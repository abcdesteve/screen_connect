"""Shared data models for ScreenConnect (PC <-> Android)."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Mode(str, Enum):
    CLOSED = "closed"             # 关闭: stop streaming/vdd/overlays, keep link
    PHONE_MIRROR = "phone_mirror" # 手机镜像: Android screen -> PC always-on-top window + 3 nav keys
    PC_MIRROR = "pc_mirror"       # 电脑镜像: selected PC display -> Android (aspect-fit)
    EXTEND = "extend"             # 拓展: Parsec VDD virtual display -> Android (auto-rotate synced)
    SHARE = "share"               # 共享: Parsec VDD (no full stream) + cursor/IME/floating windows

    @classmethod
    def from_wire(cls, value: str | None) -> "Mode | None":
        if not value:
            return None
        # Backward compatibility with legacy "mirror" string
        if value == "mirror":
            return cls.PC_MIRROR
        for member in cls:
            if member.value == value:
                return member
        return None


class StreamProtocol(str, Enum):
    RDP = "rdp"
    MOONLIGHT = "moonlight"

    @classmethod
    def from_wire(cls, value: str | None) -> "StreamProtocol":
        if value == cls.MOONLIGHT.value:
            return cls.MOONLIGHT
        return cls.RDP


class RdpBackend(str, Enum):
    IRONRDP = "ironrdp"               # Built-in IronRDP server (Win11 Home & Pro, no session lock)
    FREERDP_SHADOW = "freerdp_shadow" # wfreerdp-shadow-cli.exe if installed
    WINDOWS_RDP = "windows_rdp"       # Native Windows TermService (:3389)


class ImeMode(str, Enum):
    ANDROID = "android" # Prefer Android IME (via ADB KeyEvent or ScreenConnectImeService)
    WINDOWS = "windows" # Windows IME with visible floating proxy on primary PC monitor


# ---- Unified Resolution Tiers (360p / 540p / 720p / 1080p / 1440p / 2160p) ----
RESOLUTION_TIERS: tuple[str, ...] = (
    "native",
    "360p",
    "540p",
    "720p",
    "1080p",
    "1440p",
    "2160p",
)
VDD_SAFE_TIERS: tuple[str, ...] = ("720p", "1080p", "1440p", "2160p")

_TIER_PX: dict[str, int] = {
    "native": 0,
    "360p": 360,
    "540p": 540,
    "720p": 720,
    "1080p": 1080,
    "1440p": 1440,
    "2160p": 2160,
}

_ASPECT_RATIOS: dict[str, tuple[int, int]] = {
    "16:9": (16, 9),
    "16:10": (16, 10),
    "4:3": (4, 3),
    "9:16": (9, 16),
}


def tier_short_edge(tier: str | None) -> int:
    """Return short-edge pixel target for a tier string (0 means native/unscaled)."""
    return _TIER_PX.get((tier or "").strip().lower(), 0)


def compute_tier_scale(tier: str | None, ref_w: int, ref_h: int) -> float:
    """Compute downscale factor `0.25..1.0` from a real screen `(ref_w, ref_h)` to `tier`."""
    target = tier_short_edge(tier)
    short = min(ref_w, ref_h)
    if target <= 0 or short <= 0:
        return 1.0
    return max(0.25, min(1.0, target / float(short)))


def compute_tier_dimensions(
    tier: str | None,
    ref_w: int,
    ref_h: int,
    *,
    allow_upscale: bool = False,
    align: int = 8,
) -> tuple[int, int]:
    """Compute `(w, h)` preserving the exact aspect ratio of `(ref_w, ref_h)` at `tier`."""
    if ref_w <= 0 or ref_h <= 0:
        ref_w, ref_h = 1920, 1080
    target = tier_short_edge(tier)
    short = min(ref_w, ref_h)
    if target <= 0 or (not allow_upscale and target >= short):
        w, h = ref_w, ref_h
    else:
        ratio = target / float(short)
        w = int(round(ref_w * ratio))
        h = int(round(ref_h * ratio))
    if align > 1:
        w = max(align, (w // align) * align)
        h = max(align, (h // align) * align)
    return max(240, min(3840, w)), max(240, min(3840, h))


def compute_aspect_dimensions(tier: str | None, aspect: str = "16:9") -> tuple[int, int]:
    """Compute `(w, h)` for a named aspect ratio (`16:9`/`16:10`/`4:3`/`9:16`) at `tier`."""
    aw, ah = _ASPECT_RATIOS.get(aspect, (16, 9))
    target = tier_short_edge(tier) or 1080
    if aw >= ah:
        h = target
        w = int(round(target * aw / ah))
    else:
        w = target
        h = int(round(target * ah / aw))
    w = max(320, min(3840, (w // 8) * 8))
    h = max(320, min(3840, (h // 8) * 8))
    return w, h


@dataclass(slots=True)
class TouchEvent:
    id: int
    type: str                 # down / up / move / cancel / hover
    tool: str                 # pen / eraser / finger / mouse
    x: float                  # normalized 0..1 over rendered area
    y: float
    pressure: float = 0.0     # 0..1
    tilt_x: float = 0.0       # degrees -90..90
    tilt_y: float = 0.0       # degrees -90..90
    orientation: float = 0.0  # degrees
    buttons: int = 0          # mouse button mask (1=left, 2=right, 4=middle)
    size: tuple[float, float] | None = None

    def to_wire(self) -> dict:
        wire = {
            "id": self.id,
            "type": self.type,
            "tool": self.tool,
            "x": round(self.x, 4),
            "y": round(self.y, 4),
            "pressure": round(self.pressure, 4),
            "tiltX": round(self.tilt_x, 2),
            "tiltY": round(self.tilt_y, 2),
            "orientation": round(self.orientation, 2),
            "buttons": self.buttons,
        }
        if self.size is not None:
            wire["size"] = [round(self.size[0], 4), round(self.size[1], 4)]
        return wire


@dataclass(slots=True)
class ShareWindowRect:
    """A PC top-level window's clipped portion intersecting the virtual display."""
    hwnd: int
    title: str
    # Normalized 0..1 coordinates on the virtual display
    nx: float
    ny: float
    nw: float
    nh: float
    # Physical pixel rect of the clipped intersection on virtual desktop
    px: int
    py: int
    pw: int
    ph: int
    # Full window rect on virtual desktop (for crop offset inside PrintWindow)
    win_x: int
    win_y: int
    win_w: int
    win_h: int
    z_order: int = 0
