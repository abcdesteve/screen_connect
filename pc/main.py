"""ScreenConnect PC entry point.

Flow: DPI-aware -> logging -> QApplication (Fluent theme) -> MainWindow.

Missing optional deps (windows-capture) degrade gracefully to gdigrab.
"""
from __future__ import annotations

import sys

from logging_util import setup_logging


if __name__ == "__main__":
    # Per-monitor DPI awareness MUST be set before QApplication / any
    # window: capture code (DXGI DDA frames + gdigrab BitBlt + monitor
    # rects) assumes physical-pixel coordinates, which only hold for a
    # DPI-aware process. Without it GetSystemMetrics(78/79) and
    # EnumDisplayMonitors return LOGICAL pixels while DXGI frames stay
    # physical -> extend-mode capture crops the wrong region (black).
    from input.injector import set_dpi_aware
    set_dpi_aware()
    log = setup_logging()
    log.info("ScreenConnect PC starting")

    from PySide6.QtWidgets import QApplication
    from PySide6.QtGui import QIcon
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
