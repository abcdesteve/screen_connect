"""ADB bridge: USB/Wireless device detection, multi-port reverse tunnels,
port forwarding (for scrcpy-server), file push, and shell key injection.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path

log = logging.getLogger("screenconnect.adb")

_FALLBACK_PATHS = (
    r"D:\Dev\AndroidSDK\platform-tools\adb.exe",
    r"C:\Dev\AndroidSDK\platform-tools\adb.exe",
    r"D:\Apps\AndroidSDK\platform-tools\adb.exe",
    str(Path.home() / "AppData/Local/Android/Sdk/platform-tools/adb.exe"),
    r"C:\platform-tools\adb.exe",
    r"D:\platform-tools\adb.exe",
    r"C:\adb\adb.exe",
)

_adb_cache: str | None = None


def find_adb() -> str | None:
    """Locate adb.exe (ANDROID_HOME, PATH, then common SDK paths)."""
    global _adb_cache
    if _adb_cache and Path(_adb_cache).exists():
        return _adb_cache

    for env_key in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        sdk = os.environ.get(env_key)
        if sdk:
            cand = Path(sdk) / "platform-tools" / "adb.exe"
            if cand.exists():
                _adb_cache = str(cand)
                return _adb_cache

    exe = shutil.which("adb")
    if not exe:
        for candidate in _FALLBACK_PATHS:
            if Path(candidate).exists():
                exe = candidate
                break
    if exe:
        _adb_cache = exe
    return exe


def run_adb(args: list[str], serial: str | None = None,
            timeout: float = 10.0) -> subprocess.CompletedProcess[str] | None:
    exe = find_adb()
    if not exe:
        log.debug("adb executable not found")
        return None
    cmd = [exe]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(args)
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:
        log.debug("adb %s failed: %s", args, exc)
        return None


def list_devices() -> list[str]:
    """Serial numbers of attached, authorized devices (state == 'device')."""
    r = run_adb(["devices"])
    if r is None:
        return []
    serials: list[str] = []
    for line in r.stdout.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            serials.append(parts[0])
    return serials


def connect_wireless(host_port: str) -> bool:
    """Connect to a wireless ADB endpoint (e.g. '192.168.1.50:5555')."""
    r = run_adb(["connect", host_port], timeout=8.0)
    ok = r is not None and r.returncode == 0 and "connected" in (r.stdout or "").lower()
    if ok:
        log.info("wireless adb connected: %s", host_port)
    else:
        log.warning("wireless adb connect failed: %s (%s)", host_port,
                    r.stdout.strip() if r else "no adb")
    return ok


def setup_reverse(serial: str, port: int = 8765) -> bool:
    """Reverse-forward a single TCP port (tablet 127.0.0.1:port -> PC:port)."""
    r = run_adb(["reverse", f"tcp:{port}", f"tcp:{port}"], serial=serial)
    ok = r is not None and r.returncode == 0
    if ok:
        log.debug("adb reverse active: %s tcp:%d", serial, port)
    else:
        log.warning("adb reverse failed for %s tcp:%d", serial, port)
    return ok


def setup_reverse_ports(serial: str, ports: list[int]) -> list[int]:
    """Reverse-forward multiple TCP ports (WS control, RDP, Moonlight HTTP/HTTPS/RTSP)."""
    active: list[int] = []
    for p in ports:
        if p > 0 and setup_reverse(serial, p):
            active.append(p)
    return active


def remove_reverse(serial: str, port: int = 8765) -> None:
    run_adb(["reverse", "--remove", f"tcp:{port}"], serial=serial)


def remove_all_reverse(serial: str) -> None:
    run_adb(["reverse", "--remove-all"], serial=serial)


def setup_forward(serial: str, local_port: int, remote_spec: str) -> bool:
    """Forward PC tcp:<local_port> -> Android <remote_spec> (e.g. localabstract:scrcpy)."""
    r = run_adb(["forward", f"tcp:{local_port}", remote_spec], serial=serial)
    return r is not None and r.returncode == 0


def remove_forward(serial: str, local_port: int) -> None:
    run_adb(["forward", "--remove", f"tcp:{local_port}"], serial=serial)


def push_file(serial: str, local_path: str, remote_path: str) -> bool:
    r = run_adb(["push", local_path, remote_path], serial=serial, timeout=20.0)
    return r is not None and r.returncode == 0


def inject_android_keycode(serial: str, keycode: int) -> bool:
    """Inject a real hardware KeyEvent into Android (drives native Android IME!)."""
    r = run_adb(["shell", "input", "keyevent", str(keycode)], serial=serial, timeout=3.0)
    return r is not None and r.returncode == 0


def get_device_resolution(serial: str) -> tuple[int, int] | None:
    """Query `wm size` over ADB as a fallback."""
    r = run_adb(["shell", "wm", "size"], serial=serial, timeout=4.0)
    if not r or r.returncode != 0:
        return None
    for line in reversed(r.stdout.splitlines()):
        if ":" in line:
            dims = line.split(":", 1)[1].strip()
            if "x" in dims:
                try:
                    w, h = dims.split("x", 1)
                    return int(w), int(h)
                except ValueError:
                    pass
    return None
