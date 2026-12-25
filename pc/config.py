"""User settings (encoded/decode config to Android)."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Settings:
    fps: int = 60
    bitrate_kbps: int = 8000
    preset: str = "fast"        # libx265 preset / p-level
    scale: float = 1.0          # capture scale 0.25..1.0
    auto_reconnect: bool = True
    tablet_ip: str = ""         # manual override, empty = discover
    tablet_port: int = 8765
    # extend mode: the VDD virtual display the tablet drives
    extend_w: int = 2560
    extend_h: int = 1600
    extend_hz: int = 60