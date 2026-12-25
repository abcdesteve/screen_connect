"""Statistics page: connection / stream / tablet / input counters.

Two data sources feed one page:

  * tablet stats forwarded by MainWindow (``update(data)``), arriving
    about every 2 s per docs/PROTOCOL.md — the wire field is
    ``decodeQueue`` (legacy ``q`` still tolerated);
  * PC-side aggregates delivered through the setters below (MainWindow
    assembles them), plus this page's own 1 s QTimer ticking the
    connection uptime.

Only genuine anomalies are colored (dropped frames, high rtt); normal
values stay default-colored and ``setText`` is called directly (no
animation, no flash).
"""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QGridLayout, QHBoxLayout, QLabel,
                               QVBoxLayout, QWidget)
from qfluentwidgets import BodyLabel, CardWidget, StrongBodyLabel

_DASH = "--"
# mode key (models.Mode value) -> display text
_MODES = {
    "closed": "关闭",
    "phone_mirror": "手机镜像",
    "pc_mirror": "电脑镜像",
    "mirror": "电脑镜像",
    "extend": "拓展",
    "share": "共享",
}
# mild threshold: rtt past this turns amber; red is reserved for drops
_RTT_WARN_MS = 100
_WARN = "#e8a33d"
_BAD = "#c0504d"
_GREY = "#9a9a9a"


class StatsPage(QWidget):
    """Fluent stats page: 4 cards (connection / stream / tablet / input)."""

    def __init__(self, win=None) -> None:
        super().__init__()
        self._win = win
        # page-side state so the uptime label can tick itself
        self._device = ""
        self._mode_key: str | None = None
        self._connected = False
        self._uptime_s = 0.0

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 12)
        layout.setSpacing(12)

        title = StrongBodyLabel("统计", self)
        title.setFixedHeight(32)
        layout.addWidget(title)

        self._build_conn_card(layout)
        self._build_stream_card(layout)
        self._build_tablet_card(layout)
        self._build_input_card(layout)
        layout.addStretch(1)

        # uptime ticks locally: MainWindow only flips connected state
        self._uptime_timer = QTimer(self)
        self._uptime_timer.setInterval(1000)
        self._uptime_timer.timeout.connect(self._tick_uptime)
        self._uptime_timer.start()

    # ------------------------------------------------------------------ cards
    @staticmethod
    def _kv_row(cl: QVBoxLayout, prefix: str) -> tuple[BodyLabel, StrongBodyLabel]:
        """One ``label: value`` row; returns (prefix, value) labels.

        The row layout is added to ``cl`` here — without that the labels
        would all pile up at the card's top-left corner (the overlap
        bug: rows created but never attached).
        """
        row = QHBoxLayout()
        row.setSpacing(0)
        head = BodyLabel(f"{prefix}: ")
        value = StrongBodyLabel(_DASH)
        row.addWidget(head)
        row.addWidget(value, 1)
        cl.addLayout(row)
        return head, value

    def _build_conn_card(self, layout: QVBoxLayout) -> None:
        card = CardWidget(self)
        card.setMinimumWidth(340)
        cl = QVBoxLayout(card)
        cl.setContentsMargins(16, 16, 16, 16)
        cl.setSpacing(10)
        cl.addWidget(StrongBodyLabel("连接", card))

        _, self.device_value = self._kv_row(cl, "设备名称")
        _, self.mode_value = self._kv_row(cl, "模式")
        _, self.uptime_value = self._kv_row(cl, "连接时长")
        self.uptime_value.setText("00:00:00")
        layout.addWidget(card)

    def _build_stream_card(self, layout: QVBoxLayout) -> None:
        card = CardWidget(self)
        card.setMinimumWidth(340)
        cl = QVBoxLayout(card)
        cl.setContentsMargins(16, 16, 16, 16)
        cl.setSpacing(10)
        cl.addWidget(StrongBodyLabel("画面（PC 发送侧）", card))

        _, self.send_fps_value = self._kv_row(cl, "发送帧率")
        _, self.bitrate_value = self._kv_row(cl, "码率")
        _, self.res_value = self._kv_row(cl, "分辨率")
        _, self.encoder_value = self._kv_row(cl, "编码器")
        _, self.frames_value = self._kv_row(cl, "累计帧数")
        layout.addWidget(card)

    def _build_tablet_card(self, layout: QVBoxLayout) -> None:
        card = CardWidget(self)
        card.setMinimumWidth(340)
        cl = QVBoxLayout(card)
        cl.setContentsMargins(16, 16, 16, 16)
        cl.setSpacing(10)
        cl.addWidget(StrongBodyLabel("平板（接收侧）", card))

        grid = QGridLayout()
        grid.setHorizontalSpacing(24)
        grid.setVerticalSpacing(6)
        caps = {"fps": "fps", "rtt": "往返延迟",
                "q": "解码队列", "drop": "丢帧"}
        self._tablet_cells: dict[str, StrongBodyLabel] = {}
        for col, key in enumerate(("fps", "rtt")):
            grid.addWidget(BodyLabel(caps[key], card), 0, col)
            self._tablet_cells[key] = StrongBodyLabel(_DASH, card)
            grid.addWidget(self._tablet_cells[key], 1, col)
        for col, key in enumerate(("q", "drop")):
            grid.addWidget(BodyLabel(caps[key], card), 2, col)
            self._tablet_cells[key] = StrongBodyLabel(_DASH, card)
            grid.addWidget(self._tablet_cells[key], 3, col)
        cl.addLayout(grid)
        layout.addWidget(card)

    def _build_input_card(self, layout: QVBoxLayout) -> None:
        card = CardWidget(self)
        card.setMinimumWidth(340)
        cl = QVBoxLayout(card)
        cl.setContentsMargins(16, 16, 16, 16)
        cl.setSpacing(10)
        cl.addWidget(StrongBodyLabel("输入与剪贴板事件统计（速率 / 累计）", card))

        caps = {
            "mouse": "鼠标事件",
            "keyboard": "键盘事件",
            "touch": "触摸事件",
            "pen": "手写笔事件",
            "clipboard": "剪贴板同步",
        }
        grid = QGridLayout()
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(8)
        self._input_cells: dict[str, StrongBodyLabel] = {}
        self._input_totals: dict[str, BodyLabel] = {}
        keys = ("mouse", "keyboard", "touch", "pen", "clipboard")
        for idx, key in enumerate(keys):
            r = (idx // 3) * 3
            c = idx % 3
            grid.addWidget(BodyLabel(caps[key], card), r, c)
            val = StrongBodyLabel("--", card)
            grid.addWidget(val, r + 1, c)
            tot = BodyLabel("累计 0", card)
            tot.setStyleSheet(f"color: {_GREY}; font-size: 11px;")
            grid.addWidget(tot, r + 2, c)
            self._input_cells[key] = val
            self._input_totals[key] = tot
        cl.addLayout(grid)
        layout.addWidget(card)

    # -------------------------------------------------------------- uptime
    def _tick_uptime(self) -> None:
        if self._connected:
            self._uptime_s += 1.0
            self.uptime_value.setText(self._fmt_hms(self._uptime_s))

    @staticmethod
    def _fmt_hms(seconds: float) -> str:
        s = max(0, int(seconds))
        h, rem = divmod(s, 3600)
        m, s = divmod(rem, 60)
        return f"{h:02d}:{m:02d}:{s:02d}"

    # -------------------------------------------------------------- setters
    def set_device(self, name: str) -> None:
        """Device display name (from the tablet hello payload)."""
        self._device = name or ""
        self.device_value.setText(name or _DASH)
        # a real name overrides the grey "未连接" placeholder
        self.device_value.setStyleSheet("")

    def set_mode(self, mode_key: str | None) -> None:
        """Mode key (models.Mode value) or None before first connect."""
        key = getattr(mode_key, "value", mode_key)
        self._mode_key = key
        if key and key in _MODES:
            self.mode_value.setText(_MODES[key])
        elif key:
            self.mode_value.setText(str(key))
        else:
            self.mode_value.setText("未连接")

    def set_connected(self, connected: bool) -> None:
        """Connect/disconnect boundary; resets and starts/stops uptime."""
        if connected == self._connected:
            return
        self._connected = connected
        if connected:
            if self._device:
                self.device_value.setStyleSheet("")
        else:
            self._uptime_s = 0.0
            self.uptime_value.setText("00:00:00")
            if not self._device:
                self.device_value.setText("未连接")
                self.device_value.setStyleSheet(f"color: {_GREY};")

    def set_connected_time(self, seconds: float) -> None:
        """Absolute elapsed seconds (alternative: MainWindow drives uptime).

        Sets the base value the internal tick keeps adding to; pair it
        with ``set_connected(True)`` so the label keeps counting.
        """
        self._uptime_s = max(0.0, float(seconds))
        self.uptime_value.setText(self._fmt_hms(self._uptime_s))

    def set_stream(self, width: int = 0, height: int = 0,
                   encoder: str = "", bitrate_kbps: int = 0,
                   fps: float | None = None, frames: int | None = None) -> None:
        """PC send-side stream info.

        ``width``/``height``/``encoder``/``bitrate_kbps`` use the 0/""
        convention: 0 means "no data yet" and renders ``--``.
        ``fps``/``frames`` use None = leave unchanged (0 is a real 0).
        """
        if fps is not None:
            self.send_fps_value.setText(f"{float(fps):.1f}")
        if bitrate_kbps:
            self.bitrate_value.setText(f"{int(bitrate_kbps):,} kbps")
        else:
            self.bitrate_value.setText(_DASH)
        if width and height:
            self.res_value.setText(f"{width}×{height}")
        else:
            self.res_value.setText(_DASH)
        self.encoder_value.setText(encoder or _DASH)
        if frames is not None:
            self.frames_value.setText(f"{int(frames):,}")

    def set_input_rates(
        self,
        mouse: int | None,
        keyboard: int | None,
        touch: int | None,
        pen: int | None,
        clipboard: int | None = None,
        totals: dict[str, int] | None = None,
    ) -> None:
        """Events/second and optional cumulative totals per channel."""
        for key, value in (
            ("mouse", mouse),
            ("keyboard", keyboard),
            ("touch", touch),
            ("pen", pen),
            ("clipboard", clipboard),
        ):
            if value is not None:
                self._input_cells[key].setText(f"{int(value)} /s")
        if totals:
            for key, total in totals.items():
                if key in self._input_totals and total is not None:
                    self._input_totals[key].setText(f"累计 {int(total):,} 次")

    # ---------------------------------------------------------- data entry
    def update(self, data: dict) -> None:
        """Tablet stats (legacy entry point, ~2 s cadence from MainWindow).

        Accepts ``fps`` / ``rtt`` / ``decodeQueue`` (preferred per
        docs/PROTOCOL.md) / legacy ``q`` / ``drop``. Missing or
        malformed values are skipped, so old callers keep working.
        """
        if not isinstance(data, dict):
            return
        fps = data.get("fps")
        rtt = data.get("rtt")
        queue = data.get("decodeQueue", data.get("q"))
        drop = data.get("drop")
        if fps is not None:
            try:
                self._tablet_cells["fps"].setText(f"{float(fps):.0f}")
            except (TypeError, ValueError):
                pass
        if rtt is not None:
            try:
                rtt_f = float(rtt)
            except (TypeError, ValueError):
                rtt_f = None
            if rtt_f is not None:
                text = f"{rtt_f:.0f} ms"
                color = _WARN if rtt_f >= _RTT_WARN_MS else ""
                self._set_value(self._tablet_cells["rtt"], text, color)
        if queue is not None:
            try:
                self._tablet_cells["q"].setText(str(int(queue)))
            except (TypeError, ValueError):
                pass
        if drop is not None:
            try:
                drop_f = float(drop)
            except (TypeError, ValueError):
                drop_f = None
            if drop_f is not None:
                text = f"{drop_f:.0f} 帧"
                color = _BAD if drop_f > 0 else ""
                self._set_value(self._tablet_cells["drop"], text, color)

    def aggregate(self, data: dict) -> None:
        """One-shot funnel for MainWindow-assembled aggregates.

        Accepted keys (all optional):
          ``device`` str, ``mode`` "share"|"mirror"|"extend"|None,
          ``connected`` bool, ``connectedTime`` float,
          ``stream`` {"width","height","encoder","bitrate_kbps",
                      "fps","frames"},
          ``input`` {"mouse","keyboard","touch","pen"},
          plus top-level tablet stats (``fps``/``rtt``/``decodeQueue``/
          ``drop``) so update() events can ride the same channel.
        """
        if not isinstance(data, dict):
            return
        device = data.get("device")
        if isinstance(device, str):
            self.set_device(device)
        if "mode" in data:
            self.set_mode(data.get("mode"))
        connected = data.get("connected")
        if isinstance(connected, bool):
            self.set_connected(connected)
        t = data.get("connectedTime")
        if isinstance(t, (int, float)):
            self.set_connected_time(float(t))
        stream = data.get("stream")
        if isinstance(stream, dict):
            self.set_stream(**{k: stream[k] for k in
                               ("width", "height", "encoder",
                                "bitrate_kbps", "fps", "frames")
                               if k in stream})
        inputs = data.get("input")
        if isinstance(inputs, dict):
            self.set_input_rates(
                inputs.get("mouse"),
                inputs.get("keyboard"),
                inputs.get("touch"),
                inputs.get("pen"),
                clipboard=inputs.get("clipboard"),
                totals=data.get("inputTotals") if isinstance(data.get("inputTotals"), dict) else None,
            )
        tablet = {k: data[k] for k in ("fps", "rtt", "decodeQueue", "drop")
                  if k in data}
        if tablet:
            self.update(tablet)

    # -------------------------------------------------------------- helpers
    @staticmethod
    def _set_value(label: QLabel, text: str, color: str) -> None:
        """setText + color; empty color clears prior coloring."""
        label.setText(text)
        label.setStyleSheet(f"color: {color};" if color else "")