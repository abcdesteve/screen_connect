"""Shared data models (mirror of docs/PROTOCOL.md)."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Mode(str, Enum):
    SHARE = "share"
    MIRROR = "mirror"
    EXTEND = "extend"
    CLOSED = "closed"   # 4th segment: stop all modes, keep the link


@dataclass(slots=True)
class TouchEvent:
    id: int
    type: str                # down / up / move / cancel / hover (pen hover)
    tool: str                # pen / finger / mouse
    x: float                 # normalized 0..1 over rendered area
    y: float
    pressure: float = 0.0    # 0..1
    tilt_x: float = 0.0      # degrees -90..90
    tilt_y: float = 0.0      # degrees -90..90
    orientation: float = 0.0 # degrees
    buttons: int = 0         # mouse button mask (tool=mouse)
    size: tuple[float, float] | None = None  # finger contact (w,h) px; None = unknown

    def to_wire(self) -> dict:
        wire = {
            "id": self.id, "type": self.type, "tool": self.tool,
            "x": round(self.x, 4), "y": round(self.y, 4),
            "pressure": round(self.pressure, 4),
            "tiltX": round(self.tilt_x, 2), "tiltY": round(self.tilt_y, 2),
            "orientation": round(self.orientation, 2),
            "buttons": self.buttons,
        }
        if self.size is not None:
            wire["size"] = [round(self.size[0]), round(self.size[1])]
        return wire