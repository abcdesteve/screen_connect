"""Virtual display driver wrapper package (Parsec VDD via parsec-vdd Core API).

Provides:
- vdd.py      low-level ctypes binding to the driver IOCTL interface
- device.py   display enumeration / placement / resolution (Win32 display API)
- mode.py     driver preset registry helpers (HKLM\\SOFTWARE\\Parsec\\vdd)
- manager.py  application entry: VirtualDisplaySession (create / keep-alive / remove)
- install.py  one-time driver install from the vendored tools\\vdd package (UAC)

CLI: python -m virtual_display install|info|smoke|create|remove|presets
"""

from .manager import VirtualDisplaySession

__version__ = "0.2.0"

__all__ = ["VirtualDisplaySession"]