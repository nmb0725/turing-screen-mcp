"""Read-only macOS signals for the pixel cat. No audio streams or event taps."""

from __future__ import annotations

import ctypes as c
import sys
from dataclasses import dataclass
from functools import lru_cache

import psutil


@dataclass(frozen=True)
class Desktop:
    locked: bool | None = None
    idle: float | None = None
    conference: bool | None = None


def _api(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.restype, fn.argtypes = result, args
    return fn


def _tag(value: str) -> int:
    return int.from_bytes(value.encode("ascii"), "big")


class MacSignals:
    def __init__(self):
        def framework(name):
            return c.CDLL(f"/System/Library/Frameworks/{name}.framework/{name}")

        cg, cf = framework("CoreGraphics"), framework("CoreFoundation")
        ptr, u = c.c_void_p, c.c_uint32
        self.session = _api(cg, "CGSessionCopyCurrentDictionary", ptr)
        self.inactive = _api(cg, "CGEventSourceSecondsSinceLastEventType", c.c_double, u, u)
        self.string = _api(cf, "CFStringCreateWithCString", ptr, ptr, c.c_char_p, u)
        self.lookup = _api(cf, "CFDictionaryGetValue", ptr, ptr, ptr)
        self.truth = _api(cf, "CFBooleanGetValue", c.c_bool, ptr)
        self.release = _api(cf, "CFRelease", None, ptr)
        audio = framework("CoreAudio")
        self.size = _api(audio, "AudioObjectGetPropertyDataSize", c.c_int32, u, ptr, u, ptr, ptr)
        self.read = _api(audio, "AudioObjectGetPropertyData", c.c_int32, u, ptr, u, ptr, ptr, ptr)

    def locked(self):
        session = self.session()
        if not session:
            return None
        key = self.string(None, b"CGSSessionScreenIsLocked", 0x08000100)
        try:
            value = self.lookup(session, key)
            return bool(value and self.truth(value))
        finally:
            self.release(key)
            self.release(session)

    def _values(self, obj, selector):
        address = (c.c_uint32 * 3)(_tag(selector), _tag("glob"), 0)
        size = c.c_uint32()
        if self.size(obj, address, 0, None, c.byref(size)) or size.value % 4:
            return None
        data = (c.c_uint32 * (size.value // 4))()
        if self.read(obj, address, 0, None, c.byref(size), data):
            return None
        return data[: size.value // 4]

    def meeting(self):
        # Only inspect clients currently consuming audio input, never microphone data.
        clients = self._values(1, "prs#")
        if clients is None:
            return None
        for client in clients:
            if self._values(client, "piri") != [1]:
                continue
            pid = self._values(client, "ppid")
            if not pid:
                continue
            try:
                name = psutil.Process(pid[0]).name().casefold()
            except psutil.Error:
                continue
            if name.startswith(
                (
                    "zoom.us",
                    "caphost",
                    "tencentmeeting",
                    "wemeet",
                    "microsoft teams",
                    "msteams",
                    "feishu",
                    "lark",
                    "飞书",
                )
            ):
                return True
        return False

    def sample(self, audio: bool):
        idle = self.inactive(1, 0xFFFFFFFF)
        return Desktop(self.locked(), idle if 0 <= idle < 1e9 else None, self.meeting() if audio else None)


@lru_cache(maxsize=1)
def _signals() -> MacSignals:
    return MacSignals()


def sample_mac(audio: bool) -> Desktop:
    if sys.platform != "darwin":
        return Desktop()
    try:
        return _signals().sample(audio)
    except (AttributeError, OSError):
        return Desktop()


class Workday:
    """Use monotonic time for intervals, local civil time only for day boundaries."""

    def __init__(self):
        self.locked = None
        self.away = False
        self.started = None
        self.day = None
        self.finished = None
        self.conference = False
        self.last_audio = None

    def update(self, sample, options, now, local):
        event = None
        if sample.conference:
            self.last_audio = now
        self.conference = (
            options["meeting_enabled"] and self.last_audio is not None and now - self.last_audio < 15
        )
        if sample.locked is not None:
            if options["lock_enabled"] and self.locked and not sample.locked:
                event = "unlock"
            self.locked = sample.locked
        if not options["work_enabled"] or sample.idle is None:
            self.started = None
            self.away = False
            return event
        today = local.date()
        away = sample.idle >= options["away_min"] * 60
        if self.day == today and self.finished != today and local.hour >= options["end_hour"]:
            self.finished = today
            self.started = None
            return "off_work"
        if away or self.locked:
            self.started = None
            self.away = away
            return event
        self.away = False
        if (
            self.finished == today
            or local.hour >= options["end_hour"]
            or self.conference
            or options["manual_meeting"]
        ):
            self.started = None
            return event
        if self.started is None or self.day != today:
            self.started = now
            self.day = today
            return event or "online"
        if now - self.started >= options["work_min"] * 60:
            self.started = now
            return "tea"
        return event
