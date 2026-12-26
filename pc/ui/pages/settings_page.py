"""Settings page: all detailed parameters (resolution tiers, codec/FPS/bitrate,
RDP engine/port/creds, Moonlight Sunshine/PIN, Share IME, Phone Mirror & App Continuity
tiers, VDD fallback tier, auto-reconnect) with runtime locking for non-hot-changeable items.
"""
from __future__ import annotations

import threading

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QHBoxLayout, QScrollArea, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    CardWidget,
    ComboBox,
    CompactSpinBox,
    DoubleSpinBox,
    InfoBar,
    LineEdit,
    PasswordLineEdit,
    PrimaryPushButton,
    PushButton,
    SpinBox,
    StrongBodyLabel,
    SwitchButton,
)

from config import Settings
from models import (
    ImeMode,
    RdpBackend,
    StreamProtocol,
    compute_aspect_dimensions,
    tier_short_edge,
)

_ALL_TIERS = (
    ("原生分辨率（不缩放）", "native"),
    ("360p（超省带宽）", "360p"),
    ("540p（流畅省流）", "540p"),
    ("720p（标清流畅）", "720p"),
    ("1080p（高清推荐）", "1080p"),
    ("1440p（2K 超清）", "1440p"),
    ("2160p（4K 极清）", "2160p"),
)

_EXPLICIT_TIERS = (
    ("360p", "360p"),
    ("540p", "540p"),
    ("720p", "720p"),
    ("1080p（推荐）", "1080p"),
    ("1440p（2K）", "1440p"),
    ("2160p（4K）", "2160p"),
)

_VDD_TIERS = (
    ("720p（1280×720）", "720p"),
    ("1080p（1920×1080 · 推荐）", "1080p"),
    ("1440p（2560×1440）", "1440p"),
    ("2160p（3840×2160）", "2160p"),
)


class _DownloadRelay(QObject):
    progress = Signal(str)
    finished = Signal(bool, str)


class SettingsPage(QWidget):
    def __init__(self, win) -> None:
        super().__init__()
        self._win = win
        self._running_locked = False
        self._loading = False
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

        layout.addWidget(StrongBodyLabel("串流与协同设置", content))

        self.lock_banner = BodyLabel(
            "当前正在运行：编码格式、RDP 引擎/端口/账密、手机镜像分辨率/码率、应用流转开关与虚拟屏默认档位已锁定（切回「关闭」模式可修改）",
            content,
        )
        self.lock_banner.setStyleSheet("color: #d97706; font-weight: 600;")
        self.lock_banner.setWordWrap(True)
        self.lock_banner.setVisible(False)
        layout.addWidget(self.lock_banner)

        # ---------- Card 1: Dual Streaming Quality ----------
        proto_card = CardWidget(content)
        pl = QVBoxLayout(proto_card)
        pl.setContentsMargins(16, 14, 16, 14)
        pl.setSpacing(10)
        pl.addWidget(StrongBodyLabel("画质与帧率参数（协议类型在首页模式下方切换）", proto_card))

        self.codec_hint_label = BodyLabel("视频编码格式", proto_card)
        self.codec_hint_label.setWordWrap(True)
        pl.addWidget(self.codec_hint_label)
        self.codec_combo = ComboBox(proto_card)
        self.codec_combo.addItem("HEVC (H.265 · 推荐)", userData="hevc")
        self.codec_combo.addItem("H.264 (AVC · 最佳兼容)", userData="h264")
        self.codec_combo.addItem("AV1 (需硬件支持)", userData="av1")
        pl.addWidget(self.codec_combo)

        pl.addWidget(BodyLabel("串流分辨率档位（电脑镜像 / 拓展 · 按实际屏幕比例计算）", proto_card))
        self.res_tier_combo = ComboBox(proto_card)
        for label, val in _ALL_TIERS:
            self.res_tier_combo.addItem(label, userData=val)
        pl.addWidget(self.res_tier_combo)

        tier_note = BodyLabel(
            "拓展模式下 Parsec 虚拟屏始终维持安全标准分辨率，仅在编码推流层按此档位缩放（支持 RDP 运行中热切换，绝不与 VDD 驱动冲突）。",
            proto_card,
        )
        tier_note.setWordWrap(True)
        pl.addWidget(tier_note)

        fps_row = QHBoxLayout()
        fps_row.addWidget(BodyLabel("帧率 (10–120 FPS):", proto_card))
        self.fps_spin = SpinBox(proto_card)
        self.fps_spin.setRange(10, 120)
        fps_row.addWidget(self.fps_spin)
        pl.addLayout(fps_row)

        br_row = QHBoxLayout()
        br_row.addWidget(BodyLabel("码率 (1.0–80.0 Mbps):", proto_card))
        self.bitrate_spin = DoubleSpinBox(proto_card)
        self.bitrate_spin.setRange(1.0, 80.0)
        self.bitrate_spin.setDecimals(1)
        self.bitrate_spin.setSingleStep(1.0)
        br_row.addWidget(self.bitrate_spin)
        pl.addLayout(br_row)
        layout.addWidget(proto_card)

        # ---------- Card 2: RDP Protocol Settings ----------
        rdp_card = CardWidget(content)
        rl = QVBoxLayout(rdp_card)
        rl.setContentsMargins(16, 14, 16, 14)
        rl.setSpacing(8)
        rl.addWidget(StrongBodyLabel("RDP 协议参数", rdp_card))

        rl.addWidget(BodyLabel("RDP 服务端引擎（运行中锁定）", rdp_card))
        self.rdp_backend_combo = ComboBox(rdp_card)
        self.rdp_backend_combo.addItem("内置 IronRDP Server（免锁屏 · 支持家庭版与虚拟屏）", userData=RdpBackend.IRONRDP.value)
        self.rdp_backend_combo.addItem("FreeRDP Shadow（wfreerdp-shadow-cli）", userData=RdpBackend.FREERDP_SHADOW.value)
        self.rdp_backend_combo.addItem("Windows 原生远程桌面（:3389 · 仅专业版）", userData=RdpBackend.WINDOWS_RDP.value)
        rl.addWidget(self.rdp_backend_combo)

        rp_row = QHBoxLayout()
        rp_row.addWidget(BodyLabel("RDP 端口:", rdp_card))
        self.rdp_port_spin = SpinBox(rdp_card)
        self.rdp_port_spin.setRange(1024, 65535)
        rp_row.addWidget(self.rdp_port_spin)
        rl.addLayout(rp_row)

        cred_row = QHBoxLayout()
        self.rdp_user_edit = LineEdit(rdp_card)
        self.rdp_user_edit.setPlaceholderText("RDP 用户名")
        self.rdp_pass_edit = PasswordLineEdit(rdp_card)
        self.rdp_pass_edit.setPlaceholderText("RDP 密码")
        cred_row.addWidget(self.rdp_user_edit, 1)
        cred_row.addWidget(self.rdp_pass_edit, 1)
        rl.addLayout(cred_row)

        self.rdp_status_label = BodyLabel("状态: 检测中…", rdp_card)
        rl.addWidget(self.rdp_status_label)
        layout.addWidget(rdp_card)

        # ---------- Card 3: Moonlight (Sunshine / Apollo) Settings ----------
        ml_card = CardWidget(content)
        mll = QVBoxLayout(ml_card)
        mll.setContentsMargins(16, 14, 16, 14)
        mll.setSpacing(8)
        mll.addWidget(StrongBodyLabel("Moonlight 协议参数（Sunshine / Apollo）", ml_card))

        self.ml_status_label = BodyLabel("状态: 检测中…", ml_card)
        self.ml_status_label.setWordWrap(True)
        mll.addWidget(self.ml_status_label)

        ml_btn_row = QHBoxLayout()
        self.ml_download_btn = PrimaryPushButton("一键下载 Sunshine 便携版", ml_card)
        self.ml_download_btn.clicked.connect(self._download_sunshine)
        self.ml_refresh_btn = PushButton("刷新状态", ml_card)
        self.ml_refresh_btn.clicked.connect(self.refresh_backend_status)
        ml_btn_row.addWidget(self.ml_download_btn)
        ml_btn_row.addWidget(self.ml_refresh_btn)
        mll.addLayout(ml_btn_row)

        pin_row = QHBoxLayout()
        self.ml_pin_edit = LineEdit(ml_card)
        self.ml_pin_edit.setPlaceholderText("输入安卓端显示的 4 位配对 PIN")
        self.ml_pin_btn = PushButton("完成配对", ml_card)
        self.ml_pin_btn.clicked.connect(self._submit_moonlight_pin)
        pin_row.addWidget(self.ml_pin_edit, 1)
        pin_row.addWidget(self.ml_pin_btn)
        mll.addLayout(pin_row)
        layout.addWidget(ml_card)

        # ---------- Card 4: Share IME, Phone Mirror, App Continuity & VDD ----------
        misc_card = CardWidget(content)
        sl = QVBoxLayout(misc_card)
        sl.setContentsMargins(16, 14, 16, 14)
        sl.setSpacing(10)
        sl.addWidget(StrongBodyLabel("输入法、手机镜像、应用流转与虚拟屏", misc_card))

        sl.addWidget(BodyLabel("共享模式输入方案 (IME · 支持运行中热切换)", misc_card))
        self.ime_combo = ComboBox(misc_card)
        self.ime_combo.addItem("安卓端输入法（推荐 · 物理按键直传，保持手机默认输入法）", userData=ImeMode.ANDROID.value)
        self.ime_combo.addItem("Windows 端顶部悬浮输入条（安卓唤起输入时自动显示，不抢焦点）", userData=ImeMode.WINDOWS.value)
        self.ime_combo.currentIndexChanged.connect(self._on_ime_mode_changed)
        sl.addWidget(self.ime_combo)

        pm_res_row = QHBoxLayout()
        pm_res_row.addWidget(BodyLabel("手机镜像分辨率档位:", misc_card))
        self.pm_res_combo = ComboBox(misc_card)
        for label, val in _ALL_TIERS:
            self.pm_res_combo.addItem(label, userData=val)
        pm_res_row.addWidget(self.pm_res_combo, 1)
        sl.addLayout(pm_res_row)

        pm_row = QHBoxLayout()
        pm_row.addWidget(BodyLabel("手机镜像码率 (Mbps · 运行中锁定):", misc_card))
        self.pm_bitrate_spin = SpinBox(misc_card)
        self.pm_bitrate_spin.setRange(1, 30)
        pm_row.addWidget(self.pm_bitrate_spin)
        pm_row.addWidget(BodyLabel("默认置顶:", misc_card))
        self.pm_top_switch = SwitchButton(misc_card)
        pm_row.addWidget(self.pm_top_switch)
        sl.addLayout(pm_row)

        # ---- Single-App Continuity: Independent Tablet / Custom-Aspect Toggle ----
        sl.addWidget(StrongBodyLabel("应用流转（独立虚拟屏 · 不占手机屏幕）", misc_card))

        ac_toggle_row = QHBoxLayout()
        ac_toggle_row.addWidget(BodyLabel("启用平板适配 / 跟随 PC 窗口比例（实验性）", misc_card))
        self.ac_tablet_switch = SwitchButton(misc_card)
        self.ac_tablet_switch.checkedChanged.connect(self._on_app_cast_control_changed)
        ac_toggle_row.addWidget(self.ac_tablet_switch)
        ac_toggle_row.addStretch(1)
        sl.addLayout(ac_toggle_row)

        ac_warn = BodyLabel(
            "开启后：拖动 PC 投屏窗口边缘可实时动态调整安卓虚拟屏比例与横竖屏布局，"
            "系统会自动匹配平板 DPI（sw≥600dp）触发大屏双栏；关闭则按手机竖屏比例安全运行。",
            misc_card,
        )
        ac_warn.setWordWrap(True)
        sl.addWidget(ac_warn)

        ac_tier_row = QHBoxLayout()
        ac_tier_row.addWidget(BodyLabel("流转分辨率档位:", misc_card))
        self.ac_res_combo = ComboBox(misc_card)
        for label, val in _EXPLICIT_TIERS:
            self.ac_res_combo.addItem(label, userData=val)
        self.ac_res_combo.currentIndexChanged.connect(self._on_app_cast_control_changed)
        ac_tier_row.addWidget(self.ac_res_combo, 1)

        ac_tier_row.addWidget(BodyLabel("初始比例:", misc_card))
        self.ac_aspect_combo = ComboBox(misc_card)
        self.ac_aspect_combo.addItem("横屏 16:9", userData="16:9")
        self.ac_aspect_combo.addItem("横屏 16:10", userData="16:10")
        self.ac_aspect_combo.addItem("横屏 4:3", userData="4:3")
        self.ac_aspect_combo.addItem("竖屏 9:16", userData="9:16")
        self.ac_aspect_combo.currentIndexChanged.connect(self._on_app_cast_control_changed)
        ac_tier_row.addWidget(self.ac_aspect_combo, 1)
        sl.addLayout(ac_tier_row)

        self.ac_sw_hint = BodyLabel("", misc_card)
        self.ac_sw_hint.setWordWrap(True)
        sl.addWidget(self.ac_sw_hint)

        ac_relaunch_row = QHBoxLayout()
        ac_relaunch_row.addWidget(BodyLabel("流转时重载应用以生效新比例/平板布局 (+)", misc_card))
        self.ac_relaunch_switch = SwitchButton(misc_card)
        self.ac_relaunch_switch.checkedChanged.connect(self._on_app_cast_control_changed)
        ac_relaunch_row.addWidget(self.ac_relaunch_switch)
        ac_relaunch_row.addStretch(1)
        sl.addLayout(ac_relaunch_row)

        # ---- Parsec VDD fallback resolution tier ----
        sl.addWidget(BodyLabel("拓展虚拟屏兜底档位（未读到安卓尺寸时使用 · 运行中锁定）", misc_card))
        vdd_row = QHBoxLayout()
        self.extend_res_combo = ComboBox(misc_card)
        for label, val in _VDD_TIERS:
            self.extend_res_combo.addItem(label, userData=val)
        vdd_row.addWidget(self.extend_res_combo, 1)
        vdd_row.addWidget(BodyLabel("@", misc_card))
        self.extend_hz_spin = CompactSpinBox(misc_card)
        self.extend_hz_spin.setRange(24, 240)
        vdd_row.addWidget(self.extend_hz_spin)
        vdd_row.addWidget(BodyLabel("Hz", misc_card))
        sl.addLayout(vdd_row)

        ar_row = QHBoxLayout()
        ar_row.addWidget(BodyLabel("断线自动重连", misc_card))
        self.auto_reconnect = SwitchButton(misc_card)
        ar_row.addWidget(self.auto_reconnect)
        ar_row.addStretch(1)
        sl.addLayout(ar_row)

        self.apply_btn = PrimaryPushButton("保存并同步参数到安卓端", misc_card)
        self.apply_btn.clicked.connect(self._on_apply)
        sl.addWidget(self.apply_btn)
        layout.addWidget(misc_card)

        layout.addStretch(1)
        self.load_from_settings(self._win.settings)
        self.refresh_backend_status()

    # ---- settings binding & runtime locks -----------------------------------
    @staticmethod
    def _select_combo_data(combo: ComboBox, value: str) -> None:
        for i in range(combo.count()):
            if combo.itemData(i) == value:
                combo.setCurrentIndex(i)
                return

    def load_from_settings(self, s: Settings) -> None:
        self._loading = True
        try:
            self._select_combo_data(self.codec_combo, s.codec)
            self._select_combo_data(self.res_tier_combo, s.resolution_tier)
            self.fps_spin.setValue(s.fps)
            self.bitrate_spin.setValue(s.bitrate_kbps / 1000.0)
            self._select_combo_data(self.rdp_backend_combo, s.rdp_backend)
            self.rdp_port_spin.setValue(s.rdp_port)
            self.rdp_user_edit.setText(s.rdp_username)
            self.rdp_pass_edit.setText(s.rdp_password)
            self._select_combo_data(self.ime_combo, s.ime_mode)
            self._select_combo_data(self.pm_res_combo, s.phone_mirror_resolution)
            self.pm_bitrate_spin.setValue(s.phone_mirror_bitrate_mbps)
            self.pm_top_switch.setChecked(s.phone_mirror_always_on_top)
            self.ac_tablet_switch.setChecked(s.app_cast_tablet_mode)
            self._select_combo_data(self.ac_res_combo, s.app_cast_resolution)
            self._select_combo_data(self.ac_aspect_combo, s.app_cast_aspect)
            self.ac_relaunch_switch.setChecked(s.app_cast_force_relaunch)
            self._select_combo_data(self.extend_res_combo, s.extend_resolution)
            self.extend_hz_spin.setValue(s.extend_hz)
            self.auto_reconnect.setChecked(s.auto_reconnect)
            self._sync_locks_and_codec()
        finally:
            self._loading = False

    def _on_ime_mode_changed(self, *_args) -> None:
        """Hot-switch Share Mode IME immediately without needing to scroll down & click Save."""
        if self._loading:
            return
        mode = self.ime_combo.currentData() or ImeMode.ANDROID.value
        if self._win.settings.ime_mode == mode:
            return
        self._win.settings.ime_mode = mode
        self._win.settings.save()
        self._win.on_settings_applied()

    def _on_app_cast_control_changed(self, *_args) -> None:
        """Auto-persist App Continuity switches/combos immediately so switching back
        to Home never resets unsaved toggles."""
        self._sync_app_cast_ui()
        if self._loading or self._running_locked:
            return
        s = self._win.settings
        s.app_cast_tablet_mode = self.ac_tablet_switch.isChecked()
        s.app_cast_resolution = self.ac_res_combo.currentData() or "1080p"
        s.app_cast_aspect = self.ac_aspect_combo.currentData() or "16:9"
        s.app_cast_force_relaunch = self.ac_relaunch_switch.isChecked()
        s.save()

    def set_running_locked(self, locked: bool) -> None:
        """Disable parameters that cannot safely hot-change while a mode is running."""
        self._running_locked = locked
        self.lock_banner.setVisible(locked)
        self._sync_locks_and_codec()

    def _sync_locks_and_codec(self) -> None:
        is_rdp = self._win.settings.protocol == StreamProtocol.RDP.value
        locked = self._running_locked

        self.codec_combo.setEnabled((not is_rdp) and (not locked))
        if is_rdp:
            self._select_combo_data(self.codec_combo, "h264")
            self.codec_hint_label.setText(
                "视频编码格式（当前为 RDP：MS-RDPEGFX 规范仅支持 H.264；如需 H.265/AV1 请在首页切至 Moonlight）"
            )
        else:
            self._select_combo_data(self.codec_combo, self._win.settings.codec or "hevc")
            self.codec_hint_label.setText(
                "视频编码格式（Moonlight 生效：支持 HEVC / H.264 / AV1"
                + (" · 运行中已锁定" if locked else "")
                + "）"
            )

        # Moonlight FPS / bitrate / resolution tier only apply on stream start; RDP hot-updates live!
        ml_locked = locked and (not is_rdp)
        self.res_tier_combo.setEnabled(not ml_locked)
        self.fps_spin.setEnabled(not ml_locked)
        self.bitrate_spin.setEnabled(not ml_locked)

        self.rdp_backend_combo.setEnabled(not locked)
        self.rdp_port_spin.setEnabled(not locked)
        self.rdp_user_edit.setEnabled(not locked)
        self.rdp_pass_edit.setEnabled(not locked)
        self.pm_res_combo.setEnabled(not locked)
        self.pm_bitrate_spin.setEnabled(not locked)
        self.ac_tablet_switch.setEnabled(not locked)
        self.extend_res_combo.setEnabled(not locked)
        self.extend_hz_spin.setEnabled(not locked)
        self._sync_app_cast_ui()

    def _sync_app_cast_ui(self) -> None:
        enabled = not self._running_locked
        self.ac_res_combo.setEnabled(enabled)
        self.ac_aspect_combo.setEnabled(enabled and self.ac_tablet_switch.isChecked())
        self._update_ac_sw_hint()

    def _update_ac_sw_hint(self) -> None:
        tier = self.ac_res_combo.currentData() or "1080p"
        if not self.ac_tablet_switch.isChecked():
            w, h = compute_aspect_dimensions(tier, "9:16")
            dpi = max(160, int(round(min(w, h) * 160 / 411)))
            self.ac_sw_hint.setText(
                f"当前关闭：按手机竖屏比例运行（{w}×{h} @ {dpi} DPI · 普通手机布局）"
            )
            return
        aspect = self.ac_aspect_combo.currentData() or "16:9"
        w, h = compute_aspect_dimensions(tier, aspect)
        short = min(w, h)
        # Auto-pick DPI so smallestWidthDp >= 640dp (reliably triggers Tablet / Dual-Pane!)
        dpi = max(120, min(320, int(short * 160 / 640)))
        sw = int(short * 160 / max(1, dpi))
        self.ac_sw_hint.setText(
            f"初始虚拟屏：{w}×{h} @ {dpi} DPI · sw={sw}dp（可触发平板/双栏适配）· 拖拽窗口可实时改比例"
        )

    def read_settings(self, s: Settings) -> None:
        if self.codec_combo.isEnabled():
            s.codec = self.codec_combo.currentData() or "hevc"
        if self.res_tier_combo.isEnabled():
            s.resolution_tier = self.res_tier_combo.currentData() or "native"
        if self.fps_spin.isEnabled():
            s.fps = self.fps_spin.value()
        if self.bitrate_spin.isEnabled():
            s.bitrate_kbps = int(round(self.bitrate_spin.value() * 1000))
        if not self._running_locked:
            s.rdp_backend = self.rdp_backend_combo.currentData() or RdpBackend.IRONRDP.value
            s.rdp_port = self.rdp_port_spin.value()
            s.rdp_username = self.rdp_user_edit.text().strip() or "screenconnect"
            s.rdp_password = self.rdp_pass_edit.text() or "screenconnect"
            s.phone_mirror_resolution = self.pm_res_combo.currentData() or "1080p"
            s.phone_mirror_bitrate_mbps = self.pm_bitrate_spin.value()
            s.app_cast_tablet_mode = self.ac_tablet_switch.isChecked()
            s.app_cast_resolution = self.ac_res_combo.currentData() or "1080p"
            s.app_cast_aspect = self.ac_aspect_combo.currentData() or "16:9"
            s.extend_resolution = self.extend_res_combo.currentData() or "1080p"
            ew, eh = compute_aspect_dimensions(s.extend_resolution, "16:9")
            s.extend_w, s.extend_h = ew, eh
            s.extend_hz = self.extend_hz_spin.value()
        s.app_cast_force_relaunch = self.ac_relaunch_switch.isChecked()
        s.ime_mode = self.ime_combo.currentData() or ImeMode.ANDROID.value
        s.phone_mirror_always_on_top = self.pm_top_switch.isChecked()
        s.auto_reconnect = self.auto_reconnect.isChecked()

    def _on_apply(self) -> None:
        self.read_settings(self._win.settings)
        self._win.settings.save()
        self._win.on_settings_applied()
        InfoBar.success("设置已保存", "串流参数已生效并同步到安卓端", duration=2500, parent=self)

    def refresh_backend_status(self) -> None:
        rdp = self._win.rdp_host.detect_status()
        parts = []
        parts.append("IronRDP 已就绪" if rdp["ironrdp"] else "IronRDP 未编译")
        if rdp["freerdp_shadow"]:
            parts.append("FreeRDP-Shadow 已就绪")
        if rdp["windows_rdp"]:
            parts.append("Win原生RDP 在线")
        self.rdp_status_label.setText("状态: " + " · ".join(parts))

        ml = self._win.moonlight_host.detect_status()
        if ml["running"]:
            self.ml_status_label.setText(f"状态: Sunshine/Apollo 运行中 (:{ml['http_port']})")
            self.ml_download_btn.setEnabled(False)
        elif ml["installed"]:
            self.ml_status_label.setText(f"状态: 已安装 ({ml['path']})，切到 Moonlight 时自动启动")
            self.ml_download_btn.setEnabled(False)
        else:
            self.ml_status_label.setText("状态: 未检测到 Sunshine/Apollo（可点击下方一键下载便携版）")
            self.ml_download_btn.setEnabled(True)

    def _download_sunshine(self) -> None:
        self.ml_download_btn.setEnabled(False)
        self.ml_status_label.setText("状态: 正在下载 Sunshine 便携版…")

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
        self.ml_status_label.setText(f"状态: {msg}")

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
