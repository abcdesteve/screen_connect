"""Settings page: all detailed parameters (RDP engine/port/creds, Moonlight Sunshine/PIN,
codec/FPS/bitrate/scale, IME mode, phone mirror bitrate/pin, virtual display defaults,
auto-reconnect) with runtime locking for non-hot-changeable options while active.
"""
from __future__ import annotations

import threading

from PySide6.QtCore import QObject, Qt, Signal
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
    Slider,
    SpinBox,
    StrongBodyLabel,
    SwitchButton,
)

from config import Settings
from models import ImeMode, RdpBackend, StreamProtocol


class _DownloadRelay(QObject):
    progress = Signal(str)
    finished = Signal(bool, str)


class SettingsPage(QWidget):
    def __init__(self, win) -> None:
        super().__init__()
        self._win = win
        self._running_locked = False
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
            "当前正在运行：编码格式、RDP 引擎/端口/账密、手机镜像码率与虚拟屏默认分辨率已锁定（切回「关闭」模式可修改）",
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

        pl.addWidget(BodyLabel("画面缩放比例", proto_card))
        scale_row = QHBoxLayout()
        self.scale_slider = Slider(Qt.Orientation.Horizontal, proto_card)
        self.scale_slider.setRange(25, 100)
        self.scale_label = StrongBodyLabel("100%", proto_card)
        self.scale_slider.valueChanged.connect(lambda v: self.scale_label.setText(f"{v}%"))
        scale_row.addWidget(self.scale_slider, 1)
        scale_row.addWidget(self.scale_label)
        pl.addLayout(scale_row)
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

        # ---------- Card 4: Share IME, Phone Mirror & Virtual Display ----------
        misc_card = CardWidget(content)
        sl = QVBoxLayout(misc_card)
        sl.setContentsMargins(16, 14, 16, 14)
        sl.setSpacing(10)
        sl.addWidget(StrongBodyLabel("输入法、手机镜像与虚拟屏", misc_card))

        sl.addWidget(BodyLabel("共享模式输入方案 (IME · 支持运行中热切换)", misc_card))
        self.ime_combo = ComboBox(misc_card)
        self.ime_combo.addItem("安卓端输入法（推荐 · 物理按键直传，保持手机默认输入法）", userData=ImeMode.ANDROID.value)
        self.ime_combo.addItem("Windows 端顶部悬浮输入条（点击才聚焦，不打断前台）", userData=ImeMode.WINDOWS.value)
        sl.addWidget(self.ime_combo)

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
        self.ac_tablet_switch.checkedChanged.connect(lambda _: self._sync_app_cast_ui())
        ac_toggle_row.addWidget(self.ac_tablet_switch)
        ac_toggle_row.addStretch(1)
        sl.addLayout(ac_toggle_row)

        ac_warn = BodyLabel(
            "开启后：拖动 PC 投屏窗口边缘可实时动态调整安卓虚拟屏比例与横竖屏布局，"
            "满足 sw≥600dp 时自动触发平板/折叠屏双栏适配（关闭则固定手机竖屏比例，避免个别 App 显示异常）。",
            misc_card,
        )
        ac_warn.setWordWrap(True)
        sl.addWidget(ac_warn)

        self.ac_preset_combo = ComboBox(misc_card)
        self.ac_preset_combo.addItem("平板横屏 16:9（1920×1080 / 240 DPI · sw720dp）", userData="tablet_16_9")
        self.ac_preset_combo.addItem("平板横屏 16:10（1920×1200 / 240 DPI · sw800dp）", userData="tablet_16_10")
        self.ac_preset_combo.addItem("平板横屏 4:3（1600×1200 / 240 DPI · sw800dp）", userData="tablet_4_3")
        self.ac_preset_combo.addItem("手机竖屏 9:16（1080×1920 / 420 DPI · sw411dp）", userData="phone_9_16")
        self.ac_preset_combo.addItem("自定义分辨率与 DPI", userData="custom")
        self.ac_preset_combo.currentIndexChanged.connect(lambda _: self._sync_app_cast_ui())
        sl.addWidget(self.ac_preset_combo)

        ac_dim_row = QHBoxLayout()
        self.ac_w_spin = CompactSpinBox(misc_card)
        self.ac_w_spin.setRange(480, 2560)
        self.ac_h_spin = CompactSpinBox(misc_card)
        self.ac_h_spin.setRange(480, 2560)
        self.ac_dpi_spin = CompactSpinBox(misc_card)
        self.ac_dpi_spin.setRange(120, 640)
        for sp in (self.ac_w_spin, self.ac_h_spin, self.ac_dpi_spin):
            sp.valueChanged.connect(lambda _: self._update_ac_sw_hint())
        ac_dim_row.addWidget(BodyLabel("宽:", misc_card))
        ac_dim_row.addWidget(self.ac_w_spin)
        ac_dim_row.addWidget(BodyLabel("高:", misc_card))
        ac_dim_row.addWidget(self.ac_h_spin)
        ac_dim_row.addWidget(BodyLabel("DPI:", misc_card))
        ac_dim_row.addWidget(self.ac_dpi_spin)
        ac_dim_row.addStretch(1)
        sl.addLayout(ac_dim_row)

        self.ac_sw_hint = BodyLabel("", misc_card)
        sl.addWidget(self.ac_sw_hint)

        ac_relaunch_row = QHBoxLayout()
        ac_relaunch_row.addWidget(BodyLabel("流转时重载应用以生效新比例/平板布局 (+)", misc_card))
        self.ac_relaunch_switch = SwitchButton(misc_card)
        ac_relaunch_row.addWidget(self.ac_relaunch_switch)
        ac_relaunch_row.addStretch(1)
        sl.addLayout(ac_relaunch_row)

        sl.addWidget(BodyLabel("拓展虚拟屏默认分辨率（未读取到安卓尺寸时使用 · 运行中锁定）", misc_card))
        res_row = QHBoxLayout()
        self.extend_w_spin = CompactSpinBox(misc_card)
        self.extend_w_spin.setRange(640, 7680)
        self.extend_h_spin = CompactSpinBox(misc_card)
        self.extend_h_spin.setRange(480, 4320)
        self.extend_hz_spin = CompactSpinBox(misc_card)
        self.extend_hz_spin.setRange(24, 240)
        res_row.addWidget(self.extend_w_spin)
        res_row.addWidget(BodyLabel("×", misc_card))
        res_row.addWidget(self.extend_h_spin)
        res_row.addWidget(BodyLabel("@", misc_card))
        res_row.addWidget(self.extend_hz_spin)
        res_row.addWidget(BodyLabel("Hz", misc_card))
        res_row.addStretch(1)
        sl.addLayout(res_row)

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
        self._select_combo_data(self.codec_combo, s.codec)
        self.fps_spin.setValue(s.fps)
        self.bitrate_spin.setValue(s.bitrate_kbps / 1000.0)
        self.scale_slider.setValue(int(round(s.scale * 100)))
        self._select_combo_data(self.rdp_backend_combo, s.rdp_backend)
        self.rdp_port_spin.setValue(s.rdp_port)
        self.rdp_user_edit.setText(s.rdp_username)
        self.rdp_pass_edit.setText(s.rdp_password)
        self._select_combo_data(self.ime_combo, s.ime_mode)
        self.pm_bitrate_spin.setValue(s.phone_mirror_bitrate_mbps)
        self.pm_top_switch.setChecked(s.phone_mirror_always_on_top)
        self.ac_tablet_switch.setChecked(s.app_cast_tablet_mode)
        self._select_combo_data(self.ac_preset_combo, s.app_cast_preset)
        self.ac_w_spin.setValue(s.app_cast_custom_w)
        self.ac_h_spin.setValue(s.app_cast_custom_h)
        self.ac_dpi_spin.setValue(s.app_cast_custom_dpi)
        self.ac_relaunch_switch.setChecked(s.app_cast_force_relaunch)
        self.extend_w_spin.setValue(s.extend_w)
        self.extend_h_spin.setValue(s.extend_h)
        self.extend_hz_spin.setValue(s.extend_hz)
        self.auto_reconnect.setChecked(s.auto_reconnect)
        self._sync_locks_and_codec()

    def set_running_locked(self, locked: bool) -> None:
        """Disable parameters that cannot safely hot-change while a mode is running."""
        self._running_locked = locked
        self.lock_banner.setVisible(locked)
        self._sync_locks_and_codec()

    def _sync_locks_and_codec(self) -> None:
        is_rdp = self._win.settings.protocol == StreamProtocol.RDP.value
        locked = self._running_locked

        # Codec: fixed to H.264 under RDP; locked while running under Moonlight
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

        # Moonlight FPS / bitrate / scale only apply on stream start; RDP hot-updates live!
        ml_locked = locked and (not is_rdp)
        self.fps_spin.setEnabled(not ml_locked)
        self.bitrate_spin.setEnabled(not ml_locked)
        self.scale_slider.setEnabled(not ml_locked)

        # Low-level backend / port / creds / phone bitrate / VDD default dims lock while running
        self.rdp_backend_combo.setEnabled(not locked)
        self.rdp_port_spin.setEnabled(not locked)
        self.rdp_user_edit.setEnabled(not locked)
        self.rdp_pass_edit.setEnabled(not locked)
        self.pm_bitrate_spin.setEnabled(not locked)
        self.ac_tablet_switch.setEnabled(not locked)
        self.extend_w_spin.setEnabled(not locked)
        self.extend_h_spin.setEnabled(not locked)
        self.extend_hz_spin.setEnabled(not locked)
        self._sync_app_cast_ui()

    def _sync_app_cast_ui(self) -> None:
        enabled = self.ac_tablet_switch.isChecked() and (not self._running_locked)
        self.ac_preset_combo.setEnabled(enabled)
        is_custom = (self.ac_preset_combo.currentData() == "custom")
        for sp in (self.ac_w_spin, self.ac_h_spin, self.ac_dpi_spin):
            sp.setEnabled(enabled and is_custom)
        self._update_ac_sw_hint()

    def _update_ac_sw_hint(self) -> None:
        if not self.ac_tablet_switch.isChecked():
            self.ac_sw_hint.setText("当前关闭：应用流转将使用标准手机竖屏比例（1080×1920 / 420 DPI）")
            return
        presets = {
            "tablet_16_9": (1920, 1080, 240),
            "tablet_16_10": (1920, 1200, 240),
            "tablet_4_3": (1600, 1200, 240),
            "phone_9_16": (1080, 1920, 420),
        }
        key = self.ac_preset_combo.currentData() or "tablet_16_9"
        w, h, dpi = presets.get(key, (self.ac_w_spin.value(), self.ac_h_spin.value(), self.ac_dpi_spin.value()))
        sw = int(min(w, h) * 160 / max(1, dpi))
        tag = "可触发平板/折叠屏大屏双栏适配" if sw >= 600 else "手机布局（自定义比例）"
        self.ac_sw_hint.setText(f"初始虚拟屏：{w}×{h} @ {dpi} DPI · 最小宽度 sw={sw}dp（{tag}）· 窗口可拖拽实时缩放")

    def read_settings(self, s: Settings) -> None:
        if self.codec_combo.isEnabled():
            s.codec = self.codec_combo.currentData() or "hevc"
        if self.fps_spin.isEnabled():
            s.fps = self.fps_spin.value()
        if self.bitrate_spin.isEnabled():
            s.bitrate_kbps = int(round(self.bitrate_spin.value() * 1000))
        if self.scale_slider.isEnabled():
            s.scale = self.scale_slider.value() / 100.0
        if not self._running_locked:
            s.rdp_backend = self.rdp_backend_combo.currentData() or RdpBackend.IRONRDP.value
            s.rdp_port = self.rdp_port_spin.value()
            s.rdp_username = self.rdp_user_edit.text().strip() or "screenconnect"
            s.rdp_password = self.rdp_pass_edit.text() or "screenconnect"
            s.phone_mirror_bitrate_mbps = self.pm_bitrate_spin.value()
            s.app_cast_tablet_mode = self.ac_tablet_switch.isChecked()
            s.app_cast_preset = self.ac_preset_combo.currentData() or "tablet_16_9"
            s.app_cast_custom_w = self.ac_w_spin.value()
            s.app_cast_custom_h = self.ac_h_spin.value()
            s.app_cast_custom_dpi = self.ac_dpi_spin.value()
            s.extend_w = self.extend_w_spin.value()
            s.extend_h = self.extend_h_spin.value()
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
