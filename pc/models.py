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
