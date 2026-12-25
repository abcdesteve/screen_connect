"""adb bridge: detect attached Android devices and set up reverse tunnels.

Auto-run `adb reverse tcp:<port> tcp:<port>` for the attached device so the
tablet can reach the PC by connecting to its own loopback 127.0.0.1:<port>
(pure USB link, no tablet network needed).
"""
from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path

log = logging.getLogger("screenconnect.adb")

_FALLBACK_PATHS = (
    str(Path.home() / "AppData/Local/Android/Sdk/platform-tools/adb.exe"),
    r"C:\platform-tools\adb.exe",
    r"D:\platform-tools\adb.exe",
    r"C:\adb\adb.exe",
)


_adb_cache: str | None = None


def find_adb() -> str | None:
    """Locate the adb executable (PATH first, then common SDK locations).

    The successful path is cached: shutil.which stats every PATH entry and
    can block for a long time when one of them is a dead network share /
    disconnected mapped drive. Callers therefore must NOT run this on the
    GUI thread (the old synchronous startup call hung the whole window
    behind a single unresponsive PATH entry)."""
    global _adb_cache
    if _adb_cache:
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


def _run(args: list[str], timeout: float = 10.0):
    exe = find_adb()
    if not exe:
        log.warning("adb executable not found")
        return None
    try:
        return subprocess.run(
            [exe, *args], capture_output=True, text=True, timeout=timeout)
    except Exception as exc:  # timeout / spawn failure
        log.debug("adb %s failed: %s", args, exc)
        return None


def list_devices() -> list[str]:
    """Serial numbers of attached, authorized devices (state == 'device')."""
    r = _run(["devices"])
    if r is None:
        return []
    serials: list[str] = []
    for line in r.stdout.splitlines()[1:]:
        parts = line.split()
        if len(parts) == 2 and parts[1] == "device":
            serials.append(parts[0])
    return serials


def setup_reverse(serial: str, port: int = 8765) -> bool:
    """Make the tablet's tcp:<port> point back at this PC. Idempotent."""
    r = _run(["-s", serial, "reverse", f"tcp:{port}", f"tcp:{port}"])
    ok = r is not None and r.returncode == 0
    if ok:
        log.info("adb reverse active: %s tcp:%d", serial, port)
    else:
        log.warning("adb reverse failed for %s (USB debugging authorized?)",
                    serial)
    return ok


def remove_reverse(serial: str, port: int = 8765) -> None:
    _run(["-s", serial, "reverse", "--remove", f"tcp:{port}"])
    _run(["-s", serial, "reverse", "--remove-all"])