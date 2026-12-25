"""Main Fluent window: connection lifecycle, mode switching, USB tunnel.

Pages live in ui/pages/ (connection / stats / settings)."""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import replace

from adb import list_devices, remove_reverse, setup_reverse

from PySide6.QtCore import Qt, QTimer, QObject, Signal
from PySide6.QtWidgets import QApplication, QMessageBox
from qfluentwidgets import FluentIcon, FluentWindow, InfoBar

from config import Settings
from encode.pipeline import Encoder
from input.injector import PenInjector, send_key, send_mouse_wheel
from input.keyboard_capture import KeyboardMonitor
from input.mouse_capture import MouseMonitor
from models import Mode
from stream.pump import VideoPump
from transport.server import WsServer
from virtual_display import VirtualDisplaySession
from .share_controller import ShareController
from .pages import ConnPage, SettingsPage, StatsPage

log = logging.getLogger("screenconnect.ui")


class _ShareErrorRelay(QObject):
    """Marshal share-mode errors onto the Qt event loop."""

    failed = Signal(str)


class MainWindow(FluentWindow):
    MODES = (Mode.CLOSED, Mode.SHARE, Mode.MIRROR, Mode.EXTEND)

    # Cross-thread marshalling: both are emitted from worker threads and
    # delivered queued onto the GUI thread. Creating widgets off the GUI
    # thread is exactly what produced "QObject::setParent: Cannot set
    # parent, new parent is in a different thread" + the startup hang.
    _usb_updated = Signal(object)   # serial (str) or None
    _host_failed = Signal(str)      # ws-thread fatal error reason

    def __init__(self) -> None:
        super().__init__()
        self.settings = Settings()
        self.host = WsServer()
        self.pump = VideoPump(self.host, self.settings)
        # Share mode owns its own VDD virtual display (ShareController);
        # no secondary window anymore.
        self.mouse = MouseMonitor(self._on_mouse_event)
        self.keyboard = KeyboardMonitor(self._on_key_event)
        self._share_relay = _ShareErrorRelay()
        self._share_relay.failed.connect(self._show_share_error)
        self.share = ShareController(
            self.host, self.mouse, self.settings,
            on_error=self._share_relay.failed.emit)
        self._connected = False
        self._host_started = False
        self._usb_serial: str | None = None
        self._usb_busy = False         # single-flight guard for the poll
        # None = paused (no mode ticked); shared/mirror/extend otherwise
        self._mode: Mode | None = Mode.CLOSED   # 关闭 is the default segment
        self._pen_injector: PenInjector | None = None
        # Extend mode: the Parsec VDD virtual display owned by this app.
        # Created when entering extend while connected; removed on leave.
        self._vdd: VirtualDisplaySession | None = None
        self._vdd_rect = (0, 0, 0, 0)   # (x, y, w, h) once created
        self._vdd_monitor = -1          # index into enum_monitors()
        self._vdd_encoder = ""          # encoder label probed at create time
        # Local stats aggregation (what the PC side can count itself).
        self._tablet_stats: dict = {}   # last stats reported by the tablet
        self._device_name = "tablet"
        self._prev_sent_frames = 0       # for the 1s send-fps rollup
        self._connected_epoch: float | None = None  # monotonic timestamp
        self._input_counts = {"mouse": 0, "keyboard": 0, "touch": 0, "pen": 0}
        self._input_window = (time.monotonic(), dict(self._input_counts))

        self.setWindowTitle("ScreenConnect")
        self.setWindowIcon(FluentIcon.CONNECT.icon())
        self.resize(400, 720)

        # pages
        self.conn_page = ConnPage(self)
        self.conn_page.setObjectName("conn")
        self.stats_page = StatsPage(self)
        self.stats_page.setObjectName("stats")
        self.settings_page = SettingsPage(self)
        self.settings_page.setObjectName("settings")
        self.addSubInterface(self.conn_page, FluentIcon.CONNECT, "设备连接")
        self.addSubInterface(self.stats_page, FluentIcon.VIEW, "统计")
        self.addSubInterface(self.settings_page, FluentIcon.SETTING, "设置")
        self.navigationInterface.setCurrentItem("conn")

        # Tray is created application-level (main.py) and attached here;
        # closing the window only hides it while the tray keeps the app alive
        self._tray = None

        # signals
        self.host.tablet_connected.connect(self._on_connected)
        self.host.tablet_disconnected.connect(self._on_disconnected)
        self._usb_updated.connect(self._apply_usb_result)
        self._host_failed.connect(self._on_disconnected)
        self.host.input_events.connect(self._on_tablet_input)
        self.host.key_event.connect(self._on_tablet_key)
        self.host.wheel_event.connect(self._on_tablet_wheel)
        self.host.stats.connect(self._on_stats)
        self.host.mode_changed.connect(self._on_tablet_mode)
        self.host.rotate_reported.connect(self._on_tablet_rotate)
        self.host.clipboard_reported.connect(self._on_tablet_clipboard)

        # poll mode widget (qfluentwidgets API variance)
        self._mode_timer = QTimer(self)
        self._mode_timer.setInterval(400)
        self._mode_timer.timeout.connect(self._poll_mode)
        self._mode_timer.start()

        # USB auto-setup: poll adb, keep a reverse tunnel alive for the
        # tablet so its auto-discovery can reach 127.0.0.1:<port> over USB.
        self._usb_timer = QTimer(self)
        self._usb_timer.setInterval(5000)
        self._usb_timer.timeout.connect(self._refresh_usb)
        self._usb_timer.start()

        # Local stats refresh: merge tablet-reported stats with PC-side
        # counters (frames/bytes/encoder/input rates) once per second.
        self._stats_timer = QTimer(self)
        self._stats_timer.setInterval(1000)
        self._stats_timer.timeout.connect(self._feed_stats)

        # host listens immediately: an already-tunneled tablet connects on
        # its own once the app opens
        self.connect_tablet()
        self._refresh_usb()
        # Detect leftover virtual displays from a crash/killed previous
        # run (driver auto-unplugs its adds on handle loss, but the OS
        # display configuration can survive). Detection only, on the GUI
        # thread is fine (a couple of GDI queries): the user decides
        # whether to clean them up via the prompt below.
        self._detect_leftover_vdd()

    def _detect_leftover_vdd(self) -> None:
        """Read-only leftover VDD check at startup; informs the user.

        No cleanup happens at startup anymore: cleaning up silently can
        yank display configuration away from the user's working setup
        (e.g. a leftover they are actually using), so we report the
        count and let the user decide (the driver card's 强制关闭 button
        stays available for a manual sweep)."""
        try:
            from virtual_display import device
            leftovers = device.attached_vdd_displays()
        except Exception:  # noqa: BLE001
            log.exception("startup VDD leftover detection failed")
            return
        if not leftovers:
            return
        desc = "、".join(f"{d.device}({d.width}x{d.height})"
                         for d in leftovers[:4])
        more = "" if len(leftovers) <= 4 else \
            f" 等 {len(leftovers)} 个"
        log.warning("startup: %d leftover VDD display(s): %s%s",
                    len(leftovers), desc, more)
        InfoBar.warning(
            "检测到残留虚拟屏",
            f"检测到 {len(leftovers)} 个残留的虚拟显示器"
            f"（疑似上次程序异常退出遗留）：{desc}{more}。"
            "未自动清理——可稍后在「虚拟屏驱动」卡片手动强制关闭。",
            duration=8000,
            parent=self,
        )

    # ---- mode --------------------------------------------------------------
    def set_mode(self, mode: Mode | None) -> None:
        if mode != self._mode:
            log.info("mode -> %s", mode.value if mode else "paused")
            prev_mode = self._mode
            if mode == Mode.EXTEND:
                try:
                    self._enter_extend()
                except Exception as exc:
                    # Never stay half-entered: the 400ms mode poll would
                    # re-apply extend forever (the widget says extend,
                    # _mode says otherwise -> infinite create loop).
                    log.error("enter extend failed: %s", exc)
                    try:
                        self._leave_extend()
                    except Exception:
                        log.exception(
                            "leave extend during failed enter")
                    # Degrade to closed (nothing selected): do NOT fall
                    # back into share - the user never asked for it.
                    # Also reset the segmented widget to "关闭" so
                    # _poll_mode sees closed instead of retrying extend
                    # forever. The plain segmented picker has no paused
                    # state, so closed is the closest idle state.
                    mode = None
                    self.conn_page.select_mode(Mode.CLOSED.value)
                    InfoBar.error(
                        "拓展模式", f"进入拓展模式失败：{exc}，已回到未选择状态",
                        duration=5000, parent=self)
            elif prev_mode == Mode.EXTEND:
                self._leave_extend()
            self._mode = mode
            if mode == Mode.SHARE:
                self._enter_share()
            elif prev_mode == Mode.SHARE:
                self.share.leave()
            self.stats_page.set_mode(
                (mode or Mode.SHARE).value)
            self._restart_pump()
            if self._connected:
                # keep the tablet's UI in sync (cursor overlay, decoder);
                # pump restarted above so grabber_size() is current
                cfg = {"t": "config", "mode":
                       (mode or Mode.SHARE).value, "fps": self.settings.fps}
                if mode is not None and mode != Mode.SHARE:
                    w, h = self.pump.grabber_size()
                    if w and h:
                        cfg["w"], cfg["h"] = w, h
                self.host.send_json(cfg)

    # ---- extend mode (virtual display) --------------------------------------
    def _enter_extend(self) -> None:
        """Create the VDD virtual display and stream it to the tablet.

        Order matters: add display -> wait for the OS to see it ->
        set mode (res/position) -> start the pump pointed at the new
        display. The pump needs the monitor index, which only exists
        after the display is visible, hence the flow.
        """
        # place the virtual display to the right of the primary monitor
        # so its capture rect cannot collide with an existing display
        # (both at (0,0) would make enum_monitors() ambiguous)
        vdd_x, vdd_y = self._primary_monitor_placement()
        session = VirtualDisplaySession(
            width=self.settings.extend_w,
            height=self.settings.extend_h,
            hz=self.settings.extend_hz,
            x=vdd_x, y=vdd_y)
        # The driver's built-in mode list is enough for the app's common
        # resolutions: create the display with WxH and switch modes via
        # DisplayConfig (no registry presetSlots, no admin needed).
        try:
            dev = session.start()
        except Exception as exc:  # driver missing / admin needed / timeout
            log.error("extend mode: virtual display failed: %s", exc)
            InfoBar.error("拓展模式", f"虚拟显示器创建失败：{exc}",
                          duration=5000, parent=self)
            self._vdd = None
            return
        self._vdd = session
        self._vdd_rect = (dev.x, dev.y, dev.width, dev.height)
        # find the capture index whose rect IS the virtual display
        # (enum_monitors is left-most first; don't guess the position).
        # GDI's monitor store can lag a moment behind the newly attached
        # display; retry briefly instead of falling back to the primary
        # monitor (which would stream the wrong screen to the tablet).
        self._vdd_monitor = -1
        try:
            from capture.dxgi_capture import enum_monitors
            for _attempt in range(4):
                for i, m in enumerate(enum_monitors()):
                    if m["rect"] == self._vdd_rect:
                        self._vdd_monitor = i
                        break
                if self._vdd_monitor >= 0:
                    break
                time.sleep(0.5)
        except Exception as exc:
            log.warning("extend: monitor lookup failed: %s", exc)
        if self._vdd_monitor < 0:
            log.warning("extend: vdd rect %s not found in GDI list; "
                        "pump will fall back to primary",
                        self._vdd_rect)
        # Probe the codec label for the stats page. Guarded hard: an
        # exception here must not propagate out of _enter_extend, or
        # set_mode() leaves _mode updated while the widget still shows
        # extend -> _poll_mode re-applies extend every 400ms and loops.
        try:
            self._vdd_encoder = self._probe_encoder_label()
        except Exception as exc:  # noqa: BLE001
            log.warning("encoder probe failed: %s", exc)
            self._vdd_encoder = ""
        log.info("extend: virtual display at (%s,%s) %sx%s (capture idx %s)",
                 dev.x, dev.y, dev.width, dev.height, self._vdd_monitor)

    def _leave_extend(self) -> None:
        session = self._vdd
        self._vdd = None
        self._vdd_rect = (0, 0, 0, 0)
        self._vdd_monitor = -1
        if session is not None:
            try:
                session.stop()  # unplug + release handle
            except Exception as exc:
                log.error("extend: virtual display removal failed: %s", exc)
            # Belt-and-braces: stop() normally leaves nothing behind, but
            # verify at OS level (crash/kill leftovers land here too); the
            # force path is harmless when the display is already gone.
            try:
                from virtual_display import vdd
                n = vdd.force_remove_all()
                if n:
                    log.warning("extend: swept %d leftover VDD displays",
                                n)
            except Exception:  # noqa: BLE001
                log.exception("extend: leftover VDD sweep failed")
        else:
            log.info("extend: leaving without a live session")

    # ---- share mode (tablet-sized virtual display) ---------------------------
    def _enter_share(self) -> None:
        """Share mode: bring up the tablet-sized VDD beside the PC.

        The tablet must be connected first (enter() needs its real
        resolution from hello); on connect _on_connected re-enters.
        """
        if not self._connected:
            return
        w, h = self.share.tablet_size()
        if not w or not h:
            return  # size unknown yet; entered from _on_connected
        if not self.share.enter(w, h):
            InfoBar.error("共享模式", "虚拟显示器创建失败：请以管理员身份运行 PC 程序后重试",
                          duration=5000, parent=self)

    @staticmethod
    def _probe_encoder_label() -> str:
        """Small label for the stats page (probe without encoding).

        Must never raise: this runs inside _enter_extend, and an
        exception here used to leave the UI's mode segmented widget
        out of sync with the app state (every 400ms poll re-applied
        the mode -> virtual display + probe -> exception, looping).
        """
        try:
            enc = Encoder(64, 64, 1, 100, on_video=None)
            return enc._codec_name or "unknown"
        except Exception as exc:  # noqa: BLE001
            log.warning("encoder probe failed: %s", exc)
            return ""

    @staticmethod
    def _primary_monitor_placement() -> tuple[int, int]:
        """(x, y) to place the virtual display beside the primary REAL monitor.

        Leftover VDD displays (crashed sessions, force-remove residue) are
        skipped: a stale VDD sitting to the right used to push the new
        display past the virtual-desktop edge, CDS could not place it,
        the mode change failed and the tablet saw a black extend screen.
        """
        try:
            from virtual_display import device, vdd
            real = [d for d in device.list_displays()
                    if d.attached
                    and vdd.VDD_DISPLAY_ID not in d.device_id.upper()]
            primary = next((d for d in real if d.primary),
                           real[0] if real else None)
            if primary is not None:
                return (primary.x + primary.width, primary.y)
        except Exception as exc:
            log.debug("primary monitor lookup failed: %s", exc)
        return (0, 0)

    def _restart_pump(self) -> None:
        self.pump.stop()
        if self._connected and self._mode in (Mode.MIRROR, Mode.EXTEND):
            if self._mode == Mode.EXTEND:
                # capture the virtual display itself; index was resolved
                # when the session started (-1 = not found -> primary)
                monitor = self._vdd_monitor if self._vdd_monitor >= 0 else 0
            else:
                monitor = self.conn_page.monitor_index()
            # recreate pump so grabber captures the newly chosen display
            self.pump = VideoPump(self.host, self.settings, monitor)
            self.pump.start()
            self._push_video_config()
        self._apply_display_state()

    def _push_video_config(self) -> None:
        """Tell the tablet the real stream size (hello only echoes the
        tablet's own dims; decoder init needs the PC capture size)."""
        w, h = self.pump.grabber_size()
        if w and h:
            self.host.send_json({"t": "config", "mode": self._mode.value,
                                 "fps": self.settings.fps,
                                 "w": w, "h": h})

    def on_monitor_changed(self) -> None:
        """Mirror display selection changed: restart the pump with the new monitor."""
        if self._mode == Mode.MIRROR and self._connected:
            log.info("mirror display -> %s", self.conn_page.monitor_index())
            self._restart_pump()

    def _poll_mode(self) -> None:
        try:
            idx = self.conn_page.mode_index()
        except Exception:
            return
        if idx < 0:
            self.set_mode(None)  # all ticks unchecked -> paused
        elif idx < len(self.MODES):
            self.set_mode(self.MODES[idx])

    def _on_tablet_mode(self, mode_str: str) -> None:
        """Tablet switched its mode: follow it on the PC side.

        The tablet's mode choice is a command here - the PC ticks the same
        segment in the connection page (select_mode, no toggled echo) and
        applies the mode via the existing set_mode path. Ignored when the
        tablet is not connected (stale message racing a disconnect) and
        for unknown values.
        """
        if not self._connected:
            return
        mapping = {"share": Mode.SHARE, "mirror": Mode.MIRROR,
                   "extend": Mode.EXTEND, "closed": Mode.CLOSED}
        mode = mapping.get(mode_str)
        if mode is None:
            log.debug("ignoring unknown tablet mode: %r", mode_str)
            return
        self.conn_page.select_mode(mode.value)
        self.set_mode(mode)

    def _on_tablet_rotate(self, data: dict) -> None:
        """Tablet rotated: rebuild the tablet-sized VDD at the new size."""
        if not self._connected or self._mode != Mode.SHARE:
            return  # only the share VDD tracks the tablet's resolution
        self.share.on_rotate(int(data.get("w", 0)), int(data.get("h", 0)))

    def _on_tablet_clipboard(self, text: str) -> None:
        """Android clipboard changed: write it into the local clipboard."""
        if not self._connected:
            return
        self.share.on_clipboard(text)

    def _show_share_error(self, message: str) -> None:
        """User-visible share-mode failure (e.g. declined elevation)."""
        QMessageBox.critical(self, "共享模式提示", message)

    # ---- USB (adb reverse) ---------------------------------------------------
    def _refresh_usb(self) -> None:
        """Kick an adb poll for the tablet (never blocks the GUI thread).

        adb detection stats every PATH entry (shutil.which); one dead
        network share in PATH used to hang the GUI thread inside
        __init__ -> _refresh_usb, so the main window never showed. The
        poll itself runs on a worker thread and the UI update comes back
        via the _usb_updated signal. Single-flight: while a poll is
        running, further ticks are skipped.
        """
        if self._usb_busy:
            return
        self._usb_busy = True
        threading.Thread(target=self._usb_poll, daemon=True,
                         name="usb-poll").start()

    def _usb_poll(self) -> None:
        """Worker body: detect the tablet and keep the reverse tunnel up."""
        try:
            serials = list_devices()
        except Exception:
            serials = []
        serial: str | None = None
        if serials:
            serial = self._usb_serial if self._usb_serial in serials \
                else serials[0]
            self._usb_serial = serial
            setup_reverse(serial, self.settings.tablet_port)
        self._usb_updated.emit(serial)

    def _apply_usb_result(self, serial: str | None) -> None:
        """GUI-thread side of the USB poll (runs via _usb_updated)."""
        self._usb_busy = False
        if serial:
            self.conn_page.set_usb_ready(True, serial)
        elif self._usb_serial is not None:
            self._usb_serial = None
            self.conn_page.set_usb_ready(False)

    def refresh_usb_now(self) -> None:
        """Manual retry: re-poll adb and re-create the reverse tunnel."""
        self._usb_serial = None  # force re-detection
        self._refresh_usb()

    def _shutdown_usb(self) -> None:
        if self._usb_serial:
            remove_reverse(self._usb_serial, self.settings.tablet_port)
            self._usb_serial = None

    # ---- connection ---------------------------------------------------------
    def connect_tablet(self, ip: str | None = None) -> None:
        """Start the WS server and wait for the tablet to connect.

        The asyncio loop MUST stay alive after serve(): run_until_complete
        would kill the loop the moment serve() returns, leaving the port
        listening at kernel level but dead (TCP probes succeed, WS
        handshakes time out, server side piles up CLOSE_WAIT)."""
        if self._host_started:
            return
        self._host_started = True
        self.settings_page.read_settings(self.settings)
        loop = asyncio.new_event_loop()

        async def run() -> None:
            try:
                await self.host.start()
                await asyncio.Event().wait()  # keep the loop running forever
            except Exception as exc:
                # ws thread must not touch widgets directly; the signal
                # is queued onto the GUI thread for us
                self._host_failed.emit(repr(exc))

        def _runner() -> None:
            loop.run_until_complete(run())

        threading.Thread(target=_runner, daemon=True,
                         name="ws-thread").start()

    def disconnect_tablet(self) -> None:
        self.host.stop()

    # ---- tablet input -> Windows (mirror/extend only) -----------------------
    def _on_tablet_input(self, events: list) -> None:
        if not self._connected:
            return
        # local input-rate counters for the stats page: count every
        # tablet touch before mode filtering, so touch/pen show a rate
        # even in share mode (the events are consumed locally there)
        for ev in events:
            tool = ev.tool
            if tool == "pen":
                self._input_counts["pen"] += 1
            elif tool in ("touch", "finger"):
                self._input_counts["touch"] += 1
            else:
                self._input_counts["mouse"] += 1
        if self._mode != Mode.MIRROR and self._mode != Mode.EXTEND:
            # share/paused: tablet touch stays local to Android
            return
        # mirror/extend: normalized 0..1 over the streamed area -> virtual
        # screen pixels of the mirrored monitor (extend: whole desktop).
        # The injector routes pen/finger to InjectTouchInput and mouse
        # events to absolute SendInput (move + button edges per id).
        pen_events = [self._resolve(ev) for ev in events
                      if ev.tool in ("pen", "finger", "mouse")]
        if pen_events:
            if self._pen_injector is None:
                self._pen_injector = PenInjector()
            self._pen_injector.inject(pen_events)
        # local input-rate counters for the stats page
        for ev in events:
            tool = ev.tool
            if tool in self._input_counts:
                self._input_counts[tool] += 1

    def _resolve(self, ev):
        """Normalized coords -> physical pixels on the mirrored display."""
        from input.injector import _virtual_screen
        if self._mode == Mode.MIRROR:
            from capture.dxgi_capture import enum_monitors
            idx = self.conn_page.monitor_index()
            try:
                ox, oy, w, h = enum_monitors()[idx]["rect"]
            except Exception:
                left, top, w, h = _virtual_screen()
                ox, oy = left, top
        elif self._mode == Mode.EXTEND and self._vdd_rect != (0, 0, 0, 0):
            # map onto the virtual display the tablet drives
            ox, oy, w, h = self._vdd_rect
        else:  # extend w/o live session: fall back to the whole desktop
            left, top, w, h = _virtual_screen()
            ox, oy = left, top
        if ev.size is not None:
            # contact area arrives normalized (like x/y) — scale to the
            # physical display so the contact rect matches the screen
            return replace(ev, x=ox + ev.x * w, y=oy + ev.y * h,
                           size=[ev.size[0] * w, ev.size[1] * h])
        return replace(ev, x=ox + ev.x * w, y=oy + ev.y * h)

    def _on_tablet_key(self, data: dict) -> None:
        send_key(data.get("name", ""), data.get("text", ""),
                 data.get("down", True), data.get("mods"))

    def _on_tablet_wheel(self, data: dict) -> None:
        send_mouse_wheel(int(data.get("dy", 0)))

    def _on_connected(self, hello: dict) -> None:
        self._connected = True
        self._connected_epoch = time.monotonic()
        self._device_name = hello.get("name") or "tablet"
        self._input_counts = {"mouse": 0, "keyboard": 0, "touch": 0, "pen": 0}
        self._input_window = (time.monotonic(), dict(self._input_counts))
        self._prev_sent_frames = 0
        InfoBar.success("已连接", hello.get("name", "tablet"),
                        duration=2000, parent=self)
        self.conn_page.set_connected(True, hello.get("name", "tablet"))
        self.share.set_tablet_size(int(hello.get("w", 0)),
                                   int(hello.get("h", 0)))
        if self._mode == Mode.SHARE:
            # bring up the tablet-sized VDD once its resolution is known
            self.share.enter(int(hello.get("w", 0)), int(hello.get("h", 0)))
        # push current mode to the tablet (paused is reported as share;
        # the tablet keeps no decoder live then)
        mode = self._mode if self._mode is not None else Mode.SHARE
        self.host.send_json({"t": "config", "mode": mode.value,
                             "fps": self.settings.fps})
        if self._mode is not None and self._mode != Mode.SHARE:
            # Rebuild the pump: on a fresh connect the old grabber still
            # targets whatever monitor it was created for, and in extend
            # mode that must be the VDD (self._restart_pump resolves
            # _vdd_monitor). Starting the stale pump would stream the
            # whole virtual desktop -> tablet sees black/wrong-size
            # frames. _restart_pump also pushes the config with w/h
            # before the first video frames arrive.
            self._restart_pump()
        self._apply_display_state()
        self._feed_stats()

    def _on_disconnected(self, reason: str) -> None:
        self._connected = False
        self.pump.stop()
        self.share.leave()   # drop VDD + clipboard watcher
        # Drop extend state too: after a disconnect the session is over,
        # so on reconnect the tablet must not inherit the old mode (the
        # Android side reports share/closed on its connection screen;
        # keeping a stale extend/mirror mode here would push it back).
        try:
            self._leave_extend()
        except Exception:
            log.exception("leave extend on disconnect")
        self._mode = None
        self.conn_page.select_mode(Mode.CLOSED.value)
        self.share.reset()   # forget tablet size/geometry
        self.conn_page.set_connected(False, reason[:60])
        self._apply_display_state()
        self.stats_page.update({})
        self.stats_page.set_mode(None)
        self.stats_page.set_connected(False)
        self._input_counts = {"mouse": 0, "keyboard": 0, "touch": 0, "pen": 0}
        self._input_window = (time.monotonic(), dict(self._input_counts))
        InfoBar.error("断开", reason[:80], duration=2000, parent=self)

    def _on_stats(self, data: dict) -> None:
        self._tablet_stats.update(data)
        self._feed_stats()

    def _feed_stats(self) -> None:
        """Merge tablet-reported stats with PC-side counters once a second.

        The tablet only knows its own receive side (fps/rtt/queue/drop);
        the PC side additionally counts frames sent, bytes, encoder label,
        mode and input event rates — this is where the two sides meet.
        """
        if not self._connected:
            return
        t = time.monotonic()
        window_start, window_counts = self._input_window
        rates = {}
        for key, count in self._input_counts.items():
            rates[key] = int((count - window_counts.get(key, 0))
                             / max(0.001, t - window_start))
        self._input_window = (t, dict(self._input_counts))

        # send-fps over the last tick (frames reported by the pump)
        pump = self.pump
        w, h = pump.grabber_size()
        sent_fps = 0 if w == 0 else max(0, pump.sent_frames
                                        - self._prev_sent_frames)
        self._prev_sent_frames = pump.sent_frames
        stream = {
            "width": w, "height": h,
            "encoder": self._vdd_encoder or pump.encoder_label or "",
            "bitrate_kbps": self.settings.bitrate_kbps,
            "fps": sent_fps,
            "frames": pump.sent_frames,
        }
        stats_page = self.stats_page
        stats_page.set_device(self._device_name)
        stats_page.set_mode(self._mode.value if self._mode else None)
        stats_page.set_stream(**stream)
        stats_page.set_input_rates(
            mouse=rates.get("mouse"), keyboard=rates.get("keyboard"),
            touch=rates.get("touch"), pen=rates.get("pen"))
        stats_page.set_connected(True)
        # tablet receive side keeps flowing through update() untouched
        stats_page.update(self._tablet_stats)

    # ---- PC input routing -----------------------------------------------------
    def _on_mouse_event(self, name, x, y, delta) -> None:
        if self._mode == Mode.SHARE:
            self.share.on_mouse(name, x, y, delta)
            return
        # mirror/extend: touch/pen comes from the tablet into the PC;
        # PC mouse stays on the PC (no focus stealing needed).

    def _on_key_event(self, name: str, text: str, down: bool) -> None:
        if self._mode == Mode.SHARE:
            self.share.on_key(name, text, down)
            return
        send_key(name, text, down, None)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self.mouse.is_alive():
            self.mouse.start()
        if not self.keyboard.is_alive():
            self.keyboard.start()

    def _apply_display_state(self) -> None:
        """Share mode now owns its VDD inside ShareController; nothing to
        do here (kept as a no-op hook for callers left by other modes)."""
        return

    # ---- tray (owned by main.py, attached here) -----------------------------
    def attach_tray(self, tray) -> None:
        self._tray = tray

    def show_window(self) -> None:
        self.show()
        self.raise_()
        self.activateWindow()

    def quit_app(self) -> None:
        self._leave_extend()  # drop the virtual display before exit
        self.share.leave()    # share mode VDD + clipboard watcher too
        self._shutdown_usb()
        QApplication.quit()

    def closeEvent(self, event) -> None:
        # Tray lives: X only hides, app stays in the tray until 退出.
        # No tray available: hiding would strand the window, so honor close.
        if self._tray is None or not self._tray.is_visible():
            event.accept()
            self._shutdown_usb()
            return
        event.ignore()
        self.hide()
        self._tray.notify("ScreenConnect", "已最小化到系统托盘，双击托盘图标恢复。")
