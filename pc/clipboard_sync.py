"""Bidirectional clipboard synchronization (PC <-> Android).

Active in EVERY mode except Mode.CLOSED (phone_mirror, pc_mirror, extend, share).
Features:
  - Content SHA-256 hash deduplication (never re-sends identical content)
  - Sequence IDs + origin tracking + echo cooldown (prevents ping-pong loops)
  - Retry / catch-up when Android reconnects or requests sync
  - Ignores empty Android reads (Android 10+ background restriction) so PC
    clipboard is never accidentally wiped.
"""
from __future__ import annotations

import ctypes
import hashlib
import logging
import threading
import time

log = logging.getLogger("screenconnect.clipboard")

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
_POLL_INTERVAL = 0.4  # seconds
_ECHO_COOLDOWN = 1.5  # seconds after writing remote text locally

kernel32.GlobalAlloc.restype = ctypes.c_void_p
kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
kernel32.GlobalFree.restype = ctypes.c_void_p
kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
kernel32.GlobalSize.restype = ctypes.c_size_t
kernel32.GlobalSize.argtypes = [ctypes.c_void_p]
user32.GetClipboardSequenceNumber.restype = ctypes.c_uint
user32.OpenClipboard.restype = ctypes.c_bool
user32.OpenClipboard.argtypes = [ctypes.c_void_p]
user32.CloseClipboard.restype = ctypes.c_bool
user32.EmptyClipboard.restype = ctypes.c_bool
user32.SetClipboardData.restype = ctypes.c_void_p
user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
user32.GetClipboardData.restype = ctypes.c_void_p
user32.GetClipboardData.argtypes = [ctypes.c_uint]
user32.IsClipboardFormatAvailable.restype = ctypes.c_bool
user32.IsClipboardFormatAvailable.argtypes = [ctypes.c_uint]


def _text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()[:16]


def write_pc_clipboard(text: str) -> bool:
    for _ in range(3):
        try:
            import win32clipboard
            win32clipboard.OpenClipboard()
            try:
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardText(text, win32clipboard.CF_UNICODETEXT)
            finally:
                win32clipboard.CloseClipboard()
            return True
        except Exception:
            time.sleep(0.03)
    return _write_clipboard_ctypes(text)


def _write_clipboard_ctypes(text: str) -> bool:
    data = text.encode("utf-16-le") + b"\x00\x00"
    h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
    if not h_mem:
        return False
    p_mem = kernel32.GlobalLock(h_mem)
    if not p_mem:
        kernel32.GlobalFree(h_mem)
        return False
    try:
        ctypes.memmove(p_mem, data, len(data))
    finally:
        kernel32.GlobalUnlock(h_mem)
    if not user32.OpenClipboard(None):
        kernel32.GlobalFree(h_mem)
        return False
    try:
        user32.EmptyClipboard()
        if not user32.SetClipboardData(CF_UNICODETEXT, h_mem):
            kernel32.GlobalFree(h_mem)
            return False
    finally:
        user32.CloseClipboard()
    return True


def read_pc_clipboard() -> str | None:
    try:
        import win32clipboard
        win32clipboard.OpenClipboard()
        try:
            if win32clipboard.IsClipboardFormatAvailable(win32clipboard.CF_UNICODETEXT):
                val = win32clipboard.GetClipboardData(win32clipboard.CF_UNICODETEXT)
                return str(val) if val else None
        finally:
            win32clipboard.CloseClipboard()
    except Exception:
        pass
    if not user32.OpenClipboard(None):
        return None
    try:
        if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return None
        h = user32.GetClipboardData(CF_UNICODETEXT)
        if not h:
            return None
        p = kernel32.GlobalLock(h)
        if not p:
            return None
        try:
            raw = ctypes.string_at(p, kernel32.GlobalSize(h))
        finally:
            kernel32.GlobalUnlock(h)
        return raw.decode("utf-16-le", "ignore").rstrip("\x00") or None
    finally:
        user32.CloseClipboard()


class ClipboardSyncManager:
    """Global PC <-> Android clipboard sync with dedup, anti-loop, and catch-up."""

    def __init__(self, send_fn, on_event=None) -> None:
        self._send = send_fn
        self._on_event = on_event
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._enabled = False
        self._seq_num = 0
        self._out_seq = 0
        self._last_synced_hash: str = ""
        self._last_remote_hash: str = ""
        self._last_remote_ts: float = 0.0
        self._pending_retry_text: str | None = None
        self._pending_retry_hash: str = ""
        self._acked_hash: str = ""

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            if enabled == self._enabled:
                return
            self._enabled = enabled
        if enabled:
            self.start()
        else:
            self.stop()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._seq_num = user32.GetClipboardSequenceNumber()
        # Record baseline hash without pushing unsolicited stale clipboard
        cur = read_pc_clipboard()
        if cur:
            with self._lock:
                self._last_synced_hash = _text_hash(cur)
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name="clipboard-sync"
        )
        self._thread.start()
        log.info("clipboard sync started")

    def stop(self) -> None:
        self._stop.set()
        t, self._thread = self._thread, None
        if t is not None:
            t.join(timeout=1.5)
        log.info("clipboard sync stopped")

    def on_remote_clipboard(self, text: str, remote_hash: str = "",
                            seq: int = 0) -> None:
        """Handle clipboard text pushed from Android."""
        if not text:
            return
        h = remote_hash or _text_hash(text)
        with self._lock:
            if not self._enabled:
                return
            if h == self._last_synced_hash:
                # Already identical -> acknowledge without re-writing
                self._send({"t": "clipboard_ack", "hash": h, "seq": seq})
                return
            self._last_remote_hash = h
            self._last_remote_ts = time.monotonic()
            self._last_synced_hash = h

        if write_pc_clipboard(text):
            # Snapshot new Windows sequence number right after our write
            with self._lock:
                self._seq_num = user32.GetClipboardSequenceNumber()
            self._send({"t": "clipboard_ack", "hash": h, "seq": seq})
            if self._on_event:
                try:
                    self._on_event("android->pc")
                except Exception:
                    pass
            log.debug("clipboard Android -> PC applied (%d chars, hash=%s)", len(text), h)
        else:
            log.warning("clipboard Android -> PC write failed")

    def on_remote_ack(self, ack_hash: str) -> None:
        with self._lock:
            self._acked_hash = ack_hash
            if ack_hash == self._pending_retry_hash:
                self._pending_retry_text = None
                self._pending_retry_hash = ""

    def push_catchup(self) -> None:
        """Re-send unacknowledged PC clipboard (e.g., when Android regains focus)."""
        with self._lock:
            if not self._enabled or not self._pending_retry_text:
                return
            text = self._pending_retry_text
            h = self._pending_retry_hash
            self._out_seq += 1
            seq = self._out_seq
        self._send({"t": "clipboard", "text": text, "hash": h, "seq": seq, "origin": "pc"})
        log.debug("clipboard catch-up resent (hash=%s)", h)

    def _loop(self) -> None:
        retry_counter = 0
        while not self._stop.wait(_POLL_INTERVAL):
            with self._lock:
                if not self._enabled:
                    continue
                pending = self._pending_retry_text
                pending_h = self._pending_retry_hash

            seq = user32.GetClipboardSequenceNumber()
            if seq != self._seq_num:
                self._seq_num = seq
                text = read_pc_clipboard()
                if text:
                    h = _text_hash(text)
                    now = time.monotonic()
                    with self._lock:
                        if h == self._last_synced_hash:
                            continue
                        if h == self._last_remote_hash and (now - self._last_remote_ts) < _ECHO_COOLDOWN:
                            continue
                        self._last_synced_hash = h
                        self._out_seq += 1
                        out_seq = self._out_seq
                        self._pending_retry_text = text
                        self._pending_retry_hash = h
                    self._send({
                        "t": "clipboard",
                        "text": text,
                        "hash": h,
                        "seq": out_seq,
                        "origin": "pc",
                    })
                    if self._on_event:
                        try:
                            self._on_event("pc->android")
                        except Exception:
                            pass
                    retry_counter = 0
                    log.debug("clipboard PC -> Android sent (%d chars, hash=%s)", len(text), h)
            elif pending and pending_h:
                retry_counter += 1
                # Retry unacked clip every ~3.2s up to 3 times
                if retry_counter in (8, 16, 24):
                    self.push_catchup()
                elif retry_counter > 25:
                    with self._lock:
                        self._pending_retry_text = None
                        self._pending_retry_hash = ""
