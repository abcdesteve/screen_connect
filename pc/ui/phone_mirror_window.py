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
import time
from typing import Callable

import numpy as np
from PySide6.QtCore import Qt, QRect, QTimer, Signal
from PySide6.QtGui import QGuiApplication, QImage, QKeyEvent, QMouseEvent, QPainter, QWheelEvent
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
    child_closed = Signal(object)          # emitted by child continuity windows
    open_in_new_window = Signal()          # main mirror top bar "↗ 新窗口打开" button
    source_switch_requested = Signal(str)  # "scrcpy" | "android_cast"
    input_activity = Signal(str)           # "mouse" | "keyboard"

    def __init__(
        self,
        always_on_top: bool = True,
        *,
        is_child: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._is_child = is_child
        self.app_package: str = ""
        self._scrcpy: ScrcpyHost | None = None
        self._cast_decoder: _AndroidCastDecoder | None = None
        self._ws_sender: Callable[[dict], None] | None = None
        self._active_source: str = ""
        self._always_on_top = always_on_top
        self._last_video_size: tuple[int, int] = (0, 0)
        self._top_bar_h = 38
        self._nav_bar_h = 44
        self._follow_window_aspect = False
        self._target_short_edge = 1080
        self._autofit_in_progress = False
        self._suppress_autofit_until = 0.0
        self._last_requested_vd_size: tuple[int, int] = (0, 0)

        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.setInterval(280)
        self._resize_timer.timeout.connect(self._apply_window_aspect_to_vd)

        self.setWindowTitle("ScreenConnect · 应用流转" if is_child else "ScreenConnect · 手机镜像")
        self.resize(360, 760)
        self._apply_topmost_flag(always_on_top, re_show=False)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---- top toolbar (title + optional "↗ 新窗口打开" + Always-On-Top pin button) ----
        top_bar = QWidget(self)
        top_bar.setFixedHeight(self._top_bar_h)
        top_bar.setStyleSheet("background-color: #1e1e1e; color: #f0f0f0;")
        tl = QHBoxLayout(top_bar)
        tl.setContentsMargins(10, 4, 10, 4)
        tl.setSpacing(6)

        self._title_lbl = QLabel("应用流转 · 连接中…" if is_child else "手机镜像 · 等待连接", top_bar)
        self._title_lbl.setStyleSheet("font-weight: 600; font-size: 12px;")
        tl.addWidget(self._title_lbl, 1)

        self._new_win_btn = QPushButton("↗ 新窗口打开", top_bar)
        self._new_win_btn.setToolTip("将手机当前前台应用放到独立虚拟屏新窗口（最多同时运行 3 个窗口，含主投屏）")
        self._new_win_btn.setFixedHeight(26)
        self._new_win_btn.setStyleSheet(
            "QPushButton { background: #2d5a88; color: #fff; border-radius: 5px; padding: 0 8px; font-size: 11px; }"
            "QPushButton:hover { background: #366da3; }"
            "QPushButton:disabled { background: #3a3a3a; color: #888; }"
        )
        self._new_win_btn.clicked.connect(self.open_in_new_window.emit)
        self._new_win_btn.setVisible(False)
        tl.addWidget(self._new_win_btn)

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

        # ---- bottom permanent Android 3-button navigation bar (icons only, no text) ----
        nav_bar = QWidget(self)
        nav_bar.setFixedHeight(self._nav_bar_h)
        nav_bar.setStyleSheet("background-color: #181818; border-top: 1px solid #2c2c2c;")
        nl = QHBoxLayout(nav_bar)
        nl.setContentsMargins(20, 2, 20, 2)
        nl.setSpacing(28)

        btn_style = (
            "QPushButton { background: transparent; color: #e8e8e8; "
            "font-size: 18px; font-weight: 600; border: none; border-radius: 8px; padding: 2px 18px; }"
            "QPushButton:hover { background: #2c2c2c; }"
            "QPushButton:pressed { background: #404040; }"
        )
        self._btn_back = QPushButton("◁", nav_bar)
        self._btn_back.setToolTip("返回")
        self._btn_home = QPushButton("○", nav_bar)
        self._btn_home.setToolTip("主页")
        self._btn_recents = QPushButton("▢", nav_bar)
        self._btn_recents.setToolTip("多任务")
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
        self._new_win_btn.setVisible((not self._is_child) and self._active_source == "scrcpy")

    def set_new_window_busy(self, busy: bool) -> None:
        self._new_win_btn.setEnabled(not busy)
        self._new_win_btn.setText("识别中…" if busy else "↗ 新窗口打开")

    def send_home_on_device(self) -> None:
        if self._scrcpy is not None:
            self._scrcpy.send_nav_home()

    def start_mirror(
        self,
        serial: str,
        bitrate_mbps: int = 8,
        max_fps: int = 60,
        max_size: int = 1920,
        *,
        source_tag: str = "scrcpy",
        local_port: int = 27183,
        scid: int = 0x1A2B3C4D,
        new_display: str = "",
        start_app: str = "",
        app_title: str = "",
        app_package: str = "",
        vd_name: str = "",
        lock_orientation: bool = False,
        follow_window_aspect: bool = False,
        target_short_edge: int = 1080,
    ) -> None:
        self.stop_mirror()
        self._active_source = source_tag
        self.app_package = app_package.strip()
        self._follow_window_aspect = bool(follow_window_aspect and new_display)
        self._target_short_edge = max(360, min(2160, int(target_short_edge)))
        self._last_requested_vd_size = (0, 0)
        self._update_source_buttons()
        if source_tag == "app_cast":
            label = app_title or app_package or "虚拟桌面"
            self.setWindowTitle(f"ScreenConnect · 应用流转 · {label}")
            self._title_lbl.setText(f"应用流转 · {label} · 连接中…")
            self._canvas.set_placeholder(
                f"正在手机独立虚拟屏启动「{label}」…\n\n"
                "提示：此窗口不受手机陀螺仪控制，拖动窗口边缘即可实时改变比例与横竖屏布局"
            )
        else:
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
            local_port=local_port,
            scid=scid,
            new_display=new_display,
            start_app=start_app,
            app_title=app_title,
            vd_name=vd_name,
            lock_orientation=lock_orientation,
        )
        self._scrcpy = host
        self._canvas.set_scrcpy(host)
        self._canvas.set_ws_sender(None)
        host.start()
        self.show()
        self.raise_()
        self.activateWindow()

    def launch_app_on_active_vd(self, package: str, label: str = "", force_restart: bool = True) -> bool:
        """Switch the running app inside an active App Continuity virtual display."""
        if self._scrcpy is None or self._active_source != "app_cast":
            return False
        self._scrcpy.send_start_app(package, force_restart=force_restart)
        if label:
            self._scrcpy.device_name = label
            w, h = self._last_video_size
            suffix = f" · {w}×{h}" if w > 0 and h > 0 else ""
            self._title_lbl.setText(f"应用流转 · {label}{suffix}")
        return True

    def start_android_cast(self, send_json: Callable[[dict], None]) -> None:
        self.stop_mirror()
        self._active_source = "android_cast"
        self._ws_sender = send_json
        self._update_source_buttons()
        self._title_lbl.setText("原生投屏 · 等待手机端选择应用或屏幕…")
        self._canvas.set_placeholder(
            "请在安卓手机弹窗中选择「共享单个应用」或「共享整个屏幕」…\n\n"
            "提示：可在主界面「设备连接」页随时切换 scrcpy / 安卓应用投屏"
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
        self._resize_timer.stop()
        self._follow_window_aspect = False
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
        self._last_video_size = (0, 0)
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

    def _fit_window_to_video(self, vw: int, vh: int) -> None:
        """Resize window to exact phone aspect ratio (+ top/nav chrome) so there are zero black bars."""
        if vw <= 0 or vh <= 0:
            return
        screen = self.screen() or QGuiApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            avail_w, avail_h = geo.width(), geo.height()
        else:
            avail_w, avail_h = 1920, 1040
        chrome_h = self._top_bar_h + self._nav_bar_h
        max_canvas_h = max(320, int(avail_h * 0.84) - chrome_h)
        max_canvas_w = max(240, int(avail_w * (0.45 if vh >= vw else 0.72)))
        scale = min(max_canvas_w / vw, max_canvas_h / vh, 1.0)
        canvas_w = max(220, int(round(vw * scale)))
        canvas_h = max(220, int(round(vh * scale)))
        self._autofit_in_progress = True
        try:
            self.resize(canvas_w, canvas_h + chrome_h)
        finally:
            self._autofit_in_progress = False

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if (
            self._follow_window_aspect
            and self._scrcpy is not None
            and not self._autofit_in_progress
            and self.isVisible()
        ):
            self._resize_timer.start()

    def _apply_window_aspect_to_vd(self) -> None:
        """Resize Android Virtual Display live to match the PC window's dragged aspect ratio,
        anchored to the selected resolution tier's short edge (e.g. 720p / 1080p / 1440p)."""
        if not self._follow_window_aspect or self._scrcpy is None:
            return
        cw = max(120, self._canvas.width())
        ch = max(120, self._canvas.height())
        short_edge = self._target_short_edge
        if cw >= ch:
            th = short_edge
            tw = int(round(short_edge * (cw / ch)))
        else:
            tw = short_edge
            th = int(round(short_edge * (ch / cw)))
        tw = max(360, min(3840, (tw // 8) * 8))
        th = max(360, min(3840, (th // 8) * 8))
        if (tw, th) == self._last_requested_vd_size or (tw, th) == self._last_video_size:
            return
        self._last_requested_vd_size = (tw, th)
        # Prevent incoming session meta from snapping the user's dragged window back!
        self._suppress_autofit_until = time.monotonic() + 2.5
        self._scrcpy.send_resize_display(tw, th)

    def _on_meta_ui(self, name: str, w: int, h: int) -> None:
        if self._active_source == "android_cast":
            prefix = "原生投屏"
        elif self._active_source == "app_cast":
            prefix = f"应用流转 · {name}" if name else "应用流转"
        else:
            prefix = name or "Android"
        self._title_lbl.setText(f"{prefix} · {w}×{h}")
        if (w, h) != self._last_video_size and w > 0 and h > 0:
            self._last_video_size = (w, h)
            if time.monotonic() >= self._suppress_autofit_until:
                self._fit_window_to_video(w, h)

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
        if self._is_child:
            self.child_closed.emit(self)
        else:
            self.closed_by_user.emit()
        super().closeEvent(event)
