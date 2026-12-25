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
        self.orientation: int = 0  # DMDO_0..3

    # ---- lifecycle --------------------------------------------------------
    def start(self) -> device.DisplayInfo:
        """Create the display with WxH and start keep-alive.

        Handles portrait target resolutions (height > width) cleanly by
        selecting the matching landscape driver mode (height x width) and
        then rotating the display in-place via DMDO_90.
        """
        if self.width <= 0 or self.height <= 0:
            raise RuntimeError("虚拟屏尺寸无效：宽高必须为正数")
        want_portrait = self.height > self.width
        base_w = max(self.width, self.height)
        base_h = min(self.width, self.height)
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

        before_vdd = {d.device for d in device.attached_vdd_displays()}

        index = vdd.add_display()
        if index < 0:
            raise RuntimeError("VDD add_display failed (driver error?)")
        self.driver_index = index

        dev = None
        deadline = time.monotonic() + 7.0
        while dev is None and time.monotonic() < deadline:
            time.sleep(0.25)
            attached = device.attached_vdd_displays()
            # 1. Exact driver UID match
            for cand in attached:
                if device.parse_vdd_monitor_uid(cand.device_id) == index:
                    dev = cand
                    break
            # 2. Newly attached Parsec VDD display not present before add_display()
            if dev is None:
                for cand in attached:
                    if cand.device not in before_vdd:
                        dev = cand
                        break
            # 3. Any attached VDD display if none existed beforehand
            if dev is None and not before_vdd and attached:
                dev = attached[0]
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

        # Resolve driver-supported landscape mode (Parsec VDD exposes landscape
        # modes natively; portrait is applied via DMDO_90 rotation right after).
        # Normalize EnumDisplaySettingsExW entries to landscape (max, min) because
        # if the VDD remembers a prior portrait orientation, EnumDisplaySettingsExW
        # returns swapped (h, w) pairs that fail set_mode(..., orientation=0).
        raw_supported = device.supported_modes(dev.device)
        supported = [(max(w, h), min(w, h), hz) for w, h, hz in raw_supported]
        target_w, target_h, target_hz = base_w, base_h, self.hz
        if supported and (base_w, base_h) not in {(w, h) for w, h, _ in supported}:
            nearest = device.nearest_supported_mode(supported, base_w, base_h, self.hz)
            if nearest is not None:
                log.warning(
                    "mode %dx%d@%sHz not supported by %s; nearest "
                    "supported mode %dx%d@%dHz — applying it",
                    base_w, base_h, self.hz or "cur",
                    dev.device, nearest[0], nearest[1], nearest[2])
                target_w, target_h, target_hz = nearest

        def _matches_requested(d: device.DisplayInfo) -> bool:
            exp_w = target_h if want_portrait else target_w
            exp_h = target_w if want_portrait else target_h
            return (exp_w, exp_h) == (d.width, d.height) \
                and self.x == d.x and self.y == d.y

        if not _matches_requested(dev):
            for attempt in range(3):
                if device.set_mode(dev.index, target_w, target_h,
                                   target_hz, x=self.x, y=self.y,
                                   orientation=0,
                                   device_name=dev.device):
                    dev = (device.find_vdd_display_by_driver_index(
                               self.driver_index) or dev)
                    break
                log.warning(
                    "mode change failed (attempt %d); display stays %dx%d@%sHz",
                    attempt + 1, dev.width, dev.height, target_hz or dev.hz)
                time.sleep(1.0)
                dev = (device.find_vdd_display_by_driver_index(
                           self.driver_index) or dev)

        if want_portrait:
            if device.rotate_display(dev.device, 1, x=self.x, y=self.y):
                self.orientation = 1
                time.sleep(0.35)
                dev = (device.find_vdd_display_by_driver_index(
                           self.driver_index) or dev)

        self.info = dev
        self.width = dev.width
        self.height = dev.height
        log.info("virtual display %s at (%s,%s) %sx%s@%sHz orient=%d ready",
                 dev.device, dev.x, dev.y, dev.width, dev.height,
                 dev.hz or target_hz, dev.orientation)
        return dev

    def rotate(self, w: int, h: int, rotation_deg: int | None = None) -> device.DisplayInfo | None:
        """Synchronously rotate this live virtual display to match Android's
        new orientation WITHOUT unplugging/recreating the monitor.

        w, h: new Android physical dimensions (already swapped on rotation).
        rotation_deg: Android Display.rotation in degrees (0, 90, 180, 270)
                      if reported; otherwise inferred from w vs h.
        """
        if self.info is None or self.driver_index is None:
            return None
        dev = device.find_vdd_display_by_driver_index(self.driver_index) or self.info
        want_portrait = h > w

        if rotation_deg is not None:
            deg = int(rotation_deg) % 360
            # Map Android surface rotation to Windows DMDO orientation while
            # guaranteeing portrait/landscape parity matches (w, h).
            orient = {0: 0, 90: 1, 180: 2, 270: 3}.get(deg, 1 if want_portrait else 0)
            if want_portrait and orient in (0, 2):
                orient = 1 if deg in (0, 90) else 3
            elif not want_portrait and orient in (1, 3):
                orient = 0 if deg in (0, 90) else 2
        else:
            orient = 1 if want_portrait else 0

        if dev.orientation == orient and (dev.width > dev.height) == (w >= h):
            self.info = dev
            return dev

        if device.rotate_display(dev.device, orient, x=self.x, y=self.y):
            self.orientation = orient
            # Wait briefly for Windows GDI/DWM mode store to settle
            deadline = time.monotonic() + 2.0
            updated = dev
            while time.monotonic() < deadline:
                time.sleep(0.2)
                cand = device.find_vdd_display_by_driver_index(self.driver_index)
                if cand is not None and (cand.width > cand.height) == (w >= h):
                    updated = cand
                    break
            self.info = updated
            self.width = updated.width
            self.height = updated.height
            log.info("virtual display %s rotated in-place -> %dx%d orient=%d at (%d,%d)",
                     updated.device, updated.width, updated.height,
                     updated.orientation, updated.x, updated.y)
            return updated
        log.warning("in-place rotation of %s to orient=%d failed", dev.device, orient)
        return None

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