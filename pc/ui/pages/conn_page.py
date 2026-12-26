"""Connection (Home) page: 5-mode switcher + contextual protocol type switcher ONLY
(phone_mirror -> scrcpy / Android Cast; pc_mirror & extend -> RDP / Moonlight) +
display picker + ADB/IP connection + Parsec VDD driver card.
All detailed protocol parameters live cleanly on SettingsPage.
"""
from __future__ import annotations

import socket
import threading
import time

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QHBoxLayout, QScrollArea, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    CardWidget,
    ComboBox,
    FluentIcon,
    InfoBar,
    LineEdit,
    PrimaryPushButton,
    PushButton,
    SegmentedWidget,
    StrongBodyLabel,
)

from capture.dxgi_capture import enum_monitors
from models import Mode
from virtual_display import install as vdd_install


def detect_local_ips() -> list[str]:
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
    finished = Signal(str, bool)


class ConnPage(QWidget):
    MODES = (
        Mode.CLOSED,
        Mode.PHONE_MIRROR,
        Mode.PC_MIRROR,
        Mode.EXTEND,
        Mode.SHARE,
    )
    MODE_HINTS = {
        Mode.CLOSED: "关闭：停止所有串流与虚拟屏（保持控制连接）",
        Mode.PHONE_MIRROR: "手机镜像：将安卓画面投到 PC 置顶窗口，底部常驻返回/主页/多任务三大金刚键",
        Mode.PC_MIRROR: "电脑镜像：将选中的 PC 显示器按原始比例投屏到安卓，支持手写笔与触控",
        Mode.EXTEND: "拓展：创建与安卓同分辨率的 Parsec 虚拟屏并投屏，安卓旋转时同步旋转虚拟屏",
        Mode.SHARE: "共享：鼠标滑入虚拟屏穿透操控安卓，拖入虚拟屏的 Win 窗口在安卓悬浮展示，支持同步旋转",
    }

    def __init__(self, win) -> None:
        super().__init__()
        self._win = win
        self._running_locked = False
        self._action_relay = _ActionRelay(self)
        self._action_relay.finished.connect(self._on_action_finished)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(14, 10, 14, 14)
        layout.setSpacing(12)
        scroll.setWidget(content)
        outer.addWidget(scroll)

        # ---------- card 1: Mode Switcher + Protocol Type Switcher ONLY ----------
        mode_card = CardWidget(content)
        ml = QVBoxLayout(mode_card)
        ml.setContentsMargins(16, 14, 16, 14)
        ml.setSpacing(10)

        m_head_row = QHBoxLayout()
        m_head_row.addWidget(StrongBodyLabel("协同模式（双端实时同步）", mode_card))
        m_head_row.addStretch(1)
        self.proto_badge = BodyLabel("协议: RDP", mode_card)
        self.proto_badge.setStyleSheet("color: #0078d4; font-weight: 600;")
        m_head_row.addWidget(self.proto_badge)
        ml.addLayout(m_head_row)

        self.mode = SegmentedWidget(mode_card)
        self.mode.addItem(Mode.CLOSED.value, "关闭", icon=FluentIcon.POWER_BUTTON)
        self.mode.addItem(Mode.PHONE_MIRROR.value, "手机镜像", icon=FluentIcon.PHONE)
        self.mode.addItem(Mode.PC_MIRROR.value, "电脑镜像", icon=FluentIcon.VIEW)
        self.mode.addItem(Mode.EXTEND.value, "拓展", icon=FluentIcon.LAYOUT)
        self.mode.addItem(Mode.SHARE.value, "共享", icon=FluentIcon.SHARE)
        self.mode.setCurrentItem(Mode.CLOSED.value)
        ml.addWidget(self.mode)

        self.hint = BodyLabel(self.MODE_HINTS[Mode.CLOSED], mode_card)
        self.hint.setWordWrap(True)
        ml.addWidget(self.hint)

        # Contextual protocol-type selector ONLY (detailed params remain in SettingsPage!)
        self.proto_box = QWidget(mode_card)
        pbl = QVBoxLayout(self.proto_box)
        pbl.setContentsMargins(0, 4, 0, 0)
        pbl.setSpacing(6)

        self.proto_title_lbl = BodyLabel("选择串流协议:", self.proto_box)
        pbl.addWidget(self.proto_title_lbl)

        # PC -> Android protocol type (shown in pc_mirror & extend)
        self.pc_proto_seg = SegmentedWidget(self.proto_box)
        self.pc_proto_seg.addItem("rdp", "RDP", icon=FluentIcon.VIEW)
        self.pc_proto_seg.addItem("moonlight", "Moonlight", icon=FluentIcon.SPEED_HIGH)
        self.pc_proto_seg.setCurrentItem(self._win.settings.protocol)
        self.pc_proto_seg.currentItemChanged.connect(self._on_home_pc_proto_changed)
        pbl.addWidget(self.pc_proto_seg)

        # Android -> PC protocol type (shown in phone_mirror)
        self.phone_proto_seg = SegmentedWidget(self.proto_box)
        self.phone_proto_seg.addItem("scrcpy", "scrcpy", icon=FluentIcon.PHONE)
        self.phone_proto_seg.addItem("android_cast", "安卓应用投屏", icon=FluentIcon.APPLICATION)
        self.phone_proto_seg.addItem("app_cast", "应用流转", icon=FluentIcon.TILES)
        init_phone_src = (
            self._win.settings.phone_mirror_source
            if self._win.settings.phone_mirror_source in ("scrcpy", "android_cast", "app_cast")
            else "scrcpy"
        )
        self.phone_proto_seg.setCurrentItem(init_phone_src)
        self.phone_proto_seg.currentItemChanged.connect(self._on_home_phone_proto_changed)
        pbl.addWidget(self.phone_proto_seg)

        # Compact app picker (shown ONLY in phone_mirror + app_cast!)
        self.app_cast_box = QWidget(self.proto_box)
        acl = QHBoxLayout(self.app_cast_box)
        acl.setContentsMargins(0, 2, 0, 0)
        acl.setSpacing(6)
        self.app_combo = ComboBox(self.app_cast_box)
        self.app_combo.setMinimumWidth(200)
        self.app_combo.addItem("虚拟桌面（在窗口内自选应用）", userData="")
        self.app_combo.currentIndexChanged.connect(self._on_app_cast_picked)
        self.app_refresh_btn = PushButton("刷新应用", self.app_cast_box)
        self.app_refresh_btn.clicked.connect(lambda: self._win.refresh_android_apps())
        acl.addWidget(self.app_combo, 1)
        acl.addWidget(self.app_refresh_btn)
        self.app_cast_box.setVisible(False)
        pbl.addWidget(self.app_cast_box)

        self.proto_box.setVisible(False)
        ml.addWidget(self.proto_box)

        # PC Mirror display selector (ComboBox, shown in pc_mirror mode)
        self.mon_label = BodyLabel("选择要镜像到安卓的电脑屏幕:", mode_card)
        self.mon_label.setVisible(False)
        ml.addWidget(self.mon_label)
        mon_row = QHBoxLayout()
        self.mon_combo = ComboBox(mode_card)
        self.mon_combo.setMinimumWidth(220)
        self.mon_combo.currentIndexChanged.connect(self._on_monitor)
        self.mon_combo.setVisible(False)
        self.mon_refresh_btn = PushButton("刷新屏幕", mode_card)
        self.mon_refresh_btn.setVisible(False)
        self.mon_refresh_btn.clicked.connect(self.refresh_monitors)
        mon_row.addWidget(self.mon_combo, 1)
        mon_row.addWidget(self.mon_refresh_btn)
        ml.addLayout(mon_row)
        layout.addWidget(mode_card)

        # ---------- card 2: USB / ADB Connection ----------
        usb_card = CardWidget(content)
        ul = QVBoxLayout(usb_card)
        ul.setContentsMargins(16, 14, 16, 14)
        ul.setSpacing(8)
        ul.addWidget(StrongBodyLabel("有线 / 无线 ADB 连接（adb reverse · 推荐）", usb_card))

        usb_row = QHBoxLayout()
        usb_row.addWidget(BodyLabel("ADB 设备: ", usb_card))
        self.usb_value = BodyLabel("检测中…", usb_card)
        usb_row.addWidget(self.usb_value, 1)
        ul.addLayout(usb_row)

        status_row = QHBoxLayout()
        status_row.addWidget(BodyLabel("控制通道: ", usb_card))
        self.status_value = BodyLabel("未连接", usb_card)
        status_row.addWidget(self.status_value, 1)
        ul.addLayout(status_row)

        btn_row = QHBoxLayout()
        self.usb_retry_btn = PrimaryPushButton("刷新 USB / ADB", usb_card)
        self.usb_retry_btn.clicked.connect(lambda: self._win.refresh_usb_now())
        btn_row.addWidget(self.usb_retry_btn)

        self.wireless_adb_edit = LineEdit(usb_card)
        self.wireless_adb_edit.setPlaceholderText("无线 ADB (如 192.168.1.50:5555)")
        btn_row.addWidget(self.wireless_adb_edit, 1)
        self.wireless_adb_btn = PushButton("连接", usb_card)
        self.wireless_adb_btn.clicked.connect(self._connect_wireless_adb)
        btn_row.addWidget(self.wireless_adb_btn)
        ul.addLayout(btn_row)

        ul.addWidget(BodyLabel(
            "PC 自动为控制端口 (8765) 与串流端口建立 adb reverse 隧道，"
            "安卓端连接 127.0.0.1 即可免配置使用；手机镜像模式复用同一 ADB 通道。",
            usb_card,
        ))
        layout.addWidget(usb_card)

        # ---------- card 3: Wireless IP Connection ----------
        ip_card = CardWidget(content)
        il = QVBoxLayout(ip_card)
        il.setContentsMargins(16, 14, 16, 14)
        il.setSpacing(8)
        il.addWidget(StrongBodyLabel("无线 / 局域网直连（WiFi / USB 网络共享）", ip_card))
        self.listening_label = BodyLabel("", ip_card)
        self.listening_label.setWordWrap(True)
        il.addWidget(self.listening_label)
        self._render_listening_addr()

        self.port_test_btn = PushButton("检测本机监听端口", ip_card)
        self.port_test_btn.clicked.connect(self._test_port)
        il.addWidget(self.port_test_btn)
        layout.addWidget(ip_card)

        # ---------- card 4: Parsec VDD Driver ----------
        drv_card = CardWidget(content)
        dl = QVBoxLayout(drv_card)
        dl.setContentsMargins(16, 14, 16, 14)
        dl.setSpacing(8)
        dl.addWidget(StrongBodyLabel("虚拟屏驱动（Parsec VDD · 拓展/共享模式）", drv_card))

        drv_row = QHBoxLayout()
        drv_row.addWidget(BodyLabel("驱动状态: ", drv_card))
        self.drv_value = BodyLabel("检测中…", drv_card)
        drv_row.addWidget(self.drv_value, 1)
        dl.addLayout(drv_row)

        drv_btn_row = QHBoxLayout()
        self.drv_install_btn = PrimaryPushButton("安装驱动", drv_card)
        self.drv_install_btn.clicked.connect(lambda: self._on_driver_action("install"))
        self.drv_uninstall_btn = PushButton("卸载驱动", drv_card)
        self.drv_uninstall_btn.clicked.connect(lambda: self._on_driver_action("uninstall"))
        self.drv_force_btn = PushButton("强制关闭所有虚拟屏", drv_card)
        self.drv_force_btn.clicked.connect(self._cleanup_all_vdd)
        drv_btn_row.addWidget(self.drv_install_btn)
        drv_btn_row.addWidget(self.drv_uninstall_btn)
        drv_btn_row.addWidget(self.drv_force_btn)
        dl.addLayout(drv_btn_row)
        layout.addWidget(drv_card)

        layout.addStretch(1)

        self.mode.currentItemChanged.connect(self._on_mode_changed)
        self.refresh_monitors()
        self.refresh_driver()

    def set_protocol_badge(self, protocol: str, detail: str = "") -> None:
        label = "Moonlight" if protocol == "moonlight" else "RDP"
        text = f"协议: {label}" + (f" ({detail})" if detail else "")
        self.proto_badge.setText(text)
        self.sync_protocol_controls(protocol, self._win.settings.phone_mirror_source)

    def sync_protocol_controls(self, pc_protocol: str, phone_source: str) -> None:
        self.pc_proto_seg.blockSignals(True)
        try:
            self.pc_proto_seg.setCurrentItem(
                "moonlight" if pc_protocol == "moonlight" else "rdp"
            )
        except Exception:
            pass
        finally:
            self.pc_proto_seg.blockSignals(False)

        self.phone_proto_seg.blockSignals(True)
        try:
            mapped = phone_source if phone_source in ("scrcpy", "android_cast", "app_cast") else "scrcpy"
            self.phone_proto_seg.setCurrentItem(mapped)
        except Exception:
            pass
        finally:
            self.phone_proto_seg.blockSignals(False)
        self._sync_app_cast_box_visibility()

    def set_android_apps(self, apps: list[tuple[str, str, bool]], selected_pkg: str = "") -> None:
        """Populate the App Continuity dropdown with launchable Android apps."""
        self.app_combo.blockSignals(True)
        self.app_combo.clear()
        self.app_combo.addItem("虚拟桌面（在窗口内自选应用）", userData="")
        for label, pkg, is_user in apps:
            tag = "" if is_user else " [系统]"
            self.app_combo.addItem(f"{label}{tag} ({pkg})", userData=pkg)
        target_pkg = selected_pkg or self._win.settings.app_cast_package
        if target_pkg:
            for i in range(self.app_combo.count()):
                if self.app_combo.itemData(i) == target_pkg:
                    self.app_combo.setCurrentIndex(i)
                    break
        self.app_combo.blockSignals(False)
        self.app_refresh_btn.setEnabled(True)
        self.app_refresh_btn.setText("刷新应用")

    def set_apps_loading(self, loading: bool) -> None:
        self.app_refresh_btn.setEnabled(not loading)
        self.app_refresh_btn.setText("读取中…" if loading else "刷新应用")

    def _on_app_cast_picked(self, _idx: int) -> None:
        pkg = self.app_combo.currentData() or ""
        text = self.app_combo.currentText()
        label = text.split(" (", 1)[0].replace(" [系统]", "").strip() if pkg else ""
        self._win.on_home_app_cast_selected(pkg, label)

    def _sync_app_cast_box_visibility(self) -> None:
        is_app_cast = (
            not self.phone_proto_seg.isHidden()
            and self.phone_proto_seg.currentRouteKey() == "app_cast"
        )
        self.app_cast_box.setVisible(is_app_cast)

    def load_protocol_settings(self, s) -> None:
        self.sync_protocol_controls(s.protocol, s.phone_mirror_source)

    def refresh_backend_status(self) -> None:
        pass

    def set_running_locked(self, locked: bool, mode: Mode) -> None:
        """Keep Home protocol type switcher usable, lock only VDD driver install/uninstall."""
        self._running_locked = locked
        if locked:
            self.drv_install_btn.setEnabled(False)
            self.drv_uninstall_btn.setEnabled(False)
        else:
            self.refresh_driver()

    def _update_mode_protocol_visibility(self, mode: Mode) -> None:
        if mode in (Mode.PC_MIRROR, Mode.EXTEND):
            self.proto_title_lbl.setText("选择串流协议（电脑 → 安卓）：")
            self.pc_proto_seg.setVisible(True)
            self.phone_proto_seg.setVisible(False)
            self.app_cast_box.setVisible(False)
            self.proto_box.setVisible(True)
        elif mode == Mode.PHONE_MIRROR:
            self.proto_title_lbl.setText("选择投屏方式（安卓 → 电脑）：")
            self.pc_proto_seg.setVisible(False)
            self.phone_proto_seg.setVisible(True)
            self.proto_box.setVisible(True)
            self._sync_app_cast_box_visibility()
        else:
            self.app_cast_box.setVisible(False)
            self.proto_box.setVisible(False)

    def _on_home_pc_proto_changed(self, key: str) -> None:
        if key in ("rdp", "moonlight"):
            self._win.on_home_pc_protocol_selected(key)

    def _on_home_phone_proto_changed(self, key: str) -> None:
        if key in ("scrcpy", "android_cast", "app_cast"):
            self._sync_app_cast_box_visibility()
            self._win.on_home_phone_protocol_selected(key)

    def _connect_wireless_adb(self) -> None:
        addr = self.wireless_adb_edit.text().strip()
        if not addr:
            return
        self._win.connect_wireless_adb(addr)

    # ---- virtual display driver card ----------------------------------------
    def refresh_driver(self) -> None:
        try:
            st = vdd_install.detect()
        except Exception:
            st = {"installed": False, "version": "", "installer": None}
        if st["installed"]:
            ver = f"（v{st['version']}）" if st["version"] else ""
            self._set_colored(self.drv_value, f"已安装{ver}", "#21a366")
            self.drv_uninstall_btn.setEnabled(not self._running_locked)
            self.drv_install_btn.setEnabled(False)
        else:
            self._set_colored(
                self.drv_value,
                "未安装（请点击安装）" if st["installer"] else "未安装且缺少 tools/parsec-vdd 安装包",
                "#9a9a9a" if st["installer"] else "#c0504d",
            )
            self.drv_install_btn.setEnabled(bool(st["installer"]) and not self._running_locked)
            self.drv_uninstall_btn.setEnabled(False)

    def _on_driver_action(self, action: str) -> None:
        self.drv_install_btn.setEnabled(False)
        self.drv_uninstall_btn.setEnabled(False)
        self.drv_value.setText("处理中…" if action == "install" else "卸载中…")

        def work() -> None:
            try:
                if action == "install":
                    vdd_install.install()
                    msg = "安装已启动，完成后自动刷新状态"
                else:
                    vdd_install.uninstall()
                    msg = "卸载已启动，完成后自动刷新状态"
                ok = True
                time.sleep(8 if action == "install" else 4)
            except Exception as exc:
                msg = f"{'安装' if action == 'install' else '卸载'}失败: {exc}"
                ok = False
            self._action_relay.finished.emit(msg, ok)

        threading.Thread(target=work, daemon=True, name="vdd-driver-action").start()

    def _cleanup_all_vdd(self) -> None:
        self.set_cleanup_button_busy(True)

        def work() -> None:
            try:
                from virtual_display import vdd
                n = vdd.force_remove_all()
                msg = f"已强制关闭所有虚拟屏（清理残留 {n} 个）" if n else "没有残留的虚拟屏"
                ok = True
            except Exception as exc:
                msg = f"强制关闭失败: {exc}"
                ok = False
            self._action_relay.finished.emit(msg, ok)

        threading.Thread(target=work, daemon=True, name="vdd-force-close").start()

    def _on_action_finished(self, msg: str, ok: bool) -> None:
        self.set_cleanup_button_busy(False)
        self.refresh_driver()
        InfoBar.info("虚拟屏驱动", msg, duration=4000, parent=self)

    def set_cleanup_button_busy(self, busy: bool) -> None:
        self.drv_force_btn.setEnabled(not busy)
        self.drv_force_btn.setText("处理中…" if busy else "强制关闭所有虚拟屏")

    def _on_mode_changed(self, key: str) -> None:
        mode = Mode.from_wire(key) or Mode.CLOSED
        is_pc_mirror = mode == Mode.PC_MIRROR
        self.mon_label.setVisible(is_pc_mirror)
        self.mon_combo.setVisible(is_pc_mirror)
        self.mon_refresh_btn.setVisible(is_pc_mirror)
        self._update_mode_protocol_visibility(mode)
        self.hint.setText(self.MODE_HINTS.get(mode, ""))
        self._win.on_ui_mode_selected(mode)

    def refresh_monitors(self) -> None:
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
            w, h = m["rect"][2], m["rect"][3]
            self.mon_combo.addItem(f"{name} · {w}×{h}")
        if cur and self.mon_combo.findText(cur) >= 0:
            self.mon_combo.setCurrentText(cur)
        else:
            self.mon_combo.setCurrentIndex(0)
        self.mon_combo.blockSignals(False)

    def monitor_index(self) -> int:
        idx = self.mon_combo.currentIndex()
        try:
            monitors = enum_monitors()
        except Exception:
            monitors = []
        return idx if 0 <= idx < len(monitors) else 0

    def _on_monitor(self) -> None:
        self._win.on_monitor_changed()

    def _render_listening_addr(self) -> None:
        port = self._win.settings.tablet_port
        ips = detect_local_ips()
        lines = [f"本机控制地址: ws://{ip}:{port}" for ip in ips]
        self.listening_label.setText("\n".join(lines))

    def _test_port(self) -> None:
        try:
            with socket.create_connection(("127.0.0.1", self._win.settings.tablet_port), timeout=2.0):
                InfoBar.success(
                    "端口正常",
                    f"127.0.0.1:{self._win.settings.tablet_port} 可连接",
                    duration=2000,
                    parent=self,
                )
        except OSError as exc:
            InfoBar.error("端口不通", str(exc), duration=3000, parent=self)

    @staticmethod
    def _set_colored(label, text: str, color: str) -> None:
        label.setText(text)
        label.setStyleSheet(f"color: {color};")

    def set_connected(self, connected: bool, name: str) -> None:
        if connected:
            self._set_colored(self.status_value, f"已连接 · {name}", "#21a366")
        else:
            shown = name if name and name != "closed" else "未连接"
            color = "#9a9a9a" if shown == "未连接" else "#c0504d"
            self._set_colored(self.status_value, shown, color)

    def set_usb_ready(self, ready: bool, serial: str = "") -> None:
        if ready:
            self._set_colored(self.usb_value, f"已就绪 · {serial}", "#21a366")
        else:
            self._set_colored(self.usb_value, "未检测到 ADB 设备（请连接 USB 或无线调试）", "#c0504d")

    def select_mode(self, route_key: str) -> None:
        self.mode.blockSignals(True)
        try:
            self.mode.setCurrentItem(route_key)
            mode = Mode.from_wire(route_key) or Mode.CLOSED
            is_pc_mirror = mode == Mode.PC_MIRROR
            self.mon_label.setVisible(is_pc_mirror)
            self.mon_combo.setVisible(is_pc_mirror)
            self.mon_refresh_btn.setVisible(is_pc_mirror)
            self._update_mode_protocol_visibility(mode)
            self.hint.setText(self.MODE_HINTS.get(mode, ""))
        except Exception:
            pass
        finally:
            self.mode.blockSignals(False)
