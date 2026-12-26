"""Persistent user settings for ScreenConnect PC."""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path

from models import ImeMode, RdpBackend, StreamProtocol

log = logging.getLogger("screenconnect.config")

SETTINGS_PATH = Path(__file__).resolve().parent / "settings.json"


@dataclass
class Settings:
    # ---- Dual streaming protocol (RDP / Moonlight) ----
    protocol: str = StreamProtocol.RDP.value      # "rdp" | "moonlight"
    codec: str = "hevc"                           # "hevc" | "h264" | "av1"
    fps: int = 60
    bitrate_kbps: int = 12000                     # 1000..80000 kbps
    resolution_tier: str = "native"               # native | 360p | 540p | 720p | 1080p | 1440p | 2160p
    scale: float = 1.0                            # derived from resolution_tier + source screen
    preset: str = "fast"

    # ---- RDP settings ----
    rdp_backend: str = RdpBackend.IRONRDP.value   # "ironrdp" | "freerdp_shadow" | "windows_rdp"
    rdp_port: int = 3390                          # 3390 for IronRDP/FreeRDP-shadow; 3389 for native
    rdp_username: str = "screenconnect"
    rdp_password: str = "screenconnect"
    freerdp_shadow_path: str = ""                 # optional path to wfreerdp-shadow-cli.exe

    # ---- Moonlight (Sunshine / Apollo) settings ----
    moonlight_host_path: str = ""                 # auto-detected or portable tools/sunshine/sunshine.exe
    moonlight_http_port: int = 47989
    moonlight_https_port: int = 47984
    moonlight_web_port: int = 47990
    moonlight_username: str = "screenconnect"
    moonlight_password: str = "screenconnect123"
    moonlight_app_name: str = "Desktop"

    # ---- Phone Mirror (scrcpy + Android native MediaProjection + App Continuity) ----
    phone_mirror_source: str = "auto"             # "auto" | "scrcpy" | "android_cast" | "app_cast"
    phone_mirror_resolution: str = "1080p"        # native | 360p | 540p | 720p | 1080p | 1440p | 2160p
    phone_mirror_bitrate_mbps: int = 8
    phone_mirror_max_fps: int = 60
    phone_mirror_max_size: int = 1920
    phone_mirror_always_on_top: bool = True

    # ---- Single-App Continuity (Android Virtual Display via scrcpy new_display) ----
    app_cast_package: str = ""                    # target package (empty = virtual desktop launcher)
    app_cast_label: str = ""                      # display name for UI
    app_cast_tablet_mode: bool = False            # independent toggle: custom aspect / tablet sw600dp
    app_cast_resolution: str = "1080p"            # 360p | 540p | 720p | 1080p | 1440p | 2160p
    app_cast_aspect: str = "16:9"                 # 16:9 | 16:10 | 4:3 | 9:16
    app_cast_force_relaunch: bool = True          # '+' prefix so app adopts new display density/orientation

    # ---- Share Mode & IME settings ----
    ime_mode: str = ImeMode.ANDROID.value         # "android" | "windows"
    share_window_fps: int = 24                    # FPS for floating Windows app overlays in share mode
    share_window_quality: int = 75                # JPEG quality for floating overlays

    # ---- Connection & Virtual Display ----
    auto_reconnect: bool = True
    tablet_ip: str = ""
    tablet_port: int = 8765
    extend_resolution: str = "1080p"              # 720p | 1080p | 1440p | 2160p (safe VDD fallback)
    extend_w: int = 1920
    extend_h: int = 1080
    extend_hz: int = 60

    def to_wire_params(self) -> dict:
        """Settings subset synchronized with the Android client."""
        return {
            "protocol": self.protocol,
            "codec": self.codec,
            "fps": self.fps,
            "bitrateKbps": self.bitrate_kbps,
            "resolutionTier": self.resolution_tier,
            "scale": self.scale,
            "rdpPort": 3389 if self.rdp_backend == RdpBackend.WINDOWS_RDP.value else self.rdp_port,
            "rdpBackend": self.rdp_backend,
            "moonlightHttpPort": self.moonlight_http_port,
            "moonlightHttpsPort": self.moonlight_https_port,
            "imeMode": self.ime_mode,
            "phoneMirrorSource": self.phone_mirror_source,
        }

    def apply_wire_params(self, data: dict) -> bool:
        """Apply streaming parameters updated from Android; returns True if changed."""
        changed = False
        mapping = {
            "protocol": ("protocol", str),
            "codec": ("codec", str),
            "fps": ("fps", int),
            "bitrateKbps": ("bitrate_kbps", int),
            "resolutionTier": ("resolution_tier", str),
            "scale": ("scale", float),
            "imeMode": ("ime_mode", str),
            "rdpBackend": ("rdp_backend", str),
            "phoneMirrorSource": ("phone_mirror_source", str),
        }
        for wire_key, (attr, cast) in mapping.items():
            if wire_key in data and data[wire_key] is not None:
                try:
                    val = cast(data[wire_key])
                    if getattr(self, attr) != val:
                        setattr(self, attr, val)
                        changed = True
                except (TypeError, ValueError):
                    pass
        if changed:
            self.save()
        return changed

    def save(self, path: Path = SETTINGS_PATH) -> None:
        try:
            path.write_text(
                json.dumps(asdict(self), indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception as exc:
            log.warning("Failed to save settings: %s", exc)

    @classmethod
    def load(cls, path: Path = SETTINGS_PATH) -> "Settings":
        s = cls()
        if not path.exists():
            return s
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            for k, v in raw.items():
                if hasattr(s, k):
                    setattr(s, k, v)
        except Exception as exc:
            log.warning("Failed to load settings (%s); using defaults", exc)
        return s
