"""Tests for macOS MediaRemote JSON parsing and NetEase local SQLite cover lookup."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from turing_screen.collectors.media_macos import lookup_netease_cover_url, parse_mediaremote_json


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
