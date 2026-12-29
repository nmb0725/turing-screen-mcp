"""Orchestration layer combining HA voice client, Mac mic, afplay, cache, and screen overlay."""

from __future__ import annotations

import logging
import secrets
import threading
import time
from typing import Any, Callable

from ..renderer.config import HaApiConfig, HaVoiceConfig
from .audio import (
    MacAudioPlayer,
    MacMicRecorder,
    TTSAudioCache,
    find_afplay_bin,
    find_ffmpeg_bin,
)
from .ha_client import HaVoiceClient

_LOGGER = logging.getLogger(__name__)
_BUSY_STATES = frozenset({"recording", "transcribing", "thinking", "synthesizing"})


class HaVoiceService:
    """Single-session Home Assistant voice workflow coordinator."""

    def __init__(
        self,
        ha_cfg: HaApiConfig,
        voice_cfg: HaVoiceConfig,
        *,
        client: HaVoiceClient | None = None,
        player: MacAudioPlayer | None = None,
        recorder: MacMicRecorder | None = None,
        cache: TTSAudioCache | None = None,
        on_overlay_update: Callable[..., None] | None = None,
        on_overlay_clear: Callable[[], None] | None = None,
        remote_audio_ttl_sec: float = 6.0,
        logger: logging.Logger | None = None,
    ) -> None:
        self.ha_cfg = ha_cfg
        self.voice_cfg = voice_cfg
        self._logger = logger or _LOGGER
        self._client = client or HaVoiceClient(ha_cfg, voice_cfg)
        self._player = player or MacAudioPlayer(logger=self._logger)
        self._recorder = recorder or MacMicRecorder(logger=self._logger)
        self._cache = cache or TTSAudioCache()
        self._on_overlay_update = on_overlay_update
        self._on_overlay_clear = on_overlay_clear
        self._remote_audio_ttl_sec = max(1.0, float(remote_audio_ttl_sec))

        self._lock = threading.Lock()
        self._remote_audio_last_seen = 0.0
        self._seq = 1
        self._counter = 0
        self._state = "idle"
        self._target = "ha"
        self._stt_text = ""
        self._session_id = ""
        self._level = 0
        self._elapsed_ms = 0
        self._speech_detected = False
        self._query = ""
        self._reply = ""
        self._response_type = ""
        self._clip_id = ""
        self._clip_url = ""
        self._audio_played = False
        self._error = ""
        self._updated_at = 0.0

    def _next_session_id(self) -> str:
        with self._lock:
            self._counter += 1
            return f"voice_{self._counter}_{secrets.token_hex(3)}"

    def _is_active_session(self, session_id: str) -> bool:
        with self._lock:
            return self._session_id == session_id

    def _snapshot_session_locked(self) -> dict[str, Any]:
        return {
            "state": self._state,
            "target": self._target,
            "stt_text": self._stt_text,
            "session_id": self._session_id,
            "level": self._level,
            "elapsed_ms": self._elapsed_ms,
            "speech_detected": self._speech_detected,
            "query": self._query,
            "reply": self._reply,
            "response_type": self._response_type,
            "clip_id": self._clip_id,
            "clip_url": self._clip_url,
            "audio_played": self._audio_played,
            "error": self._error,
            "updated_at": round(self._updated_at, 3),
        }

    def get_seq(self) -> int:
        with self._lock:
            return self._seq

    def _snapshot_session(self) -> dict[str, Any]:
        with self._lock:
            return self._snapshot_session_locked()

    def _emit_overlay(
        self,
        title: str,
        body: str,
        *,
        level: str = "info",
        duration_sec: float | None = None,
        sub_tag: str = "",
        meta_text: str = "",
        right_value: str = "",
        right_label: str = "",
        show_progress_bar: bool = True,
        show_overlay: bool | None = None,
    ) -> None:
        allow = self.voice_cfg.auto_overlay if show_overlay is None else bool(show_overlay)
        if not allow or self._on_overlay_update is None:
            return
        try:
            self._on_overlay_update(
                title,
                body,
                level=level,
                duration_sec=duration_sec,
                source_badge="HA 语音",
                sub_tag=sub_tag,
                meta_text=meta_text,
                right_value=right_value,
                right_label=right_label,
                show_progress_bar=show_progress_bar,
                notice_key="ha_voice:session",
            )
        except Exception:
            self._logger.warning("Failed to update HA voice overlay", exc_info=True)

    def _clear_overlay(self) -> None:
        if self._on_overlay_clear is None:
            return
        try:
            self._on_overlay_clear()
        except Exception:
            self._logger.warning("Failed to clear HA voice overlay", exc_info=True)

    def note_remote_audio_heartbeat(
        self,
        active: bool,
        *,
        now_mono: float | None = None,
    ) -> None:
        """Record whether a remote browser/phone client is actively playing TTS clips."""
        now = time.monotonic() if now_mono is None else float(now_mono)
        with self._lock:
            self._remote_audio_last_seen = now if active else 0.0

    def has_active_remote_audio(self, *, now_mono: float | None = None) -> bool:
        now = time.monotonic() if now_mono is None else float(now_mono)
        with self._lock:
            seen = self._remote_audio_last_seen
        return seen > 0.0 and (now - seen) < self._remote_audio_ttl_sec

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            seq = self._seq
            session = self._snapshot_session_locked()
        return {
            "seq": seq,
            "enabled": bool(self.voice_cfg.enabled),
            "ha_configured": self._client.is_configured(),
            "assist_agent_id": self.voice_cfg.assist_agent_id,
            "mac_play": bool(self.voice_cfg.mac_play),
            "remote_audio_active": self.has_active_remote_audio(),
            "auto_overlay": bool(self.voice_cfg.auto_overlay),
            "reply_duration_sec": float(self.voice_cfg.reply_duration_sec),
            "ffmpeg_available": bool(find_ffmpeg_bin()),
            "afplay_available": bool(find_afplay_bin()),
            "recording": self._recorder.is_recording(),
            "playing": self._player.is_playing(),
            "session": session,
        }

    def transcribe_wav(
        self,
        wav_bytes: bytes,
        *,
        language: str | None = None,
    ) -> dict[str, Any]:
        """Transcribe WAV bytes via the configured HA STT engine."""
        if not wav_bytes:
            return {"ok": False, "text": "", "error": "音频内容为空"}
        if not self._client.is_configured():
            return {"ok": False, "text": "", "error": "Home Assistant API 未配置"}
        stt_res = self._client.transcribe_stt(wav_bytes, language=language)
        return {
            "ok": bool(stt_res.ok and stt_res.text),
            "text": stt_res.text,
            "engine_id": stt_res.engine_id,
            "language": stt_res.language,
            "error": stt_res.error or ("" if stt_res.text else "未识别到有效文字"),
        }

    def get_clip(self, clip_id: str) -> tuple[bytes, str, str] | None:
        return self._cache.get(clip_id)

    def ask_text(
        self,
        text: str,
        *,
        language: str | None = None,
        agent_id: str | None = None,
        play_audio: bool | None = None,
        show_overlay: bool | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        clean_text = str(text or "").strip()
        if not clean_text:
            return {"ok": False, "error": "输入文本为空", "session": self._snapshot_session()}
        if not self._client.is_configured():
            return {
                "ok": False,
                "error": "Home Assistant API 未配置（请检查 config.yaml 中 ha_api）",
                "session": self._snapshot_session(),
            }

        sid = session_id or self._next_session_id()
        with self._lock:
            if session_id is not None and self._session_id != session_id:
                return {"ok": False, "cancelled": True, "session_id": sid, "session": self._snapshot_session_locked()}
            self._session_id = sid
            self._state = "thinking"
            self._target = "ha"
            self._level = 0
            if session_id is None:
                self._elapsed_ms = 0
                self._speech_detected = False
                self._stt_text = ""
            self._query = clean_text
            self._reply = ""
            self._response_type = ""
            self._clip_id = ""
            self._clip_url = ""
            self._audio_played = False
            self._error = ""
            self._updated_at = time.time()
            self._seq += 1

        self._emit_overlay(
            clean_text,
            "正在请求 Home Assistant Assist…",
            level="info",
            sub_tag="思考中",
            duration_sec=max(10.0, float(self.voice_cfg.assist_timeout_sec)),
            show_progress_bar=False,
            show_overlay=show_overlay,
        )

        assist_res = self._client.ask_assist(clean_text, language=language, agent_id=agent_id)
        if not self._is_active_session(sid):
            return {"ok": False, "cancelled": True, "session_id": sid, "session": self._snapshot_session()}

        if not assist_res.ok:
            err = assist_res.error or "HA Assist 请求失败"
            with self._lock:
                if self._session_id == sid:
                    self._state = "error"
                    self._error = err
                    self._updated_at = time.time()
                    self._seq += 1
            self._emit_overlay(
                "语音问答失败",
                err,
                level="alert",
                sub_tag="异常",
                meta_text=clean_text,
                duration_sec=8.0,
                show_progress_bar=True,
                show_overlay=show_overlay,
            )
            return {
                "ok": False,
                "session_id": sid,
                "query": clean_text,
                "error": err,
                "assist": {
                    "ok": False,
                    "reply": "",
                    "response_type": assist_res.response_type,
                    "agent_id": assist_res.agent_id,
                    "error": err,
                },
                "session": self._snapshot_session(),
            }

        has_tts = bool((self.voice_cfg.tts_engine_id or "").strip())
        with self._lock:
            if self._session_id != sid:
                return {"ok": False, "cancelled": True, "session_id": sid, "session": self._snapshot_session_locked()}
            self._state = "synthesizing" if has_tts else "done"
            self._reply = assist_res.reply
            self._response_type = assist_res.response_type
            self._error = ""
            self._updated_at = time.time()
            self._seq += 1

        # Emit the final-layout green card once immediately so font size & progress bar never jump after TTS.
        self._emit_overlay(
            clean_text,
            assist_res.reply,
            level="ok",
            sub_tag="已回复",
            duration_sec=float(self.voice_cfg.reply_duration_sec),
            show_progress_bar=True,
            show_overlay=show_overlay,
        )

        tts_payload: dict[str, Any] = {
            "ok": False,
            "engine_id": self.voice_cfg.tts_engine_id,
            "content_type": "",
            "clip_id": "",
            "clip_url": "",
            "error": "",
        }
        audio_played = False
        clip_id = ""
        clip_url = ""

        if has_tts:
            tts_res = self._client.synthesize_tts(assist_res.reply, language=language)
            if not self._is_active_session(sid):
                return {"ok": False, "cancelled": True, "session_id": sid, "session": self._snapshot_session()}
            tts_payload["ok"] = tts_res.ok
            tts_payload["engine_id"] = tts_res.engine_id
            tts_payload["content_type"] = tts_res.content_type
            tts_payload["error"] = tts_res.error
            if tts_res.ok and tts_res.audio_bytes:
                try:
                    clip_id = self._cache.put(tts_res.audio_bytes, tts_res.content_type, tts_res.ext)
                    clip_url = f"/api/voice/clips/{clip_id}"
                    tts_payload["clip_id"] = clip_id
                    tts_payload["clip_url"] = clip_url
                except ValueError as exc:
                    tts_payload["error"] = str(exc)

                eff_play = self.voice_cfg.mac_play if play_audio is None else bool(play_audio)
                if play_audio is None and eff_play and self.has_active_remote_audio():
                    eff_play = False
                if eff_play:
                    def _on_play_done(target_sid: str = sid) -> None:
                        with self._lock:
                            if self._session_id == target_sid and self._state == "playing":
                                self._state = "done"
                                self._updated_at = time.time()
                                self._seq += 1

                    audio_played = self._player.play(
                        tts_res.audio_bytes,
                        tts_res.ext,
                        on_finished=_on_play_done,
                    )

        with self._lock:
            if self._session_id != sid:
                return {"ok": False, "cancelled": True, "session_id": sid, "session": self._snapshot_session_locked()}
            self._clip_id = clip_id
            self._clip_url = clip_url
            self._audio_played = audio_played
            self._state = "playing" if audio_played else "done"
            self._updated_at = time.time()
            self._seq += 1

        if has_tts and not tts_payload["ok"] and tts_payload["error"]:
            self._emit_overlay(
                clean_text,
                assist_res.reply,
                level="ok",
                sub_tag="已回复",
                meta_text=f"TTS 失败：{tts_payload['error']}",
                duration_sec=float(self.voice_cfg.reply_duration_sec),
                show_progress_bar=True,
                show_overlay=show_overlay,
            )

        return {
            "ok": True,
            "session_id": sid,
            "query": clean_text,
            "assist": {
                "ok": True,
                "reply": assist_res.reply,
                "response_type": assist_res.response_type,
                "agent_id": assist_res.agent_id,
            },
            "tts": tts_payload,
            "audio_played": audio_played,
            "session": self._snapshot_session(),
        }

    def process_audio(
        self,
        wav_bytes: bytes,
        *,
        language: str | None = None,
        agent_id: str | None = None,
        play_audio: bool | None = None,
        show_overlay: bool | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        if not wav_bytes:
            return {"ok": False, "error": "音频内容为空", "session": self._snapshot_session()}
        if not self._client.is_configured():
            return {
                "ok": False,
                "error": "Home Assistant API 未配置（请检查 config.yaml 中 ha_api）",
                "session": self._snapshot_session(),
            }

        sid = session_id or self._next_session_id()
        with self._lock:
            if session_id is not None and self._session_id != session_id:
                return {"ok": False, "cancelled": True, "session_id": sid, "session": self._snapshot_session_locked()}
            self._session_id = sid
            self._state = "transcribing"
            self._target = "ha"
            self._level = 0
            if session_id is None:
                self._elapsed_ms = 0
                self._speech_detected = False
            self._stt_text = ""
            self._error = ""
            self._updated_at = time.time()
            self._seq += 1

        self._emit_overlay(
            "正在识别语音…",
            "已发送至 Home Assistant STT",
            level="info",
            sub_tag="识别中",
            duration_sec=max(10.0, float(self.voice_cfg.stt_timeout_sec)),
            show_progress_bar=False,
            show_overlay=show_overlay,
        )

        stt_res = self._client.transcribe_stt(wav_bytes, language=language)
        if not self._is_active_session(sid):
            return {"ok": False, "cancelled": True, "session_id": sid, "session": self._snapshot_session()}

        stt_payload = {
            "ok": stt_res.ok,
            "text": stt_res.text,
            "engine_id": stt_res.engine_id,
            "language": stt_res.language,
            "error": stt_res.error,
        }
        if not stt_res.ok or not stt_res.text:
            err = stt_res.error or "未识别到有效语音内容"
            with self._lock:
                if self._session_id == sid:
                    self._state = "error"
                    self._error = err
                    self._updated_at = time.time()
                    self._seq += 1
            self._emit_overlay(
                "未识别到语音",
                err,
                level="warn",
                sub_tag="未识别",
                duration_sec=6.0,
                show_progress_bar=True,
                show_overlay=show_overlay,
            )
            return {
                "ok": False,
                "session_id": sid,
                "error": err,
                "stt": stt_payload,
                "session": self._snapshot_session(),
            }

        with self._lock:
            if self._session_id == sid:
                self._stt_text = stt_res.text
                self._updated_at = time.time()
                self._seq += 1

        result = self.ask_text(
            stt_res.text,
            language=language,
            agent_id=agent_id,
            play_audio=play_audio,
            show_overlay=show_overlay,
            session_id=sid,
        )
        result["stt"] = stt_payload
        return result

    def speak_text(
        self,
        text: str,
        *,
        language: str | None = None,
        play_audio: bool | None = None,
        show_overlay: bool | None = None,
    ) -> dict[str, Any]:
        clean_text = str(text or "").strip()
        if not clean_text:
            return {"ok": False, "error": "播报文本为空", "session": self._snapshot_session()}
        if not self._client.is_configured():
            return {
                "ok": False,
                "error": "Home Assistant API 未配置（请检查 config.yaml 中 ha_api）",
                "session": self._snapshot_session(),
            }

        sid = self._next_session_id()
        with self._lock:
            self._session_id = sid
            self._state = "synthesizing"
            self._target = "ha"
            self._stt_text = ""
            self._query = ""
            self._reply = clean_text
            self._clip_id = ""
            self._clip_url = ""
            self._audio_played = False
            self._error = ""
            self._updated_at = time.time()
            self._seq += 1

        tts_res = self._client.synthesize_tts(clean_text, language=language)
        if not self._is_active_session(sid):
            return {"ok": False, "cancelled": True, "session_id": sid, "session": self._snapshot_session()}

        clip_id = ""
        clip_url = ""
        audio_played = False
        err = tts_res.error
        if tts_res.ok and tts_res.audio_bytes:
            try:
                clip_id = self._cache.put(tts_res.audio_bytes, tts_res.content_type, tts_res.ext)
                clip_url = f"/api/voice/clips/{clip_id}"
            except ValueError as exc:
                err = str(exc)

            eff_play = self.voice_cfg.mac_play if play_audio is None else bool(play_audio)
            if play_audio is None and eff_play and self.has_active_remote_audio():
                eff_play = False
            if eff_play:
                def _on_play_done(target_sid: str = sid) -> None:
                    with self._lock:
                        if self._session_id == target_sid and self._state == "playing":
                            self._state = "done"
                            self._updated_at = time.time()
                            self._seq += 1

                audio_played = self._player.play(
                    tts_res.audio_bytes,
                    tts_res.ext,
                    on_finished=_on_play_done,
                )

        with self._lock:
            if self._session_id != sid:
                return {"ok": False, "cancelled": True, "session_id": sid, "session": self._snapshot_session_locked()}
            self._clip_id = clip_id
            self._clip_url = clip_url
            self._audio_played = audio_played
            self._error = "" if tts_res.ok else (err or "TTS 合成失败")
            self._state = ("playing" if audio_played else "done") if tts_res.ok else "error"
            self._updated_at = time.time()
            self._seq += 1

        if tts_res.ok:
            self._emit_overlay(
                "语音播报",
                clean_text,
                level="ok",
                sub_tag="播报中" if audio_played else "已合成",
                duration_sec=float(self.voice_cfg.reply_duration_sec),
                show_progress_bar=True,
                show_overlay=show_overlay,
            )
        else:
            self._emit_overlay(
                "语音播报失败",
                err or "TTS 合成失败",
                level="alert",
                sub_tag="异常",
                duration_sec=6.0,
                show_progress_bar=True,
                show_overlay=show_overlay,
            )

        return {
            "ok": tts_res.ok,
            "session_id": sid,
            "text": clean_text,
            "tts": {
                "ok": tts_res.ok,
                "engine_id": tts_res.engine_id,
                "content_type": tts_res.content_type,
                "clip_id": clip_id,
                "clip_url": clip_url,
                "error": err,
            },
            "audio_played": audio_played,
            "error": "" if tts_res.ok else (err or "TTS 合成失败"),
            "session": self._snapshot_session(),
        }

    def start_mic(self) -> dict[str, Any]:
        if not self._client.is_configured():
            return {
                "ok": False,
                "action": "not_configured",
                "error": "Home Assistant API 未配置（请检查 config.yaml 中 ha_api）",
                "session": self._snapshot_session(),
            }

        with self._lock:
            if self._state in _BUSY_STATES or self._recorder.is_recording():
                return {
                    "ok": False,
                    "action": "busy",
                    "error": "正在处理语音，请稍候",
                    "session": self._snapshot_session_locked(),
                }
            self._counter += 1
            sid = f"voice_{self._counter}_{secrets.token_hex(3)}"
            self._session_id = sid
            self._state = "recording"
            self._target = "ha"
            self._stt_text = ""
            self._level = 0
            self._elapsed_ms = 0
            self._speech_detected = False
            self._query = ""
            self._reply = ""
            self._response_type = ""
            self._clip_id = ""
            self._clip_url = ""
            self._audio_played = False
            self._error = ""
            self._updated_at = time.time()
            self._seq += 1

        # Stop any active playback before opening the mic so it won't capture speaker tail.
        self._player.stop()

        self._emit_overlay(
            "正在聆听…",
            "再按一次结束并发送" if self.voice_cfg.vad_enabled else "再按一次结束录音",
            level="info",
            sub_tag="聆听中",
            right_value="REC",
            right_label="录音中",
            duration_sec=float(self.voice_cfg.max_record_sec) + 5.0,
            show_progress_bar=False,
        )

        def _on_progress(target_sid: str, level: int, elapsed_ms: int, speech_detected: bool) -> None:
            # Update in-memory state only; never refresh USB screen on 100 ms PCM chunks.
            with self._lock:
                if self._session_id != target_sid or self._state != "recording":
                    return
                self._level = level
                self._elapsed_ms = elapsed_ms
                self._speech_detected = speech_detected
                self._updated_at = time.time()

        def _on_complete(
            target_sid: str,
            wav_bytes: bytes | None,
            err: str | None,
            cancelled: bool,
        ) -> None:
            if cancelled or not self._is_active_session(target_sid):
                return
            if err or not wav_bytes:
                message = err or "未录到有效音频"
                with self._lock:
                    if self._session_id == target_sid:
                        self._state = "error"
                        self._level = 0
                        self._error = message
                        self._updated_at = time.time()
                        self._seq += 1
                self._emit_overlay(
                    "录音失败",
                    message,
                    level="warn",
                    sub_tag="录音异常",
                    duration_sec=6.0,
                    show_progress_bar=True,
                )
                return
            self.process_audio(wav_bytes, session_id=target_sid)

        started = self._recorder.start(
            sid,
            max_record_sec=float(self.voice_cfg.max_record_sec),
            vad_enabled=bool(self.voice_cfg.vad_enabled),
            vad_silence_ms=int(self.voice_cfg.vad_silence_ms),
            vad_initial_timeout_ms=int(self.voice_cfg.vad_initial_timeout_ms),
            mic_device=self.voice_cfg.mic_device,
            on_progress=_on_progress,
            on_complete=_on_complete,
        )
        if not started:
            with self._lock:
                if self._session_id == sid:
                    self._state = "idle"
                    self._updated_at = time.time()
                    self._seq += 1
            self._clear_overlay()
            return {
                "ok": False,
                "action": "busy",
                "error": "麦克风已在录音中",
                "session": self._snapshot_session(),
            }
        return {
            "ok": True,
            "action": "recording_started",
            "session_id": sid,
            "session": self._snapshot_session(),
        }

    def start_mic_custom(
        self,
        *,
        target: str,
        on_audio: Callable[[bytes], dict[str, Any]],
    ) -> dict[str, Any]:
        """Record from the shared Mac mic and dispatch WAV bytes to a custom callback."""
        clean_target = (target or "custom").strip().lower()
        with self._lock:
            if self._state in _BUSY_STATES or self._recorder.is_recording():
                return {
                    "ok": False,
                    "action": "busy",
                    "error": "正在处理语音，请稍候",
                    "session": self._snapshot_session_locked(),
                }
            self._counter += 1
            sid = f"voice_{self._counter}_{secrets.token_hex(3)}"
            self._session_id = sid
            self._state = "recording"
            self._target = clean_target
            self._stt_text = ""
            self._level = 0
            self._elapsed_ms = 0
            self._speech_detected = False
            self._query = ""
            self._reply = ""
            self._response_type = ""
            self._clip_id = ""
            self._clip_url = ""
            self._audio_played = False
            self._error = ""
            self._updated_at = time.time()
            self._seq += 1

        self._player.stop()

        def _on_progress(target_sid: str, level: int, elapsed_ms: int, speech_detected: bool) -> None:
            with self._lock:
                if self._session_id != target_sid or self._state != "recording":
                    return
                self._level = level
                self._elapsed_ms = elapsed_ms
                self._speech_detected = speech_detected
                self._updated_at = time.time()

        def _on_complete(
            target_sid: str,
            wav_bytes: bytes | None,
            err: str | None,
            cancelled: bool,
        ) -> None:
            if cancelled or not self._is_active_session(target_sid):
                return
            if err or not wav_bytes:
                message = err or "未录到有效音频"
                with self._lock:
                    if self._session_id == target_sid:
                        self._state = "error"
                        self._level = 0
                        self._error = message
                        self._updated_at = time.time()
                        self._seq += 1
                return
            with self._lock:
                if self._session_id != target_sid:
                    return
                self._state = "transcribing"
                self._level = 0
                self._updated_at = time.time()
                self._seq += 1
            try:
                res = on_audio(wav_bytes)
            except Exception as exc:
                self._logger.warning("Custom mic handler failed (%s): %s", clean_target, exc)
                with self._lock:
                    if self._session_id == target_sid:
                        self._state = "error"
                        self._error = f"语音处理失败: {exc}"
                        self._updated_at = time.time()
                        self._seq += 1
                return
            text = str((res or {}).get("text") or "").strip()
            ok = bool((res or {}).get("ok") and text)
            with self._lock:
                if self._session_id != target_sid:
                    return
                if ok:
                    self._state = "done"
                    self._stt_text = text
                    self._error = ""
                else:
                    self._state = "error"
                    self._error = str((res or {}).get("error") or "未识别到语音文字")
                self._updated_at = time.time()
                self._seq += 1

        started = self._recorder.start(
            sid,
            max_record_sec=float(self.voice_cfg.max_record_sec),
            vad_enabled=bool(self.voice_cfg.vad_enabled),
            vad_silence_ms=int(self.voice_cfg.vad_silence_ms),
            vad_initial_timeout_ms=int(self.voice_cfg.vad_initial_timeout_ms),
            mic_device=self.voice_cfg.mic_device,
            on_progress=_on_progress,
            on_complete=_on_complete,
        )
        if not started:
            with self._lock:
                if self._session_id == sid:
                    self._state = "idle"
                    self._updated_at = time.time()
                    self._seq += 1
            return {
                "ok": False,
                "action": "busy",
                "error": "麦克风已在录音中",
                "session": self._snapshot_session(),
            }
        return {
            "ok": True,
            "action": "recording_started",
            "session_id": sid,
            "session": self._snapshot_session(),
        }

    def stop_mic(self) -> dict[str, Any]:
        with self._lock:
            cur_state = self._state
        if cur_state == "recording" or self._recorder.is_recording():
            self._recorder.stop()
            return {
                "ok": True,
                "action": "recording_stopping",
                "session": self._snapshot_session(),
            }
        if cur_state == "playing" or self._player.is_playing():
            self._player.stop()
            with self._lock:
                if self._state == "playing":
                    self._state = "done"
                    self._updated_at = time.time()
                    self._seq += 1
            return {
                "ok": True,
                "action": "playback_stopped",
                "session": self._snapshot_session(),
            }
        return {
            "ok": True,
            "action": "idle",
            "session": self._snapshot_session(),
        }

    def toggle_mic(self) -> dict[str, Any]:
        with self._lock:
            cur_state = self._state
        if cur_state == "recording" or self._recorder.is_recording():
            return self.stop_mic()
        if cur_state == "playing" or self._player.is_playing():
            return self.stop_mic()
        if cur_state in ("transcribing", "thinking", "synthesizing"):
            return {
                "ok": True,
                "action": "busy",
                "session": self._snapshot_session(),
            }
        return self.start_mic()

    def cancel(self) -> dict[str, Any]:
        with self._lock:
            self._session_id = ""
            self._state = "idle"
            self._target = "ha"
            self._stt_text = ""
            self._level = 0
            self._elapsed_ms = 0
            self._speech_detected = False
            self._error = ""
            self._updated_at = time.time()
            self._seq += 1
        self._recorder.cancel()
        self._player.stop()
        self._clear_overlay()
        return {
            "ok": True,
            "action": "cancelled",
            "session": self._snapshot_session(),
        }

    def shutdown(self) -> None:
        self._recorder.shutdown(timeout=2.0)
        self._player.stop()
        self._client.close()
