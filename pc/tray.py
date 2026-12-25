"""Application-level system tray icon.

Created once in main.py — independent of any window (Windows tray icons
belong to the application, not a window). Right-click offers 「显示窗口」/
「退出」; double-click shows the window. The window's X only hides it.
"""
from __future__ import annotations

from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import QMenu, QSystemTrayIcon
from qfluentwidgets import FluentIcon, Theme


class Tray(QSystemTrayIcon):
    def __init__(self, on_show, on_quit) -> None:
        # Windows tray (Shell_NotifyIcon) needs a raster icon: the SVG-backed
        # QIcon that works for the title bar often fails to render here, in
        # an accent color visible on both light and dark taskbars.
        super().__init__()
        icon = QIcon(FluentIcon.CONNECT.icon(Theme.AUTO, "#0078D4").pixmap(32, 32))
        self.setIcon(icon)
        self.setToolTip("ScreenConnect")

        self.menu = QMenu()
        act_show = QAction("显示窗口", self.menu)
        act_show.triggered.connect(on_show)
        act_quit = QAction("退出", self.menu)
        act_quit.triggered.connect(on_quit)
        self.menu.addAction(act_show)
        self.menu.addAction(act_quit)
        self.setContextMenu(self.menu)

        self.activated.connect(self._on_activated)
        self._on_show = on_show
        self.show()

    def _on_activated(self, reason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self._on_show()


    def is_visible(self) -> bool:
        return self.isVisible()

    def notify(self, title: str, message: str, ms: int = 3000) -> None:
        self.showMessage(title, message,
                               QSystemTrayIcon.MessageIcon.Information, ms)