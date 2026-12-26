"""Top-center Windows IME Floating Bar for Share Mode (no auto focus stealing).

Design guarantees:
  1. Anchors at the TOP-CENTER of the PC primary monitor and displays the live
     text of the currently focused Android EditText (synced via Accessibility).
  2. NEVER steals focus from active Windows foreground apps automatically:
     shown with `WA_ShowWithoutActivating` when Android focuses an input box.
  3. Only takes keyboard focus when the user explicitly clicks the input box
     (necessary so Windows TSF/IMM32 anchors 3rd-party pinyin IME candidates
     right at the floating bar), and restores the previous Windows foreground
     window (`SetForegroundWindow`) on Escape or hide.
  4. Fully compatible with 3rd-party Chinese pinyin IMEs (Sogou / WeChat /
     Microsoft Pinyin / Rime): pre-edit composition candidates are NEVER sent
     to Android; ONLY committed text (`QInputMethodEvent.commitString()`) is
     forwarded, and the field is cleared asynchronously after composition ends.
"""
from __future__ import annotations

import ctypes
import logging
from typing import Callable

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication, QInputMethodEvent, QKeyEvent
from PySide6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget

log = logging.getLogger("screenconnect.ui.ime_proxy")

_user32 = ctypes.windll.user32


class _ImeLineEdit(QLineEdit):
    """QLineEdit with explicit IME pre-edit/commit separation for 3rd-party pinyin IMEs."""

    committed = Signal(str)
    special_key = Signal(str)
    clicked_to_focus = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._composing = False

    def mousePressEvent(self, ev) -> None:
        self.clicked_to_focus.emit()
        super().mousePressEvent(ev)

    def inputMethodEvent(self, ev: QInputMethodEvent) -> None:
        preedit = ev.preeditString() or ""
        commit = ev.commitString() or ""
        self._composing = bool(preedit)
        super().inputMethodEvent(ev)
        # Forward ONLY final committed text (never candidate pre-edit strings!)
        if commit:
            self.committed.emit(commit)
        if not self._composing and self.text():
            # Clear asynchronously AFTER TSF finishes its current event cycle
            QTimer.singleShot(0, self._safe_clear)

    def keyPressEvent(self, ev: QKeyEvent) -> None:
        # While IME candidate box is open, let the IME own every key (Space/Enter/Backspace/1-9)
        if self._composing:
            super().keyPressEvent(ev)
            return

        key = ev.key()
        if key == Qt.Key.Key_Backspace:
            if not self.text():
                self.special_key.emit("Backspace")
                return
        elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if self.text():
                self.committed.emit(self.text())
                QTimer.singleShot(0, self._safe_clear)
            self.special_key.emit("Enter")
            return
        elif key == Qt.Key.Key_Escape:
            self.special_key.emit("Escape")
            return
        elif key in (
            Qt.Key.Key_Left,
            Qt.Key.Key_Right,
            Qt.Key.Key_Up,
            Qt.Key.Key_Down,
            Qt.Key.Key_Tab,
        ):
            name = {
                Qt.Key.Key_Left: "ArrowLeft",
                Qt.Key.Key_Right: "ArrowRight",
                Qt.Key.Key_Up: "ArrowUp",
                Qt.Key.Key_Down: "ArrowDown",
                Qt.Key.Key_Tab: "Tab",
            }[key]
            self.special_key.emit(name)
            return

        # Direct ASCII / symbol input when no IME composition is active
        txt = ev.text()
        mods = ev.modifiers()
        if (
            txt
            and txt.isprintable()
            and not (mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier))
        ):
            self.committed.emit(txt)
            return

        super().keyPressEvent(ev)

    def _safe_clear(self) -> None:
        if not self._composing and self.text():
            self.blockSignals(True)
            self.clear()
            self.blockSignals(False)


class WindowsImeProxyWindow(QWidget):
    """Top-center floating Android-text preview & on-demand Win IME bar."""

    def __init__(
        self,
        on_commit_text: Callable[[str], None],
        on_special_key: Callable[[str], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._on_commit = on_commit_text
        self._on_special = on_special_key
        self._prev_hwnd: int = 0
        self._android_text: str = ""

        self.setWindowFlags(
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        # CRITICAL: show without stealing focus from active Windows apps!
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFixedWidth(520)
        self.setStyleSheet(
            "QWidget#ImeRoot { background: #1f1f1f; border: 1px solid #0078d4; border-radius: 10px; }"
            "QLabel#TitleLbl { color: #8ab4f8; font-size: 11px; font-weight: 600; border: none; }"
            "QLabel#PreviewLbl { color: #e6e6e6; font-size: 12.5px; background: #292929; "
            "border-radius: 6px; padding: 4px 8px; border: none; }"
            "QLineEdit { background: #2d2d2d; color: #ffffff; border: 1px solid #444; "
            "border-radius: 6px; padding: 5px 10px; font-size: 13.5px; }"
            "QLineEdit:focus { border: 1px solid #4cc2ff; }"
            "QPushButton { background: transparent; color: #aaa; border: none; font-size: 12px; padding: 2px 6px; }"
            "QPushButton:hover { color: #fff; background: #333; border-radius: 4px; }"
        )
        self.setObjectName("ImeRoot")

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 8, 12, 10)
        root.setSpacing(6)

        top_row = QHBoxLayout()
        top_row.setSpacing(6)
        title = QLabel("安卓输入框同步 · 顶部 Win 输入条（不自动抢焦点）", self)
        title.setObjectName("TitleLbl")
        top_row.addWidget(title, 1)

        close_btn = QPushButton("收起 (Esc)", self)
        close_btn.clicked.connect(self.release_focus_and_hide)
        top_row.addWidget(close_btn)
        root.addLayout(top_row)

        self._preview_lbl = QLabel("安卓当前文本：（空）", self)
        self._preview_lbl.setObjectName("PreviewLbl")
        self._preview_lbl.setWordWrap(False)
        root.addWidget(self._preview_lbl)

        self._edit = _ImeLineEdit(self)
        self._edit.setPlaceholderText("点击此处启用 Windows 拼音输入法（选好候选词后再上屏到安卓）…")
        self._edit.clicked_to_focus.connect(self._activate_for_typing)
        self._edit.committed.connect(self._handle_committed)
        self._edit.special_key.connect(self._handle_special)
        root.addWidget(self._edit)

    def update_android_text(self, text: str) -> None:
        """Mirror the focused Android EditText's current content in the top preview bar."""
        self._android_text = text or ""
        shown = self._android_text.replace("\n", " ↵ ")
        if len(shown) > 64:
            shown = "…" + shown[-64:]
        self._preview_lbl.setText(
            f"安卓当前文本：{shown}" if shown else "安卓当前文本：（空）"
        )

    def show_on_primary_monitor(self, activate: bool = False) -> None:
        """Position at top-center of PC primary monitor without stealing focus unless requested."""
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            self.adjustSize()
            x = geo.x() + (geo.width() - self.width()) // 2
            y = geo.y() + 18
            self.move(x, y)
        if not self.isVisible():
            self.show()
        if activate:
            self._activate_for_typing()

    def _activate_for_typing(self) -> None:
        """Remember previous Windows foreground app and take focus so Win IME opens here."""
        cur = int(_user32.GetForegroundWindow() or 0)
        my_hwnd = int(self.winId())
        if cur and cur != my_hwnd:
            self._prev_hwnd = cur
        self.raise_()
        self.activateWindow()
        self._edit.setFocus()

    def release_focus_and_hide(self) -> None:
        """Hide bar and restore focus back to the previous Windows foreground app."""
        prev = self._prev_hwnd
        self._prev_hwnd = 0
        self.hide_proxy()
        if prev:
            try:
                _user32.SetForegroundWindow(prev)
            except Exception:
                pass

    def hide_proxy(self) -> None:
        self._edit.blockSignals(True)
        self._edit.clear()
        self._edit.blockSignals(False)
        self.hide()

    def _handle_committed(self, text: str) -> None:
        if not text:
            return
        self._on_commit(text)
        # Optimistically append to local preview until Android echoes back
        self.update_android_text(self._android_text + text)

    def _handle_special(self, name: str) -> None:
        if name == "Escape":
            self.release_focus_and_hide()
            return
        self._on_special(name)
