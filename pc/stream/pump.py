"""Video pump: capture -> encode -> re-frame -> WS send.

Re-frames the raw annex-B byte stream into access units (split on NAL
start codes) and prefixes the 16-byte wire header (see docs/PROTOCOL.md).
"""
from __future__ import annotations

import logging
import struct
import threading

from capture.dxgi_capture import DesktopGrabber
from encode.pipeline import Encoder

log = logging.getLogger("screenconnect.stream")

MAGIC = 0x53534331  # "SC1"
_HEADER = struct.Struct("<IIII")


class VideoPump:
    def __init__(self, host, settings, monitor: int = -1) -> None:
        self._host = host
        self._settings = settings
        self._monitor = monitor
        self._grabber: DesktopGrabber | None = None
        self._encoder: Encoder | None = None
        self._acc = bytearray()
        self._seq = 0
        self._lock = threading.Lock()

    def start(self) -> None:
        with self._lock:
            if self._grabber is not None:
                return
            self._grabber = DesktopGrabber(self._on_frame,
                                           self._settings.fps,
                                           self._settings.scale,
                                           self._monitor)
            self._encoder = Encoder(self._grabber.width, self._grabber.height,
                                    self._settings.fps, self._settings.bitrate_kbps,
                                    on_video=self._on_encoded)
            self._grabber.start()
            self._encoder.start()
            log.info("video pump started (%dx%d @ %dfps, %dkbps)",
                     self._grabber.width, self._grabber.height,
                     self._settings.fps, self._settings.bitrate_kbps)

    def stop(self) -> None:
        with self._lock:
            if self._grabber is not None:
                self._grabber.stop()
            if self._encoder is not None:
                self._encoder.stop()
            self._grabber = None
            self._encoder = None
            self._acc.clear()

    def grabber_size(self) -> tuple[int, int]:
        g = self._grabber
        return (g.width, g.height) if g is not None else (0, 0)

    @property
    def encoder_label(self) -> str:
        """Human-readable codec label for the stats page (no encoding)."""
        e = self._encoder
        return e._codec_name if e is not None else ""

    @property
    def sent_frames(self) -> int:
        """Total access units sent since start (0 before the pump runs)."""
        return self._seq

    def _on_frame(self, arr, w, h) -> None:
        enc = self._encoder
        if enc is not None:
            enc.write_frame(arr.tobytes())

    def _on_encoded(self, chunk: bytes) -> None:
        """Split annex-B stream into access units; send each with header.

        Emits one AU per picture. Boundary rules (HEVC):
        - a VPS/SPS/PPS (32/33/34) after already-buffered VCL data
          starts a new AU;
        - a VCL NAL (<32) directly after another VCL NAL starts a new
          AU (multi-slice pictures keep their NALs together);
        - leading parameter sets are kept with the AU they precede.
        Start codes are matched in 3-byte (00 00 01) and 4-byte
        (00 00 00 01) forms."""
        buf = self._acc
        buf.extend(chunk)
        start = 0
        i = 0
        n = len(buf)
        seen_vcl = False   # pending buffer already contains a VCL NAL
        while i + 3 < n:
            c3 = buf[i] == 0 and buf[i + 1] == 0 and buf[i + 2] == 1
            c4 = (buf[i] == 0 and buf[i + 1] == 0 and buf[i + 2] == 0
                  and i + 4 < n and buf[i + 3] == 1)
            if not (c3 or c4):
                i += 1
                continue
            skip = 3 if c3 else 4
            nal_type = (buf[i + skip] & 0x7E) >> 1
            if start < i:
                is_vcl = nal_type < 32
                if is_vcl and seen_vcl:
                    # second+ VCL of a (multi-slice) picture? No: a new
                    # picture's first VCL after a completed one.
                    self._emit(bytes(buf[start:i]))
                    start = i
                    seen_vcl = False
                elif not is_vcl and seen_vcl:
                    # param set for the NEXT picture follows a finished one
                    self._emit(bytes(buf[start:i]))
                    start = i
                    seen_vcl = False
                if is_vcl:
                    seen_vcl = True
            i += skip
        if start > 0:
            del buf[:start]
        elif len(buf) > 4 * 1024 * 1024:
            buf.clear()

    def _emit(self, unit: bytes) -> None:
        self._seq += 1
        header = _HEADER.pack(MAGIC, len(unit), 0, self._seq & 0xFFFFFFFF)
        self._host.send_video(header + unit)