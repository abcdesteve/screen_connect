"""Parsec VDD driver: detect / install / uninstall.

The installer is vendored at <project root>\\tools\\parsec-vdd-*.exe (official
Parsec build, GPLv3). Detection reads the driver state via SetupDi/CfgMgr32;
install runs the exe with /S elevated (UAC, user-initiated only); uninstall
deletes the driver package via pnputil. Nothing here runs automatically --
the UI card calls these on button clicks.
"""

from __future__ import annotations

import ctypes
import glob
import logging
import os
import subprocess

from . import vdd

log = logging.getLogger("screenconnect.virtual_display.install")

TOOLS_DIR_NAME = "tools"


def _project_root() -> str:
    # pc/virtual_display/install.py -> screen_connect project root (2 levels up)
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _tools_dir() -> str:
    return os.path.join(_project_root(), TOOLS_DIR_NAME)


def _version_key(path: str):
    """Parse 'parsec-vdd-<A.B.C...>.exe' into a comparable tuple."""
    import re
    m = re.search(r"parsec-vdd-(\d+(?:\.\d+)*)\.exe$", os.path.basename(path))
    if not m:
        return (0,)
    return tuple(int(x) for x in m.group(1).split("."))


def find_installer() -> str | None:
    """Locate the vendored parsec-vdd installer exe in tools/ (any version;
    highest wins)."""
    matches = glob.glob(os.path.join(_tools_dir(), "parsec-vdd-*.exe"))
    return max(matches, key=_version_key) if matches else None


def detect() -> dict:
    """Driver state for the UI card: {'installed': bool, 'version': str,
    'installer': str | None}."""
    installed = vdd._driver.status() == vdd.DEVICE_OK
    version = ""
    if installed:
        try:
            if vdd._driver.open():
                version = vdd._driver.version()
        except Exception:
            version = ""
    return {"installed": installed, "version": version,
            "installer": find_installer()}


def _run_elevated(cmd: list[str]) -> subprocess.Popen:
    """Run cmd elevated via ShellExecuteW 'runas' (UAC prompt)."""
    exe, rest = cmd[0], cmd[1:]
    ret = ctypes.windll.shell32.ShellExecuteW(
        None, "runas", exe, subprocess.list2cmdline(rest), None, 1)
    if ret <= 32:
        raise OSError(f"elevation failed (code {ret})")
    log.info("elevated: %s", " ".join(cmd))
    # elevated child is detached; nothing to wait on
    return subprocess.Popen(rest if rest else [], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=0x00000008)


def install() -> None:
    """Install the driver. User-initiated only: elevates and runs the
    vendored installer silently (/S)."""
    installer = find_installer()
    if not installer:
        raise FileNotFoundError(
            f"vendored installer not found: put parsec-vdd-*.exe into "
            f"{_tools_dir()}")
    log.info("installing driver: %s /S", installer)
    _run_elevated([installer, "/S"])


def uninstall() -> None:
    """Uninstall the driver: elevated pnputil deletes the driver package
    (removes the Root\\Parsec\\VDA device along with it)."""
    ps = r"""
$ErrorActionPreference = 'Stop'
$d = Get-CimInstance Win32_PnPSignedDriver |
    Where-Object { $_.DeviceName -like '*Parsec Virtual Display Adapter*' }
if (-not $d) { Write-Error 'driver not found'; exit 1 }
$inf = @($d)[0].InfName
if (-not $inf) { Write-Error 'no inf name'; exit 1 }
pnputil /delete-driver $inf /uninstall /force
"""
    cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps]
    _run_elevated(cmd)
    log.info("driver package deleted (inf %r)", "n/a (elevated)")