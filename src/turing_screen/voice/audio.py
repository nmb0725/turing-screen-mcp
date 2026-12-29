"""macOS audio playback (afplay), microphone capture (ffmpeg AVFoundation), VAD, and clip cache."""

from __future__ import annotations

from collections import OrderedDict
import logging
import math
import os
import secrets
import select
import shutil
import struct
import subprocess
import tempfile
import threading
from typing import Any, Callable

from .ha_client import MAX_STT_AUDIO_BYTES, MAX_TTS_AUDIO_BYTES

_LOGGER = logging.getLogger(__name__)

PCM_SAMPLE_RATE = 16000
PCM_CHUNK_BYTES = 3200  # 100 ms of 16 kHz 16-bit signed mono PCM
MIN_PCM_BYTES = PCM_SAMPLE_RATE * 2 // 5  # 0.2 s
VAD_SPEECH_RMS = 280
VAD_SILENCE_RMS = 200
AFPLAY_NATIVE_EXTS = frozenset({".mp3", ".wav", ".m4a", ".aac", ".aif", ".aiff", ".caf", ".flac"})

_MIC_PERM_TOKENS = (
    "permission",
    "not authorized",
    "operation not permitted",
    "input/output error",
)
_MIC_PERM_HINT = "（请在 macOS 系统设置 → 隐私与安全性 → 麦克风 中允许 Turing Screen 访问，或检查输入设备）"

PcmRunner = Callable[[threading.Event, Callable[[bytes], bool]], None]


def find_ffmpeg_bin() -> str:
    for candidate in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return shutil.which("ffmpeg") or ""


def find_afplay_bin() -> str:
    if os.path.isfile("/usr/bin/afplay") and os.access("/usr/bin/afplay", os.X_OK):
        return "/usr/bin/afplay"
    return shutil.which("afplay") or ""


def compute_pcm_rms(pcm_bytes: bytes) -> float:
    """Compute RMS amplitude for little-endian 16-bit signed mono PCM without audioop."""
    sample_count = len(pcm_bytes) // 2
    if sample_count <= 0:
        return 0.0
    usable = pcm_bytes[: sample_count * 2]
    samples = struct.unpack(f"<{sample_count}h", usable)
    total = 0
    for sample in samples:
        total += sample * sample
    return math.sqrt(total / sample_count)


def rms_to_level(rms: float) -> int:
    """Map PCM RMS amplitude to a 0..100 UI meter percentage."""
    if rms <= 20:
        return 0
    return max(0, min(100, int(round((math.log10(rms) - 1.3) * 48.0))))


def build_wav_16k_mono(pcm_bytes: bytes, sample_rate: int = PCM_SAMPLE_RATE) -> bytes:
    """Wrap raw s16le mono PCM bytes into a standard 44-byte RIFF/WAVE payload."""
    data_len = len(pcm_bytes) - (len(pcm_bytes) % 2)
    payload = pcm_bytes[:data_len]
    byte_rate = sample_rate * 2
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_len,
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        sample_rate,
        byte_rate,
        2,
        16,
        b"data",
        data_len,
    )
    return header + payload


def inspect_wav_pcm(wav_bytes: bytes) -> dict[str, Any]:
    """Parse WAV header (or raw s16le fallback) and compute PCM amplitude stats."""
    sample_rate = PCM_SAMPLE_RATE
    channels = 1
    bits_per_sample = 16
    data_offset = 0
    data_size = len(wav_bytes)

    if len(wav_bytes) >= 12 and wav_bytes[:4] == b"RIFF" and wav_bytes[8:12] == b"WAVE":
        off = 12
        total_len = len(wav_bytes)
        found_data = False
        while off + 8 <= total_len:
            chunk_id = wav_bytes[off : off + 4]
            chunk_size = struct.unpack_from("<I", wav_bytes, off + 4)[0]
            body_off = off + 8
            if chunk_id == b"fmt " and chunk_size >= 16 and body_off + 16 <= total_len:
                _audio_fmt, channels, sample_rate, _byte_rate, _block_align, bits_per_sample = (
                    struct.unpack_from("<HHIIHH", wav_bytes, body_off)
                )
                channels = max(1, int(channels))
                sample_rate = max(1, int(sample_rate))
                bits_per_sample = max(1, int(bits_per_sample))
            elif chunk_id == b"data":
                data_offset = body_off
                data_size = min(chunk_size, max(0, total_len - body_off))
                found_data = True
                break
            off = body_off + chunk_size + (chunk_size & 1)
        if not found_data:
            data_offset = min(44, total_len)
            data_size = max(0, total_len - data_offset)

    rms = 0.0
    peak = 0
    nonzero_samples = 0
    total_samples = 0
    duration_sec = 0.0

    if bits_per_sample == 16 and data_size >= 2 and data_offset < len(wav_bytes):
        usable_bytes = min(data_size, len(wav_bytes) - data_offset)
        usable_bytes -= usable_bytes % 2
        sample_count = usable_bytes // 2
        if sample_count > 0:
            pcm = wav_bytes[data_offset : data_offset + usable_bytes]
            samples = struct.unpack(f"<{sample_count}h", pcm)
            sq_sum = 0
            for s in samples:
                if s:
                    nonzero_samples += 1
                    a = -s if s < 0 else s
                    if a > peak:
                        peak = a
                    sq_sum += s * s
            total_samples = sample_count
            rms = math.sqrt(sq_sum / sample_count)
            duration_sec = sample_count / float(sample_rate * channels)

    return {
        "sample_rate": sample_rate,
        "channels": channels,
        "bits_per_sample": bits_per_sample,
        "data_offset": data_offset,
        "data_size": data_size,
        "duration_sec": duration_sec,
        "rms": rms,
        "peak": peak,
        "nonzero_samples": nonzero_samples,
        "total_samples": total_samples,
    }


def ensure_ha_stt_safe_wav(wav_bytes: bytes, *, max_span: int = 65536) -> bytes:
    """Prevent HA Core/aiohttp LineTooLong 500 on >128KB PCM runs without 0x0a.

    HA's SpeechToTextView streams request.content via `async for`, which invokes
    aiohttp StreamReader.readline() (131072-byte limit). Normal speech contains
    frequent 0x0a bytes, so this is zero-copy on the fast path. Only when a span
    exceeds `max_span` does it nudge a single int16 sample's low byte to 0x0a
    (e.g. 0 -> +10, -70.3 dBFS for 0.0625 ms at 16 kHz).
    """
    n = len(wav_bytes)
    if max_span < 4 or n <= max_span:
        return wav_bytes

    pos = 0
    needs_patch = False
    while n - pos > max_span:
        nxt = wav_bytes.find(b"\n", pos, pos + max_span)
        if nxt == -1:
            needs_patch = True
            break
        pos = nxt + 1
    if not needs_patch:
        return wav_bytes

    info = inspect_wav_pcm(wav_bytes)
    data_start = int(info["data_offset"])
    data_end = min(n, data_start + int(info["data_size"]))
    if int(info["bits_per_sample"]) != 16 or data_end - data_start < 2:
        return wav_bytes

    buf = bytearray(wav_bytes)
    pos = 0
    while pos < n:
        window_end = min(n, pos + max_span)
        nxt = buf.find(b"\n", pos, window_end)
        if nxt != -1:
            pos = nxt + 1
            continue
        if n - pos <= max_span:
            break
        target = min(window_end - 2, data_end - 2)
        target = data_start + ((target - data_start) & ~1)
        if target < data_start or target < pos:
            break
        sample = struct.unpack_from("<h", buf, target)[0]
        cand_a = (sample & ~0xFF) | 0x0A
        if cand_a > 32767:
            cand_a -= 256
        cand_b = cand_a - 256 if cand_a >= sample else cand_a + 256
        chosen = (
            cand_b
            if (-32768 <= cand_b <= 32767 and abs(cand_b - sample) < abs(cand_a - sample))
            else cand_a
        )
        struct.pack_into("<h", buf, target, chosen)
        pos = target + 1
    return bytes(buf)


def is_wav_16k_mono_pcm(raw_bytes: bytes) -> bool:
    """Return True if raw_bytes is a standard 16 kHz mono 16-bit PCM WAV with data."""
    if len(raw_bytes) < 44 or raw_bytes[:4] != b"RIFF" or raw_bytes[8:12] != b"WAVE":
        return False
    info = inspect_wav_pcm(raw_bytes)
    return (
        int(info["sample_rate"]) == 16000
        and int(info["channels"]) == 1
        and int(info["bits_per_sample"]) == 16
        and int(info["data_size"]) > 0
    )


def _infer_audio_suffix(content_type: str) -> str:
    ct = (content_type or "").lower()
    if "quicktime" in ct:
        return ".mov"
    if "mp4" in ct:
        return ".mp4"
    if "m4a" in ct or "aac" in ct:
        return ".m4a"
    if "webm" in ct:
        return ".webm"
    if "ogg" in ct:
        return ".ogg"
    if "wav" in ct:
        return ".wav"
    return ".bin"


def transcode_to_wav_16k_mono(
    raw_bytes: bytes,
    *,
    content_type: str = "",
    ffmpeg_bin: str | None = None,
) -> bytes:
    """Convert non-WAV audio/video containers (mp4/mov/webm/m4a) to 16 kHz mono s16le WAV."""
    if not raw_bytes:
        raise ValueError("音频内容为空")
    if is_wav_16k_mono_pcm(raw_bytes):
        return raw_bytes
    ffmpeg = find_ffmpeg_bin() if ffmpeg_bin is None else ffmpeg_bin
    if not ffmpeg:
        raise ValueError("服务器未安装 ffmpeg，无法转码非 WAV 音频")

    suffix = _infer_audio_suffix(content_type)
    in_path = ""
    out_path = ""
    try:
        fd_in, in_path = tempfile.mkstemp(prefix="turing_stt_in_", suffix=suffix)
        with os.fdopen(fd_in, "wb") as fp:
            fp.write(raw_bytes)
        fd_out, out_path = tempfile.mkstemp(prefix="turing_stt_out_", suffix=".wav")
        os.close(fd_out)
        conv = subprocess.run(
            [
                ffmpeg,
                "-y",
                "-loglevel",
                "error",
                "-i",
                in_path,
                "-vn",
                "-ar",
                "16000",
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                "-f",
                "wav",
                out_path,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=12,
            check=False,
        )
        if conv.returncode != 0:
            detail = (conv.stderr or b"").decode("utf-8", errors="replace").strip().replace("\r", " ").replace("\n", " ")
            raise ValueError(f"ffmpeg 转码失败 (code={conv.returncode}): {detail[:120]}" if detail else f"ffmpeg 转码失败 (code={conv.returncode})")
        with open(out_path, "rb") as fp:
            out_bytes = fp.read()
        if not out_bytes:
            raise ValueError("ffmpeg 转码输出为空")
        if len(out_bytes) > MAX_STT_AUDIO_BYTES:
            raise ValueError("转码后音频超过上限")
        return out_bytes
    except subprocess.TimeoutExpired as exc:
        raise ValueError("ffmpeg 转码超时") from exc
    finally:
        for path in (in_path, out_path):
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass


def normalize_tts_audio(
    audio_bytes: bytes,
    content_type: str,
    ext: str,
    *,
    ffmpeg_bin: str | None = None,
) -> tuple[bytes, str, str]:
    """Boost quiet TTS output to ~-14 LUFS MP3 for iPad/small speakers using ffmpeg."""
    if not audio_bytes or len(audio_bytes) < 512:
        return audio_bytes, content_type, ext
    ffmpeg = find_ffmpeg_bin() if ffmpeg_bin is None else ffmpeg_bin
    if not ffmpeg:
        return audio_bytes, content_type, ext

    clean_ext = ext if (ext and ext.startswith(".")) else ".mp3"
    in_path = ""
    out_path = ""
    try:
        fd_in, in_path = tempfile.mkstemp(prefix="turing_tts_in_", suffix=clean_ext)
        with os.fdopen(fd_in, "wb") as fp:
            fp.write(audio_bytes)
        fd_out, out_path = tempfile.mkstemp(prefix="turing_tts_out_", suffix=".mp3")
        os.close(fd_out)
        conv = subprocess.run(
            [
                ffmpeg,
                "-y",
                "-loglevel",
                "error",
                "-i",
                in_path,
                "-af",
                "loudnorm=I=-14:TP=-1.0:LRA=9",
                "-ar",
                "44100",
                "-ac",
                "1",
                "-c:a",
                "libmp3lame",
                "-q:a",
                "4",
                out_path,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=8,
            check=False,
        )
        if conv.returncode != 0:
            return audio_bytes, content_type, ext
        with open(out_path, "rb") as fp:
            out_bytes = fp.read()
        if not out_bytes or len(out_bytes) > MAX_TTS_AUDIO_BYTES:
            return audio_bytes, content_type, ext
        return out_bytes, "audio/mpeg", ".mp3"
    except Exception:
        return audio_bytes, content_type, ext
    finally:
        for path in (in_path, out_path):
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass


class TTSAudioCache:
    """Thread-safe bounded in-memory audio clip cache."""

    def __init__(
        self,
        *,
        max_clips: int = 4,
        max_clip_bytes: int = MAX_TTS_AUDIO_BYTES,
    ) -> None:
        self.max_clips = max(1, int(max_clips))
        self.max_clip_bytes = max(1, int(max_clip_bytes))
        self._lock = threading.Lock()
        self._clips: OrderedDict[str, tuple[bytes, str, str]] = OrderedDict()
        self._counter = 0

    def put(self, audio_bytes: bytes, content_type: str, ext: str = ".mp3") -> str:
        if not audio_bytes:
            raise ValueError("Empty audio clip")
        if len(audio_bytes) > self.max_clip_bytes:
            raise ValueError(f"Audio clip exceeds {self.max_clip_bytes} byte cap")
        with self._lock:
            self._counter += 1
            clip_id = f"clip_{self._counter}_{secrets.token_hex(4)}"
            self._clips[clip_id] = (audio_bytes, content_type or "audio/mpeg", ext or ".mp3")
            while len(self._clips) > self.max_clips:
                self._clips.popitem(last=False)
            return clip_id

    def get(self, clip_id: str) -> tuple[bytes, str, str] | None:
        with self._lock:
            return self._clips.get(clip_id)

    def clear(self) -> None:
        with self._lock:
            self._clips.clear()

    def count(self) -> int:
        with self._lock:
            return len(self._clips)


class MacAudioPlayer:
    """Async macOS afplay playback with single active clip and guaranteed temp file cleanup."""

    def __init__(self, logger: logging.Logger | None = None) -> None:
        self._logger = logger or _LOGGER
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._temp_files: list[str] = []
        self._generation = 0

    @staticmethod
    def _unlink_quiet(path: str) -> None:
        try:
            os.unlink(path)
        except OSError:
            pass

    def _stop_locked(self) -> None:
        self._generation += 1
        proc = self._proc
        self._proc = None
        files = list(self._temp_files)
        self._temp_files.clear()
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        for path in files:
            self._unlink_quiet(path)

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()

    def is_playing(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def play(
        self,
        audio_bytes: bytes,
        ext: str = ".mp3",
        *,
        on_finished: Callable[[], None] | None = None,
    ) -> bool:
        afplay_bin = find_afplay_bin()
        if not afplay_bin:
            self._logger.warning("macOS afplay unavailable; skipping local audio playback")
            return False

        clean_ext = ext if (ext and ext.startswith(".")) else ".mp3"
        created_paths: list[str] = []
        try:
            fd, src_path = tempfile.mkstemp(prefix="turing_ha_tts_", suffix=clean_ext)
            created_paths.append(src_path)
            with os.fdopen(fd, "wb") as fp:
                fp.write(audio_bytes)

            play_path = src_path
            if clean_ext.lower() not in AFPLAY_NATIVE_EXTS:
                ffmpeg_bin = find_ffmpeg_bin()
                if not ffmpeg_bin:
                    raise OSError(f"Unsupported audio format {clean_ext} and ffmpeg not found")
                fd_wav, wav_path = tempfile.mkstemp(prefix="turing_ha_tts_", suffix=".wav")
                os.close(fd_wav)
                created_paths.append(wav_path)
                conv = subprocess.run(
                    [
                        ffmpeg_bin,
                        "-y",
                        "-loglevel",
                        "error",
                        "-i",
                        src_path,
                        "-ar",
                        "24000",
                        "-ac",
                        "1",
                        wav_path,
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=15,
                    check=False,
                )
                if conv.returncode != 0:
                    raise OSError(f"ffmpeg conversion failed with exit {conv.returncode}")
                play_path = wav_path

            with self._lock:
                self._stop_locked()
                gen = self._generation
                proc = subprocess.Popen(
                    [afplay_bin, play_path],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self._proc = proc
                self._temp_files = list(created_paths)

            def _reap(
                target_proc: subprocess.Popen[bytes],
                paths: list[str],
                play_gen: int,
            ) -> None:
                natural_done = False
                try:
                    rc = target_proc.wait()
                    with self._lock:
                        if self._proc is target_proc and self._generation == play_gen:
                            self._proc = None
                            self._temp_files = []
                            natural_done = rc == 0
                finally:
                    for p in paths:
                        self._unlink_quiet(p)
                if natural_done and on_finished is not None:
                    try:
                        on_finished()
                    except Exception:
                        self._logger.debug("on_finished callback failed", exc_info=True)

            threading.Thread(
                target=_reap,
                args=(proc, list(created_paths), gen),
                name="turing-ha-afplay-reaper",
                daemon=True,
            ).start()
            return True
        except Exception as exc:
            self._logger.warning("Local afplay playback failed: %s", exc)
            for p in created_paths:
                self._unlink_quiet(p)
            return False


def _format_ffmpeg_error(stderr_bytes: bytes, returncode: int | None) -> str:
    detail = stderr_bytes.decode("utf-8", errors="replace").strip()
    if len(detail) > 240:
        detail = detail[:240].rstrip() + "..."
    low = detail.lower()
    needs_hint = any(tok in low for tok in _MIC_PERM_TOKENS)
    base = f"ffmpeg 录音异常 (code={returncode})" if not detail else f"ffmpeg 录音异常：{detail}"
    return f"{base} {_MIC_PERM_HINT}" if needs_hint else base


def default_ffmpeg_pcm_runner(
    stop_event: threading.Event,
    on_chunk: Callable[[bytes], bool],
    *,
    mic_device: str = ":default",
) -> None:
    """Spawn ffmpeg AVFoundation capture and push 100 ms s16le mono PCM chunks."""
    ffmpeg_bin = find_ffmpeg_bin()
    if not ffmpeg_bin:
        raise RuntimeError("未找到 ffmpeg，无法使用 Mac 麦克风（请先执行 brew install ffmpeg）")

    cmd = [
        ffmpeg_bin,
        "-loglevel",
        "error",
        "-f",
        "avfoundation",
        "-i",
        mic_device or ":default",
        "-ar",
        str(PCM_SAMPLE_RATE),
        "-ac",
        "1",
        "-f",
        "s16le",
        "-flush_packets",
        "1",
        "pipe:1",
    ]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    stderr_bytes = b""
    got_any_chunk = False
    try:
        stdout = proc.stdout
        if stdout is None:
            raise RuntimeError("ffmpeg 音频管道创建失败")
        fd = stdout.fileno()
        while not stop_event.is_set():
            ready, _, _ = select.select([fd], [], [], 0.1)
            if not ready:
                if proc.poll() is not None:
                    break
                continue
            chunk = os.read(fd, PCM_CHUNK_BYTES)
            if not chunk:
                break
            got_any_chunk = True
            if not on_chunk(chunk):
                break
    finally:
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
        if proc.stderr is not None:
            try:
                stderr_bytes = proc.stderr.read(4096)
            except Exception:
                stderr_bytes = b""
            try:
                proc.stderr.close()
            except Exception:
                pass
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except Exception:
                pass

    if not stop_event.is_set() and not got_any_chunk and proc.returncode not in (0, None):
        raise RuntimeError(_format_ffmpeg_error(stderr_bytes, proc.returncode))
    if not stop_event.is_set() and proc.returncode not in (0, None) and stderr_bytes.strip():
        raise RuntimeError(_format_ffmpeg_error(stderr_bytes, proc.returncode))


class MacMicRecorder:
    """Single-session Mac microphone recorder with optional energy VAD."""

    def __init__(
        self,
        *,
        pcm_runner: Callable[..., None] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._pcm_runner = pcm_runner or default_ffmpeg_pcm_runner
        self._logger = logger or _LOGGER
        self._lock = threading.Lock()
        self._recording = False
        self._session_id = ""
        self._stop_event = threading.Event()
        self._cancel_event = threading.Event()
        self._manual_stop = False
        self._thread: threading.Thread | None = None

    def is_recording(self) -> bool:
        with self._lock:
            return self._recording

    def start(
        self,
        session_id: str,
        *,
        max_record_sec: float = 20.0,
        vad_enabled: bool = True,
        vad_silence_ms: int = 1400,
        vad_initial_timeout_ms: int = 8000,
        mic_device: str = ":default",
        on_progress: Callable[[str, int, int, bool], None] | None = None,
        on_complete: Callable[[str, bytes | None, str | None, bool], None],
    ) -> bool:
        with self._lock:
            if self._recording:
                return False
            self._recording = True
            self._session_id = session_id
            self._stop_event = threading.Event()
            self._cancel_event = threading.Event()
            self._manual_stop = False
            stop_ev = self._stop_event
            cancel_ev = self._cancel_event
            worker = threading.Thread(
                target=self._run,
                args=(
                    session_id,
                    stop_ev,
                    cancel_ev,
                    max(1.0, float(max_record_sec)),
                    bool(vad_enabled),
                    max(200, int(vad_silence_ms)),
                    max(500, int(vad_initial_timeout_ms)),
                    mic_device or ":default",
                    on_progress,
                    on_complete,
                ),
                name=f"turing-ha-mic-{session_id}",
                daemon=True,
            )
            self._thread = worker
        worker.start()
        return True

    def stop(self) -> bool:
        with self._lock:
            if not self._recording:
                return False
            self._manual_stop = True
            self._stop_event.set()
            return True

    def cancel(self) -> bool:
        with self._lock:
            if not self._recording:
                return False
            self._cancel_event.set()
            self._stop_event.set()
            return True

    def shutdown(self, timeout: float = 2.0) -> None:
        with self._lock:
            self._cancel_event.set()
            self._stop_event.set()
            worker = self._thread
        if worker is not None and worker.is_alive():
            worker.join(timeout=timeout)

    def _run(
        self,
        session_id: str,
        stop_event: threading.Event,
        cancel_event: threading.Event,
        max_record_sec: float,
        vad_enabled: bool,
        vad_silence_ms: int,
        vad_initial_timeout_ms: int,
        mic_device: str,
        on_progress: Callable[[str, int, int, bool], None] | None,
        on_complete: Callable[[str, bytes | None, str | None, bool], None],
    ) -> None:
        max_pcm_bytes = max(MIN_PCM_BYTES, int(max_record_sec * PCM_SAMPLE_RATE * 2))
        pcm_buf = bytearray()
        total_ms = 0
        silence_ms = 0
        speech_detected = False
        timed_out_no_speech = False
        error_msg: str | None = None

        def on_chunk(chunk: bytes) -> bool:
            nonlocal total_ms, silence_ms, speech_detected, timed_out_no_speech
            if stop_event.is_set() or cancel_event.is_set():
                return False
            remaining = max_pcm_bytes - len(pcm_buf)
            if remaining <= 0:
                return False
            piece = chunk[:remaining]
            pcm_buf.extend(piece)
            chunk_ms = max(1, int(round((len(piece) / 2) * 1000.0 / PCM_SAMPLE_RATE)))
            total_ms += chunk_ms
            rms = compute_pcm_rms(piece)
            level = rms_to_level(rms)

            if vad_enabled:
                if rms >= VAD_SPEECH_RMS:
                    speech_detected = True
                    silence_ms = 0
                elif speech_detected:
                    if rms < VAD_SILENCE_RMS:
                        silence_ms += chunk_ms
                    else:
                        silence_ms = 0
            elif rms >= VAD_SPEECH_RMS:
                speech_detected = True

            if on_progress is not None:
                try:
                    on_progress(session_id, level, total_ms, speech_detected)
                except Exception:
                    pass

            if len(pcm_buf) >= max_pcm_bytes:
                return False
            if vad_enabled and speech_detected and silence_ms >= vad_silence_ms:
                return False
            if vad_enabled and (not speech_detected) and total_ms >= vad_initial_timeout_ms:
                timed_out_no_speech = True
                return False
            return True

        try:
            if self._pcm_runner is default_ffmpeg_pcm_runner:
                self._pcm_runner(stop_event, on_chunk, mic_device=mic_device)
            else:
                self._pcm_runner(stop_event, on_chunk)
        except Exception as exc:
            error_msg = f"Mac 录音失败: {exc}"
        finally:
            with self._lock:
                manual_stop = self._manual_stop
                if self._session_id == session_id:
                    self._recording = False
                    self._manual_stop = False

        if cancel_event.is_set():
            on_complete(session_id, None, None, True)
            return
        if error_msg:
            self._logger.warning("Mac mic session %s failed: %s", session_id, error_msg)
            on_complete(session_id, None, error_msg, False)
            return
        if timed_out_no_speech and not manual_stop:
            on_complete(session_id, None, "未检测到说话声音（已超时）", False)
            return
        if len(pcm_buf) < MIN_PCM_BYTES:
            on_complete(session_id, None, "录音过短或未检测到麦克风输入", False)
            return
        wav_bytes = build_wav_16k_mono(bytes(pcm_buf))
        on_complete(session_id, wav_bytes, None, False)
