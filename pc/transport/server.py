"""WebSocket SERVER (asyncio) on the PC: the tablet connects to us.

Handles:
  tablet -> PC: hello / input / key / wheel / stats / pong / mode /
                rotate / clipboard
  PC  -> tablet: hello (handshake reply) / config / start / stop / ping /
                clipboard / binary video frames
"""
from __future__ import annotations

import asyncio
import json
import logging

from PySide6.QtCore import QObject, Signal

log = logging.getLogger("screenconnect.host")

import websockets
from websockets.asyncio.server import serve


class WsServer(QObject):
    tablet_connected = Signal(dict)      # hello payload
    tablet_disconnected = Signal(str)    # reason
    input_events = Signal(object)        # list[TouchEvent]
    key_event = Signal(object)           # dict
    wheel_event = Signal(object)         # dict
    stats = Signal(dict)
    mode_changed = Signal(str)           # 'mode' message: share/mirror/extend
    rotate_reported = Signal(dict)       # 'rotate' message: {'w','h'} new size
    clipboard_reported = Signal(str)     # 'clipboard' message: changed text

    def __init__(self, port: int = 8765) -> None:
        super().__init__()
        self._port = port
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server = None
        self._ws = None

    # ---- lifecycle -------------------------------------------------------
    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._server = await serve(self._handler, "0.0.0.0", self._port,
                                   max_size=8 * 1024 * 1024)
        log.info("host ws listening on :%d", self._port)

    async def _handler(self, ws) -> None:
        self._ws = ws
        try:
            async for msg in ws:
                if isinstance(msg, bytes):
                    log.debug("binary from tablet (%d bytes)", len(msg))
                else:
                    self._handle_json(json.loads(msg))
        except websockets.ConnectionClosed:
            pass
        finally:
            self._ws = None
            self.tablet_disconnected.emit("closed")

    def _handle_json(self, data: dict) -> None:
        t = data.get("t")
        if t == "hello":
            self.tablet_connected.emit(data)
            # Complete the handshake: the tablet only considers itself
            # connected once it receives a hello reply.
            self.send_json({"t": "hello", "name": "PC", "model": "windows",
                            "w": data.get("w"), "h": data.get("h")})
        elif t == "input":
            from models import TouchEvent
            events = []
            for ev in data.get("events", []):
                size = ev.get("size")
                size = (float(size[0]), float(size[1])) \
                    if size else None
                events.append(TouchEvent(
                    id=ev.get("id", 0), type=ev.get("type", "move"),
                    tool=ev.get("tool", "finger"),
                    x=float(ev.get("x", 0)), y=float(ev.get("y", 0)),
                    pressure=float(ev.get("pressure", 0)),
                    tilt_x=float(ev.get("tiltX", 0)), tilt_y=float(ev.get("tiltY", 0)),
                    orientation=float(ev.get("orientation", 0)),
                    buttons=int(ev.get("buttons", 0)), size=size))
            self.input_events.emit(events)
        elif t == "key":
            self.key_event.emit(data)
        elif t == "wheel":
            self.wheel_event.emit(data)
        elif t == "stats":
            self.stats.emit(data)
        elif t == "mode":
            # tablet-initiated mode switch (share/mirror/extend)
            mode = data.get("mode")
            if mode in ("share", "mirror", "extend"):
                self.mode_changed.emit(mode)
            else:
                log.debug("invalid mode message: %r", mode)
        elif t == "pong":
            pass
        elif t == "rotate":
            # tablet rotated: report the new resolution (w/h already swapped)
            self.rotate_reported.emit(data)
        elif t == "clipboard":
            # Android clipboard changed
            self.clipboard_reported.emit(data.get("text", ""))
        else:
            log.debug("unknown client message: %s", t)

    # ---- sending -----------------------------------------------------------
    def send_json(self, obj: dict) -> None:
        if self._loop and self._ws:
            asyncio.run_coroutine_threadsafe(self._ws.send(json.dumps(obj)), self._loop)

    def send_video(self, payload: bytes) -> None:
        if self._loop and self._ws:
            asyncio.run_coroutine_threadsafe(self._ws.send(payload), self._loop)

    def stop(self) -> None:
        # websockets>=14: Server.close() is synchronous
        if self._server:
            self._server.close()