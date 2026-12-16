"""Tests for macOS MediaRemote JSON parsing, dynamic source, and system artwork caching."""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from turing_screen.collectors import media_macos
from turing_screen.collectors.media_macos import (
    MacOsMediaCollector,
    parse_mediaremote_json,
)
from turing_screen.renderer.engine import PageRenderer


def _encode_png_b64(color: tuple[int, int, int], size: tuple[int, int] = (24, 16)) -> str:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def test_parse_mediaremote_json_and_elapsed():
    raw = json.dumps(
        {
            "is_playing": True,
            "source": "Music",
            "title": "Mana, the Girl from Kanagawa",
            "artist": "Funky DL",
            "album": "Le Emporium de Jazz",
            "duration": 257.16,
            "elapsed": 40.0,
            "artwork_hash": "abc12345",
        }
    )
    st = parse_mediaremote_json(raw, source_label="系统媒体", now_ts=1000.0)
    assert st.is_playing is True
    assert st.source == "Music"
    assert st.title == "Mana, the Girl from Kanagawa"
    assert st.artist == "Funky DL"
    assert st.artwork_id == "abc12345"
    assert st.current_elapsed_sec(now_ts=1025.5) == 65.5
    assert st.current_elapsed_sec(now_ts=1500.0) == 257.16

    # Missing or blank source falls back to source_label
    paused = parse_mediaremote_json(
        '{"is_playing": false, "source": "", "title": "Song", "elapsed": 12.0, "duration": 100.0}',
        source_label="系统媒体",
        now_ts=100.0,
    )
    assert paused.is_playing is False
    assert paused.source == "系统媒体"
    assert paused.artwork_id == ""
    assert paused.current_elapsed_sec(now_ts=150.0) == 12.0

    # artwork_hash is cleared when title is empty
    no_title = parse_mediaremote_json(
        '{"is_playing": true, "title": "", "artwork_hash": "orphan"}',
        source_label="系统媒体",
    )
    assert no_title.is_playing is False
    assert no_title.artwork_id == ""

    empty = parse_mediaremote_json("{}")
    assert empty.is_playing is False
    assert empty.title == ""
    assert empty.source == "系统媒体"

    # Non-finite duration/elapsed (e.g. livestreams emitting inf/NaN) are sanitized safely
    non_finite = parse_mediaremote_json(
        '{"is_playing": true, "title": "Live Stream", "duration": Infinity, "elapsed": NaN}',
        source_label="系统媒体",
        now_ts=100.0,
    )
    assert non_finite.duration_sec == 0.0
    assert non_finite.elapsed_sec == 0.0
    assert non_finite.current_elapsed_sec(now_ts=105.0) == 5.0
    assert PageRenderer._format_mmss(float("inf")) == "--:--"
    assert PageRenderer._format_mmss(float("nan")) == "--:--"


def test_media_collector_decodes_and_caches_system_artwork(tmp_path: Path, monkeypatch):
    collector = MacOsMediaCollector(cache_dir=tmp_path / "cache")
    fake_stdout = SimpleNamespace(readline=lambda: "")
    fake_stdin = SimpleNamespace(write=lambda _: None, flush=lambda: None)
    fake_proc = SimpleNamespace(stdin=fake_stdin, stdout=fake_stdout, poll=lambda: None)
    monkeypatch.setattr(collector, "_ensure_process_locked", lambda: fake_proc)
    monkeypatch.setattr(media_macos.select, "select", lambda r, w, x, t: (r, [], []))

    b64_red = _encode_png_b64((220, 40, 40))
    b64_blue = _encode_png_b64((30, 90, 230))

    # 1. First poll with artwork_hash + artwork_b64 decodes & resizes to (164, 164) RGB
    fake_stdout.readline = lambda: json.dumps(
        {
            "is_playing": True,
            "source": "Spotify",
            "title": "Track A",
            "artist": "Artist A",
            "artwork_hash": "h1",
            "artwork_b64": b64_red,
        }
    )
    s1 = collector.poll()
    assert s1.source == "Spotify"
    assert s1.artwork_id == "h1"
    assert s1.artwork is not None
    assert s1.artwork.size == (164, 164)
    assert s1.artwork.mode == "RGB"
    assert s1.artwork.getpixel((82, 82)) == (220, 40, 40)

    # 2. Second poll with same artwork_hash and NO artwork_b64 reuses cached Image instance
    fake_stdout.readline = lambda: json.dumps(
        {
            "is_playing": True,
            "source": "Spotify",
            "title": "Track A",
            "artist": "Artist A",
            "artwork_hash": "h1",
        }
    )
    s2 = collector.poll()
    assert s2.artwork_id == "h1"
    assert s2.artwork is s1.artwork

    # 3. Third poll with changed artwork_hash + new artwork_b64 updates artwork
    fake_stdout.readline = lambda: json.dumps(
        {
            "is_playing": True,
            "source": "Apple Music",
            "title": "Track B",
            "artist": "Artist B",
            "artwork_hash": "h2",
            "artwork_b64": b64_blue,
        }
    )
    s3 = collector.poll()
    assert s3.source == "Apple Music"
    assert s3.artwork_id == "h2"
    assert s3.artwork is not None
    assert s3.artwork.getpixel((82, 82)) == (30, 90, 230)

    # 4. Empty artwork_hash clears artwork
    fake_stdout.readline = lambda: json.dumps(
        {
            "is_playing": False,
            "title": "Track B",
            "artist": "Artist B",
            "artwork_hash": "",
        }
    )
    s4 = collector.poll()
    assert s4.artwork_id == ""
    assert s4.artwork is None

    # 5. Corrupt base64 does not raise and yields None artwork
    fake_stdout.readline = lambda: json.dumps(
        {
            "is_playing": True,
            "title": "Track C",
            "artwork_hash": "bad_hash",
            "artwork_b64": "not-valid-b64!!!",
        }
    )
    s5 = collector.poll()
    assert s5.artwork_id == "bad_hash"
    assert s5.artwork is None


def test_media_collector_prefers_apple_python3_helper(tmp_path: Path, monkeypatch):
    import sys

    monkeypatch.setattr(sys, "platform", "darwin")
    collector = MacOsMediaCollector(cache_dir=tmp_path / "cache")

    captured: dict[str, object] = {}

    class _FakeProc:
        stdin = SimpleNamespace(write=lambda _: None, flush=lambda: None, close=lambda: None)
        stdout = SimpleNamespace(readline=lambda: "")

        def poll(self):
            return None

        def terminate(self):
            pass

        def wait(self, timeout=None):
            pass

    def _fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        return _FakeProc()

    real_exists = Path.exists

    def _fake_exists(self: Path) -> bool:
        if str(self) == "/usr/bin/python3":
            return True
        return real_exists(self)

    monkeypatch.setattr(Path, "exists", _fake_exists)
    monkeypatch.setattr(media_macos.subprocess, "Popen", _fake_popen)

    proc = collector._ensure_process_locked()
    assert proc is not None
    cmd = captured["cmd"]
    assert isinstance(cmd, list)
    assert cmd[0] == "/usr/bin/python3"
    assert cmd[1] == "-u"
    assert str(cmd[2]).endswith(".py")
    assert Path(str(cmd[2])).exists()
    collector.close()
