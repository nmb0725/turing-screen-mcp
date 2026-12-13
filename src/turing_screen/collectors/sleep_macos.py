"""macOS display & system sleep/wake watcher backed by Apple-signed /usr/bin/swift."""

from __future__ import annotations

import hashlib
from pathlib import Path
import subprocess
import threading
from typing import Callable

_SWIFT_SLEEP_SOURCE = r"""
import AppKit
import CoreGraphics
import Foundation

let args = CommandLine.arguments
let pollSec = args.count > 1 ? (Double(args[1]) ?? 2.0) : 2.0

let app = NSApplication.shared
app.setActivationPolicy(.prohibited)

var lastAsleep: Bool = (CGDisplayIsAsleep(CGMainDisplayID()) != 0)
let stateLock = NSLock()

func emit(_ asleep: Bool) {
    stateLock.lock()
    defer { stateLock.unlock() }
    if asleep == lastAsleep {
        return
    }
    lastAsleep = asleep
    print(asleep ? "sleep" : "wake")
    fflush(stdout)
}

let nc = NSWorkspace.shared.notificationCenter
_ = nc.addObserver(forName: NSWorkspace.screensDidSleepNotification, object: nil, queue: .main) { _ in
    emit(true)
}
_ = nc.addObserver(forName: NSWorkspace.willSleepNotification, object: nil, queue: .main) { _ in
    emit(true)
}
_ = nc.addObserver(forName: NSWorkspace.screensDidWakeNotification, object: nil, queue: .main) { _ in
    emit(false)
}
_ = nc.addObserver(forName: NSWorkspace.didWakeNotification, object: nil, queue: .main) { _ in
    emit(false)
}

Timer.scheduledTimer(withTimeInterval: max(0.5, pollSec), repeats: true) { _ in
    let asleepNow = (CGDisplayIsAsleep(CGMainDisplayID()) != 0)
    emit(asleepNow)
}

print("ready asleep=\(lastAsleep ? 1 : 0)")
fflush(stdout)
RunLoop.main.run()
"""


def parse_sleep_event(line: str) -> str | None:
    """Parse one stdout event line from the Swift sleep watcher into 'sleep', 'wake', or None."""
    token = str(line or "").strip().lower()
    if token in ("sleep", "screen_sleep", "system_sleep"):
        return "sleep"
    if token in ("wake", "screen_wake", "system_wake"):
        return "wake"
    return None


class MacOsSleepWatcher:
    """Watches macOS display/system sleep & wake notifications via Apple-signed /usr/bin/swift."""

    def __init__(
        self,
        on_sleep: Callable[[], None],
        on_wake: Callable[[], None],
        swift_bin: str = "/usr/bin/swift",
        poll_interval_sec: float = 2.0,
    ) -> None:
        self._on_sleep = on_sleep
        self._on_wake = on_wake
        self._swift_bin = swift_bin
        self._poll_interval_sec = max(0.5, float(poll_interval_sec))
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._proc: subprocess.Popen[str] | None = None
        self._thread: threading.Thread | None = None
        self._script_path: Path | None = None

    def _ensure_script(self) -> Path:
        if self._script_path is not None and self._script_path.exists():
            return self._script_path
        digest = hashlib.sha256(_SWIFT_SLEEP_SOURCE.encode("utf-8")).hexdigest()[:8]
        cache_dir = Path.home() / ".cache" / "turing-screen"
        cache_dir.mkdir(parents=True, exist_ok=True)
        path = cache_dir / f"sleep_watcher_{digest}.swift"
        if not path.exists():
            path.write_text(_SWIFT_SLEEP_SOURCE, encoding="utf-8")
        self._script_path = path
        return path

    def start(self) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return True
            if not Path(self._swift_bin).exists():
                return False
            script_path = self._ensure_script()
            self._stop_event.clear()
            self._proc = subprocess.Popen(
                [self._swift_bin, str(script_path), f"{self._poll_interval_sec:.1f}"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
            self._thread = threading.Thread(
                target=self._read_loop,
                name="turing-sleep-watcher",
                daemon=True,
            )
            self._thread.start()
            return True

    def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            for raw_line in proc.stdout:
                if self._stop_event.is_set():
                    break
                ev = parse_sleep_event(raw_line)
                if ev == "sleep":
                    try:
                        self._on_sleep()
                    except Exception:
                        pass
                elif ev == "wake":
                    try:
                        self._on_wake()
                    except Exception:
                        pass
        except Exception:
            pass

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            proc = self._proc
            thread = self._thread
            self._proc = None
            self._thread = None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.5)

    def close(self) -> None:
        self.stop()
