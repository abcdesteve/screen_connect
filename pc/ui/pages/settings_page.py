"""Settings page: fps / bitrate / scale / auto-reconnect controls."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QVBoxLayout, QWidget
from qfluentwidgets import (BodyLabel, CardWidget, CompactSpinBox,
                            DoubleSpinBox, Slider, SpinBox, StrongBodyLabel,
                            SwitchButton)

from config import Settings


class SettingsPage(QWidget):
    def __init__(self, win) -> None:
        super().__init__()
        self._win = win
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 12)
        layout.setSpacing(12)

        title = StrongBodyLabel("设置", self)
        title.setFixedHeight(32)
        layout.addWidget(title)

        card = CardWidget(self)
        card.setMinimumWidth(340)
        cl = QVBoxLayout(card)
        cl.setContentsMargins(16, 16, 16, 16)
        cl.setSpacing(14)

        cl.addWidget(BodyLabel("采集帧率 (10–120)", card))
        self.fps_spin = SpinBox(card)
        self.fps_spin.setRange(10, 120)
        self.fps_spin.setValue(60)
        cl.addWidget(self.fps_spin)

        cl.addWidget(BodyLabel("码率 (0.5–30.0 Mbps)", card))
        self.bitrate_spin = DoubleSpinBox(card)
        self.bitrate_spin.setRange(0.5, 30.0)
        self.bitrate_spin.setDecimals(1)
        self.bitrate_spin.setSingleStep(0.5)
        self.bitrate_spin.setValue(8.0)
        cl.addWidget(self.bitrate_spin)

        cl.addWidget(BodyLabel("采集缩放", card))
        self.scale_label = StrongBodyLabel("100%", card)
        self.scale_slider = Slider(card)
        self.scale_slider.setOrientation(Qt.Orientation.Horizontal)
        self.scale_slider.setRange(25, 100)
        self.scale_slider.setValue(100)
        self.scale_slider.valueChanged.connect(
            lambda v: self.scale_label.setText(f"{v}%"))
        # slider on the left, numeric value on the right
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.scale_slider, 1)
        row.addWidget(self.scale_label)
        cl.addLayout(row)

        cl.addWidget(BodyLabel("自动重连", card))
        self.auto_reconnect = SwitchButton(card)
        self.auto_reconnect.setChecked(True)
        cl.addWidget(self.auto_reconnect)

        cl.addWidget(BodyLabel("拓展模式虚拟显示器", card))
        res_row = QHBoxLayout()
        res_row.setContentsMargins(0, 0, 0, 0)
        res_row.setSpacing(8)
        self.extend_w_spin = CompactSpinBox(card)
        self.extend_w_spin.setRange(640, 7680)
        self.extend_w_spin.setValue(2560)
        res_row.addWidget(self.extend_w_spin)
        res_row.addWidget(BodyLabel("×", card))
        self.extend_h_spin = CompactSpinBox(card)
        self.extend_h_spin.setRange(480, 4320)
        self.extend_h_spin.setValue(1600)
        res_row.addWidget(self.extend_h_spin)
        res_row.addWidget(BodyLabel("@", card))
        self.extend_hz_spin = CompactSpinBox(card)
        self.extend_hz_spin.setRange(24, 240)
        self.extend_hz_spin.setValue(60)
        res_row.addWidget(self.extend_hz_spin)
        res_row.addWidget(BodyLabel("Hz", card))
        res_row.addStretch(1)
        cl.addLayout(res_row)

        layout.addWidget(card)
        layout.addStretch(1)

    def read_settings(self, s: Settings) -> None:
        s.fps = self.fps_spin.value()
        # spinbox is Mbps with one decimal; Settings stores kbps
        s.bitrate_kbps = int(round(self.bitrate_spin.value() * 1000))
        s.scale = self.scale_slider.value() / 100.0
        s.auto_reconnect = self.auto_reconnect.isChecked()
        s.extend_w = self.extend_w_spin.value()
        s.extend_h = self.extend_h_spin.value()
        s.extend_hz = self.extend_hz_spin.value()