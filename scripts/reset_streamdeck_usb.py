#!/usr/bin/env python3
"""Manually reset a stuck Stream Deck (Force) or recover only when the Elgato log shows failure."""

from __future__ import annotations

import argparse
import sys

from turing_screen.collectors.streamdeck_recovery import (
    maybe_reset_streamdeck_usb,
    _usb_reset_streamdeck,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="Reset Stream Deck USB regardless of app log state")
    args = parser.parse_args()
    if args.force:
        ok = _usb_reset_streamdeck()
    else:
        ok = maybe_reset_streamdeck_usb()
    print("Stream Deck USB reset performed" if ok else "Stream Deck USB reset skipped/failed")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
