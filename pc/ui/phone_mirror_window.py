"""Phone Mirror Window (手机镜像): displays Android screen inside a PySide6
window with Always-On-Top (置顶) toggle, source switcher supporting BOTH
scrcpy (ADB full-screen) AND Android Native Cast (MediaProjection single-app
or full-screen wireless sharing), and permanent bottom Android 3-button
navigation bar (Back / Home / Recents).
"""
from __future__ import annotations

import logging
import queue
import threading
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

_QT_TO_SPECIAL_NAME: dict[int, str] = {
    Qt.Key.Key_Return: "Enter",
    Qt.Key.Key_Enter: "Enter",
    Qt.Key.Key_Backspace: "Backspace",
    Qt.Key.Key_Escape: "Escape",
    Qt.Key.Key_Tab: "Tab",
    Qt.Key.Key_Space: "Space",
    Qt.Key.Key_Up: "ArrowUp",
    Qt.Key.Key_Down: "ArrowDown",
    Qt.Key.Key_Left: "ArrowLeft",
    Qt.Key.Key_Right: "ArrowRight",
}


class _AndroidCastDecoder:
    """Background PyAV H.264 Annex-B decoder for Android MediaProjection cast."""

    def __init__(
        self,
        on_frame: Callable[[np.ndarray, int, int], None],
        on_meta: Callable[[str, int, int], None],
    ) -> None:
        self._on_frame = on_frame
        self._on_meta = on_meta
        self._queue: queue.Queue[tuple[int, int, int, bytes] | None] = queue.Queue(maxsize=12)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="android-cast-dec")
        self._thread.start()

    def feed(self, flags: int, w: int, h: int, payload: bytes) -> None:
        if self._stop.is_set():
            return
        try:
            self._queue.put_nowait((flags, w, h, payload))
        except queue.Full:
            # Drop oldest non-keyframe to stay low-latency
            try:
                self._queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._queue.put_nowait((flags, w, h, payload))
            except queue.Full:
                pass

    def stop(self) -> None:
        self._stop.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        if self._thread.is_alive():
            self._thread.join(timeout=1.0)

    def _run(self) -> None:
        import av

        codec = av.CodecContext.create("h264", "r")
        codec.thread_type = "SLICE"
        last_dims = (0, 0)

        while not self._stop.is_set():
            try:
                item = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None:
                break
            _flags, w, h, payload = item
            try:
                pkt = av.Packet(payload)
                for frame in codec.decode(pkt):
                    rgb = np.ascontiguousarray(frame.to_ndarray(format="rgb24"))
                    fh, fw = rgb.shape[:2]
                    if (fw, fh) != last_dims:
                        last_dims = (fw, fh)
                        self._on_meta("原生投屏", fw, fh)
                    self._on_frame(rgb, fw, fh)
            except Exception as exc:
                log.debug("android_cast decode packet skipped: %s", exc)


class _PhoneCanvas(QWidget):
    """Aspect-ratio-preserving Android video surface with touch/mouse/key forwarding."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._image: QImage | None = None
        self._draw_rect = QRect()
        self._pressed = False
        self._press_norm: tuple[float, float] | None = None
        self._scrcpy: ScrcpyHost | None = None
        self._ws_sender: Callable[[dict], None] | None = None
        self._on_input: Callable[[str], None] | None = None
        self._placeholder = "正在连接安卓手机画面…"
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setStyleSheet("background-color: #111111;")

    def set_scrcpy(self, host: ScrcpyHost | None) -> None:
        self._scrcpy = host

    def set_ws_sender(self, sender: Callable[[dict], None] | None) -> None:
        self._ws_sender = sender

    def set_input_callback(self, cb: Callable[[str], None] | None) -> None:
        self._on_input = cb

    def set_placeholder(self, text: str) -> None:
        self._placeholder = text
        self.update()

    def update_image(self, image: QImage) -> None:
        self._image = image
        self.update()

    def clear_image(self, placeholder: str = "正在连接安卓手机画面…") -> None:
        self._image = None
        self._placeholder = placeholder
        self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), Qt.GlobalColor.black)
        img = self._image
        if img is None or img.isNull():
            p.setPen(Qt.GlobalColor.gray)
            p.drawText(
                self.rect().adjusted(24, 24, -24, -24),
                Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                self._placeholder,
            )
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
        if ev.button() == Qt.MouseButton.RightButton:
            if self._scrcpy is not None:
                self._scrcpy.send_nav_back()
            elif self._ws_sender is not None:
                self._ws_sender({"t": "vnav", "action": "back"})
            return
        norm = self._to_norm(ev.position())
        if norm is None:
            return
        self._pressed = True
        self._press_norm = norm
        if self._on_input:
            self._on_input("mouse")
        if self._scrcpy is not None:
            self._scrcpy.send_touch(ACTION_DOWN, norm[0], norm[1], buttons=1)

    def mouseMoveEvent(self, ev: QMouseEvent) -> None:
        if not self._pressed:
            return
        norm = self._to_norm(ev.position())
        if norm is not None and self._scrcpy is not None:
            if self._on_input:
                self._on_input("mouse")
            self._scrcpy.send_touch(ACTION_MOVE, norm[0], norm[1], buttons=1)

    def mouseReleaseEvent(self, ev: QMouseEvent) -> None:
        if not self._pressed:
            return
        self._pressed = False
        norm = self._to_norm(ev.position())
        start = self._press_norm
        self._press_norm = None
        if norm is None:
            return
        if self._scrcpy is not None:
            self._scrcpy.send_touch(ACTION_UP, norm[0], norm[1], buttons=1)
        elif self._ws_sender is not None:
            if start is not None and (abs(norm[0] - start[0]) > 0.015 or abs(norm[1] - start[1]) > 0.015):
                self._ws_sender({
                    "t": "vdrag",
                    "x0": start[0], "y0": start[1],
                    "x1": norm[0], "y1": norm[1],
                })
            else:
                self._ws_sender({"t": "vclick", "x": norm[0], "y": norm[1], "down": True})

    def wheelEvent(self, ev: QWheelEvent) -> None:
        norm = self._to_norm(ev.position())
        if norm is None:
            return
        dy = ev.angleDelta().y() / 120.0
        dx = ev.angleDelta().x() / 120.0
        if self._on_input:
            self._on_input("mouse")
        if self._scrcpy is not None:
            self._scrcpy.send_scroll(norm[0], norm[1], dx, dy)
        elif self._ws_sender is not None:
            self._ws_sender({"t": "vwheel", "x": norm[0], "y": norm[1], "dx": dx, "dy": dy})

    def keyPressEvent(self, ev: QKeyEvent) -> None:
        if self._on_input:
            self._on_input("keyboard")
        if self._scrcpy is not None:
            ak = _QT_TO_AKEYCODE.get(ev.key())
            if ak is not None:
                self._scrcpy.send_keycode(ak)
                return
            txt = ev.text()
            if txt and txt.isprintable():
                self._scrcpy.send_text(txt)
        elif self._ws_sender is not None:
            name = _QT_TO_SPECIAL_NAME.get(ev.key())
            if name is not None:
                self._ws_sender({"t": "vkey", "name": name})
                return
            txt = ev.text()
            if txt and txt.isprintable():
                self._ws_sender({"t": "vkey", "text": txt})


class PhoneMirrorWindow(QWidget):
    """Floating always-on-top Android mirror window supporting BOTH scrcpy and
    Android native MediaProjection (single-app / full-screen) with permanent
    3-button Android nav bar."""

    _frame_ready = Signal(QImage)
    _meta_ready = Signal(str, int, int)
    _error_ready = Signal(str)
    closed_by_user = Signal()
    source_switch_requested = Signal(str)  # "scrcpy" | "android_cast"
    input_activity = Signal(str)           # "mouse" | "keyboard"

    def __init__(self, always_on_top: bool = True, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._scrcpy: ScrcpyHost | None = None
        self._cast_decoder: _AndroidCastDecoder | None = None
        self._ws_sender: Callable[[dict], None] | None = None
        self._active_source: str = ""
        self._always_on_top = always_on_top
        self._last_aspect_portrait: bool | None = None

        self.setWindowTitle("ScreenConnect · 手机镜像")
        self.resize(420, 860)
        self._apply_topmost_flag(always_on_top, re_show=False)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---- top toolbar (title + scrcpy/选应用切换 + Always-On-Top pin button) ----
        top_bar = QWidget(self)
        top_bar.setFixedHeight(40)
        top_bar.setStyleSheet("background-color: #1e1e1e; color: #f0f0f0;")
        tl = QHBoxLayout(top_bar)
        tl.setContentsMargins(10, 4, 10, 4)
        tl.setSpacing(6)

        self._title_lbl = QLabel("手机镜像 · 等待连接", top_bar)
        self._title_lbl.setStyleSheet("font-weight: 600; font-size: 12px;")
        tl.addWidget(self._title_lbl, 1)

        src_style = (
            "QPushButton { background: #2f2f2f; color: #ddd; border-radius: 5px; "
            "padding: 0 8px; font-size: 11px; }"
            "QPushButton:hover { background: #3f3f3f; }"
            "QPushButton:checked { background: #0078d4; color: #fff; font-weight: 600; }"
        )
        self._btn_src_scrcpy = QPushButton("scrcpy", top_bar)
        self._btn_src_scrcpy.setCheckable(True)
        self._btn_src_scrcpy.setFixedHeight(26)
        self._btn_src_scrcpy.setStyleSheet(src_style)
        self._btn_src_scrcpy.setToolTip("使用 ADB scrcpy 整屏投屏（低延迟免弹窗）")
        self._btn_src_scrcpy.clicked.connect(lambda: self.source_switch_requested.emit("scrcpy"))

        self._btn_src_cast = QPushButton("选应用投屏", top_bar)
        self._btn_src_cast.setCheckable(True)
        self._btn_src_cast.setFixedHeight(26)
        self._btn_src_cast.setStyleSheet(src_style)
        self._btn_src_cast.setToolTip("调用安卓原生 MediaProjection（支持选择单个应用或整个屏幕，无线免 ADB）")
        self._btn_src_cast.clicked.connect(lambda: self.source_switch_requested.emit("android_cast"))

        tl.addWidget(self._btn_src_scrcpy)
        tl.addWidget(self._btn_src_cast)

        self._pin_btn = QPushButton("📌 已置顶" if always_on_top else "置顶", top_bar)
        self._pin_btn.setCheckable(True)
        self._pin_btn.setChecked(always_on_top)
        self._pin_btn.setFixedHeight(26)
        self._pin_btn.setStyleSheet(
            "QPushButton { background: #333; color: #fff; border-radius: 5px; padding: 0 8px; font-size: 11px; }"
            "QPushButton:checked { background: #0078d4; }"
        )
        self._pin_btn.toggled.connect(self._on_pin_toggled)
        tl.addWidget(self._pin_btn)
        root.addWidget(top_bar)

        # ---- center video canvas ----
        self._canvas = _PhoneCanvas(self)
        self._canvas.set_input_callback(self.input_activity.emit)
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

        self._btn_back.clicked.connect(lambda: self._send_nav("back"))
        self._btn_home.clicked.connect(lambda: self._send_nav("home"))
        self._btn_recents.clicked.connect(lambda: self._send_nav("recents"))

        nl.addStretch(1)
        nl.addWidget(self._btn_back)
        nl.addWidget(self._btn_home)
        nl.addWidget(self._btn_recents)
        nl.addStretch(1)
        root.addWidget(nav_bar)

        # Thread-safe signal wiring
        self._frame_ready.connect(self._canvas.update_image)
        self._meta_ready.connect(self._on_meta_ui)
        self._error_ready.connect(self._on_error_ui)

    @property
    def active_source(self) -> str:
        return self._active_source

    def _send_nav(self, action: str) -> None:
        if self._scrcpy is not None:
            if action == "back":
                self._scrcpy.send_nav_back()
            elif action == "home":
                self._scrcpy.send_nav_home()
            elif action == "recents":
                self._scrcpy.send_nav_recents()
        elif self._ws_sender is not None:
            self._ws_sender({"t": "vnav", "action": action})

    def _update_source_buttons(self) -> None:
        self._btn_src_scrcpy.setChecked(self._active_source == "scrcpy")
        self._btn_src_cast.setChecked(self._active_source == "android_cast")

    def start_mirror(self, serial: str, bitrate_mbps: int = 8,
                     max_fps: int = 60, max_size: int = 1920) -> None:
        self.stop_mirror()
        self._active_source = "scrcpy"
        self._update_source_buttons()
        self._title_lbl.setText(f"scrcpy · 连接 {serial}…")
        self._canvas.set_placeholder("正在通过 ADB scrcpy 连接安卓手机画面…")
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
        self._canvas.set_ws_sender(None)
        host.start()
        self.show()
        self.raise_()
        self.activateWindow()

    def start_android_cast(self, send_json: Callable[[dict], None]) -> None:
        self.stop_mirror()
        self._active_source = "android_cast"
        self._ws_sender = send_json
        self._update_source_buttons()
        self._title_lbl.setText("原生投屏 · 等待手机端选择应用或屏幕…")
        self._canvas.set_placeholder(
            "请在安卓手机弹窗中选择「共享单个应用」或「共享整个屏幕」…\n\n"
            "提示：点击顶部「选应用投屏」可随时重新选择应用，点击「scrcpy」可切换回 ADB 整屏"
        )
        self._canvas.set_scrcpy(None)
        self._canvas.set_ws_sender(send_json)
        self._cast_decoder = _AndroidCastDecoder(
            on_frame=self._on_frame_bg,
            on_meta=lambda name, w, h: self._meta_ready.emit(name, w, h),
        )
        self.show()
        self.raise_()
        self.activateWindow()

    def feed_android_cast_frame(self, flags: int, w: int, h: int, payload: bytes) -> None:
        dec = self._cast_decoder
        if dec is not None and self._active_source == "android_cast":
            dec.feed(flags, w, h, payload)

    def on_android_cast_state(self, data: dict) -> None:
        if self._active_source != "android_cast":
            return
        st = str(data.get("state", ""))
        if st == "started":
            w, h = int(data.get("w", 0)), int(data.get("h", 0))
            if w > 0 and h > 0:
                self._title_lbl.setText(f"原生投屏 · {w}×{h}")
        elif st == "denied":
            self._title_lbl.setText("原生投屏已取消")
            self._canvas.clear_image("手机端取消了屏幕/应用共享授权\n\n可点击顶部「选应用投屏」重试，或切换到「scrcpy」")
        elif st == "stopped":
            self._title_lbl.setText("原生投屏已停止")
            self._canvas.clear_image("安卓原生投屏已停止\n\n点击顶部「选应用投屏」可重新选择应用")
        elif st == "error":
            msg = str(data.get("msg", "投屏启动失败"))
            self._title_lbl.setText(f"原生投屏错误：{msg[:40]}")

    def stop_mirror(self) -> None:
        host, self._scrcpy = self._scrcpy, None
        dec, self._cast_decoder = self._cast_decoder, None
        self._ws_sender = None
        self._active_source = ""
        self._canvas.set_scrcpy(None)
        self._canvas.set_ws_sender(None)
        if host is not None:
            host.stop()
        if dec is not None:
            dec.stop()
        self._update_source_buttons()
        self._canvas.clear_image()

    def _on_frame_bg(self, rgb: np.ndarray, w: int, h: int) -> None:
        """Convert a decoded RGB888 numpy frame on a worker thread to a Qt-safe QImage."""
        if w <= 0 or h <= 0 or rgb is None or rgb.size == 0:
            return
        # Ensure C-contiguous buffer! FFmpeg pads linesize to 32-byte alignment
        # (e.g. 858*3=2574 -> stride 2592), which causes PySide6 QImage(rgb.data)
        # to raise BufferError: underlying buffer is not C-contiguous!
        rgb_c = np.ascontiguousarray(rgb)
        qimg = QImage(
            rgb_c.data, w, h, int(rgb_c.strides[0]), QImage.Format.Format_RGB888
        ).copy()
        self._frame_ready.emit(qimg)

    def _on_meta_ui(self, name: str, w: int, h: int) -> None:
        prefix = "原生投屏" if self._active_source == "android_cast" else (name or "Android")
        self._title_lbl.setText(f"{prefix} · {w}×{h}")
        is_portrait = h >= w
        if self._last_aspect_portrait != is_portrait:
            self._last_aspect_portrait = is_portrait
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
