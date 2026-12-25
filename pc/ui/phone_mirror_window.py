"""Phone Mirror Window (手机镜像): displays Android screen inside a PySide6
window with Always-On-Top (置顶) toggle and permanent bottom Android 3-button
navigation bar (Back / Home / Recents), regardless of Android's system nav mode.
"""
from __future__ import annotations

import logging
from typing import Callable

import numpy as np
from PySide6.QtCore import Qt, QRect, Signal
from PySide6.QtGui import QImage, QKeyEvent, QMouseEvent, QPainter, QWheelEvent
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import FluentIcon, ToolButton, TransparentToolButton

from streaming.scrcpy_host import (
    ACTION_DOWN,
    ACTION_MOVE,
    ACTION_UP,
    AKEYCODE_BACK,
    AKEYCODE_DEL,
    AKEYCODE_ENTER,
    AKEYCODE_HOME,
    ScrcpyHost,
)

log = logging.getLogger("screenconnect.ui.phone_mirror")

# Qt key -> Android KeyEvent keycode for common non-printable keys
_QT_TO_AKEYCODE: dict[int, int] = {
    Qt.Key.Key_Return: AKEYCODE_ENTER,
    Qt.Key.Key_Enter: AKEYCODE_ENTER,
    Qt.Key.Key_Backspace: AKEYCODE_DEL,
    Qt.Key.Key_Escape: AKEYCODE_BACK,
    Qt.Key.Key_Home: AKEYCODE_HOME,
    Qt.Key.Key_Tab: 61,
    Qt.Key.Key_Space: 62,
    Qt.Key.Key_Delete: 112,
    Qt.Key.Key_Up: 19,
    Qt.Key.Key_Down: 20,
    Qt.Key.Key_Left: 21,
    Qt.Key.Key_Right: 22,
}


class _PhoneCanvas(QWidget):
    """Aspect-ratio-preserving Android video surface with touch/mouse/key forwarding."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._image: QImage | None = None
        self._draw_rect = QRect()
        self._pressed = False
        self._scrcpy: ScrcpyHost | None = None
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setStyleSheet("background-color: #111111;")

    def set_scrcpy(self, host: ScrcpyHost | None) -> None:
        self._scrcpy = host

    def update_image(self, image: QImage) -> None:
        self._image = image
        self.update()

    def clear_image(self) -> None:
        self._image = None
        self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), Qt.GlobalColor.black)
        img = self._image
        if img is None or img.isNull():
            p.setPen(Qt.GlobalColor.gray)
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "正在连接安卓手机画面…")
            return
        avail = self.rect()
        iw, ih = img.width(), img.height()
        scale = min(avail.width() / max(1, iw), avail.height() / max(1, ih))
        dw, dh = int(iw * scale), int(ih * scale)
        dx = (avail.width() - dw) // 2
        dy = (avail.height() - dh) // 2
        self._draw_rect = QRect(dx, dy, dw, dh)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        p.drawImage(self._draw_rect, img)

    def _to_norm(self, pos) -> tuple[float, float] | None:
        r = self._draw_rect
        if r.width() <= 0 or r.height() <= 0:
            return None
        nx = (pos.x() - r.x()) / r.width()
        ny = (pos.y() - r.y()) / r.height()
        if nx < 0.0 or nx > 1.0 or ny < 0.0 or ny > 1.0:
            return None
        return nx, ny

    def mousePressEvent(self, ev: QMouseEvent) -> None:
        self.setFocus()
        if self._scrcpy is None:
            return
        if ev.button() == Qt.MouseButton.RightButton:
            self._scrcpy.send_nav_back()
            return
        norm = self._to_norm(ev.position())
        if norm is not None:
            self._pressed = True
            self._scrcpy.send_touch(ACTION_DOWN, norm[0], norm[1], buttons=1)

    def mouseMoveEvent(self, ev: QMouseEvent) -> None:
        if self._scrcpy is None or not self._pressed:
            return
        norm = self._to_norm(ev.position())
        if norm is not None:
            self._scrcpy.send_touch(ACTION_MOVE, norm[0], norm[1], buttons=1)

    def mouseReleaseEvent(self, ev: QMouseEvent) -> None:
        if self._scrcpy is None or not self._pressed:
            return
        self._pressed = False
        norm = self._to_norm(ev.position())
        if norm is not None:
            self._scrcpy.send_touch(ACTION_UP, norm[0], norm[1], buttons=1)

    def wheelEvent(self, ev: QWheelEvent) -> None:
        if self._scrcpy is None:
            return
        norm = self._to_norm(ev.position())
        if norm is None:
            return
        dy = ev.angleDelta().y() / 120.0
        dx = ev.angleDelta().x() / 120.0
        self._scrcpy.send_scroll(norm[0], norm[1], dx, dy)

    def keyPressEvent(self, ev: QKeyEvent) -> None:
        if self._scrcpy is None:
            return
        ak = _QT_TO_AKEYCODE.get(ev.key())
        if ak is not None:
            self._scrcpy.send_keycode(ak)
            return
        txt = ev.text()
        if txt and txt.isprintable():
            self._scrcpy.send_text(txt)


class PhoneMirrorWindow(QWidget):
    """Floating always-on-top Android mirror window with 3-button Android nav bar."""

    _frame_ready = Signal(QImage)
    _meta_ready = Signal(str, int, int)
    _error_ready = Signal(str)
    closed_by_user = Signal()

    def __init__(self, always_on_top: bool = True, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._scrcpy: ScrcpyHost | None = None
        self._always_on_top = always_on_top
        self._last_aspect_portrait: bool | None = None

        self.setWindowTitle("ScreenConnect · 手机镜像")
        self.resize(420, 860)
        self._apply_topmost_flag(always_on_top, re_show=False)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---- top toolbar (device title + Always-On-Top pin button) ----
        top_bar = QWidget(self)
        top_bar.setFixedHeight(38)
        top_bar.setStyleSheet("background-color: #1e1e1e; color: #f0f0f0;")
        tl = QHBoxLayout(top_bar)
        tl.setContentsMargins(10, 4, 10, 4)
        tl.setSpacing(8)

        self._title_lbl = QLabel("手机镜像 · 等待连接", top_bar)
        self._title_lbl.setStyleSheet("font-weight: 600; font-size: 12px;")
        tl.addWidget(self._title_lbl, 1)

        self._pin_btn = QPushButton("📌 已置顶" if always_on_top else "置顶", top_bar)
        self._pin_btn.setCheckable(True)
        self._pin_btn.setChecked(always_on_top)
        self._pin_btn.setFixedHeight(26)
        self._pin_btn.setStyleSheet(
            "QPushButton { background: #333; color: #fff; border-radius: 5px; padding: 0 10px; }"
            "QPushButton:checked { background: #0078d4; }"
        )
        self._pin_btn.toggled.connect(self._on_pin_toggled)
        tl.addWidget(self._pin_btn)
        root.addWidget(top_bar)

        # ---- center video canvas ----
        self._canvas = _PhoneCanvas(self)
        root.addWidget(self._canvas, 1)

        # ---- bottom permanent Android 3-button navigation bar ----
        nav_bar = QWidget(self)
        nav_bar.setFixedHeight(48)
        nav_bar.setStyleSheet("background-color: #181818; border-top: 1px solid #2c2c2c;")
        nl = QHBoxLayout(nav_bar)
        nl.setContentsMargins(20, 4, 20, 4)
        nl.setSpacing(24)

        btn_style = (
            "QPushButton { background: transparent; color: #e8e8e8; "
            "font-size: 16px; font-weight: 600; border: none; border-radius: 8px; padding: 4px 16px; }"
            "QPushButton:hover { background: #2c2c2c; }"
            "QPushButton:pressed { background: #404040; }"
        )
        self._btn_back = QPushButton("◁  返回", nav_bar)
        self._btn_home = QPushButton("○  主页", nav_bar)
        self._btn_recents = QPushButton("▢  多任务", nav_bar)
        for btn in (self._btn_back, self._btn_home, self._btn_recents):
            btn.setStyleSheet(btn_style)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self._btn_back.clicked.connect(lambda: self._scrcpy and self._scrcpy.send_nav_back())
        self._btn_home.clicked.connect(lambda: self._scrcpy and self._scrcpy.send_nav_home())
        self._btn_recents.clicked.connect(lambda: self._scrcpy and self._scrcpy.send_nav_recents())

        nl.addStretch(1)
        nl.addWidget(self._btn_back)
        nl.addWidget(self._btn_home)
        nl.addWidget(self._btn_recents)
        nl.addStretch(1)
        root.addWidget(nav_bar)

        # Thread-safe signal wiring from ScrcpyHost worker thread
        self._frame_ready.connect(self._canvas.update_image)
        self._meta_ready.connect(self._on_meta_ui)
        self._error_ready.connect(self._on_error_ui)

    def start_mirror(self, serial: str, bitrate_mbps: int = 8,
                     max_fps: int = 60, max_size: int = 1920) -> None:
        self.stop_mirror()
        self._title_lbl.setText(f"手机镜像 · 连接 {serial}…")
        host = ScrcpyHost(
            serial=serial,
            on_frame=self._on_frame_bg,
            on_error=lambda msg: self._error_ready.emit(msg),
            on_device_meta=lambda name, w, h: self._meta_ready.emit(name, w, h),
            bitrate_mbps=bitrate_mbps,
            max_fps=max_fps,
            max_size=max_size,
        )
        self._scrcpy = host
        self._canvas.set_scrcpy(host)
        host.start()
        self.show()
        self.raise_()
        self.activateWindow()

    def stop_mirror(self) -> None:
        host, self._scrcpy = self._scrcpy, None
        self._canvas.set_scrcpy(None)
        if host is not None:
            host.stop()
        self._canvas.clear_image()

    def _on_frame_bg(self, rgb: np.ndarray, w: int, h: int) -> None:
        # Deep-copy QImage so numpy buffer lifetime stays safe across Qt queued delivery
        qimg = QImage(rgb.data, w, h, w * 3, QImage.Format.Format_RGB888).copy()
        self._frame_ready.emit(qimg)

    def _on_meta_ui(self, name: str, w: int, h: int) -> None:
        self._title_lbl.setText(f"{name or 'Android'} · {w}×{h}")
        is_portrait = h >= w
        if self._last_aspect_portrait != is_portrait:
            self._last_aspect_portrait = is_portrait
            # Automatically adapt window shape when phone rotates!
            if is_portrait:
                self.resize(420, 860)
            else:
                self.resize(860, 520)

    def _on_error_ui(self, msg: str) -> None:
        self._title_lbl.setText(f"手机镜像错误：{msg[:50]}")

    def _on_pin_toggled(self, checked: bool) -> None:
        self._always_on_top = checked
        self._pin_btn.setText("📌 已置顶" if checked else "置顶")
        self._apply_topmost_flag(checked, re_show=True)

    def _apply_topmost_flag(self, on_top: bool, re_show: bool) -> None:
        flags = self.windowFlags()
        if on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        else:
            flags &= ~Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        if re_show and self.isVisible():
            self.show()

    def closeEvent(self, event) -> None:
        self.stop_mirror()
        self.closed_by_user.emit()
        super().closeEvent(event)
