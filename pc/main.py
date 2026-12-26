"""ScreenConnect PC entry point.

Boot sequence:
  1. Enable Per-Monitor-V2 DPI awareness BEFORE creating QApplication so Win32
     monitor rects, DXGI capture, and pointer injection all share physical px.
  2. Configure console + rotating file logging (`pc/logs/pc.log`).
  3. Launch the Fluent UI main window and system tray icon.
"""
from __future__ import annotations

import sys

from logging_util import setup_logging


def main() -> None:
    """Initialize DPI awareness, logging, Fluent UI window, and Qt event loop."""
    from input.injector import set_dpi_aware
    set_dpi_aware()
    log = setup_logging()
    log.info("ScreenConnect PC starting")

    from PySide6.QtWidgets import QApplication
    from qfluentwidgets import Theme, setTheme
    from tray import Tray
    from ui import MainWindow

    app = QApplication(sys.argv)
    setTheme(Theme.AUTO)
    win = MainWindow()
    tray = Tray(win.show_window, win.quit_app)
    win.attach_tray(tray)
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
