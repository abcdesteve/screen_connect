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


import threading


class _AdbShellKeyPipe:
    """Persistent `adb -s <serial> shell` pipe for low-latency (<15ms) hardware key injection."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._serial: str = ""
        self._proc: subprocess.Popen | None = None

    def send_shell(self, serial: str, cmd_line: str) -> bool:
        exe = find_adb()
        if not exe or not serial:
            return False
        with self._lock:
            if self._proc is None or self._proc.poll() is not None or self._serial != serial:
                self._close_locked()
                try:
                    self._proc = subprocess.Popen(
                        [exe, "-s", serial, "shell"],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        text=True,
                        bufsize=1,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    self._serial = serial
                except Exception as exc:
                    log.debug("adb shell pipe open failed: %s", exc)
                    self._proc = None
                    return False
            try:
                assert self._proc.stdin is not None
                self._proc.stdin.write(cmd_line.rstrip("\n") + "\n")
                self._proc.stdin.flush()
                return True
            except Exception as exc:
                log.debug("adb shell pipe write failed: %s", exc)
                self._close_locked()
                return False

    def send_keycode(self, serial: str, keycode: int) -> bool:
        return self.send_shell(serial, f"input keyevent {int(keycode)}")

    def _close_locked(self) -> None:
        proc, self._proc = self._proc, None
        self._serial = ""
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass


_KEY_PIPE = _AdbShellKeyPipe()


def inject_android_keycode(serial: str, keycode: int) -> bool:
    """Inject a real hardware KeyEvent into Android (drives native Android IME!)."""
    return _KEY_PIPE.send_keycode(serial, keycode)


def inject_android_tap(serial: str, x: int, y: int) -> bool:
    """Inject an ADB `input tap` fallback when AccessibilityService is temporarily unbound."""
    return _KEY_PIPE.send_shell(serial, f"input tap {int(x)} {int(y)}")


def inject_android_swipe(serial: str, x0: int, y0: int, x1: int, y1: int, duration_ms: int = 180) -> bool:
    """Inject an ADB `input swipe` fallback (drag / long-press) over the persistent shell pipe."""
    dur = max(60, min(2000, int(duration_ms)))
    return _KEY_PIPE.send_shell(
        serial, f"input swipe {int(x0)} {int(y0)} {int(x1)} {int(y1)} {dur}"
    )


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


_LAUNCHER_PACKAGES = frozenset({
    "com.hihonor.android.launcher",
    "com.huawei.android.launcher",
    "com.android.launcher",
    "com.android.launcher3",
    "com.google.android.apps.nexuslauncher",
    "com.miui.home",
    "com.oppo.launcher",
    "com.coloros.launcher",
    "com.bbk.launcher2",
    "com.sec.android.app.launcher",
    "com.oneplus.launcher",
    "com.android.systemui",
})


def get_foreground_package(serial: str) -> str | None:
    """Detect the current foreground Android app package on physical Display 0.

    Returns the package name (e.g. 'com.tencent.mm'), or None if the phone is
    currently on the home launcher / lockscreen or ADB query fails.
    """
    import re

    if not serial:
        return None

    # 1. Primary: `dumpsys activity activities` — inspect Display #0 section first
    r = run_adb(["shell", "dumpsys", "activity", "activities"], serial=serial, timeout=5.0)
    if r and r.stdout:
        text = r.stdout
        # Extract Display #0 block if multi-display output is present
        disp0 = text
        m_d0 = re.search(r"Display #0\b(.*?)(?:Display #[1-9]\d*\b|\Z)", text, re.S)
        if m_d0:
            disp0 = m_d0.group(1)
        for pat in (
            r"topResumedActivity=ActivityRecord\{[^\s]+\s+\w+\s+([A-Za-z0-9_.]+)/",
            r"mResumedActivity:\s*ActivityRecord\{[^\s]+\s+\w+\s+([A-Za-z0-9_.]+)/",
            r"ResumedActivity:\s*ActivityRecord\{[^\s]+\s+\w+\s+([A-Za-z0-9_.]+)/",
            r"mFocusedApp=ActivityRecord\{[^\s]+\s+\w+\s+([A-Za-z0-9_.]+)/",
        ):
            for chunk in (disp0, text):
                m = re.search(pat, chunk)
                if m:
                    pkg = m.group(1).strip()
                    if pkg and pkg not in _LAUNCHER_PACKAGES:
                        return pkg
                    if pkg in _LAUNCHER_PACKAGES and chunk is disp0:
                        return None

    # 2. Fallback: `dumpsys window displays` (mCurrentFocus on Display 0)
    r2 = run_adb(["shell", "dumpsys", "window", "displays"], serial=serial, timeout=4.0)
    if r2 and r2.stdout:
        for pat in (
            r"mCurrentFocus=Window\{[^\}]+\s+([A-Za-z0-9_.]+)/",
            r"mFocusedApp=ActivityRecord\{[^\s]+\s+\w+\s+([A-Za-z0-9_.]+)/",
        ):
            m = re.search(pat, r2.stdout)
            if m:
                pkg = m.group(1).strip()
                if pkg and pkg not in _LAUNCHER_PACKAGES:
                    return pkg
    return None
