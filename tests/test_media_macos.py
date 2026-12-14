"""Tests for macOS MediaRemote JSON parsing and NetEase local SQLite cover lookup."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from turing_screen.collectors import media_macos
from turing_screen.collectors.media_macos import (
    MacOsMediaCollector,
    lookup_netease_cover_url,
    parse_mediaremote_json,
)


def test_parse_mediaremote_json_and_elapsed():
    raw = json.dumps(
        {
            "is_playing": True,
            "title": "Mana, the Girl from Kanagawa",
            "artist": "Funky DL",
            "album": "Le Emporium de Jazz",
            "duration": 257.16,
            "elapsed": 40.0,
        }
    )
    st = parse_mediaremote_json(raw, source_label="网易云音乐", now_ts=1000.0)
    assert st.is_playing is True
    assert st.title == "Mana, the Girl from Kanagawa"
    assert st.artist == "Funky DL"
    assert st.current_elapsed_sec(now_ts=1025.5) == 65.5
    assert st.current_elapsed_sec(now_ts=1500.0) == 257.16

    paused = parse_mediaremote_json('{"is_playing": false, "title": "Song", "elapsed": 12.0, "duration": 100.0}', now_ts=100.0)
    assert paused.is_playing is False
    assert paused.current_elapsed_sec(now_ts=150.0) == 12.0

    empty = parse_mediaremote_json("{}")
    assert empty.is_playing is False
    assert empty.title == ""


def test_lookup_netease_cover_url_read_only(tmp_path: Path):
    db_file = tmp_path / "sqlite_storage.sqlite3"
    conn = sqlite3.connect(db_file)
    conn.execute("CREATE TABLE historyTracks (playtime INTEGER, id TEXT, jsonStr TEXT)")
    conn.execute("CREATE TABLE dbTrack (id TEXT, jsonStr TEXT)")
    track_json = json.dumps(
        {
            "id": "123",
            "name": "Mana, the Girl from Kanagawa",
            "artists": [{"name": "Funky DL"}],
            "album": {"name": "Le Emporium", "picUrl": "https://p4.music.126.net/abc/cover.jpg"},
        }
    )
    conn.execute("INSERT INTO historyTracks VALUES (?, ?, ?)", (1797152254620, "123", track_json))
    conn.commit()
    conn.close()

    url = lookup_netease_cover_url(db_file, "Mana, the Girl from Kanagawa", "Funky DL")
    assert url == "https://p4.music.126.net/abc/cover.jpg?param=180y180"
    assert lookup_netease_cover_url(db_file, "Nonexistent Track") == ""
    assert lookup_netease_cover_url(tmp_path / "missing.sqlite3", "Any") == ""


def test_media_collector_caches_cover_url_and_skips_redundant_sqlite_lookups(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "sqlite_storage.sqlite3"
    conn = sqlite3.connect(db_file)
    conn.execute("CREATE TABLE historyTracks (playtime INTEGER, id TEXT, jsonStr TEXT)")
    conn.execute("CREATE TABLE dbTrack (id TEXT, jsonStr TEXT)")
    conn.execute(
        "INSERT INTO historyTracks VALUES (?, ?, ?)",
        (
            1797152254620,
            "1",
            json.dumps(
                {
                    "name": "Track A",
                    "artists": [{"name": "Artist A"}],
                    "album": {"picUrl": "https://p4.music.126.net/track_a/cover.jpg"},
                }
            ),
        ),
    )
    conn.commit()
    conn.close()

    collector = MacOsMediaCollector(db_path=db_file, cache_dir=tmp_path / "cache")
    fake_stdout = SimpleNamespace(readline=lambda: "")
    fake_stdin = SimpleNamespace(write=lambda _: None, flush=lambda: None)
    fake_proc = SimpleNamespace(stdin=fake_stdin, stdout=fake_stdout, poll=lambda: None)
    monkeypatch.setattr(collector, "_ensure_process_locked", lambda: fake_proc)
    monkeypatch.setattr(media_macos.select, "select", lambda r, w, x, t: (r, [], []))
    monkeypatch.setattr(collector, "_get_cached_artwork", lambda url: Image.new("RGB", (4, 4), (1, 2, 3)))

    sqlite_calls = 0
    orig_lookup = lookup_netease_cover_url

    def _counting_lookup(path, title, artist=""):
        nonlocal sqlite_calls
        sqlite_calls += 1
        return orig_lookup(path, title, artist)

    monkeypatch.setattr(media_macos, "lookup_netease_cover_url", _counting_lookup)

    # 1. Track A first poll hits SQLite once and caches cover_url
    fake_stdout.readline = lambda: json.dumps({"is_playing": True, "title": "Track A", "artist": "Artist A"})
    s1 = collector.poll()
    assert s1.artwork_url == "https://p4.music.126.net/track_a/cover.jpg?param=180y180"
    assert sqlite_calls == 1

    # 2. Repeated polls (playing or paused) for Track A skip SQLite completely
    collector.poll()
    fake_stdout.readline = lambda: json.dumps({"is_playing": False, "title": "Track A", "artist": "Artist A"})
    s2 = collector.poll()
    assert s2.artwork_url == "https://p4.music.126.net/track_a/cover.jpg?param=180y180"
    assert sqlite_calls == 1

    # 3. Missing Track B queries SQLite once, skips repeats while DB unchanged
    fake_stdout.readline = lambda: json.dumps({"is_playing": True, "title": "Track B", "artist": "Artist B"})
    assert collector.poll().artwork_url == ""
    assert sqlite_calls == 2
    assert collector.poll().artwork_url == ""
    assert sqlite_calls == 2

    # 4. Updating DB triggers 1 fresh lookup for Track B and caches the newly written cover
    conn = sqlite3.connect(db_file)
    conn.execute(
        "INSERT INTO historyTracks VALUES (?, ?, ?)",
        (
            1797152254999,
            "2",
            json.dumps(
                {
                    "name": "Track B",
                    "artists": [{"name": "Artist B"}],
                    "album": {"picUrl": "https://p4.music.126.net/track_b/cover.jpg"},
                }
            ),
        ),
    )
    conn.commit()
    conn.close()
    os.utime(db_file, ns=(db_file.stat().st_mtime_ns + 1_000_000, db_file.stat().st_mtime_ns + 1_000_000))

    s4 = collector.poll()
    assert s4.artwork_url == "https://p4.music.126.net/track_b/cover.jpg?param=180y180"
    assert sqlite_calls == 3
    assert collector.poll().artwork_url == "https://p4.music.126.net/track_b/cover.jpg?param=180y180"
    assert sqlite_calls == 3


def test_media_collector_prefers_apple_python3_helper(tmp_path: Path, monkeypatch):
    import sys

    monkeypatch.setattr(sys, "platform", "darwin")
    collector = MacOsMediaCollector(db_path=tmp_path / "missing.sqlite3", cache_dir=tmp_path / "cache")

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
