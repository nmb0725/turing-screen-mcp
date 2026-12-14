"""macOS display sleep/wake watcher backed by CoreGraphics ctypes polling (no Swift compiler)."""

from __future__ import annotations

import ctypes
import sys
import threading
from typing import Callable

_CG_LIB: ctypes.CDLL | None = None
_CG_LOAD_ATTEMPTED = False


def is_macos_display_asleep() -> bool | None:
    """Return True if main macOS display is asleep, False if awake, or None if unavailable."""
    global _CG_LIB, _CG_LOAD_ATTEMPTED
    if sys.platform != "darwin":
        return None
    if not _CG_LOAD_ATTEMPTED:
        _CG_LOAD_ATTEMPTED = True
        try:
            cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
            cg.CGMainDisplayID.restype = ctypes.c_uint32
            cg.CGDisplayIsAsleep.argtypes = [ctypes.c_uint32]
            cg.CGDisplayIsAsleep.restype = ctypes.c_uint32
            _CG_LIB = cg
        except Exception:
            _CG_LIB = None
    if _CG_LIB is None:
        return None
    try:
        did = _CG_LIB.CGMainDisplayID()
        return bool(_CG_LIB.CGDisplayIsAsleep(did))
    except Exception:
        return None


def parse_sleep_event(line: str) -> str | None:
    """Parse one stdout event line into 'sleep', 'wake', or None."""
    token = str(line or "").strip().lower()
    if token in ("sleep", "screen_sleep", "system_sleep"):
        return "sleep"
    if token in ("wake", "screen_wake", "system_wake"):
        return "wake"
    return None


class MacOsSleepWatcher:
    """Watches macOS display sleep & wake via lightweight CoreGraphics polling."""

    def __init__(
        self,
        on_sleep: Callable[[], None],
        on_wake: Callable[[], None],
        swift_bin: str = "/usr/bin/swift",  # kept for backwards compatibility, unused
        poll_interval_sec: float = 2.0,
        is_asleep_fn: Callable[[], bool | None] | None = None,
    ) -> None:
        del swift_bin
        self._on_sleep = on_sleep
        self._on_wake = on_wake
        self._poll_interval_sec = max(0.5, float(poll_interval_sec))
        self._is_asleep_fn = is_asleep_fn if is_asleep_fn is not None else is_macos_display_asleep
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_asleep: bool | None = None

    def start(self) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return True
            initial = self._is_asleep_fn()
            if initial is None:
                return False
            self._last_asleep = bool(initial)
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._poll_loop,
                name="turing-sleep-watcher",
                daemon=True,
            )
            self._thread.start()
            return True

    def _poll_loop(self) -> None:
        while not self._stop_event.wait(self._poll_interval_sec):
            try:
                cur = self._is_asleep_fn()
            except Exception:
                continue
            if cur is None:
                continue
            asleep = bool(cur)
            if asleep == self._last_asleep:
                continue
            self._last_asleep = asleep
            try:
                if asleep:
                    self._on_sleep()
                else:
                    self._on_wake()
            except Exception:
                pass

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            thread = self._thread
            self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    def close(self) -> None:
        self.stop()
