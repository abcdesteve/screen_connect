"""Connection (Home) page: 5-mode switcher + contextual concrete protocol settings
(RDP / Moonlight / scrcpy / Android Cast / Share IME) + runtime config locking +
display picker + ADB/IP connection + Parsec VDD driver card.
"""
from __future__ import annotations

import socket
import threading
import time

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import QHBoxLayout, QScrollArea, QStackedWidget, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    CardWidget,
    ComboBox,
    DoubleSpinBox,
    FluentIcon,
    InfoBar,
    LineEdit,
    PasswordLineEdit,
    PrimaryPushButton,
    PushButton,
    SegmentedWidget,
    Slider,
    SpinBox,
    StrongBodyLabel,
    SwitchButton,
)

from capture.dxgi_capture import enum_monitors
from config import Settings
from models import ImeMode, Mode, RdpBackend, StreamProtocol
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


class _DownloadRelay(QObject):
    progress = Signal(str)
    finished = Signal(bool, str)


class ConnPage(QWidget):
    MODES = (
        Mode.CLOSED,
        Mode.PHONE_MIRROR,
        Mode.PC_MIRROR,
        Mode.EXTEND,
        Mode.SHARE,
    )
    MODE_HINTS = {
        Mode.CLOSED: "关闭：所有协议与底层配置均可自由修改；选好后切换上方模式立即生效",
        Mode.PHONE_MIRROR: "手机镜像：将安卓画面投到 PC 置顶窗口，底部常驻返回/主页/多任务三大金刚键",
        Mode.PC_MIRROR: "电脑镜像：将选中的 PC 显示器按原始比例投屏到安卓，支持手写笔与触控",
        Mode.EXTEND: "拓展：创建与安卓同分辨率的 Parsec 虚拟屏并投屏，安卓旋转时同步旋转虚拟屏",
        Mode.SHARE: "共享：鼠标滑入虚拟屏穿透操控安卓，拖入虚拟屏的 Win 窗口在安卓悬浮展示，支持同步旋转与双 IME",
    }

    def __init__(self, win) -> None:
        super().__init__()
        self._win = win
        self._current_mode = Mode.CLOSED
        self._running_locked = False
        self._closed_proto_key = (
            "moonlight" if win.settings.protocol == StreamProtocol.MOONLIGHT.value else "rdp"
        )

        self._action_relay = _ActionRelay(self)
        self._action_relay.finished.connect(self._on_action_finished)
        self._dl_relay = _DownloadRelay(self)
        self._dl_relay.progress.connect(self._on_dl_progress)
        self._dl_relay.finished.connect(self._on_dl_finished)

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

        # ---------- card 1: Mode Switcher + Contextual Protocol Config ----------
        mode_card = CardWidget(content)
        ml = QVBoxLayout(mode_card)
        ml.setContentsMargins(16, 14, 16, 14)
        ml.setSpacing(10)

        m_head_row = QHBoxLayout()
        m_head_row.addWidget(StrongBodyLabel("协同模式与协议配置", mode_card))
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

        self.lock_banner = BodyLabel(
            "运行中：协议、引擎、端口、编码等底层配置已锁定（切回「关闭」模式可修改）",
            mode_card,
        )
        self.lock_banner.setStyleSheet("color: #d97706; font-weight: 600;")
        self.lock_banner.setWordWrap(True)
        self.lock_banner.setVisible(False)
        ml.addWidget(self.lock_banner)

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

        # Contextual protocol switcher
        self.proto_title_lbl = BodyLabel("配置具体协议参数:", mode_card)
        ml.addWidget(self.proto_title_lbl)

        # 1) Closed-mode full protocol selector (configure any protocol before starting!)
        self.closed_proto_seg = SegmentedWidget(mode_card)
        self.closed_proto_seg.addItem("rdp", "RDP")
        self.closed_proto_seg.addItem("moonlight", "Moonlight")
        self.closed_proto_seg.addItem("scrcpy", "scrcpy")
        self.closed_proto_seg.addItem("android_cast", "选应用投屏")
        self.closed_proto_seg.addItem("share", "共享 IME")
        self.closed_proto_seg.setCurrentItem(self._closed_proto_key)
        self.closed_proto_seg.currentItemChanged.connect(self._on_closed_proto_changed)
        ml.addWidget(self.closed_proto_seg)

        # 2) PC -> Android protocol selector (pc_mirror / extend)
        self.pc_proto_seg = SegmentedWidget(mode_card)
        self.pc_proto_seg.addItem("rdp", "RDP (硬件 H.264)", icon=FluentIcon.VIEW)
        self.pc_proto_seg.addItem("moonlight", "Moonlight (Sunshine)", icon=FluentIcon.SPEED_HIGH)
        self.pc_proto_seg.setCurrentItem(self._win.settings.protocol)
        self.pc_proto_seg.currentItemChanged.connect(self._on_home_pc_proto_changed)
        self.pc_proto_seg.setVisible(False)
        ml.addWidget(self.pc_proto_seg)

        # 3) Android -> PC protocol selector (phone_mirror)
        self.phone_proto_seg = SegmentedWidget(mode_card)
        self.phone_proto_seg.addItem("scrcpy", "scrcpy (ADB 整屏)", icon=FluentIcon.PHONE)
        self.phone_proto_seg.addItem("android_cast", "安卓标准投屏 (选应用)", icon=FluentIcon.APPLICATION)
        init_phone_src = (
            "android_cast"
            if self._win.settings.phone_mirror_source == "android_cast"
            else "scrcpy"
        )
        self.phone_proto_seg.setCurrentItem(init_phone_src)
        self.phone_proto_seg.currentItemChanged.connect(self._on_home_phone_proto_changed)
        self.phone_proto_seg.setVisible(False)
        ml.addWidget(self.phone_proto_seg)

        # Concrete per-protocol settings stack right on the Home page!
        self.proto_stack = QStackedWidget(mode_card)
        self._page_rdp = self._build_rdp_panel()
        self._page_ml = self._build_moonlight_panel()
        self._page_phone = self._build_phone_panel()
        self._page_share = self._build_share_panel()
        self.proto_stack.addWidget(self._page_rdp)    # 0
        self.proto_stack.addWidget(self._page_ml)     # 1
        self.proto_stack.addWidget(self._page_phone)  # 2
        self.proto_stack.addWidget(self._page_share)  # 3
        ml.addWidget(self.proto_stack)

        self.apply_proto_btn = PrimaryPushButton("保存并应用协议配置", mode_card)
        self.apply_proto_btn.clicked.connect(self._on_apply_proto_settings)
        ml.addWidget(self.apply_proto_btn)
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
        self.load_protocol_settings(self._win.settings)
        self._update_mode_protocol_visibility(Mode.CLOSED)
        self.refresh_monitors()
        self.refresh_driver()
        self.refresh_backend_status()

    # ---- embedded per-protocol setting panels -------------------------------
    def _build_rdp_panel(self) -> QWidget:
        w = QWidget()
        vl = QVBoxLayout(w)
        vl.setContentsMargins(0, 4, 0, 0)
        vl.setSpacing(8)

        vl.addWidget(BodyLabel("RDP 服务端引擎（运行中锁定）:", w))
        self.rdp_backend_combo = ComboBox(w)
        self.rdp_backend_combo.addItem("内置 IronRDP Server（免锁屏 · 硬件 H.264）", userData=RdpBackend.IRONRDP.value)
        self.rdp_backend_combo.addItem("FreeRDP Shadow（wfreerdp-shadow-cli）", userData=RdpBackend.FREERDP_SHADOW.value)
        self.rdp_backend_combo.addItem("Windows 原生远程桌面（:3389 · 仅专业版）", userData=RdpBackend.WINDOWS_RDP.value)
        vl.addWidget(self.rdp_backend_combo)

        rp_row = QHBoxLayout()
        rp_row.addWidget(BodyLabel("端口:", w))
        self.rdp_port_spin = SpinBox(w)
        self.rdp_port_spin.setRange(1024, 65535)
        rp_row.addWidget(self.rdp_port_spin)
        self.rdp_user_edit = LineEdit(w)
        self.rdp_user_edit.setPlaceholderText("用户名")
        self.rdp_pass_edit = PasswordLineEdit(w)
        self.rdp_pass_edit.setPlaceholderText("密码")
        rp_row.addWidget(self.rdp_user_edit, 1)
        rp_row.addWidget(self.rdp_pass_edit, 1)
        vl.addLayout(rp_row)

        fps_br = QHBoxLayout()
        fps_br.addWidget(BodyLabel("帧率 (FPS):", w))
        self.rdp_fps_spin = SpinBox(w)
        self.rdp_fps_spin.setRange(10, 120)
        fps_br.addWidget(self.rdp_fps_spin)
        fps_br.addWidget(BodyLabel("码率 (Mbps):", w))
        self.rdp_bitrate_spin = DoubleSpinBox(w)
        self.rdp_bitrate_spin.setRange(1.0, 80.0)
        self.rdp_bitrate_spin.setDecimals(1)
        self.rdp_bitrate_spin.setSingleStep(1.0)
        fps_br.addWidget(self.rdp_bitrate_spin)
        vl.addLayout(fps_br)

        sc_row = QHBoxLayout()
        sc_row.addWidget(BodyLabel("缩放:", w))
        self.rdp_scale_slider = Slider(Qt.Orientation.Horizontal, w)
        self.rdp_scale_slider.setRange(25, 100)
        self.rdp_scale_lbl = StrongBodyLabel("100%", w)
        self.rdp_scale_slider.valueChanged.connect(lambda v: self.rdp_scale_lbl.setText(f"{v}%"))
        sc_row.addWidget(self.rdp_scale_slider, 1)
        sc_row.addWidget(self.rdp_scale_lbl)
        vl.addLayout(sc_row)

        note = BodyLabel("编码格式：MS-RDPEGFX 规范固定使用 H.264 硬件编码（如需 H.265/AV1 请用 Moonlight）", w)
        note.setWordWrap(True)
        vl.addWidget(note)

        self.rdp_status_label = BodyLabel("RDP 状态: 检测中…", w)
        vl.addWidget(self.rdp_status_label)
        return w

    def _build_moonlight_panel(self) -> QWidget:
        w = QWidget()
        vl = QVBoxLayout(w)
        vl.setContentsMargins(0, 4, 0, 0)
        vl.setSpacing(8)

        self.ml_status_label = BodyLabel("Moonlight 状态: 检测中…", w)
        self.ml_status_label.setWordWrap(True)
        vl.addWidget(self.ml_status_label)

        btn_row = QHBoxLayout()
        self.ml_download_btn = PrimaryPushButton("一键下载 Sunshine 便携版", w)
        self.ml_download_btn.clicked.connect(self._download_sunshine)
        self.ml_refresh_btn = PushButton("刷新状态", w)
        self.ml_refresh_btn.clicked.connect(self.refresh_backend_status)
        btn_row.addWidget(self.ml_download_btn)
        btn_row.addWidget(self.ml_refresh_btn)
        vl.addLayout(btn_row)

        pin_row = QHBoxLayout()
        self.ml_pin_edit = LineEdit(w)
        self.ml_pin_edit.setPlaceholderText("输入安卓端显示的 4 位配对 PIN")
        self.ml_pin_btn = PushButton("完成配对", w)
        self.ml_pin_btn.clicked.connect(self._submit_moonlight_pin)
        pin_row.addWidget(self.ml_pin_edit, 1)
        pin_row.addWidget(self.ml_pin_btn)
        vl.addLayout(pin_row)

        vl.addWidget(BodyLabel("编码格式（运行中锁定）:", w))
        self.ml_codec_combo = ComboBox(w)
        self.ml_codec_combo.addItem("HEVC (H.265 · 推荐)", userData="hevc")
        self.ml_codec_combo.addItem("H.264 (AVC · 最佳兼容)", userData="h264")
        self.ml_codec_combo.addItem("AV1 (需硬件支持)", userData="av1")
        vl.addWidget(self.ml_codec_combo)

        fps_br = QHBoxLayout()
        fps_br.addWidget(BodyLabel("帧率 (FPS):", w))
        self.ml_fps_spin = SpinBox(w)
        self.ml_fps_spin.setRange(10, 120)
        fps_br.addWidget(self.ml_fps_spin)
        fps_br.addWidget(BodyLabel("码率 (Mbps):", w))
        self.ml_bitrate_spin = DoubleSpinBox(w)
        self.ml_bitrate_spin.setRange(1.0, 80.0)
        self.ml_bitrate_spin.setDecimals(1)
        self.ml_bitrate_spin.setSingleStep(1.0)
        fps_br.addWidget(self.ml_bitrate_spin)
        vl.addLayout(fps_br)
        return w

    def _build_phone_panel(self) -> QWidget:
        w = QWidget()
        vl = QVBoxLayout(w)
        vl.setContentsMargins(0, 4, 0, 0)
        vl.setSpacing(8)

        self.phone_panel_desc = BodyLabel(
            "scrcpy：ADB 整屏免弹窗低延迟；安卓标准投屏：Android 14+ 支持仅共享单个应用且无线免 ADB",
            w,
        )
        self.phone_panel_desc.setWordWrap(True)
        vl.addWidget(self.phone_panel_desc)

        pm_row = QHBoxLayout()
        pm_row.addWidget(BodyLabel("投屏码率 (Mbps · 运行中锁定):", w))
        self.pm_bitrate_spin = SpinBox(w)
        self.pm_bitrate_spin.setRange(1, 30)
        pm_row.addWidget(self.pm_bitrate_spin)
        pm_row.addWidget(BodyLabel("窗口置顶:", w))
        self.pm_top_switch = SwitchButton(w)
        pm_row.addWidget(self.pm_top_switch)
        vl.addLayout(pm_row)
        return w

    def _build_share_panel(self) -> QWidget:
        w = QWidget()
        vl = QVBoxLayout(w)
        vl.setContentsMargins(0, 4, 0, 0)
        vl.setSpacing(8)

        vl.addWidget(BodyLabel("共享模式输入法方案（支持运行中实时切换）:", w))
        self.ime_combo = ComboBox(w)
        self.ime_combo.addItem("安卓端输入法（推荐 · 物理按键直传，保持手机默认输入法）", userData=ImeMode.ANDROID.value)
        self.ime_combo.addItem("Windows 端顶部悬浮输入条（点击才聚焦，不打断前台窗口）", userData=ImeMode.WINDOWS.value)
        vl.addWidget(self.ime_combo)

        desc = BodyLabel(
            "说明：安卓端方案通过 ADB 硬件按键/无障碍直注，无需把默认输入法改成 ScreenConnect；"
            "Win 端方案会在屏幕顶部居中显示安卓输入框预览，仅点击输入条时才接管键盘并显示第三方拼音候选词。",
            w,
        )
        desc.setWordWrap(True)
        vl.addWidget(desc)
        return w

    # ---- protocol settings sync & runtime locking ---------------------------
    @staticmethod
    def _select_combo_data(combo: ComboBox, value: str) -> None:
        for i in range(combo.count()):
            if combo.itemData(i) == value:
                combo.setCurrentIndex(i)
                return

    def load_protocol_settings(self, s: Settings) -> None:
        self._select_combo_data(self.rdp_backend_combo, s.rdp_backend)
        self.rdp_port_spin.setValue(s.rdp_port)
        self.rdp_user_edit.setText(s.rdp_username)
        self.rdp_pass_edit.setText(s.rdp_password)
        self.rdp_fps_spin.setValue(s.fps)
        self.rdp_bitrate_spin.setValue(s.bitrate_kbps / 1000.0)
        self.rdp_scale_slider.setValue(int(round(s.scale * 100)))

        self._select_combo_data(self.ml_codec_combo, s.codec)
        self.ml_fps_spin.setValue(s.fps)
        self.ml_bitrate_spin.setValue(s.bitrate_kbps / 1000.0)

        self.pm_bitrate_spin.setValue(s.phone_mirror_bitrate_mbps)
        self.pm_top_switch.setChecked(s.phone_mirror_always_on_top)
        self._select_combo_data(self.ime_combo, s.ime_mode)

        self.sync_protocol_controls(s.protocol, s.phone_mirror_source)

    def _on_apply_proto_settings(self) -> None:
        s = self._win.settings
        idx = self.proto_stack.currentIndex()
        if idx == 0:  # RDP
            if not self._running_locked:
                s.protocol = StreamProtocol.RDP.value
                s.rdp_backend = self.rdp_backend_combo.currentData() or RdpBackend.IRONRDP.value
                s.rdp_port = self.rdp_port_spin.value()
                s.rdp_username = self.rdp_user_edit.text().strip() or "screenconnect"
                s.rdp_password = self.rdp_pass_edit.text() or "screenconnect"
            s.fps = self.rdp_fps_spin.value()
            s.bitrate_kbps = int(round(self.rdp_bitrate_spin.value() * 1000))
            s.scale = self.rdp_scale_slider.value() / 100.0
        elif idx == 1:  # Moonlight
            if not self._running_locked:
                s.protocol = StreamProtocol.MOONLIGHT.value
                s.codec = self.ml_codec_combo.currentData() or "hevc"
                s.fps = self.ml_fps_spin.value()
                s.bitrate_kbps = int(round(self.ml_bitrate_spin.value() * 1000))
        elif idx == 2:  # Phone mirror
            if not self._running_locked:
                s.phone_mirror_bitrate_mbps = self.pm_bitrate_spin.value()
            s.phone_mirror_always_on_top = self.pm_top_switch.isChecked()
        elif idx == 3:  # Share IME
            s.ime_mode = self.ime_combo.currentData() or ImeMode.ANDROID.value

        s.save()
        self.load_protocol_settings(s)
        self._win.on_settings_applied()
        InfoBar.success("协议配置已应用", "参数已保存并同步到安卓端", duration=2200, parent=self)

    def set_running_locked(self, locked: bool, mode: Mode) -> None:
        """Disable settings that cannot be safely changed while a mode is actively running."""
        self._running_locked = locked
        self._current_mode = mode
        self.lock_banner.setVisible(locked)

        # Protocol switchers cannot switch mid-stream
        self.pc_proto_seg.setEnabled(not locked)
        self.phone_proto_seg.setEnabled(not locked)

        # RDP backend / port / creds cannot change while RDP server is running;
        # RDP fps / bitrate / scale CAN hot-update via stdin JSON!
        self.rdp_backend_combo.setEnabled(not locked)
        self.rdp_port_spin.setEnabled(not locked)
        self.rdp_user_edit.setEnabled(not locked)
        self.rdp_pass_edit.setEnabled(not locked)

        # Moonlight codec / fps / bitrate only take effect on session start
        self.ml_codec_combo.setEnabled(not locked)
        self.ml_fps_spin.setEnabled(not locked)
        self.ml_bitrate_spin.setEnabled(not locked)

        # Phone mirror bitrate only applies on scrcpy/MediaProjection startup
        self.pm_bitrate_spin.setEnabled(not locked)

        # Virtual display driver install/uninstall disabled while running
        if locked:
            self.drv_install_btn.setEnabled(False)
            self.drv_uninstall_btn.setEnabled(False)
        else:
            self.refresh_driver()

    def refresh_backend_status(self) -> None:
        rdp = self._win.rdp_host.detect_status()
        parts = []
        parts.append("IronRDP 已就绪" if rdp["ironrdp"] else "IronRDP 未编译")
        if rdp["freerdp_shadow"]:
            parts.append("FreeRDP-Shadow 已就绪")
        if rdp["windows_rdp"]:
            parts.append("Win原生RDP 在线")
        self.rdp_status_label.setText("RDP 状态: " + " · ".join(parts))

        ml = self._win.moonlight_host.detect_status()
        if ml["running"]:
            self.ml_status_label.setText(f"Moonlight 状态: Sunshine/Apollo 运行中 (:{ml['http_port']})")
            self.ml_download_btn.setEnabled(False)
        elif ml["installed"]:
            self.ml_status_label.setText(f"Moonlight 状态: 已安装 ({ml['path']})，切到 Moonlight 时自动启动")
            self.ml_download_btn.setEnabled(False)
        else:
            self.ml_status_label.setText("Moonlight 状态: 未检测到 Sunshine/Apollo（可点击一键下载便携版）")
            self.ml_download_btn.setEnabled(True)

    def _download_sunshine(self) -> None:
        self.ml_download_btn.setEnabled(False)
        self.ml_status_label.setText("Moonlight 状态: 正在下载 Sunshine 便携版…")

        def work() -> None:
            try:
                p = self._win.moonlight_host.download_portable_sunshine(
                    on_progress=self._dl_relay.progress.emit
                )
                self._dl_relay.finished.emit(True, f"Sunshine 便携版就绪: {p}")
            except Exception as exc:
                self._dl_relay.finished.emit(False, str(exc))

        threading.Thread(target=work, daemon=True, name="sunshine-dl").start()

    def _on_dl_progress(self, msg: str) -> None:
        self.ml_status_label.setText(f"Moonlight 状态: {msg}")

    def _on_dl_finished(self, ok: bool, msg: str) -> None:
        self.refresh_backend_status()
        if ok:
            InfoBar.success("Sunshine 下载完成", msg, duration=4000, parent=self)
        else:
            InfoBar.error("Sunshine 下载失败", msg, duration=5000, parent=self)

    def _submit_moonlight_pin(self) -> None:
        pin = self.ml_pin_edit.text().strip()
        if not pin:
            return
        ok = self._win.moonlight_host.submit_pin(pin)
        if ok:
            self.ml_pin_edit.clear()
            InfoBar.success("配对成功", "Moonlight PIN 配对完成", duration=2500, parent=self)
        else:
            InfoBar.error("配对失败", "请确认 Sunshine 已启动且 PIN 正确", duration=3500, parent=self)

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
            self.phone_proto_seg.setCurrentItem(
                "android_cast" if phone_source == "android_cast" else "scrcpy"
            )
        except Exception:
            pass
        finally:
            self.phone_proto_seg.blockSignals(False)

        if self._current_mode in (Mode.PC_MIRROR, Mode.EXTEND):
            self.proto_stack.setCurrentIndex(1 if pc_protocol == "moonlight" else 0)

    def _update_mode_protocol_visibility(self, mode: Mode) -> None:
        self._current_mode = mode
        if mode == Mode.CLOSED:
            self.proto_title_lbl.setText("选择并配置协议参数（关闭模式下所有参数均可自由修改）：")
            self.closed_proto_seg.setVisible(True)
            self.pc_proto_seg.setVisible(False)
            self.phone_proto_seg.setVisible(False)
            self._show_closed_panel(self._closed_proto_key)
        elif mode in (Mode.PC_MIRROR, Mode.EXTEND):
            self.proto_title_lbl.setText("当前模式协议（电脑 → 安卓）：")
            self.closed_proto_seg.setVisible(False)
            self.pc_proto_seg.setVisible(True)
            self.phone_proto_seg.setVisible(False)
            self.proto_stack.setCurrentIndex(
                1 if self._win.settings.protocol == StreamProtocol.MOONLIGHT.value else 0
            )
        elif mode == Mode.PHONE_MIRROR:
            self.proto_title_lbl.setText("当前模式协议（安卓 → 电脑）：")
            self.closed_proto_seg.setVisible(False)
            self.pc_proto_seg.setVisible(False)
            self.phone_proto_seg.setVisible(True)
            self.proto_stack.setCurrentIndex(2)
        elif mode == Mode.SHARE:
            self.proto_title_lbl.setText("共享模式配置（WebSocket + Parsec 虚拟屏）：")
            self.closed_proto_seg.setVisible(False)
            self.pc_proto_seg.setVisible(False)
            self.phone_proto_seg.setVisible(False)
            self.proto_stack.setCurrentIndex(3)

    def _show_closed_panel(self, key: str) -> None:
        if key == "moonlight":
            self.proto_stack.setCurrentIndex(1)
        elif key in ("scrcpy", "android_cast"):
            self.proto_stack.setCurrentIndex(2)
        elif key == "share":
            self.proto_stack.setCurrentIndex(3)
        else:
            self.proto_stack.setCurrentIndex(0)

    def _on_closed_proto_changed(self, key: str) -> None:
        self._closed_proto_key = key
        self._show_closed_panel(key)
        if key in ("rdp", "moonlight"):
            self._win.on_home_pc_protocol_selected(key)
        elif key in ("scrcpy", "android_cast"):
            self._win.on_home_phone_protocol_selected(key)

    def _on_home_pc_proto_changed(self, key: str) -> None:
        if self._running_locked:
            return
        if key in ("rdp", "moonlight"):
            self._closed_proto_key = key
            self.proto_stack.setCurrentIndex(1 if key == "moonlight" else 0)
            self._win.on_home_pc_protocol_selected(key)

    def _on_home_phone_proto_changed(self, key: str) -> None:
        if self._running_locked:
            return
        if key in ("scrcpy", "android_cast"):
            self._closed_proto_key = key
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
