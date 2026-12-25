r"""Programmatic virtual-display session (what the future PC app calls).

    from virtual_display import VirtualDisplaySession

    session = VirtualDisplaySession(width=2800, height=1840, hz=60,
                                    x=2560, y=0)
    info = session.start()      # driver check -> add -> set mode -> keep-alive
    ... app runs, session.pings the driver on a background thread ...
    session.stop()              # unplug + release handle

The CLI (`python -m virtual_display create`) is a thin wrapper over this.
"""

from __future__ import annotations

import logging
import threading
import time

from . import device, mode, vdd

log = logging.getLogger("screenconnect.virtual_display.manager")

KEEPALIVE_INTERVAL = 0.1  # s; driver unplugs everything after ~1s silence


class VirtualDisplaySession:
    """Owns one virtual display: create, keep-alive, remove."""

    def __init__(self, width: int = 1920, height: int = 1080,
                 hz: int | None = 60, x: int | None = None,
                 y: int | None = None) -> None:
        self.width = width
        self.height = height
        self.hz = hz
        self.x = x
        self.y = y
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.info: device.DisplayInfo | None = None
        self.driver_index: int | None = None

    # ---- lifecycle --------------------------------------------------------
    def start(self) -> device.DisplayInfo:
        """Create the display with WxH and start keep-alive.

        The driver's built-in mode list covers common resolutions;
        custom registry presets are not used (they are a separate
        ParsecVDD panel feature and would need admin rights).
        Raises RuntimeError with a fix on failure.
        """
        if self.width <= 0 or self.height <= 0:
            raise RuntimeError("虚拟屏尺寸无效：宽高必须为正数")
        if not vdd.is_installed():
            diag = vdd.diagnose()
            detail = "；".join(diag["recommendations"][:2]) or "未知原因"
            raise RuntimeError(
                "Parsec VDD driver not installed - see the 驱动 card "
                "on the connection page. 诊断：%s" % detail)
        if not vdd.is_reachable():
            diag = vdd.diagnose()
            detail = "；".join(diag["recommendations"][:3]) or "未知原因"
            raise RuntimeError(
                "VDD driver installed but not reachable. 诊断：%s" % detail)

        # Keep-alive must start BEFORE the attach: the driver deletes
        # every virtual display ~1s after the last IOCTL_UPDATE, and the
        # attach + mode-change sequence below takes seconds.
        self._thread = threading.Thread(target=self._keep_alive_loop,
                                        daemon=True,
                                        name="vdd-keepalive")
        self._thread.start()

        index = vdd.add_display()
        if index < 0:
            raise RuntimeError("VDD add_display failed (driver error?)")
        self.driver_index = index

        dev = None
        for delay in (0.6, 2.0):
            time.sleep(delay)
            dev = device.find_vdd_display()
            if dev is not None:
                break
        if dev is None:
            # Fallback: find_vdd_display matches on the ADAPTER-level
            # DeviceID, which lags behind attach when several sessions
            # add displays back-to-back (single-session flow sees it in
            # time, multi-session does not). The two-level query sees the
            # monitor immediately; match it on the driver index just added.
            deadline = time.monotonic() + 4.0
            while dev is None and time.monotonic() < deadline:
                time.sleep(0.25)
                for cand in device.attached_vdd_displays():
                    if device.parse_vdd_monitor_uid(cand.device_id) == index:
                        dev = cand
                        break
        if dev is None:
            vdd.remove_display(index)
            raise RuntimeError("virtual display added but not visible to the OS")
        self.info = dev

        if self.x is None or self.y is None:
            primary = next((d for d in device.list_displays()
                            if d.primary), None)
            if primary is not None:
                self.x = primary.x + primary.width
                self.y = 0

        # If the created display is not already at the requested mode,
        # apply it explicitly (some VDD builds attach at a default mode).
        # Right after attach EnumDisplaySettingsEx can transiently fail
        # ("Cannot read current mode"), so retry with a short pause,
        # refreshing the actual mode between attempts.
        def _matches_requested(d: DisplayInfo) -> bool:
            return (self.width, self.height) == (d.width, d.height) \
                and self.x == d.x and self.y == d.y \
                and (not self.hz or self.hz == d.hz)

        if not _matches_requested(dev):
            # The driver's mode list may not contain the requested mode
            # (many VDD builds lack 2560x1600). Query it once and degrade
            # to the nearest supported mode instead of failing the whole
            # mode change — a display without the exact mode is still a
            # usable extend target (content is scaled/cropped by us).
            supported = device.supported_modes(dev.device)
            if supported and (self.width, self.height) \
                    not in {(w, h) for w, h, _ in supported}:
                nearest = device.nearest_supported_mode(
                    supported, self.width, self.height)
                if nearest is not None:
                    log.warning(
                        "mode %dx%d@%sHz not supported by %s; nearest "
                        "supported mode %dx%d@%dHz — applying it",
                        self.width, self.height, self.hz or "cur",
                        dev.device, nearest[0], nearest[1], nearest[2])
                    self.width, self.height, self.hz = nearest
            for attempt in range(3):
                if device.set_mode(dev.index, self.width, self.height,
                                   self.hz, x=self.x, y=self.y,
                                   device_name=dev.device):
                    dev = (device.find_vdd_display_by_driver_index(
                               self.driver_index) or dev)
                    break
                log.warning(
                    "mode change failed (attempt %d); display stays "
                    "%dx%d@%sHz", attempt + 1, dev.width, dev.height,
                    self.hz or dev.hz)
                time.sleep(1.0)
                dev = (device.find_vdd_display_by_driver_index(
                           self.driver_index) or dev)
            if not _matches_requested(dev):
                log.warning(
                    "giving up on mode change; display stays %dx%d@%sHz "
                    "at (%d,%d)", dev.width, dev.height,
                    self.hz or dev.hz, dev.x, dev.y)

        log.info("virtual display %s at (%s,%s) %sx%s@%sHz ready",
                 dev.device, self.x, self.y, self.width, self.height,
                 self.hz or dev.hz)
        return dev

    def _keep_alive_loop(self) -> None:
        while not self._stop.is_set():
            if not vdd.keep_alive():
                log.error("keep-alive failed - driver unplugged the display")
                return
            self._stop.wait(KEEPALIVE_INTERVAL)

    def stop(self) -> None:
        """Remove the display and stop pinging (reverse index order)."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        if self.driver_index is not None:
            vdd.remove_display(self.driver_index)
            self.driver_index = None
        self.info = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()