"""Visible Windows IME Proxy Bar for Share Mode (PC primary monitor).

When the user selects Windows-side IME (`ime_mode == "windows"`) in Share Mode,
Windows' native Chinese IME candidate popup MUST appear on the visible physical
PC monitor — NEVER on the invisible virtual display!
This lightweight floating window anchors at the bottom-center of the PC's
primary monitor whenever focus is on an Android text field, captures full
Windows IME composition/commit text, and forwards committed Chinese text
directly to Android.
"""
from __future__ import annotations

import logging
from typing import Callable

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QGuiApplication, QKeyEvent
from PySide6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QWidget

log = logging.getLogger("screenconnect.ui.ime_proxy")


class _ImeLineEdit(QLineEdit):
    special_key = Signal(str)

    def keyPressEvent(self, ev: QKeyEvent) -> None:
        if ev.key() == Qt.Key.Key_Backspace and not self.text():
            self.special_key.emit("Backspace")
            return
        if ev.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not self.text():
            self.special_key.emit("Enter")
            return
        if ev.key() == Qt.Key.Key_Escape:
            self.special_key.emit("Escape")
            return
        super().keyPressEvent(ev)


class WindowsImeProxyWindow(QWidget):
    """Compact always-on-top IME bar anchored on the PC's primary visible monitor."""

    def __init__(
        self,
        on_commit_text: Callable[[str], None],
        on_special_key: Callable[[str], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._on_commit = on_commit_text
        self._on_special = on_special_key

        self.setWindowFlags(
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
        self.setFixedSize(460, 48)
        self.setStyleSheet(
            "QWidget { background: #202020; border: 1px solid #0078d4; border-radius: 10px; }"
            "QLabel { color: #8ab4f8; font-size: 12px; font-weight: 600; border: none; }"
            "QLineEdit { background: #2d2d2d; color: #ffffff; border: 1px solid #444; "
            "border-radius: 6px; padding: 4px 10px; font-size: 14px; }"
        )

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 6, 12, 6)
        layout.setSpacing(8)
        layout.addWidget(QLabel("安卓输入中 (Win IME)", self))

        self._edit = _ImeLineEdit(self)
        self._edit.setPlaceholderText("在此输入中文/英文，自动上屏到安卓端…")
        self._edit.textEdited.connect(self._on_text_edited)
        self._edit.returnPressed.connect(self._on_return)
        self._edit.special_key.connect(self._on_special)
        layout.addWidget(self._edit, 1)

    def show_on_primary_monitor(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            x = geo.x() + (geo.width() - self.width()) // 2
            y = geo.y() + geo.height() - self.height() - 48
            self.move(x, y)
        self.show()
        self.raise_()
        self.activateWindow()
        self._edit.setFocus()

    def hide_proxy(self) -> None:
        self._edit.clear()
        self.hide()

    def _on_text_edited(self, text: str) -> None:
        # Qt fires textEdited ONLY for committed text (not pre-edit IME composition!)
        if text:
            self._on_commit(text)
            self._edit.blockSignals(True)
            self._edit.clear()
            self._edit.blockSignals(False)

    def _on_return(self) -> None:
        txt = self._edit.text()
        if txt:
            self._on_commit(txt)
            self._edit.clear()
        self._on_special("Enter")
