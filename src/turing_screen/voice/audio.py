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
from typing import Callable

from .ha_client import MAX_TTS_AUDIO_BYTES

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
