"""Connection page: USB (adb reverse) + IP connection + mode picker."""
from __future__ import annotations

import socket
import threading
import time

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import QHBoxLayout, QVBoxLayout, QWidget
from qfluentwidgets import (BodyLabel, CardWidget, ComboBox, FluentIcon,
                            InfoBar, PrimaryPushButton, PushButton,
                            SegmentedWidget, StrongBodyLabel)

from capture.dxgi_capture import enum_monitors
from models import Mode
from virtual_display import install as vdd_install


def detect_local_ips() -> list[str]:
    """All usable non-loopback IPv4 addresses, acquired at runtime.

    A UDP "connect" only selects the route (no packets are sent); the
    hostname resolution adds addresses of the other NICs. If nothing is
    found we fall back to loopback so the UI still renders.
    """
    ips: list[str] = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and ip != "127.0.0.1":
            ips.append(ip)
    except OSError:
        pass
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if ip not in ips and not ip.startswith("127."):
                ips.append(ip)
    except OSError:
        pass
    if not ips:
        ips.append("127.0.0.1")
    return ips


class _ActionRelay(QObject):
    """GUI-thread relay for vdd maintenance actions (install/uninstall/
    force-cleanup).

    The work runs on a plain threading.Thread with no QEventLoop; calling
    QTimer.singleShot from there lands on a thread whose event dispatcher
    is already gone once the thread exits, so the callback never runs
    and the UI stays 处理中… forever (the reported bug). Emitting this
    signal instead queues the slot onto the GUI thread safely.
    """
    finished = Signal(str, bool)


class ConnPage(QWidget):
    MODES = (Mode.CLOSED, Mode.SHARE, Mode.MIRROR, Mode.EXTEND)
    MODE_HINTS = {
        Mode.SHARE: "共享：平板独立运行；鼠标滑出屏幕右侧 → 平板虚拟光标",
        Mode.MIRROR: "镜像：平板投屏主显示器，触控/手写笔同步到 PC",
        Mode.EXTEND: "拓展：平板作为虚拟副屏，可拖动窗口到平板",
        Mode.CLOSED: "关闭：停止所有模式（投屏暂停，连接保持）",
    }

    def __init__(self, win) -> None:
        super().__init__()
        self._win = win
        # Created on the GUI thread; worker threads only emit its signal.
        self._action_relay = _ActionRelay(self)
        self._action_relay.finished.connect(self._on_action_finished)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 12)
        layout.setSpacing(12)

        # ---------- card 1: USB (adb reverse, recommended) ----------
        usb_card = CardWidget(self)
        usb_card.setMinimumWidth(340)
        ul = QVBoxLayout(usb_card)
        ul.setContentsMargins(16, 16, 16, 16)
        ul.setSpacing(10)

        head = StrongBodyLabel("USB 连接（adb reverse · 推荐）", usb_card)
        head.setFixedHeight(28)
        ul.addWidget(head)

        # adb link status first, then the communication (websocket) status.
        # Each row: uncolored prefix label + colored value label.
        usb_row = QHBoxLayout()
        usb_row.setSpacing(0)
        self.usb_label = BodyLabel("adb 状态: ", usb_card)
        self.usb_value = BodyLabel("检测中…", usb_card)
        usb_row.addWidget(self.usb_label)
        usb_row.addWidget(self.usb_value)
        ul.addLayout(usb_row)

        # single connection-status line (no separate green box around it):
        # only the value text turns green when the tablet is connected.
        status_row = QHBoxLayout()
        status_row.setSpacing(0)
        self.status_label = BodyLabel("连接状态: ", usb_card)
        self.status_value = BodyLabel("未连接", usb_card)
        status_row.addWidget(self.status_label)
        status_row.addWidget(self.status_value)
        ul.addLayout(status_row)

        self.usb_retry_btn = PrimaryPushButton("重试 USB", usb_card)
        self.usb_retry_btn.clicked.connect(
            lambda: self._win.refresh_usb_now())
        ul.addWidget(self.usb_retry_btn)

        ul.addWidget(BodyLabel(
            "PC 自动建立 adb reverse 隧道后，平板 App 搜索其自身的 "
            "127.0.0.1:8765 即可，全程无网络配置。平板插上 USB、"
            "授权调试后本页显示绿色就绪。",
            usb_card))

        # ---------- card 1: virtual display driver (needed by extend mode) ---
        drv_card = CardWidget(self)
        drv_card.setMinimumWidth(340)
        dl = QVBoxLayout(drv_card)
        dl.setContentsMargins(16, 16, 16, 16)
        dl.setSpacing(10)

        head3 = StrongBodyLabel("虚拟屏驱动（拓展模式需要）", drv_card)
        head3.setFixedHeight(28)
        dl.addWidget(head3)

        drv_row = QHBoxLayout()
        drv_row.setSpacing(0)
        self.drv_label = BodyLabel("驱动状态: ", drv_card)
        self.drv_value = BodyLabel("检测中…", drv_card)
        drv_row.addWidget(self.drv_label)
        drv_row.addWidget(self.drv_value)
        dl.addLayout(drv_row)

        drv_btn_row = QHBoxLayout()
        drv_btn_row.setSpacing(8)
        self.drv_install_btn = PrimaryPushButton("安装驱动", drv_card)
        self.drv_install_btn.clicked.connect(
            lambda: self._on_driver_action("install"))
        self.drv_uninstall_btn = PushButton("卸载驱动", drv_card)
        self.drv_uninstall_btn.clicked.connect(
            lambda: self._on_driver_action("uninstall"))
        drv_btn_row.addWidget(self.drv_install_btn)
        drv_btn_row.addWidget(self.drv_uninstall_btn)
        dl.addLayout(drv_btn_row)

        # Force-close: for leftovers after a crash / killed app - the
        # driver unplugs adds when its handle is lost, but attached VDD
        # display configuration can still linger in Windows.
        self.drv_force_btn = PushButton("强制关闭所有虚拟屏", drv_card)
        self.drv_force_btn.clicked.connect(self._cleanup_all_vdd)
        dl.addWidget(self.drv_force_btn)

        dl.addWidget(BodyLabel(
            "拓展模式需要 Parsec 虚拟屏驱动：安装后平板才能作为虚拟副屏。"
            "安装包位于项目 tools\\ 目录（parsec-vdd-*.exe，自动匹配版本），"
            "点击按钮手动触发，UAC 授权后静默安装。", drv_card))

        layout.addWidget(usb_card)

        # ---------- card 3: IP (manual, WiFi / tethering) ----------
        ip_card = CardWidget(self)
        ip_card.setMinimumWidth(340)
        il = QVBoxLayout(ip_card)
        il.setContentsMargins(16, 16, 16, 16)
        il.setSpacing(10)

        head2 = StrongBodyLabel("IP 连接（WiFi / USB 网络共享）", ip_card)
        head2.setFixedHeight(28)
        il.addWidget(head2)

        # PC's own address(es) on its network interfaces, acquired at
        # runtime (never hardcoded): the tablet fills one of these into
        # its "IP 手动连接" card.
        self.listening_label = BodyLabel("", ip_card)
        self.listening_label.setWordWrap(True)
        il.addWidget(self.listening_label)
        self._render_listening_addr()

        self.port_test_btn = PrimaryPushButton("测试本机端口", ip_card)
        self.port_test_btn.clicked.connect(self._test_port)
        il.addWidget(self.port_test_btn)

        il.addWidget(BodyLabel(
            "平板与 PC 连同一路由器（或开启 USB 网络共享）时，"
            "把上面的地址填到平板 App 的「IP 手动连接」卡片。",
            ip_card))

        layout.addWidget(ip_card)

        # ---------- mode (shared by both paths) ----------
        mode_card = CardWidget(self)
        mode_card.setMinimumWidth(340)
        ml = QVBoxLayout(mode_card)
        ml.setContentsMargins(16, 16, 16, 16)
        ml.setSpacing(12)
        self.mode = SegmentedWidget(mode_card)
        self.mode.addItem("closed", "关闭", icon=FluentIcon.POWER_BUTTON)
        self.mode.addItem("share", "共享", icon=FluentIcon.SHARE)
        self.mode.addItem("mirror", "镜像", icon=FluentIcon.CAMERA)
        self.mode.addItem("extend", "拓展", icon=FluentIcon.LAYOUT)
        # Default segment: "关闭" - idle start state. Plain (non-toggle)
        # picker: one segment is always selected, so the default cannot
        # be unselected.
        self.mode.setCurrentItem("closed")
        ml.addWidget(self.mode)
        self.hint = BodyLabel(self.MODE_HINTS[Mode.SHARE], mode_card)
        self.hint.setWordWrap(True)
        self.hint.setText(
            self.MODE_HINTS[Mode.SHARE] +
            "选择「关闭」时停止所有模式（连接保持）。")
        ml.addWidget(self.hint)

        # mirror display picker (only shown in mirror mode)
        self.mon_label = BodyLabel("镜像投到平板的 PC 显示器:", mode_card)
        self.mon_label.setVisible(False)
        ml.addWidget(self.mon_label)
        self.mon_combo = ComboBox(mode_card)
        self.mon_combo.setMinimumWidth(200)
        self.mon_combo.currentIndexChanged.connect(self._on_monitor)
        self.mon_combo.setVisible(False)
        ml.addWidget(self.mon_combo)
        layout.addWidget(mode_card)

        # ---------- card 1: virtual display driver (needed by extend mode) ---
        # Lives at the bottom: it is install/maintenance tooling, not part
        # of the connect flow.
        layout.addWidget(drv_card)
        layout.addStretch(1)

        # Plain (non-toggle) segmented picker: one of the four segments is
        # always selected - "关闭" is both first and the default, and the
        # user cannot unselect it (no paused state).
        self.mode.currentItemChanged.connect(self._on_mode_changed)
        self.refresh_monitors()
        self.refresh_driver()

    # ---- virtual display driver card --------------------------------------
    def refresh_driver(self) -> None:
        """Re-detect driver state (Status / version / installer presence)."""
        try:
            st = vdd_install.detect()
        except Exception:
            st = {"installed": False, "version": "",
                  "installer": None}
        if st["installed"]:
            self._set_colored(
                self.drv_value, f"已安装" + (f"（v{st['version']}）"
                                            if st["version"] else ""),
                "#21a366")
            self.drv_uninstall_btn.setEnabled(True)
            self.drv_install_btn.setEnabled(False)
        else:
            self._set_colored(
                self.drv_value,
                "未安装（拓展模式不可用）"
                if not st["installer"]
                else "未安装，点击下方按钮安装",
                "#9a9a9a" if st["installer"] else "#c0504d")
            self.drv_install_btn.setEnabled(bool(st["installer"]))
            self.drv_uninstall_btn.setEnabled(False)

    def _on_driver_action(self, action: str) -> None:
        """Install/uninstall on button click (user-initiated only).
        Elevated process is detached; the UI thread stays responsive and
        re-detects a few seconds later when the UAC flow has settled."""
        self.drv_install_btn.setEnabled(False)
        self.drv_uninstall_btn.setEnabled(False)
        self.drv_value.setText("处理中…" if action == "install"
                               else "卸载中…")

        def work() -> None:
            try:
                if action == "install":
                    vdd_install.install()
                    msg = "安装已启动，完成后自动刷新状态"
                else:
                    vdd_install.uninstall()
                    msg = "卸载已启动，完成后自动刷新状态"
                ok = True
                # Elevated process is detached; let the UAC flow settle
                # before re-detecting (sleep on the worker thread).
                time.sleep(8000 if action == "install" else 4000)
            except Exception as exc:
                msg = f"{'安装' if action == 'install' else '卸载'}失败: {exc}"
                ok = False
            self._action_relay.finished.emit(msg, ok)

        threading.Thread(target=work, daemon=True,
                         name="vdd-driver-action").start()

    def _cleanup_all_vdd(self) -> None:
        """Force-close all virtual displays (leftover cleanup).

        Driver-side removes run first (works while our handle is alive);
        OS-level detach then sweeps attached VDD monitors that outlived
        a crashed app. Same busy state as the startup prompt so the
        button can never get stuck on 处理中…"""
        self.set_cleanup_button_busy(True)

        def work() -> None:
            try:
                from virtual_display import vdd
                n = vdd.force_remove_all()
                msg = (f"已强制关闭所有虚拟屏（清理残留 {n} 个）"
                       if n else "没有残留的虚拟屏")
                ok = True
            except Exception as exc:  # noqa: BLE001
                msg = f"强制关闭失败: {exc}"
                ok = False
            self._action_relay.finished.emit(msg, ok)

        threading.Thread(target=work, daemon=True,
                         name="vdd-force-close").start()

    def _on_action_finished(self, msg: str, ok: bool) -> None:
        """GUI-thread slot: refresh driver state + report (relayed from
        worker threads). Also releases the cleanup-button busy state."""
        self.set_cleanup_button_busy(False)
        self.refresh_driver()
        InfoBar.info("虚拟屏驱动", msg, duration=4000, parent=self)

    def set_cleanup_button_busy(self, busy: bool) -> None:
        """One shared busy state for the cleanup button (manual + startup).

        While busy the button is disabled and reads 处理中…; every path
        that runs a cleanup must call this, otherwise a failure inside
        the worker thread leaves the button stuck on 处理中… forever."""
        self.drv_force_btn.setEnabled(not busy)
        self.drv_force_btn.setText("处理中…" if busy
                                   else "强制关闭所有虚拟屏")

    def _on_mode_changed(self, key: str) -> None:
        """Segment switched (user or tablet driven).

        Visibility only: the monitor picker shows in mirror mode. Mode
        application goes through the 400ms _poll_mode in main_window.
        """
        self.mon_label.setVisible(key == Mode.MIRROR.value)
        self.mon_combo.setVisible(key == Mode.MIRROR.value)

    def refresh_monitors(self) -> None:
        """(Re)fill the mirror display combo; keep current selection."""
        try:
            monitors = enum_monitors()
        except Exception:
            monitors = []
        cur = self.mon_combo.currentText()
        self.mon_combo.blockSignals(True)
        self.mon_combo.clear()
        if not monitors:
            self.mon_combo.addItem("主显示器")
        for i, m in enumerate(monitors):
            name = m["name"] or f"显示器 {i + 1}"
            self.mon_combo.addItem(f"{name} · {m['rect'][2]}x{m['rect'][3]}")
        if cur and self.mon_combo.findText(cur) >= 0:
            self.mon_combo.setCurrentText(cur)
        else:
            self.mon_combo.setCurrentIndex(0)
        self.mon_combo.blockSignals(False)

    def monitor_index(self) -> int:
        """Selected monitor index (-1 = whole desktop)."""
        idx = self.mon_combo.currentIndex()
        try:
            monitors = enum_monitors()
        except Exception:
            monitors = []
        if idx < len(monitors):
            return idx
        return -1

    def _on_monitor(self) -> None:
        self._win.on_monitor_changed()

    def _render_listening_addr(self) -> None:
        """Show the PC's runtime-detected WS address(es) for the tablet."""
        port = self._win.settings.tablet_port
        ips = detect_local_ips()
        lines = [f"本机监听地址: ws://{ip}:{port}" for ip in ips]
        if len(ips) > 1:
            lines.append(
                f"（检测到 {len(ips)} 个网卡地址，同一网段时任一均可）")
        self.listening_label.setText("\n".join(lines))

    def _test_port(self) -> None:
        """Verify the local WS port is accepting connections."""
        try:
            with socket.create_connection(
                    ("127.0.0.1", self._win.settings.tablet_port),
                    timeout=2.0):
                InfoBar.success("端口正常",
                                f"127.0.0.1:{self._win.settings.tablet_port} 可连接",
                                duration=2000, parent=self)
        except OSError as exc:
            InfoBar.error("端口不通", str(exc), duration=3000, parent=self)

    @staticmethod
    def _set_colored(label, text: str, color: str) -> None:
        """Value text gets the accent color; the row prefix stays default."""
        label.setText(text)
        label.setStyleSheet(f"color: {color};")

    def set_connected(self, connected: bool, name: str) -> None:
        # name comes straight from the device's hello payload (e.g.
        # "tablet"); the Android side decides how to identify itself.
        # Prefix is uncolored; only the value is colored.
        if connected:
            self._set_colored(self.status_value,
                              f"已连接 · {name}", "#21a366")
        else:
            shown = name if name and name != "closed" else "未连接"
            color = "#9a9a9a" if shown == "未连接" else "#c0504d"
            self._set_colored(self.status_value, shown, color)

    def set_usb_ready(self, ready: bool, serial: str = "") -> None:
        if ready:
            self._set_colored(self.usb_value, f"已就绪 · {serial}", "#21a366")
        else:
            self._set_colored(
                self.usb_value,
                "未检测到设备（未装 adb 或未授权调试）", "#c0504d")

    def mode_index(self) -> int:
        """Selected mode index from SegmentedWidget; one of the four
        segments is always selected (default "关闭")."""
        try:
            key = self.mode.currentRouteKey()
        except Exception:
            return 0
        if key is None or key not in {m.value for m in self.MODES}:
            return -1
        return {m.value: i for i, m in enumerate(self.MODES)}[key]

    # ---- pass-throughs for main_window (widget-owned state) --------------
    def select_mode(self, route_key: str) -> None:
        """Driver selection without emitting: the 400ms _poll_mode picks
        the selection up anyway; emitting would echo back to main_window."""
        try:
            self.mode.setCurrentItem(route_key)
        except Exception:
            pass