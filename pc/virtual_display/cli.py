"""Command-line interface for the virtual display driver wrapper.

Usage (from pc/ with the project venv):
  python -m virtual_display install
  python -m virtual_display uninstall
  python -m virtual_display info
  python -m virtual_display create --width 2800 --height 1840 --hz 60 --x 2560 --y 0
  python -m virtual_display remove --index 1

`create` starts the driver keep-alive thread and stays alive (Ctrl+C to exit
and unplug the virtual display).
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading

from . import device, install, vdd
from .manager import VirtualDisplaySession

log = logging.getLogger("screenconnect.virtual_display.cli")


def cmd_install(args) -> int:
    """Install the driver from the vendored tools\\ installer (UAC prompt)."""
    try:
        install.install()
    except (FileNotFoundError, OSError) as exc:
        print(f"Install failed: {exc}")
        return 2
    print("Driver installer launched (UAC). After it finishes, refresh "
          "the 驱动 card or re-run `info`.")
    return 0


def cmd_uninstall(args) -> int:
    try:
        install.uninstall()
    except OSError as exc:
        print(f"Uninstall failed: {exc}")
        return 2
    print("Driver package deleted (UAC). Refresh the 驱动 card; a reboot "
          "cleans up leftovers if any.")
    return 0


def cmd_info(args) -> int:
    st = install.detect()
    print("== driver ==")
    print(f"  installed: {st['installed']}")
    print(f"  version: {st['version'] or 'n/a'}")
    print(f"  installer: {st['installer'] or 'NOT FOUND in tools/'}")
    print("== displays ==")
    for d in device.list_displays():
        print(f"  [{d.index}] {d.device}  {d.name!r} attached={d.attached} "
              f"primary={d.primary} "
              + (f"rect=({d.x},{d.y},{d.width}x{d.height})@{d.hz}Hz"
                 if d.attached else ""))
    return 0


def cmd_create(args) -> int:
    session = VirtualDisplaySession(width=args.width, height=args.height,
                                    hz=args.hz, x=args.x, y=args.y)
    try:
        dev = session.start()
    except RuntimeError as exc:
        print(f"Failed: {exc}")
        return 2
    print(f"Virtual display: {dev.device} ({dev.name!r}) "
          f"rect=({dev.x},{dev.y},{dev.width}x{dev.height})@{dev.hz}Hz")

    print("\nKeep-alive running. Ctrl+C to remove the virtual display and exit.")
    stop = threading.Event()

    def _on_sigint(*_):
        print("\nRemoving virtual display...")
        stop.set()

    signal.signal(signal.SIGINT, _on_sigint)

    while not stop.is_set():
        stop.wait(0.2)
    session.stop()
    print("Removed.")
    return 0


def cmd_remove(args) -> int:
    if args.all:
        removed = [vdd.remove_display(i) for i in vdd.list_displays()]
        print(f"Removed {sum(removed)}/{len(removed)} virtual displays")
        return 0
    idx = args.index
    ok = vdd.remove_display(idx)
    print(f"Removed index {idx}: {ok}")
    return 0 if ok else 1


def cmd_presets(args) -> int:
    if args.set:
        try:
            mode.add_preset(args.set[0], args.set[1], args.set[2], args.set[3])
        except OSError as exc:
            print(f"preset write failed: {exc}")
            return 2
        print(f"Preset {args.set[0]}: {args.set[1]}x{args.set[2]}@{args.set[3]}Hz written")
        return 0
    presets = mode.list_presets()
    if not presets:
        print("No registry presets (HKLM\\SOFTWARE\\Parsec\\vdd absent/empty). "
              "Driver still has built-in modes.")
    for p in presets:
        print(f"  [{p['index']}] {p['width']}x{p['height']}@{p['hz']}Hz")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="virtual_display",
                                description="Parsec VDD virtual display control")
    sub = p.add_subparsers(dest="cmd", required=True)

    i = sub.add_parser("install",
                       help="install driver from vendored tools\\ installer (UAC)")
    i.set_defaults(func=cmd_install)

    u = sub.add_parser("uninstall",
                       help="uninstall driver package (UAC)")
    u.set_defaults(func=cmd_uninstall)

    sub.add_parser("info", help="show driver status + display list").set_defaults(
        func=cmd_info)

    c = sub.add_parser("create", help="add a virtual display and keep it alive")
    c.add_argument("--width", type=int, default=2560)
    c.add_argument("--height", type=int, default=1440)
    c.add_argument("--hz", type=int, default=60)
    c.add_argument("--x", type=int, default=None,
                   help="virtual-desktop X (default: right of primary)")
    c.add_argument("--y", type=int, default=None,
                   help="virtual-desktop Y (default: 0)")
    c.set_defaults(func=cmd_create)

    r = sub.add_parser("remove", help="remove a virtual display by driver index")
    r.add_argument("--index", type=int, help="driver index from `create` output")
    r.add_argument("--all", action="store_true")
    r.set_defaults(func=cmd_remove)

    m = sub.add_parser("presets", help="list or set driver preset modes")
    m.add_argument("--set", nargs=4, type=int, metavar=("IDX", "W", "H", "HZ"),
                   help="write a preset (requires admin)")
    m.set_defaults(func=cmd_presets)

    return p


def main(argv=None) -> int:
    # centralized logging (logs/pc.log + console), same as the GUI app
    from logging_util import setup_logging
    setup_logging()
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())