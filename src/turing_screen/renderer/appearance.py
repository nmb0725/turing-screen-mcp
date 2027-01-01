"""Display appearance resolution. Only system mode needs an OS lookup."""

from dataclasses import fields, replace
from datetime import datetime
import subprocess
import sys
import time

from .config import DisplayConfig, ThemeConfig


def _mac_appearance() -> str | None:
    if sys.platform != "darwin":
        return None
    # Read preferences without System Events, accessibility or automation permissions.
    script = """ObjC.import('Foundation');
    const style = ObjC.unwrap($.NSUserDefaults.standardUserDefaults.stringForKey('AppleInterfaceStyle'));
    style === 'Dark' ? 'dark' : 'light'"""
    try:
        result = subprocess.run(
            ["/usr/bin/osascript", "-l", "JavaScript", "-e", script],
            capture_output=True, text=True, timeout=0.6, check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return result if result in ("light", "dark") else None


class Appearance:
    def __init__(self) -> None:
        self._next_check = 0.0
        self._system: str | None = None

    def resolve(self, display: DisplayConfig, now: datetime) -> str:
        if display.theme_mode in ("classic", "light", "dark"):
            return display.theme_mode
        if display.theme_mode == "system":
            tick = time.monotonic()
            if tick >= self._next_check:
                self._system = _mac_appearance()
                self._next_check = tick + 30
            if self._system:
                return self._system
        start, end = display.light_hour, display.dark_hour
        if start == end:
            start, end = 6, 19
        return "light" if (now.hour - start) % 24 < (end - start) % 24 else "dark"


def palette(base: ThemeConfig, mode: str) -> ThemeConfig:
    if mode == "classic":
        return base
    if mode == "light":
        result = replace(
            base, bg="#FFF7E8", top_bar_bg="#F7E6D0", card_bg="#FFFBF2", card_border="#DCC5AA",
            card_hi="#F6E3CD", text_primary="#402B29", text_secondary="#593F37", text_muted="#725244",
            accent="#BE4824", ok="#16674F", warn="#905005", danger="#B81E28", media="#A42B5C",
            track_bg="#EAD8C0", warn_bg="#FFE4AC", danger_bg="#FFDCD4",
            ok_bg="#D7F0DF", info_bg="#FBE4CD", ai_bg="#E4E3FF",
        )
    else:
        result = replace(
            base, bg="#081829", top_bar_bg="#102740", card_bg="#112A46",
            card_border="#295071", card_hi="#1F4262", track_bg="#284963",
            text_muted="#AAC5DD", text_secondary="#CADDF0", text_primary="#EDF5FF", accent="#65E6CB",
        )
    # Shipped YAML includes legacy defaults. Preserve deliberate overrides.
    defaults = ThemeConfig()
    for field in fields(base):
        value = getattr(base, field.name)
        if value != getattr(defaults, field.name):
            setattr(result, field.name, value)
    result.classic = False
    return result
