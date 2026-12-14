"""macOS MediaRemote + read-only NetEase Cloud Music playback & artwork collector."""

from __future__ import annotations

from collections import OrderedDict
import hashlib
import io
import json
from pathlib import Path
import select
import sqlite3
import subprocess
import sys
import threading
import time

import httpx
from PIL import Image, ImageOps

from ..state import MediaPlaybackState

DEFAULT_NETEASE_DB_PATH = (
    Path.home()
    / "Library/Application Support/com.netease.163music/Documents/storage/sqlite_storage.sqlite3"
)

_SWIFT_HELPER_SOURCE = r"""
import Foundation

guard let bundle = CFBundleCreate(
    kCFAllocatorDefault,
    NSURL(fileURLWithPath: "/System/Library/PrivateFrameworks/MediaRemote.framework")
) else {
    while let _ = readLine() {
        print("{}")
        fflush(stdout)
    }
    exit(0)
}

typealias MRGetInfoFn = @convention(c) (DispatchQueue, @escaping ([String: Any]) -> Void) -> Void
typealias MRGetIsPlayingFn = @convention(c) (DispatchQueue, @escaping (Bool) -> Void) -> Void

guard let infoPtr = CFBundleGetFunctionPointerForName(bundle, "MRMediaRemoteGetNowPlayingInfo" as CFString),
      let playPtr = CFBundleGetFunctionPointerForName(bundle, "MRMediaRemoteGetNowPlayingApplicationIsPlaying" as CFString) else {
    while let _ = readLine() {
        print("{}")
        fflush(stdout)
    }
    exit(0)
}

let getInfo = unsafeBitCast(infoPtr, to: MRGetInfoFn.self)
let getIsPlaying = unsafeBitCast(playPtr, to: MRGetIsPlayingFn.self)

while let _ = readLine() {
    var playing = false
    var out: [String: Any] = [:]

    let sem1 = DispatchSemaphore(value: 0)
    getIsPlaying(DispatchQueue.global()) { val in
        playing = val
        sem1.signal()
    }
    _ = sem1.wait(timeout: .now() + 1.5)

    let sem2 = DispatchSemaphore(value: 0)
    getInfo(DispatchQueue.global()) { info in
        out["is_playing"] = playing
        out["title"] = (info["kMRMediaRemoteNowPlayingInfoTitle"] as? String) ?? ""
        out["artist"] = (info["kMRMediaRemoteNowPlayingInfoArtist"] as? String) ?? ""
        out["album"] = (info["kMRMediaRemoteNowPlayingInfoAlbum"] as? String) ?? ""
        let duration = (info["kMRMediaRemoteNowPlayingInfoDuration"] as? NSNumber)?.doubleValue ?? 0.0
        var elapsed = (info["kMRMediaRemoteNowPlayingInfoElapsedTime"] as? NSNumber)?.doubleValue ?? 0.0
        let rate = (info["kMRMediaRemoteNowPlayingInfoPlaybackRate"] as? NSNumber)?.doubleValue ?? (playing ? 1.0 : 0.0)
        if playing, rate > 0, let ts = info["kMRMediaRemoteNowPlayingInfoTimestamp"] as? Date {
            let delta = Date().timeIntervalSince(ts)
            if delta > 0 {
                elapsed += delta * rate
            }
        }
        if duration > 0 {
            elapsed = min(duration, max(0.0, elapsed))
        } else {
            elapsed = max(0.0, elapsed)
        }
        out["duration"] = duration
        out["elapsed"] = elapsed
        sem2.signal()
    }
    _ = sem2.wait(timeout: .now() + 1.5)

    if let data = try? JSONSerialization.data(withJSONObject: out, options: []),
       let text = String(data: data, encoding: .utf8) {
        print(text)
    } else {
        print("{}")
    }
    fflush(stdout)
}
"""


def parse_mediaremote_json(
    raw: str,
    source_label: str = "网易云音乐",
    now_ts: float | None = None,
) -> MediaPlaybackState:
    """Parse JSON line emitted by the MediaRemote Swift helper into MediaPlaybackState."""
    text = (raw or "").strip()
    if not text:
        return MediaPlaybackState(source=source_label)
    try:
        data = json.loads(text)
    except ValueError:
        return MediaPlaybackState(source=source_label)
    if not isinstance(data, dict) or not data:
        return MediaPlaybackState(source=source_label)

    title = str(data.get("title") or "").strip()
    artist = str(data.get("artist") or "").strip()
    album = str(data.get("album") or "").strip()
    is_playing = bool(data.get("is_playing", False)) and bool(title)
    try:
        duration = max(0.0, float(data.get("duration") or 0.0))
    except (TypeError, ValueError):
        duration = 0.0
    try:
        elapsed = max(0.0, float(data.get("elapsed") or 0.0))
    except (TypeError, ValueError):
        elapsed = 0.0
    if duration > 0:
        elapsed = min(duration, elapsed)

    ts = time.time() if now_ts is None else float(now_ts)
    return MediaPlaybackState(
        is_playing=is_playing,
        title=title,
        artist=artist,
        album=album,
        source=source_label,
        duration_sec=duration,
        elapsed_sec=elapsed,
        sampled_at=ts,
    )


def _normalize_cover_url(url: str) -> str:
    clean = str(url or "").strip()
    if not clean:
        return ""
    if "music.126.net" in clean and "?" not in clean:
        return f"{clean}?param=180y180"
    return clean


def _extract_cover_from_track_json(raw_json: str, title_low: str, artist_low: str) -> tuple[int, str]:
    try:
        obj = json.loads(raw_json)
    except ValueError:
        return (0, "")
    if not isinstance(obj, dict):
        return (0, "")
    name = str(obj.get("name") or "").strip()
    if not name:
        return (0, "")
    name_low = name.lower()
    if name_low == title_low:
        score = 3
    elif title_low in name_low or name_low in title_low:
        score = 1
    else:
        return (0, "")

    artists_raw = obj.get("artists") or obj.get("ar") or []
    artist_names = " ".join(
        str(a.get("name", "")).strip().lower() for a in artists_raw if isinstance(a, dict)
    )
    if artist_low and artist_names and (artist_low in artist_names or any(part in artist_names for part in artist_low.split(",") if part.strip())):
        score += 2

    album = obj.get("album") or obj.get("al") or {}
    if not isinstance(album, dict):
        return (0, "")
    url = _normalize_cover_url(album.get("picUrl") or album.get("blurPicUrl") or "")
    if not url:
        return (0, "")
    return (score, url)


def lookup_netease_cover_url(
    db_path: Path | None,
    title: str,
    artist: str = "",
) -> str:
    """Look up the album cover URL from NetEase Cloud Music's local SQLite cache read-only."""
    title_clean = (title or "").strip()
    if not title_clean or db_path is None or not db_path.exists():
        return ""

    title_low = title_clean.lower()
    artist_low = (artist or "").strip().lower()
    best_score = 0
    best_url = ""

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        cur = conn.cursor()
        queries = (
            "SELECT jsonStr FROM historyTracks ORDER BY playtime DESC LIMIT 40",
            "SELECT jsonStr FROM dbTrack ORDER BY rowid DESC LIMIT 120",
        )
        for sql in queries:
            try:
                rows = cur.execute(sql).fetchall()
            except sqlite3.Error:
                continue
            for row in rows:
                if not row or not row[0]:
                    continue
                score, url = _extract_cover_from_track_json(str(row[0]), title_low, artist_low)
                if score > best_score:
                    best_score = score
                    best_url = url
                    if best_score >= 5:
                        return best_url
        return best_url
    except Exception:
        return ""
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


class MacOsMediaCollector:
    """Polls macOS MediaRemote Now Playing metadata and caches NetEase album covers."""

    def __init__(
        self,
        source_label: str = "网易云音乐",
        db_path: Path | None = None,
        cache_dir: Path | None = None,
        cover_size: tuple[int, int] = (112, 112),
    ) -> None:
        self.source_label = source_label
        self.db_path = db_path if db_path is not None else DEFAULT_NETEASE_DB_PATH
        self.cache_dir = cache_dir if cache_dir is not None else (Path.home() / ".cache" / "turing-screen")
        self.cover_size = cover_size
        self._proc_lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._cover_cache: OrderedDict[str, Image.Image] = OrderedDict()
        self._cover_url_cache: OrderedDict[tuple[str, str], str] = OrderedDict()
        self._miss_db_stamp: OrderedDict[tuple[str, str], tuple[tuple[int, int], ...]] = OrderedDict()

    def _reset_process_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=1.5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _ensure_process_locked(self) -> subprocess.Popen[str] | None:
        if sys.platform != "darwin":
            return None
        swift_bin = Path("/usr/bin/swift")
        if not swift_bin.exists():
            return None
        if self._proc is not None and self._proc.poll() is None:
            return self._proc

        self._reset_process_locked()
        digest = hashlib.sha256(_SWIFT_HELPER_SOURCE.encode("utf-8")).hexdigest()[:8]
        src_path = self.cache_dir / f"nowplaying_daemon_{digest}.swift"
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            if not src_path.exists():
                src_path.write_text(_SWIFT_HELPER_SOURCE, encoding="utf-8")
            self._proc = subprocess.Popen(
                [str(swift_bin), str(src_path)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
            return self._proc
        except Exception:
            self._proc = None
            return None

    def close(self) -> None:
        """Stop the persistent Apple-signed /usr/bin/swift MediaRemote worker."""
        with self._proc_lock:
            self._reset_process_locked()

    def _get_cached_artwork(self, url: str) -> Image.Image | None:
        if not url:
            return None
        cached = self._cover_cache.get(url)
        if cached is not None:
            self._cover_cache.move_to_end(url)
            return cached
        try:
            resp = httpx.get(url, timeout=4.0)
            resp.raise_for_status()
            img = Image.open(io.BytesIO(resp.content)).convert("RGB")
            fitted = ImageOps.fit(img, self.cover_size, method=Image.Resampling.LANCZOS)
            self._cover_cache[url] = fitted
            while len(self._cover_cache) > 20:
                self._cover_cache.popitem(last=False)
            return fitted
        except Exception:
            return None

    def _db_stamp(self) -> tuple[tuple[int, int], ...]:
        if self.db_path is None:
            return ()
        parts: list[tuple[int, int]] = []
        for path in (self.db_path, Path(f"{self.db_path}-wal")):
            try:
                st = path.stat()
                parts.append((st.st_mtime_ns, st.st_size))
            except OSError:
                parts.append((0, 0))
        return tuple(parts)

    def _resolve_cover_url(self, title: str, artist: str, *, is_playing: bool) -> str:
        track_key = (title, artist)
        cached_url = self._cover_url_cache.get(track_key)
        if cached_url is not None:
            self._cover_url_cache.move_to_end(track_key)
            return cached_url

        cur_stamp = self._db_stamp()
        miss_stamp = self._miss_db_stamp.get(track_key)
        if miss_stamp is not None and (not is_playing or miss_stamp == cur_stamp):
            return ""

        url = lookup_netease_cover_url(self.db_path, title, artist)
        if url:
            self._cover_url_cache[track_key] = url
            while len(self._cover_url_cache) > 64:
                self._cover_url_cache.popitem(last=False)
            self._miss_db_stamp.pop(track_key, None)
            return url

        self._miss_db_stamp[track_key] = cur_stamp
        while len(self._miss_db_stamp) > 32:
            self._miss_db_stamp.popitem(last=False)
        return ""

    def poll(self) -> MediaPlaybackState:
        """Query macOS MediaRemote once via persistent /usr/bin/swift worker and attach artwork."""
        line = ""
        with self._proc_lock:
            proc = self._ensure_process_locked()
            if proc is None or proc.stdin is None or proc.stdout is None:
                return MediaPlaybackState(source=self.source_label)
            try:
                proc.stdin.write("\n")
                proc.stdin.flush()
                ready, _, _ = select.select([proc.stdout], [], [], 4.0)
                if not ready:
                    self._reset_process_locked()
                    return MediaPlaybackState(source=self.source_label)
                line = proc.stdout.readline()
                if not line:
                    self._reset_process_locked()
                    return MediaPlaybackState(source=self.source_label)
            except Exception:
                self._reset_process_locked()
                return MediaPlaybackState(source=self.source_label)

        state = parse_mediaremote_json(line, source_label=self.source_label)
        if state.title:
            cover_url = self._resolve_cover_url(state.title, state.artist, is_playing=state.is_playing)
            if cover_url:
                state.artwork_url = cover_url
                state.artwork = self._get_cached_artwork(cover_url)
        return state
