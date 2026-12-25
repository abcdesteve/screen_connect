"""Share-mode secondary window: a borderless always-on-top window parked on
the physical tablet area (user maps tablet position in the UI), showing a
black backdrop. Keyboard focus switches to this window when the cursor
enters its rect, and to the PC when it leaves (via the global mouse hook).

The window itself never renders video in v1 (the tablet keeps showing the
Android desktop); it exists to claim focus so that the tablet's touch/pen
events are delivered to it and converted to Windows cursor input.
"""
from __future__ import annotations

import logging

from PySide6.QtCore import Qt, QRect
from PySide6.QtWidgets import QWidget

log = logging.getLogger("screenconnect.display")


class SecondaryWindow(QWidget):
    def __init__(self) -> None:
        super().__init__(None, Qt.WindowType.FramelessWindowHint |
                         Qt.WindowType.WindowStaysOnTopHint |
                         Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
        self.setStyleSheet("background-color: rgba(0,0,0,60);")
        self.resize(200, 320)
        self.move(1200, 0)
        self._active = False

    def set_rect(self, x: int, y: int, w: int, h: int) -> None:
        self.setGeometry(QRect(x, y, w, h))
        if self.isVisible():
            self.activateWindow()

    def set_active(self, active: bool) -> None:
        if active == self._active:
            return
        self._active = active
        if active:
            self.activateWindow()
            self.setFocus()
        else:
            self.setFocus(Qt.FocusReason.OtherFocusReason)
        log.debug("focus %s", "tablet" if active else "pc")