"""Encoding pipeline: BGRA frames -> HEVC (NVENC preferred, libx265 fallback)
-> video chunks handed over via callback (annex B).

In-process PyAV encoding: no external ffmpeg binary required.
"""
from __future__ import annotations

import io
import logging
import queue
import threading

import av
import numpy as np

log = logging.getLogger("screenconnect.encode")


class Encoder:
    def __init__(self, width: int, height: int, fps: int, bitrate_kbps: int,
                 on_video=None) -> None:
        self._w, self._h, self._fps = width, height, fps
        self._bitrate = bitrate_kbps
        # Optional: probe-only callers (stats codec label) pass None and
        # must not receive callbacks. The encode runner checks this.
        self._on_video = on_video
        self._stop = threading.Event()
        self._q: queue.Queue = queue.Queue(maxsize=4)
        self._drop_count = 0
        self._pts = 0
        self._container = None
        self._stream = None
        self._codec_name = self._probe_codec()

    # ---- codec selection ----------------------------------------------------
    def _probe_codec(self) -> str:
        """Try NVENC HEVC, fall back to libx265 (software)."""
        for name in ("hevc_nvenc", "libx265"):
            try:
                container, stream = _open_stream(name, self._bitrate,
                                                 self._w, self._h, self._fps)
                probe = _solid_frame(self._h, self._w)
                list(stream.encode(probe))
                log.info("encoder codec: %s", name)
                return name
            except Exception as exc:
                log.debug("%s probe failed: %s", name, exc)
        raise RuntimeError("no working HEVC encoder (need PyAV with "
                           "libx265 or nvenc)")

    # ---- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        self._container, self._stream = _open_stream(
            self._codec_name, self._bitrate, self._w, self._h, self._fps)
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="encode-runner")
        self._thread.start()

    def _run(self) -> None:
        if self._on_video is None:
            # probe-only encoder: nothing to run (no callback registered)
            return
        while not self._stop.is_set():
            try:
                frame = self._q.get(timeout=0.25)
            except queue.Empty:
                continue
            self._q.task_done()
            try:
                for packet in self._stream.encode(frame):
                    self._on_video(bytes(packet))
            except Exception as exc:
                log.warning("encode error: %s", exc)
        # flush remaining frames
        try:
            for packet in self._stream.encode():
                self._on_video(bytes(packet))
        except Exception as exc:
            log.debug("flush: %s", exc)

    def write_frame(self, frame_bytes: bytes) -> None:
        """frame_bytes: BGRA packed buffer (w*h*4)."""
        try:
            arr = np.frombuffer(frame_bytes, dtype=np.uint8)
            frame = av.VideoFrame.from_ndarray(
                arr.reshape(self._h, self._w, 4), format="bgra")
            frame.pts = self._pts
            self._pts += 1
            self._q.put_nowait(frame)
        except queue.Full:
            self._drop_count += 1
        except Exception as exc:
            log.debug("write_frame: %s", exc)

    def stop(self) -> None:
        self._stop.set()
        # drain pending frames so the runner can flush and exit
        while True:
            try:
                self._q.get_nowait()
                self._q.task_done()
            except queue.Empty:
                break
        if getattr(self, "_thread", None) is not None:
            self._thread.join(timeout=3.0)
        if self._container is not None:
            try:
                self._container.close()
            except Exception:
                pass
            self._container = None
            self._stream = None

    @property
    def drop_count(self) -> int:
        return self._drop_count


# ---- helpers ----------------------------------------------------------------
def _solid_frame(h: int, w: int):
    return av.VideoFrame.from_ndarray(
        np.zeros((h, w, 4), dtype=np.uint8), format="bgra")


def _open_stream(codec_name: str, bitrate_kbps: int, width: int, height: int,
                 fps: int):
    """Open an in-memory HEVC stream (never touches disk).

    Both codecs are configured for LOW LATENCY — without these settings
    the encoder's lookahead + B-frame reorder add hundreds of ms (and a
    ~4s GOP) which the end user perceives as a 2s+ stream lag:
      * x265 (libx265): tune=zerolatency sets lookahead=0, bframes=0,
        rc-lookahead=0, and forces immediate frame submission.
      * NVENC (hevc_nvenc): tune=ull (ultra low latency) disables B
        frames / lookahead / delay; zerolatency=1 keeps the encoder
        from reordering.
    GOP is clamped to ~1s so a decoder that drops parameter sets can
    resync quickly instead of waiting for the default 250-frame keyint.
    """
    buf = io.BytesIO()
    if codec_name == "hevc_nvenc":
        opts = {
            "preset": "p4",            # speed > quality for screen share
            "tune": "ull",             # ultra low latency
            "rc": "vbr",
            "zerolatency": "1",
            "delay": "0",
            "rc-lookahead": "0",
            "gop": str(max(2, fps)),  # 1 fps keyframe cadence
        }
    else:  # libx265
        opts = {
            "preset": "ultrafast",
            "tune": "zerolatency",
            "keyint": str(max(2, fps)),  # 1 fps keyframe cadence
            "scenecut": "0",
        }
    container = av.open(buf, format="hevc", mode="w")
    stream = container.add_stream(codec_name, rate=fps)
    stream.width = width
    stream.height = height
    stream.pix_fmt = "yuv420p"
    stream.bit_rate = bitrate_kbps * 1000
    stream.options = opts
    return container, stream