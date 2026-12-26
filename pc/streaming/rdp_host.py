"""RDP Host Manager (PC -> Android streaming via standard RDP protocol).

Supports three real RDP server backends:
  1. `ironrdp` (default): Built-in `tools/screenconnect-rdp-server.exe`
     (Rust ironrdp-server). Streams ANY chosen monitor rect (physical monitor
     or Parsec VDD virtual screen) WITHOUT locking the Windows desktop, works
     on Win11 Home & Pro, supports dynamic resize/rotation via stdin JSON,
     and tunnels cleanly over `adb reverse tcp:3390 tcp:3390`!
  2. `freerdp_shadow`: `wfreerdp-shadow-cli.exe` (FreeRDP Shadow Server) if
     installed / configured in settings.
  3. `windows_rdp`: Native Windows Terminal Services (`TermService` on :3389).
"""
from __future__ import annotations

import json
import logging
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

from config import Settings
from models import RdpBackend

log = logging.getLogger("screenconnect.streaming.rdp")

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = REPO_ROOT / "tools"


class RdpHostManager:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._active_rect: tuple[int, int, int, int] = (0, 0, 1920, 1080)
        self._active_port: int = settings.rdp_port
        self._active_backend: str = settings.rdp_backend

    # ---- binary discovery ---------------------------------------------------
    @staticmethod
    def find_ironrdp_binary() -> Path | None:
        candidates = [
            TOOLS_DIR / "screenconnect-rdp-server.exe",
            REPO_ROOT / "pc" / "rdp_server" / "target" / "release" / "screenconnect-rdp-server.exe",
        ]
        for p in candidates:
            if p.exists():
                return p
        return None

    def find_freerdp_shadow(self) -> Path | None:
        if self._settings.freerdp_shadow_path:
            p = Path(self._settings.freerdp_shadow_path)
            if p.exists():
                return p
        for cand in [
            TOOLS_DIR / "freerdp" / "wfreerdp-shadow-cli.exe",
            TOOLS_DIR / "wfreerdp-shadow-cli.exe",
        ]:
            if cand.exists():
                return cand
        found = shutil.which("wfreerdp-shadow-cli")
        return Path(found) if found else None

    @staticmethod
    def is_windows_rdp_listening() -> bool:
        try:
            with socket.create_connection(("127.0.0.1", 3389), timeout=0.5):
                return True
        except OSError:
            return False

    def detect_status(self) -> dict:
        return {
            "ironrdp": str(self.find_ironrdp_binary() or ""),
            "freerdp_shadow": str(self.find_freerdp_shadow() or ""),
            "windows_rdp": self.is_windows_rdp_listening(),
            "running": self.is_running,
            "port": self._active_port,
            "backend": self._active_backend,
        }

    @property
    def is_running(self) -> bool:
        if self._active_backend == RdpBackend.WINDOWS_RDP.value:
            return self.is_windows_rdp_listening()
        return self._proc is not None and self._proc.poll() is None

    @property
    def port(self) -> int:
        return 3389 if self._settings.rdp_backend == RdpBackend.WINDOWS_RDP.value else self._settings.rdp_port

    # ---- lifecycle ----------------------------------------------------------
    def start(self, rect: tuple[int, int, int, int], monitor_index: int = 0) -> dict:
        """Start the configured RDP server for `rect=(x, y, w, h)`.

        Returns stream metadata dictionary to send to the Android client.
        """
        with self._lock:
            self._stop_locked()
            self._active_rect = rect
            x, y, w, h = rect
            backend = self._settings.rdp_backend
            self._active_backend = backend

            if backend == RdpBackend.WINDOWS_RDP.value:
                self._active_port = 3389
                if not self.is_windows_rdp_listening():
                    raise RuntimeError(
                        "Windows 原生 RDP (3389) 未启用。请改用内置 IronRDP Server，"
                        "或在 Windows 设置 → 系统 → 远程桌面 中启用（仅 Win11 专业版支持）。"
                    )
                log.info("RDP host using Windows native TermService on :3389")
                return self._stream_info(w, h)

            if backend == RdpBackend.FREERDP_SHADOW.value:
                exe = self.find_freerdp_shadow()
                if exe is None:
                    log.warning("wfreerdp-shadow-cli.exe not found; falling back to ironrdp")
                    backend = RdpBackend.IRONRDP.value
                    self._active_backend = backend
                else:
                    self._active_port = self._settings.rdp_port
                    cmd = [
                        str(exe),
                        f"/port:{self._active_port}",
                        f"/monitors:{monitor_index}",
                        "-auth",
                        "+may-interact",
                    ]
                    self._spawn(cmd, "freerdp-shadow")
                    return self._stream_info(w, h)

            # Default: built-in IronRDP Server
            exe = self.find_ironrdp_binary()
            if exe is None:
                raise RuntimeError(
                    "内置 IronRDP Server (tools/screenconnect-rdp-server.exe) 未编译或缺失。"
                )
            self._active_port = self._settings.rdp_port
            cmd = [
                str(exe),
                "--bind", "0.0.0.0",
                "--port", str(self._active_port),
                "--x", str(x),
                "--y", str(y),
                "--width", str(w),
                "--height", str(h),
                "--fps", str(max(10, min(120, self._settings.fps))),
                "--bitrate-kbps", str(max(1000, min(80000, self._settings.bitrate_kbps))),
                "--scale", f"{max(0.25, min(1.0, self._settings.scale)):.2f}",
                "--codec", self._settings.codec or "h264",
                "--username", self._settings.rdp_username or "screenconnect",
                "--password", self._settings.rdp_password or "screenconnect",
            ]
            self._spawn(cmd, "ironrdp-server")
            self._wait_listening(self._active_port, timeout=4.0)
            return self._stream_info(w, h)

    def update_rect(self, rect: tuple[int, int, int, int]) -> bool:
        """Dynamically update capture rectangle / resolution (e.g. on Android rotation!)."""
        with self._lock:
            self._active_rect = rect
            if self._proc is None or self._proc.poll() is not None:
                return False
            if self._active_backend == RdpBackend.IRONRDP.value and self._proc.stdin:
                x, y, w, h = rect
                msg = json.dumps({"cmd": "set_rect", "x": x, "y": y, "w": w, "h": h}) + "\n"
                try:
                    self._proc.stdin.write(msg)
                    self._proc.stdin.flush()
                    log.info("RDP host rect updated dynamically -> (%d,%d) %dx%d", x, y, w, h)
                    return True
                except OSError as exc:
                    log.warning("RDP dynamic rect update failed: %s", exc)
            return False

    def update_stream_params(
        self,
        fps: int | None = None,
        bitrate_kbps: int | None = None,
        scale: float | None = None,
    ) -> bool:
        """Hot-update IronRDP FPS / bitrate / scale via stdin JSON without restarting."""
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                return False
            if self._active_backend != RdpBackend.IRONRDP.value or not self._proc.stdin:
                return False
            cmds: list[dict] = []
            if fps is not None:
                cmds.append({"cmd": "set_fps", "fps": max(10, min(120, int(fps)))})
            if bitrate_kbps is not None:
                cmds.append({"cmd": "set_bitrate", "bitrate_kbps": max(1000, min(80000, int(bitrate_kbps)))})
            if scale is not None:
                cmds.append({"cmd": "set_scale", "scale": round(max(0.25, min(1.0, float(scale))), 2)})
            if not cmds:
                return True
            try:
                for c in cmds:
                    self._proc.stdin.write(json.dumps(c) + "\n")
                self._proc.stdin.flush()
                log.info("RDP host stream params hot-updated: %s", cmds)
                return True
            except OSError as exc:
                log.warning("RDP hot param update failed: %s", exc)
                return False

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()

    # ---- internals ----------------------------------------------------------
    def _spawn(self, cmd: list[str], label: str) -> None:
        log.info("Starting %s: %s", label, " ".join(cmd))
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        threading.Thread(
            target=self._drain_logs, args=(self._proc, label),
            daemon=True, name=f"{label}-log",
        ).start()

    @staticmethod
    def _drain_logs(proc: subprocess.Popen, label: str) -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.rstrip()
            if line:
                log.info("[%s] %s", label, line)

    @staticmethod
    def _wait_listening(port: int, timeout: float = 4.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                    return
            except OSError:
                time.sleep(0.1)
        log.warning("RDP server port %d did not respond within %.1fs", port, timeout)

    def _stop_locked(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=2.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            log.info("RDP server stopped")

    def _stream_info(self, w: int, h: int) -> dict:
        return {
            "protocol": "rdp",
            "backend": self._active_backend,
            "port": self._active_port,
            "username": self._settings.rdp_username or "screenconnect",
            "password": self._settings.rdp_password or "screenconnect",
            "w": w,
            "h": h,
            "fps": self._settings.fps,
            "bitrateKbps": self._settings.bitrate_kbps,
            "codec": self._settings.codec,
        }
