"""Core verification suite for ScreenConnect PC (no hardware/display mutations)."""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

PC_DIR = Path(__file__).resolve().parents[1]
if str(PC_DIR) not in sys.path:
    sys.path.insert(0, str(PC_DIR))

from clipboard_sync import ClipboardSyncManager, _text_hash
from config import Settings
from input.injector import _self_check as pen_self_check
from models import ImeMode, Mode, RdpBackend, StreamProtocol
from streaming import MoonlightHostManager, RdpHostManager


def test_modes_and_settings() -> None:
    assert Mode.from_wire("closed") == Mode.CLOSED
    assert Mode.from_wire("phone_mirror") == Mode.PHONE_MIRROR
    assert Mode.from_wire("pc_mirror") == Mode.PC_MIRROR
    assert Mode.from_wire("mirror") == Mode.PC_MIRROR  # legacy alias
    assert Mode.from_wire("extend") == Mode.EXTEND
    assert Mode.from_wire("share") == Mode.SHARE
    assert Mode.from_wire("bogus") is None

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "settings.json"
        s = Settings(
            protocol=StreamProtocol.MOONLIGHT.value,
            codec="h264",
            fps=120,
            bitrate_kbps=25000,
            ime_mode=ImeMode.WINDOWS.value,
            rdp_backend=RdpBackend.IRONRDP.value,
        )
        s.save(p)
        loaded = Settings.load(p)
        assert loaded.protocol == "moonlight"
        assert loaded.codec == "h264"
        assert loaded.fps == 120
        assert loaded.bitrate_kbps == 25000
        assert loaded.ime_mode == "windows"

        wire = loaded.to_wire_params()
        assert wire["protocol"] == "moonlight"
        assert wire["bitrateKbps"] == 25000
        assert loaded.apply_wire_params({"protocol": "rdp", "fps": 60})
        assert loaded.protocol == "rdp" and loaded.fps == 60


def test_clipboard_dedup_and_ack() -> None:
    sent: list[dict] = []
    mgr = ClipboardSyncManager(sent.append)
    mgr._enabled = True

    h = _text_hash("hello world")
    mgr._last_synced_hash = h
    # Identical remote text must only ack, never echo back
    mgr.on_remote_clipboard("hello world", remote_hash=h, seq=7)
    assert sent == [{"t": "clipboard_ack", "hash": h, "seq": 7}]

    # Catch-up resend clears after ack
    sent.clear()
    mgr._pending_retry_text = "retry me"
    mgr._pending_retry_hash = _text_hash("retry me")
    mgr.push_catchup()
    assert len(sent) == 1 and sent[0]["t"] == "clipboard" and sent[0]["text"] == "retry me"
    mgr.on_remote_ack(mgr._pending_retry_hash)
    assert mgr._pending_retry_text is None


def test_streaming_managers() -> None:
    s = Settings()
    rdp = RdpHostManager(s)
    st_rdp = rdp.detect_status()
    assert "ironrdp" in st_rdp and "windows_rdp" in st_rdp

    ml = MoonlightHostManager(s)
    st_ml = ml.detect_status()
    assert "installed" in st_ml and "running" in st_ml


def test_pen_injector_structs() -> None:
    pen_self_check()


if __name__ == "__main__":
    test_modes_and_settings()
    test_clipboard_dedup_and_ack()
    test_streaming_managers()
    test_pen_injector_structs()
    print("ALL PC CORE TESTS PASSED")
