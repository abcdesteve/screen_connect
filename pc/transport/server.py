"""WebSocket Control & Share-Overlay Server (asyncio) on PC (:8765).

Handles bidirectional control plane for all 5 modes + RDP/Moonlight signaling,
pen/touch injection, clipboard sync (with dedup/ack), rotation sync, Android
input-focus tracking, Moonlight PIN pairing, and Share-mode floating window
streams & reverse touch input.
"""
from __future__ import annotations

import asyncio
import json
import logging
import struct

from PySide6.QtCore import QObject, Signal
import websockets
from websockets.asyncio.server import serve

from models import Mode

log = logging.getLogger("screenconnect.host")

MAGIC_PHONE_FRAME = 0x53535031  # "SSP1" little-endian (Android native MediaProjection H.264)


class WsServer(QObject):
    tablet_connected = Signal(dict)        # hello payload {name, model, w, h, rotation, ...}
    tablet_disconnected = Signal(str)      # reason
    input_events = Signal(object)          # list[TouchEvent]
    key_event = Signal(object)             # dict
    wheel_event = Signal(object)           # dict
    stats = Signal(dict)
    mode_changed = Signal(str)             # closed / phone_mirror / pc_mirror / extend / share
    rotate_reported = Signal(dict)         # {w, h, rotation}
    clipboard_reported = Signal(dict)      # {text, hash, seq}
    clipboard_acked = Signal(str)          # hash
    focus_reported = Signal(bool, str)     # (editable, current_text) from Android Accessibility
    share_win_input = Signal(dict)         # touch/click on floating Windows app overlay
    stream_params_updated = Signal(dict)   # settings changed on Android
    moonlight_pin_reported = Signal(dict)  # {pin, name}
    phone_frame_received = Signal(int, int, int, bytes)  # (flags, w, h, annex_b_bytes)
    phone_cast_state = Signal(dict)        # {state, w, h, msg, ...}
    phone_cast_requested = Signal(str)     # "scrcpy" | "android_cast"
    inject_fallback = Signal(dict)         # ADB touch/nav fallback when A11y unbound
    cleanup_android_vd = Signal()          # Android requested force-closing its VirtualDisplay

    def __init__(self, port: int = 8765) -> None:
        super().__init__()
        self._port = port
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server = None
        self._ws = None

    async def start(self) -> None:
        """Start listening for Android client WebSocket connections on `0.0.0.0:port`."""
        self._loop = asyncio.get_running_loop()
        self._server = await serve(
            self._handler, "0.0.0.0", self._port, max_size=16 * 1024 * 1024
        )
        log.info("host ws listening on :%d", self._port)

    async def _handler(self, ws) -> None:
        """Handle a single client WebSocket session until disconnect."""
        self._ws = ws
        try:
            async for msg in ws:
                if isinstance(msg, bytes):
                    self._handle_binary(msg)
                else:
                    try:
                        payload = json.loads(msg)
                    except (ValueError, TypeError) as exc:
                        log.warning("malformed JSON from tablet: %s", exc)
                        continue
                    if isinstance(payload, dict):
                        self._handle_json(payload)
        except websockets.ConnectionClosed:
            pass
        except Exception as exc:
            log.warning("ws session error: %s", exc)
        finally:
            if self._ws is ws:
                self._ws = None
            self.tablet_disconnected.emit("closed")

    def _handle_binary(self, data: bytes) -> None:
        """Dispatch binary frames from Android (currently `SSP1` MediaProjection H.264)."""
        if len(data) < 20:
            return
        magic, flags, w, h, payload_len = struct.unpack_from("<IIIII", data, 0)
        if magic == MAGIC_PHONE_FRAME and 20 + payload_len <= len(data):
            self.phone_frame_received.emit(flags, w, h, data[20:20 + payload_len])
        else:
            log.debug("binary from tablet (%d bytes, magic=0x%08x)", len(data), magic)

    def _handle_json(self, data: dict) -> None:
        """Route decoded JSON control messages to Qt signals."""
        t = data.get("t")
        if t == "hello":
            self.tablet_connected.emit(data)
            self.send_json({
                "t": "hello",
                "name": "PC",
                "model": "windows",
                "w": data.get("w"),
                "h": data.get("h"),
                "protocolVersion": 3,
            })
        elif t == "input":
            from models import TouchEvent
            events = []
            for ev in data.get("events", []):
                size = ev.get("size")
                size = (float(size[0]), float(size[1])) if size else None
                events.append(TouchEvent(
                    id=ev.get("id", 0),
                    type=ev.get("type", "move"),
                    tool=ev.get("tool", "finger"),
                    x=float(ev.get("x", 0)),
                    y=float(ev.get("y", 0)),
                    pressure=float(ev.get("pressure", 0)),
                    tilt_x=float(ev.get("tiltX", 0)),
                    tilt_y=float(ev.get("tiltY", 0)),
                    orientation=float(ev.get("orientation", 0)),
                    buttons=int(ev.get("buttons", 0)),
                    size=size,
                ))
            self.input_events.emit(events)
        elif t == "key":
            self.key_event.emit(data)
        elif t == "wheel":
            self.wheel_event.emit(data)
        elif t == "stats":
            self.stats.emit(data)
        elif t == "mode":
            mode = Mode.from_wire(data.get("mode"))
            if mode is not None:
                self.mode_changed.emit(mode.value)
            else:
                log.debug("invalid mode message: %r", data.get("mode"))
        elif t == "rotate":
            self.rotate_reported.emit(data)
        elif t == "clipboard":
            self.clipboard_reported.emit(data)
        elif t == "clipboard_ack":
            self.clipboard_acked.emit(str(data.get("hash", "")))
        elif t == "focus":
            self.focus_reported.emit(
                bool(data.get("editable", False)),
                str(data.get("text", "")),
            )
        elif t == "share_win_input":
            self.share_win_input.emit(data)
        elif t == "stream_params":
            self.stream_params_updated.emit(data)
        elif t == "moonlight_pin":
            self.moonlight_pin_reported.emit(data)
        elif t == "phone_cast_state":
            self.phone_cast_state.emit(data)
        elif t == "phone_cast_request":
            src = str(data.get("source", "")).strip()
            if src in ("scrcpy", "android_cast", "auto"):
                self.phone_cast_requested.emit(src)
        elif t == "inject_fallback":
            self.inject_fallback.emit(data)
        elif t == "cleanup_android_vd":
            self.cleanup_android_vd.emit()
        elif t == "pong":
            pass
        else:
            log.debug("unknown client message: %s", t)

    async def _send_coro(self, ws, payload: str | bytes) -> None:
        """Safely send a frame on the asyncio loop, swallowing closed-socket races."""
        try:
            await ws.send(payload)
        except websockets.ConnectionClosed:
            pass
        except Exception as exc:
            log.debug("ws send skipped: %s", exc)

    def send_json(self, obj: dict) -> None:
        """Thread-safely enqueue a JSON control message to the connected client."""
        loop, ws = self._loop, self._ws
        if loop and ws and not loop.is_closed():
            asyncio.run_coroutine_threadsafe(
                self._send_coro(ws, json.dumps(obj, ensure_ascii=False)), loop
            )

    def send_video(self, payload: bytes) -> None:
        """Thread-safely enqueue a binary packet (e.g. `SSW1` overlay frame) to the client."""
        loop, ws = self._loop, self._ws
        if loop and ws and not loop.is_closed():
            asyncio.run_coroutine_threadsafe(self._send_coro(ws, payload), loop)

    def stop(self) -> None:
        """Close the listening WebSocket server socket."""
        if self._server:
            self._server.close()
