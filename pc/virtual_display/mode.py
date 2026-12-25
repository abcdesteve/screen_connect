r"""Driver preset registry helpers (HKLM\SOFTWARE\Parsec\vdd).

Parsec VDD reads custom modes at adapter init from up to five slot keys:

    HKLM\SOFTWARE\Parsec\vdd\<0..4>
        w   (REG_DWORD)   width
        h   (REG_DWORD)   height
        hz  (REG_DWORD)   refresh rate

Slots must be written BEFORE displays are added (session startup ordering:
custom resolutions registered first, then displays are created). Reading
works unelevated; writing requires admin (run the installer script or an
elevated shell).

Without registry presets the driver still exposes its built-in preset list
(~28 modes incl. 1080p/1440p/4K @ 24..240Hz; default 1920x1080@60), so
registry presets are optional.
"""

from __future__ import annotations

import logging
import winreg

log = logging.getLogger("screenconnect.virtual_display.mode")

_VDD_REGISTRY_PATH = r"SOFTWARE\Parsec\vdd"  # HKLM subtree for custom modes
MAX_SLOTS = 5  # driver parses slots 0..4; more requires patching mm.dll


class _Reg:
    """winreg wrapper holding the module-level handles for HKLM\\SOFTWARE\\Parsec\\vdd."""

    def __init__(self) -> None:
        self._hkey = None

    def open(self, writable: bool):
        """Open HKLM\\SOFTWARE\\Parsec\\vdd; when writable the key (and any
        missing parents such as SOFTWARE\\Parsec) is CREATED, so a fresh
        install no longer fails with ERROR_FILE_NOT_FOUND (2)."""
        access = winreg.KEY_WRITE if writable else winreg.KEY_READ
        try:
            if writable:
                self._hkey = winreg.CreateKey(
                    winreg.HKEY_LOCAL_MACHINE, _VDD_REGISTRY_PATH)
            else:
                self._hkey = winreg.OpenKey(
                    winreg.HKEY_LOCAL_MACHINE, _VDD_REGISTRY_PATH, 0, access)
        except OSError as e:
            if writable:
                raise OSError(
                    "写入注册表预设需要管理员权限"
                    f"（{_VDD_REGISTRY_PATH}，winerror={e.winerror}）") from e
            return None
        return self._hkey

    def open_slot(self, hkey, slot: int, writable: bool = False):
        """Open (or create) a slot key like ...\\vdd\\3. Returns a handle or
        None when the slot does not exist (read mode)."""
        access = winreg.KEY_WRITE if writable else winreg.KEY_READ
        try:
            if writable:
                return winreg.CreateKey(hkey, str(slot))
            return winreg.OpenKey(hkey, str(slot), 0, access)
        except OSError:
            if writable:
                # never swallow write failures: the caller must see the
                # permission error (elevation flow depends on it)
                raise
            return None

    def query_dword(self, hkey, name: str):
        try:
            value, typ = winreg.QueryValueEx(hkey, name)
        except OSError:
            return None
        if typ != winreg.REG_DWORD:
            log.warning("value %r is type %s, expected REG_DWORD", name, typ)
            return None
        return value

    def set_dword(self, hkey, name: str, data: int) -> None:
        winreg.SetValueEx(hkey, name, 0, winreg.REG_DWORD, data)

    def close(self, hkey) -> None:
        if hkey is not None:
            winreg.CloseKey(hkey)


_reg = _Reg()


def list_presets() -> list[dict]:
    """[{index, width, height, hz}] for every slot holding a complete mode."""
    presets: list[dict] = []
    try:
        hkey = _reg.open(writable=False)
    except OSError:
        return presets  # not installed / no presets yet
    try:
        for slot in range(MAX_SLOTS):
            sub = _reg.open_slot(hkey, slot)
            if not sub:
                continue
            try:
                w = _reg.query_dword(sub, "w")
                h = _reg.query_dword(sub, "h")
                hz = _reg.query_dword(sub, "hz")
                if w and h and hz:
                    presets.append({"index": slot, "width": w, "height": h,
                                    "hz": hz})
            finally:
                _reg.close(sub)
    finally:
        _reg.close(hkey)
    return presets


def add_preset(index: int, width: int, height: int, hz: int) -> None:
    """Write slot `index` (0..4) as three REG_DWORD values. Requires admin."""
    if not 0 <= index < MAX_SLOTS:
        raise ValueError(f"preset slot must be 0..{MAX_SLOTS - 1}")
    hkey = _reg.open(writable=True)
    try:
        sub = _reg.open_slot(hkey, index, writable=True)
        try:
            _reg.set_dword(sub, "w", width)
            _reg.set_dword(sub, "h", height)
            _reg.set_dword(sub, "hz", hz)
        finally:
            _reg.close(sub)
    finally:
        _reg.close(hkey)
    log.info("Preset %d: %dx%d@%dHz registered", index, width, height, hz)