#!/usr/bin/env python3
"""Deep hardware recovery for a wedged Turing 3.5-inch USB display."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

from turing_screen.driver import UsbDeviceBusyError, recover_usb_display
from turing_screen.protocol import Orientation
from turing_screen.renderer.config import load_config

_ORIENTATION_MAP = {
    "portrait": Orientation.PORTRAIT,
    "reverse_portrait": Orientation.REVERSE_PORTRAIT,
    "landscape": Orientation.LANDSCAPE,
    "reverse_landscape": Orientation.REVERSE_LANDSCAPE,
}


def _load_defaults(config_path: str | None) -> tuple[Orientation, int, bool, bool]:
    try:
        cfg = load_config(Path(config_path) if config_path else None)
        return (
            cfg.display.orientation,
            int(cfg.display.brightness),
            bool(cfg.display.mirror),
            bool(cfg.display.invert),
        )
    except Exception:
        return (Orientation.REVERSE_LANDSCAPE, 25, False, False)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config",
        default=None,
        help="Optional path to config.yaml for default orientation and brightness",
    )
    parser.add_argument(
        "--orientation",
        choices=list(_ORIENTATION_MAP.keys()),
        default=None,
        help="Override target display orientation (default: config.yaml or reverse_landscape)",
    )
    parser.add_argument(
        "--brightness",
        type=int,
        default=None,
        help="Override target brightness 0..100 (default: config.yaml or 25)",
    )
    args = parser.parse_args()

    default_orient, default_brightness, mirror, invert = _load_defaults(args.config)
    orientation = _ORIENTATION_MAP[args.orientation] if args.orientation else default_orient
    brightness = default_brightness if args.brightness is None else max(0, min(100, int(args.brightness)))

    try:
        recover_usb_display(
            orientation=orientation,
            brightness=brightness,
            mirror=mirror,
            invert=invert,
            log_fn=lambda msg: print(msg, flush=True),
        )
    except UsbDeviceBusyError as exc:
        print(f"ERROR (USB busy): {exc}", file=sys.stderr, flush=True)
        return 1
    except Exception as exc:
        print(f"ERROR: Display hardware recovery failed: {exc}", file=sys.stderr, flush=True)
        return 1

    print("Turing 3.5-inch display hardware recovery completed.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
