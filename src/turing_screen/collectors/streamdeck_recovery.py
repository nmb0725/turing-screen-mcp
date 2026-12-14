"""Best-effort USB recovery for Elgato Stream Deck devices that get stuck after power cycling."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import sys
import threading
import time
from typing import Callable

_LOGGER = logging.getLogger(__name__)

STREAMDECK_VID = 0x0FD9
STREAMDECK_PID = 0x006C
DEFAULT_LOG_PATH = Path.home() / "Library" / "Logs" / "ElgatoStreamDeck" / "StreamDeck.log"
_RESET_COOLDOWN_SEC = 15.0
_STATE_LOCK = threading.Lock()
_last_reset_at = 0.0
_stale_reset_attempts = 0


def get_log_size(log_path: Path | None = None) -> int:
    """Return current StreamDeck.log byte size (0 if unreadable)."""
    path = DEFAULT_LOG_PATH if log_path is None else Path(log_path)
    try:
        return int(path.stat().st_size)
    except OSError:
        return 0


def _read_log_tail(log_path: Path | None, *, min_offset: int | None = None) -> str:
    path = DEFAULT_LOG_PATH if log_path is None else Path(log_path)
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            tail_start = max(0, size - 131_072)
            if min_offset is not None:
                if size == min_offset:
                    return ""
                start = max(min_offset, tail_start) if size > min_offset else tail_start
            else:
                start = tail_start
            fh.seek(start)
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _analyze_log(text: str) -> tuple[str, bool]:
    last_state = ""
    hid_stuck = False
    for line in text.splitlines():
        if "device status changed" in line and ": connected" in line:
            last_state = "connected"
            hid_stuck = False
        elif "device purged" in line:
            last_state = "purged"
        elif "Read FW version: FAILED" in line:
            last_state = "failed"
        elif "HIDManager" in line and "monitor ready" in line:
            hid_stuck = False
        elif "HIDManager" in line and "err" in line and "monitor terminating" in line:
            hid_stuck = True
        elif "HIDManager" in line and "err" in line and "monitor terminated" in line:
            hid_stuck = True
    return last_state, hid_stuck


def streamdeck_log_needs_reset(
    log_path: Path | None = None,
    *,
    min_offset: int | None = None,
) -> bool:
    """Return True when the Stream Deck app's latest device state is failed/purged/HID-stuck."""
    state, hid_stuck = _analyze_log(_read_log_tail(log_path, min_offset=min_offset))
    return state in ("purged", "failed") or hid_stuck


def _usb_reset_streamdeck() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        import usb.core

        from ..driver import _get_libusb_backend

        dev = usb.core.find(
            idVendor=STREAMDECK_VID,
            idProduct=STREAMDECK_PID,
            backend=_get_libusb_backend(),
        )
        if dev is None:
            return False
        dev.reset()
        _LOGGER.warning("Stream Deck USB connection looked stale; performed USB reset")
        return True
    except Exception as exc:
        _LOGGER.warning("Stream Deck USB reset failed: %s", exc)
        return False


def _restart_streamdeck_app() -> bool:
    if sys.platform != "darwin":
        return False
    import signal
    import subprocess

    app_path = "/Applications/Elgato Stream Deck.app"
    pattern = f"{app_path}/Contents/MacOS/Stream Deck"
    try:
        found = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True, timeout=5)
        pids = [int(x) for x in found.stdout.split() if x.isdigit()]
        for pid in pids:
            if pid != os.getpid():
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            check = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True, timeout=5)
            if not check.stdout.strip():
                break
            time.sleep(0.2)
        else:
            rem = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True, timeout=5)
            for pid in [int(x) for x in rem.stdout.split() if x.isdigit()]:
                if pid != os.getpid():
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except OSError:
                        pass
            time.sleep(0.2)
        subprocess.run(["open", "-a", app_path], check=False, timeout=10)
        _LOGGER.warning("Stream Deck HID watcher looked stuck; restarted Elgato Stream Deck app")
        return True
    except Exception as exc:
        _LOGGER.warning("Stream Deck app restart failed: %s", exc)
        return False


def maybe_reset_streamdeck_usb(
    log_path: Path | None = None,
    *,
    min_offset: int | None = None,
    reset_fn: Callable[[], bool] | None = None,
    restart_app_fn: Callable[[], bool] | None = None,
) -> bool:
    """Reset the Stream Deck over USB only when the Elgato app lost the device."""
    global _last_reset_at, _stale_reset_attempts
    state, hid_stuck = _analyze_log(_read_log_tail(log_path, min_offset=min_offset))
    with _STATE_LOCK:
        if state not in ("purged", "failed") and not hid_stuck:
            _stale_reset_attempts = 0
            return False
        now = time.monotonic()
        if now - _last_reset_at < _RESET_COOLDOWN_SEC:
            return False
        # A USB reset may fix a firmware preheat failure, but when the Elgato HID
        # monitor itself died (e.g. wake error -102) resets are never noticed;
        # restart the app on the next attempt.
        if hid_stuck or _stale_reset_attempts >= 1:
            ok = (restart_app_fn or _restart_streamdeck_app)()
            if ok:
                _last_reset_at = now
                _stale_reset_attempts = 0
            return ok
        ok = (reset_fn or _usb_reset_streamdeck)()
        if ok:
            _last_reset_at = now
            _stale_reset_attempts = 1
        return ok
