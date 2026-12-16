"""macOS MediaRemote system playback & artwork collector."""

from __future__ import annotations

import base64
from collections import OrderedDict
import hashlib
import io
import json
import math
from pathlib import Path
import select
import subprocess
import sys
import threading
import time

from PIL import Image, ImageOps

from ..state import MediaPlaybackState

_PYTHON_MEDIA_HELPER_SOURCE = r"""
import base64
import ctypes
import hashlib
import json
import math
import sys
import threading
import time

try:
    _libSystem = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    _cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    _mr = ctypes.CDLL("/System/Library/PrivateFrameworks/MediaRemote.framework/MediaRemote")
    _READY = True
except Exception:
    _READY = False

if not _READY:
    for _ in sys.stdin:
        sys.stdout.write("{}\n")
        sys.stdout.flush()
    sys.exit(0)

_kCFStringEncodingUTF8 = 0x08000100
_kCFNumberDoubleType = 13
_kCFAbsoluteTimeIntervalSince1970 = 978307200.0
_MAX_ARTWORK_BYTES = 10 * 1024 * 1024

_cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
_cf.CFStringCreateWithCString.restype = ctypes.c_void_p
_cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
_cf.CFStringGetCString.restype = ctypes.c_bool
_cf.CFStringGetLength.argtypes = [ctypes.c_void_p]
_cf.CFStringGetLength.restype = ctypes.c_long
_cf.CFStringGetMaximumSizeForEncoding.argtypes = [ctypes.c_long, ctypes.c_uint32]
_cf.CFStringGetMaximumSizeForEncoding.restype = ctypes.c_long
_cf.CFDictionaryGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
_cf.CFDictionaryGetValue.restype = ctypes.c_void_p
_cf.CFGetTypeID.argtypes = [ctypes.c_void_p]
_cf.CFGetTypeID.restype = ctypes.c_ulong
_cf.CFStringGetTypeID.restype = ctypes.c_ulong
_cf.CFNumberGetTypeID.restype = ctypes.c_ulong
_cf.CFDateGetTypeID.restype = ctypes.c_ulong
_cf.CFDataGetTypeID.restype = ctypes.c_ulong
_cf.CFNumberGetValue.argtypes = [ctypes.c_void_p, ctypes.c_long, ctypes.c_void_p]
_cf.CFNumberGetValue.restype = ctypes.c_bool
_cf.CFDateGetAbsoluteTime.argtypes = [ctypes.c_void_p]
_cf.CFDateGetAbsoluteTime.restype = ctypes.c_double
_cf.CFDataGetLength.argtypes = [ctypes.c_void_p]
_cf.CFDataGetLength.restype = ctypes.c_long
_cf.CFDataGetBytePtr.argtypes = [ctypes.c_void_p]
_cf.CFDataGetBytePtr.restype = ctypes.c_void_p

_TYPE_STR = _cf.CFStringGetTypeID()
_TYPE_NUM = _cf.CFNumberGetTypeID()
_TYPE_DATE = _cf.CFDateGetTypeID()
_TYPE_DATA = _cf.CFDataGetTypeID()


def _make_cfstr(s):
    return _cf.CFStringCreateWithCString(None, s.encode("utf-8"), _kCFStringEncodingUTF8)


_KEYS = {
    k: _make_cfstr(k)
    for k in (
        "kMRMediaRemoteNowPlayingInfoTitle",
        "kMRMediaRemoteNowPlayingInfoArtist",
        "kMRMediaRemoteNowPlayingInfoAlbum",
        "kMRMediaRemoteNowPlayingInfoDuration",
        "kMRMediaRemoteNowPlayingInfoElapsedTime",
        "kMRMediaRemoteNowPlayingInfoPlaybackRate",
        "kMRMediaRemoteNowPlayingInfoTimestamp",
        "kMRMediaRemoteNowPlayingInfoArtworkData",
    )
}


def _cf_to_str(ptr):
    if not ptr or _cf.CFGetTypeID(ptr) != _TYPE_STR:
        return ""
    length = _cf.CFStringGetLength(ptr)
    max_sz = _cf.CFStringGetMaximumSizeForEncoding(length, _kCFStringEncodingUTF8) + 1
    buf = ctypes.create_string_buffer(max(16, max_sz))
    if _cf.CFStringGetCString(ptr, buf, len(buf), _kCFStringEncodingUTF8):
        return buf.value.decode("utf-8", errors="replace")
    return ""


def _cf_to_opt_float(ptr):
    if not ptr or _cf.CFGetTypeID(ptr) != _TYPE_NUM:
        return None
    out = ctypes.c_double(0.0)
    if _cf.CFNumberGetValue(ptr, _kCFNumberDoubleType, ctypes.byref(out)):
        val = float(out.value)
        return val if math.isfinite(val) else None
    return None


def _cf_to_unix_ts(ptr):
    if not ptr or _cf.CFGetTypeID(ptr) != _TYPE_DATE:
        return None
    return float(_cf.CFDateGetAbsoluteTime(ptr)) + _kCFAbsoluteTimeIntervalSince1970


def _cf_to_bytes(ptr):
    if not ptr or _cf.CFGetTypeID(ptr) != _TYPE_DATA:
        return b""
    ln = _cf.CFDataGetLength(ptr)
    if ln <= 0 or ln > _MAX_ARTWORK_BYTES:
        return b""
    raw_ptr = _cf.CFDataGetBytePtr(ptr)
    if not raw_ptr:
        return b""
    return ctypes.string_at(raw_ptr, ln)


class _BlockDescriptor(ctypes.Structure):
    _fields_ = [("reserved", ctypes.c_ulong), ("size", ctypes.c_ulong)]


_INVOKE_BOOL = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_bool)
_INVOKE_PTR = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p)


class _BlockLiteral(ctypes.Structure):
    _fields_ = [
        ("isa", ctypes.c_void_p),
        ("flags", ctypes.c_int),
        ("reserved", ctypes.c_int),
        ("invoke", ctypes.c_void_p),
        ("descriptor", ctypes.POINTER(_BlockDescriptor)),
    ]


_isa_global = ctypes.c_void_p.in_dll(_libSystem, "_NSConcreteGlobalBlock")
_desc = _BlockDescriptor(0, ctypes.sizeof(_BlockLiteral))
_libSystem.dispatch_get_global_queue.argtypes = [ctypes.c_long, ctypes.c_ulong]
_libSystem.dispatch_get_global_queue.restype = ctypes.c_void_p
_queue = _libSystem.dispatch_get_global_queue(0, 0)
_mr.MRMediaRemoteGetNowPlayingApplicationIsPlaying.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
_mr.MRMediaRemoteGetNowPlayingInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p]

_HAS_CLIENT_API = hasattr(_mr, "MRMediaRemoteGetNowPlayingClient") and hasattr(
    _mr, "MRNowPlayingClientGetDisplayName"
)
if _HAS_CLIENT_API:
    _mr.MRMediaRemoteGetNowPlayingClient.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _mr.MRNowPlayingClientGetDisplayName.argtypes = [ctypes.c_void_p]
    _mr.MRNowPlayingClientGetDisplayName.restype = ctypes.c_void_p

_state_lock = threading.Lock()
_req_seq = 0
_active_play_seq = 0
_active_client_seq = 0
_active_info_seq = 0
_playing_val = False
_client_name = ""
_info_raw = {}
_last_artwork_hash = ""
_ev_play = threading.Event()
_ev_client = threading.Event()
_ev_info = threading.Event()


@_INVOKE_BOOL
def _on_play(_blk, val):
    with _state_lock:
        if _active_play_seq != _req_seq:
            return
        globals()["_playing_val"] = bool(val)
        _ev_play.set()


@_INVOKE_PTR
def _on_client(_blk, cptr):
    with _state_lock:
        if _active_client_seq != _req_seq:
            return
        dn = _cf_to_str(_mr.MRNowPlayingClientGetDisplayName(cptr)).strip() if cptr else ""
        globals()["_client_name"] = dn
        _ev_client.set()


@_INVOKE_PTR
def _on_info(_blk, dptr):
    with _state_lock:
        if _active_info_seq != _req_seq:
            return
        raw = {}
        if dptr:
            duration = _cf_to_opt_float(_cf.CFDictionaryGetValue(dptr, _KEYS["kMRMediaRemoteNowPlayingInfoDuration"]))
            elapsed = _cf_to_opt_float(_cf.CFDictionaryGetValue(dptr, _KEYS["kMRMediaRemoteNowPlayingInfoElapsedTime"]))
            rate = _cf_to_opt_float(_cf.CFDictionaryGetValue(dptr, _KEYS["kMRMediaRemoteNowPlayingInfoPlaybackRate"]))
            raw = {
                "title": _cf_to_str(_cf.CFDictionaryGetValue(dptr, _KEYS["kMRMediaRemoteNowPlayingInfoTitle"])),
                "artist": _cf_to_str(_cf.CFDictionaryGetValue(dptr, _KEYS["kMRMediaRemoteNowPlayingInfoArtist"])),
                "album": _cf_to_str(_cf.CFDictionaryGetValue(dptr, _KEYS["kMRMediaRemoteNowPlayingInfoAlbum"])),
                "duration": 0.0 if duration is None else duration,
                "elapsed": 0.0 if elapsed is None else elapsed,
                "rate": rate,
                "ts": _cf_to_unix_ts(_cf.CFDictionaryGetValue(dptr, _KEYS["kMRMediaRemoteNowPlayingInfoTimestamp"])),
                "artwork_bytes": _cf_to_bytes(
                    _cf.CFDictionaryGetValue(dptr, _KEYS["kMRMediaRemoteNowPlayingInfoArtworkData"])
                ),
            }
        globals()["_info_raw"] = raw
        _ev_info.set()


_BLK_IS_GLOBAL = 1 << 28
_blk_play = _BlockLiteral(
    ctypes.addressof(_isa_global),
    _BLK_IS_GLOBAL,
    0,
    ctypes.cast(_on_play, ctypes.c_void_p).value,
    ctypes.pointer(_desc),
)
_blk_client = _BlockLiteral(
    ctypes.addressof(_isa_global),
    _BLK_IS_GLOBAL,
    0,
    ctypes.cast(_on_client, ctypes.c_void_p).value,
    ctypes.pointer(_desc),
)
_blk_info = _BlockLiteral(
    ctypes.addressof(_isa_global),
    _BLK_IS_GLOBAL,
    0,
    ctypes.cast(_on_info, ctypes.c_void_p).value,
    ctypes.pointer(_desc),
)


def _query_once():
    global _req_seq, _active_play_seq, _active_client_seq, _active_info_seq
    global _playing_val, _client_name, _info_raw, _last_artwork_hash
    with _state_lock:
        _req_seq += 1
        seq = _req_seq
        _active_play_seq = seq
        _active_client_seq = seq if _HAS_CLIENT_API else -1
        _active_info_seq = seq
        _playing_val = False
        _client_name = ""
        _info_raw = {}
        _ev_play.clear()
        _ev_client.clear()
        _ev_info.clear()

    _mr.MRMediaRemoteGetNowPlayingApplicationIsPlaying(_queue, ctypes.byref(_blk_play))
    if _HAS_CLIENT_API:
        _mr.MRMediaRemoteGetNowPlayingClient(_queue, ctypes.byref(_blk_client))
    _mr.MRMediaRemoteGetNowPlayingInfo(_queue, ctypes.byref(_blk_info))

    deadline = time.monotonic() + 1.5
    events = (_ev_play, _ev_client, _ev_info) if _HAS_CLIENT_API else (_ev_play, _ev_info)
    for ev in events:
        rem = deadline - time.monotonic()
        if rem > 0:
            ev.wait(rem)

    with _state_lock:
        _active_play_seq = -1
        _active_client_seq = -1
        _active_info_seq = -1
        playing = _playing_val
        client_name = _client_name
        raw = dict(_info_raw)

    out = {"is_playing": playing}
    if client_name:
        out["source"] = client_name
    if raw:
        raw_dur = raw["duration"]
        duration = raw_dur if (math.isfinite(raw_dur) and raw_dur > 0) else 0.0
        raw_el = raw["elapsed"]
        elapsed = raw_el if (math.isfinite(raw_el) and raw_el > 0) else 0.0
        raw_rate = raw["rate"]
        if raw_rate is not None and math.isfinite(raw_rate):
            rate = raw_rate
        else:
            rate = 1.0 if playing else 0.0
        ts = raw["ts"]
        if playing and rate > 0 and ts is not None and math.isfinite(ts):
            delta = time.time() - ts
            if delta > 0:
                elapsed += delta * rate
        if duration > 0:
            elapsed = min(duration, max(0.0, elapsed))
        else:
            elapsed = max(0.0, elapsed)
        out.update(
            {
                "title": raw["title"],
                "artist": raw["artist"],
                "album": raw["album"],
                "duration": duration,
                "elapsed": elapsed,
            }
        )
        artwork_bytes = raw.get("artwork_bytes") or b""
        if artwork_bytes:
            artwork_hash = hashlib.sha1(artwork_bytes).hexdigest()[:16]
            out["artwork_hash"] = artwork_hash
            if artwork_hash != _last_artwork_hash:
                out["artwork_b64"] = base64.b64encode(artwork_bytes).decode("ascii")
            _last_artwork_hash = artwork_hash
        else:
            _last_artwork_hash = ""
            out["artwork_hash"] = ""
    else:
        _last_artwork_hash = ""
        out["artwork_hash"] = ""
    return out


for _ in sys.stdin:
    try:
        data = _query_once()
        sys.stdout.write(json.dumps(data, ensure_ascii=False) + "\n")
    except Exception:
        sys.stdout.write("{}\n")
    sys.stdout.flush()
"""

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
typealias MRGetClientFn = @convention(c) (DispatchQueue, @escaping (UnsafeMutableRawPointer?) -> Void) -> Void
typealias MRClientNameFn = @convention(c) (UnsafeMutableRawPointer?) -> Unmanaged<CFString>?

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
let getClient: MRGetClientFn? = CFBundleGetFunctionPointerForName(
    bundle, "MRMediaRemoteGetNowPlayingClient" as CFString
).map { unsafeBitCast($0, to: MRGetClientFn.self) }
let getClientName: MRClientNameFn? = CFBundleGetFunctionPointerForName(
    bundle, "MRNowPlayingClientGetDisplayName" as CFString
).map { unsafeBitCast($0, to: MRClientNameFn.self) }

let maxArtworkBytes = 10 * 1024 * 1024
var lastArtworkHash = ""

func fnv1aHash(_ data: Data) -> String {
    var h: UInt64 = 14695981039346656037
    for b in data {
        h ^= UInt64(b)
        h &*= 1099511628211
    }
    return String(format: "%d:%016llx", data.count, h)
}

while let _ = readLine() {
    var playing = false
    var clientName = ""
    var rawInfo: [String: Any] = [:]

    let group = DispatchGroup()
    group.enter()
    getIsPlaying(DispatchQueue.global()) { val in
        playing = val
        group.leave()
    }
    if let getClient = getClient, let getClientName = getClientName {
        group.enter()
        getClient(DispatchQueue.global()) { clientPtr in
            if let clientPtr = clientPtr, let cfName = getClientName(clientPtr) {
                clientName = (cfName.takeUnretainedValue() as String).trimmingCharacters(in: .whitespacesAndNewlines)
            }
            group.leave()
        }
    }
    group.enter()
    getInfo(DispatchQueue.global()) { info in
        rawInfo = info
        group.leave()
    }
    _ = group.wait(timeout: .now() + 1.5)

    var out: [String: Any] = ["is_playing": playing]
    if !clientName.isEmpty {
        out["source"] = clientName
    }
    out["title"] = (rawInfo["kMRMediaRemoteNowPlayingInfoTitle"] as? String) ?? ""
    out["artist"] = (rawInfo["kMRMediaRemoteNowPlayingInfoArtist"] as? String) ?? ""
    out["album"] = (rawInfo["kMRMediaRemoteNowPlayingInfoAlbum"] as? String) ?? ""
    let rawDuration = (rawInfo["kMRMediaRemoteNowPlayingInfoDuration"] as? NSNumber)?.doubleValue ?? 0.0
    let duration = (rawDuration.isFinite && rawDuration > 0) ? rawDuration : 0.0
    let rawElapsed = (rawInfo["kMRMediaRemoteNowPlayingInfoElapsedTime"] as? NSNumber)?.doubleValue ?? 0.0
    var elapsed = (rawElapsed.isFinite && rawElapsed > 0) ? rawElapsed : 0.0
    let rawRate = (rawInfo["kMRMediaRemoteNowPlayingInfoPlaybackRate"] as? NSNumber)?.doubleValue
    let rate = (rawRate != nil && rawRate!.isFinite) ? rawRate! : (playing ? 1.0 : 0.0)
    if playing, rate > 0, let ts = rawInfo["kMRMediaRemoteNowPlayingInfoTimestamp"] as? Date {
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

    if let artData = rawInfo["kMRMediaRemoteNowPlayingInfoArtworkData"] as? Data,
       !artData.isEmpty,
       artData.count <= maxArtworkBytes {
        let h = fnv1aHash(artData)
        out["artwork_hash"] = h
        if h != lastArtworkHash {
            out["artwork_b64"] = artData.base64EncodedString()
        }
        lastArtworkHash = h
    } else {
        lastArtworkHash = ""
        out["artwork_hash"] = ""
    }

    if let data = try? JSONSerialization.data(withJSONObject: out, options: []),
       let text = String(data: data, encoding: .utf8) {
        print(text)
    } else {
        print("{}")
    }
    fflush(stdout)
}
"""


def _state_from_mediaremote_dict(
    data: dict[str, object],
    source_label: str = "系统媒体",
    now_ts: float | None = None,
) -> MediaPlaybackState:
    source = str(data.get("source") or "").strip() or source_label or "系统媒体"
    if not data:
        return MediaPlaybackState(source=source)

    title = str(data.get("title") or "").strip()
    artist = str(data.get("artist") or "").strip()
    album = str(data.get("album") or "").strip()
    is_playing = bool(data.get("is_playing", False)) and bool(title)
    try:
        raw_dur = float(data.get("duration") or 0.0)
        duration = raw_dur if (math.isfinite(raw_dur) and raw_dur > 0) else 0.0
    except (TypeError, ValueError):
        duration = 0.0
    try:
        raw_el = float(data.get("elapsed") or 0.0)
        elapsed = raw_el if (math.isfinite(raw_el) and raw_el > 0) else 0.0
    except (TypeError, ValueError):
        elapsed = 0.0
    if duration > 0:
        elapsed = min(duration, elapsed)

    artwork_id = str(data.get("artwork_hash") or "").strip() if title else ""
    ts = time.time() if now_ts is None else float(now_ts)
    return MediaPlaybackState(
        is_playing=is_playing,
        title=title,
        artist=artist,
        album=album,
        source=source,
        duration_sec=duration,
        elapsed_sec=elapsed,
        sampled_at=ts,
        artwork_id=artwork_id,
    )


def parse_mediaremote_json(
    raw: str,
    source_label: str = "系统媒体",
    now_ts: float | None = None,
) -> MediaPlaybackState:
    """Parse JSON line emitted by the MediaRemote helper into MediaPlaybackState."""
    text = (raw or "").strip()
    if not text:
        return MediaPlaybackState(source=source_label)
    try:
        data = json.loads(text)
    except ValueError:
        return MediaPlaybackState(source=source_label)
    if not isinstance(data, dict) or not data:
        return MediaPlaybackState(source=source_label)
    return _state_from_mediaremote_dict(data, source_label=source_label, now_ts=now_ts)


class MacOsMediaCollector:
    """Polls macOS MediaRemote Now Playing metadata and caches system album artwork."""

    def __init__(
        self,
        source_label: str = "系统媒体",
        cache_dir: Path | None = None,
        cover_size: tuple[int, int] = (164, 164),
    ) -> None:
        self.source_label = source_label
        self.cache_dir = cache_dir if cache_dir is not None else (Path.home() / ".cache" / "turing-screen")
        self.cover_size = cover_size
        self._proc_lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._cover_cache: OrderedDict[str, Image.Image] = OrderedDict()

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
        if self._proc is not None and self._proc.poll() is None:
            return self._proc

        self._reset_process_locked()
        py_bin = Path("/usr/bin/python3")
        if py_bin.exists():
            digest = hashlib.sha256(_PYTHON_MEDIA_HELPER_SOURCE.encode("utf-8")).hexdigest()[:8]
            src_path = self.cache_dir / f"nowplaying_daemon_{digest}.py"
            cmd_source = _PYTHON_MEDIA_HELPER_SOURCE
            cmd = [str(py_bin), "-u", str(src_path)]
        else:
            swift_bin = Path("/usr/bin/swift")
            if not swift_bin.exists():
                return None
            digest = hashlib.sha256(_SWIFT_HELPER_SOURCE.encode("utf-8")).hexdigest()[:8]
            src_path = self.cache_dir / f"nowplaying_daemon_{digest}.swift"
            cmd_source = _SWIFT_HELPER_SOURCE
            cmd = [str(swift_bin), str(src_path)]

        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            if not src_path.exists():
                src_path.write_text(cmd_source, encoding="utf-8")
            self._proc = subprocess.Popen(
                cmd,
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

    def _resolve_artwork(self, artwork_id: str, artwork_b64: str | None) -> Image.Image | None:
        if not artwork_id:
            return None
        cached = self._cover_cache.get(artwork_id)
        if cached is not None:
            self._cover_cache.move_to_end(artwork_id)
            return cached
        if not artwork_b64:
            return None
        try:
            raw = base64.b64decode(artwork_b64, validate=True)
            if not raw:
                return None
            img = Image.open(io.BytesIO(raw)).convert("RGB")
            fitted = ImageOps.fit(img, self.cover_size, method=Image.Resampling.LANCZOS)
            self._cover_cache[artwork_id] = fitted
            while len(self._cover_cache) > 20:
                self._cover_cache.popitem(last=False)
            return fitted
        except Exception:
            return None

    def poll(self) -> MediaPlaybackState:
        """Query macOS MediaRemote once via persistent worker and attach cached system artwork."""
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

        text = (line or "").strip()
        if not text:
            return MediaPlaybackState(source=self.source_label)
        try:
            data = json.loads(text)
        except ValueError:
            return MediaPlaybackState(source=self.source_label)
        if not isinstance(data, dict) or not data:
            return MediaPlaybackState(source=self.source_label)

        state = _state_from_mediaremote_dict(data, source_label=self.source_label)
        if state.title and state.artwork_id:
            b64_val = data.get("artwork_b64")
            state.artwork = self._resolve_artwork(
                state.artwork_id,
                b64_val if isinstance(b64_val, str) else None,
            )
        return state
