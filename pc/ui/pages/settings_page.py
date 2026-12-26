"""Settings page: global & advanced defaults (virtual display fallback resolution,
auto-reconnect). Concrete per-protocol settings (RDP / Moonlight / scrcpy / Share IME)
live directly on the Home page (`ConnPage`) right beneath the Mode switcher.
"""
from __future__ import annotations

from PySide6.QtWidgets import QHBoxLayout, QScrollArea, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    CardWidget,
    CompactSpinBox,
    InfoBar,
    PrimaryPushButton,
    StrongBodyLabel,
    SwitchButton,
)

from config import Settings


class SettingsPage(QWidget):
    def __init__(self, win) -> None:
        super().__init__()
        self._win = win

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

        layout.addWidget(StrongBodyLabel("通用与高级设置", content))

        # Info card pointing to Home page for per-protocol settings
        tip_card = CardWidget(content)
        tl = QVBoxLayout(tip_card)
        tl.setContentsMargins(16, 14, 16, 14)
        tl.setSpacing(6)
        tl.addWidget(StrongBodyLabel("协议参数已整合至「设备连接」首页", tip_card))
        tip_lbl = BodyLabel(
            "RDP（引擎/端口/账密/帧率/码率）、Moonlight（Sunshine/PIN/编码格式）、"
            "手机镜像（scrcpy/选应用投屏码率）以及共享模式 IME 方案，"
            "均已移至首页模式切换栏下方，按当前模式自动展示并在运行中自动锁定不可热改项。",
            tip_card,
        )
        tip_lbl.setWordWrap(True)
        tl.addWidget(tip_lbl)
        layout.addWidget(tip_card)

        # Global settings card
        misc_card = CardWidget(content)
        sl = QVBoxLayout(misc_card)
        sl.setContentsMargins(16, 14, 16, 14)
        sl.setSpacing(10)
        sl.addWidget(StrongBodyLabel("虚拟屏兜底分辨率与连接行为", misc_card))

        self.lock_lbl = BodyLabel(
            "拓展/共享运行中已锁定虚拟屏默认分辨率（切回「关闭」模式后可修改）",
            misc_card,
        )
        self.lock_lbl.setStyleSheet("color: #d97706; font-weight: 600;")
        self.lock_lbl.setVisible(False)
        sl.addWidget(self.lock_lbl)

        sl.addWidget(BodyLabel("拓展虚拟屏默认分辨率（未读取到安卓尺寸时使用）", misc_card))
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

        self.apply_btn = PrimaryPushButton("保存通用设置", misc_card)
        self.apply_btn.clicked.connect(self._on_apply)
        sl.addWidget(self.apply_btn)
        layout.addWidget(misc_card)

        layout.addStretch(1)
        self.load_from_settings(self._win.settings)

    def load_from_settings(self, s: Settings) -> None:
        self.extend_w_spin.setValue(s.extend_w)
        self.extend_h_spin.setValue(s.extend_h)
        self.extend_hz_spin.setValue(s.extend_hz)
        self.auto_reconnect.setChecked(s.auto_reconnect)

    def set_running_locked(self, locked: bool) -> None:
        self.lock_lbl.setVisible(locked)
        self.extend_w_spin.setEnabled(not locked)
        self.extend_h_spin.setEnabled(not locked)
        self.extend_hz_spin.setEnabled(not locked)

    def refresh_backend_status(self) -> None:
        if hasattr(self._win, "conn_page"):
            self._win.conn_page.refresh_backend_status()

    def _on_apply(self) -> None:
        s = self._win.settings
        if self.extend_w_spin.isEnabled():
            s.extend_w = self.extend_w_spin.value()
            s.extend_h = self.extend_h_spin.value()
            s.extend_hz = self.extend_hz_spin.value()
        s.auto_reconnect = self.auto_reconnect.isChecked()
        s.save()
        self._win.on_settings_applied()
        InfoBar.success("设置已保存", "通用配置已更新", duration=2000, parent=self)
