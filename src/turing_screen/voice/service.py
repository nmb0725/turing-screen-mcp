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
    normalize_tts_audio,
)
from .ha_client import HaVoiceClient
from .xiaoai import XiaoaiSpeakerConfig, speak_on_xiaoai_speaker, stop_xiaoai_speaker

_LOGGER = logging.getLogger(__name__)
_BUSY_STATES = frozenset({"recording", "transcribing", "thinking", "synthesizing"})
_VALID_OUTPUT_MODES = frozenset({"mac", "xiaoai", "off"})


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
        xiaoai_cfg: XiaoaiSpeakerConfig | None = None,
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
        self._xiaoai_cfg = xiaoai_cfg or XiaoaiSpeakerConfig()
        self._on_overlay_update = on_overlay_update
        self._on_overlay_clear = on_overlay_clear
        self._remote_audio_ttl_sec = max(1.0, float(remote_audio_ttl_sec))

        self._lock = threading.Lock()
        self._remote_audio_last_seen = 0.0
        self._xiaoai_active_until = 0.0
        self._xiaoai_mode = ""
        self._session_output_mode: str | None = None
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

    def _xiaoai_configured(self) -> bool:
        return self._xiaoai_cfg.is_configured()

    def _xiaoai_label(self) -> str:
        return self._xiaoai_cfg.display_label()

    def _is_xiaoai_active(self) -> bool:
        with self._lock:
            return time.monotonic() < self._xiaoai_active_until

    def _set_xiaoai_active(self, est_sec: float) -> None:
        with self._lock:
            self._xiaoai_active_until = time.monotonic() + max(1.0, float(est_sec))

    def _stop_xiaoai_quietly(self, *, force: bool = False) -> bool:
        if not self._xiaoai_configured() or not self._client.is_configured():
            return False
        with self._lock:
            active = time.monotonic() < self._xiaoai_active_until
            if not force and not active:
                return False
            self._xiaoai_active_until = 0.0
        return stop_xiaoai_speaker(self._client, self._xiaoai_cfg, logger=self._logger)

    def _resolve_output_mode(
        self,
        output_mode: str | None = None,
        *,
        play_audio: bool | None = None,
    ) -> tuple[str, bool]:
        """Return (effective_mode, skip_local_tts_download_and_cache)."""
        raw_out = str(output_mode or "").strip().lower()
        if raw_out in _VALID_OUTPUT_MODES:
            return raw_out, raw_out in ("xiaoai", "off")
        if play_audio is not None:
            return ("mac" if play_audio else "off"), False
        cfg_mode = str(self.voice_cfg.output_mode or "").strip().lower()
        if cfg_mode in _VALID_OUTPUT_MODES:
            return cfg_mode, cfg_mode in ("xiaoai", "off")
        fallback = "mac" if self.voice_cfg.mac_play else "off"
        return fallback, fallback == "off"

    def _snapshot_session_locked(self) -> dict[str, Any]:
        eff_mode, _ = self._resolve_output_mode(self._session_output_mode)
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
            "output_mode": eff_mode,
            "xiaoai_mode": self._xiaoai_mode,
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
        xiaoai_playing = self._is_xiaoai_active()
        eff_mode, _ = self._resolve_output_mode()
        return {
            "seq": seq,
            "enabled": bool(self.voice_cfg.enabled),
            "ha_configured": self._client.is_configured(),
            "assist_agent_id": self.voice_cfg.assist_agent_id,
            "mac_play": bool(self.voice_cfg.mac_play),
            "output_mode": eff_mode,
            "xiaoai_configured": self._xiaoai_configured(),
            "xiaoai_label": self._xiaoai_label(),
            "xiaoai_playing": xiaoai_playing,
            "remote_audio_active": self.has_active_remote_audio(),
            "auto_overlay": bool(self.voice_cfg.auto_overlay),
            "reply_duration_sec": float(self.voice_cfg.reply_duration_sec),
            "ffmpeg_available": bool(find_ffmpeg_bin()),
            "afplay_available": bool(find_afplay_bin()),
            "recording": self._recorder.is_recording(),
            "playing": bool(self._player.is_playing() or xiaoai_playing),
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
        output_mode: str | None = None,
        show_overlay: bool | None = None,
        session_id: str | None = None,
        skip_tts: bool = False,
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

        eff_mode, skip_local_tts = self._resolve_output_mode(output_mode, play_audio=play_audio)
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
            self._xiaoai_mode = ""
            self._session_output_mode = eff_mode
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
            updated_error = False
            with self._lock:
                if self._session_id == sid:
                    self._state = "error"
                    self._error = err
                    self._updated_at = time.time()
                    self._seq += 1
                    updated_error = True
            if updated_error:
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

        use_xiaoai = (not skip_tts) and eff_mode == "xiaoai"
        has_tts = (not skip_tts) and (
            use_xiaoai or ((not skip_local_tts) and bool((self.voice_cfg.tts_engine_id or "").strip()))
        )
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
        overlay_meta = f"播报：{self._xiaoai_label()}" if use_xiaoai else ""
        self._emit_overlay(
            clean_text,
            assist_res.reply,
            level="ok",
            sub_tag="已回复",
            meta_text=overlay_meta,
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
        xiaoai_mode = ""
        xiaoai_est_sec = 0.0
        play_finished = threading.Event()

        if use_xiaoai:
            xres = speak_on_xiaoai_speaker(
                self._client,
                self._xiaoai_cfg,
                assist_res.reply,
                tts_engine_id=self.voice_cfg.tts_engine_id,
                tts_timeout_sec=float(self.voice_cfg.tts_timeout_sec),
                cancel_check=lambda: not self._is_active_session(sid),
                logger=self._logger,
            )
            if xres.get("cancelled") or not self._is_active_session(sid):
                if xres.get("audio_played") and not self._is_xiaoai_active():
                    stop_xiaoai_speaker(self._client, self._xiaoai_cfg, logger=self._logger)
                return {"ok": False, "cancelled": True, "session_id": sid, "session": self._snapshot_session()}
            xiaoai_mode = str(xres.get("xiaoai_mode") or "")
            tts_payload["ok"] = bool(xres.get("tts_ok"))
            tts_payload["error"] = str(xres.get("tts_error") or "")
            tts_payload["xiaoai_mode"] = xiaoai_mode
            audio_played = bool(xres.get("audio_played"))
            if audio_played:
                xiaoai_est_sec = float(xres.get("xiaoai_est_sec") or 5.0)
        elif has_tts:
            tts_res = self._client.synthesize_tts(assist_res.reply, language=language)
            if not self._is_active_session(sid):
                return {"ok": False, "cancelled": True, "session_id": sid, "session": self._snapshot_session()}
            tts_payload["ok"] = tts_res.ok
            tts_payload["engine_id"] = tts_res.engine_id
            tts_payload["content_type"] = tts_res.content_type
            tts_payload["error"] = tts_res.error
            if tts_res.ok and tts_res.audio_bytes:
                norm_bytes, norm_ct, norm_ext = normalize_tts_audio(
                    tts_res.audio_bytes,
                    tts_res.content_type,
                    tts_res.ext,
                )
                tts_payload["content_type"] = norm_ct
                try:
                    clip_id = self._cache.put(norm_bytes, norm_ct, norm_ext)
                    clip_url = f"/api/voice/clips/{clip_id}"
                    tts_payload["clip_id"] = clip_id
                    tts_payload["clip_url"] = clip_url
                except ValueError as exc:
                    tts_payload["error"] = str(exc)

                eff_play = (eff_mode == "mac") if play_audio is None else bool(play_audio)
                if play_audio is None and eff_play and self.has_active_remote_audio():
                    eff_play = False
                if eff_play:
                    if not self._is_active_session(sid):
                        return {"ok": False, "cancelled": True, "session_id": sid, "session": self._snapshot_session()}

                    def _on_play_done(target_sid: str = sid) -> None:
                        play_finished.set()
                        with self._lock:
                            if self._session_id == target_sid and self._state == "playing":
                                self._state = "done"
                                self._updated_at = time.time()
                                self._seq += 1

                    audio_played = self._player.play(
                        norm_bytes,
                        norm_ext,
                        on_finished=_on_play_done,
                    )

        stale_mac_audio = False
        stale_xiaoai_audio = False
        cancelled_snap: dict[str, Any] | None = None
        with self._lock:
            if self._session_id != sid:
                stale_mac_audio = bool(audio_played and not use_xiaoai and self._state != "playing")
                stale_xiaoai_audio = bool(audio_played and use_xiaoai and time.monotonic() >= self._xiaoai_active_until)
                cancelled_snap = self._snapshot_session_locked()
            else:
                self._clip_id = clip_id
                self._clip_url = clip_url
                self._audio_played = audio_played
                self._xiaoai_mode = xiaoai_mode
                if use_xiaoai and audio_played:
                    self._xiaoai_active_until = time.monotonic() + max(1.0, xiaoai_est_sec)
                self._state = (
                    "playing"
                    if (audio_played and not use_xiaoai and not play_finished.is_set())
                    else "done"
                )
                self._updated_at = time.time()
                self._seq += 1

        if cancelled_snap is not None:
            if stale_mac_audio:
                self._player.stop()
            if stale_xiaoai_audio:
                stop_xiaoai_speaker(self._client, self._xiaoai_cfg, logger=self._logger)
            return {"ok": False, "cancelled": True, "session_id": sid, "session": cancelled_snap}

        if has_tts and not tts_payload["ok"] and tts_payload["error"] and self._is_active_session(sid):
            err_prefix = "小爱播报失败" if use_xiaoai else "TTS 失败"
            self._emit_overlay(
                clean_text,
                assist_res.reply,
                level="ok",
                sub_tag="已回复",
                meta_text=f"{err_prefix}：{tts_payload['error']}",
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
            "output_mode": eff_mode,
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
        output_mode: str | None = None,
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
            updated_error = False
            with self._lock:
                if self._session_id == sid:
                    self._state = "error"
                    self._error = err
                    self._updated_at = time.time()
                    self._seq += 1
                    updated_error = True
            if updated_error:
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
            output_mode=output_mode,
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
        output_mode: str | None = None,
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

        eff_mode, skip_local_tts = self._resolve_output_mode(output_mode, play_audio=play_audio)
        sid = self._next_session_id()
        with self._lock:
            self._session_id = sid
            self._state = "done" if (eff_mode == "off" and skip_local_tts) else "synthesizing"
            self._target = "ha"
            self._stt_text = ""
            self._query = ""
            self._reply = clean_text
            self._clip_id = ""
            self._clip_url = ""
            self._audio_played = False
            self._xiaoai_mode = ""
            self._session_output_mode = eff_mode
            self._error = ""
            self._updated_at = time.time()
            self._seq += 1

        if eff_mode == "xiaoai":
            xres = speak_on_xiaoai_speaker(
                self._client,
                self._xiaoai_cfg,
                clean_text,
                tts_engine_id=self.voice_cfg.tts_engine_id,
                tts_timeout_sec=float(self.voice_cfg.tts_timeout_sec),
                cancel_check=lambda: not self._is_active_session(sid),
                logger=self._logger,
            )
            if xres.get("cancelled") or not self._is_active_session(sid):
                if xres.get("audio_played") and not self._is_xiaoai_active():
                    stop_xiaoai_speaker(self._client, self._xiaoai_cfg, logger=self._logger)
                return {"ok": False, "cancelled": True, "session_id": sid, "session": self._snapshot_session()}
            ok = bool(xres.get("tts_ok"))
            err = str(xres.get("tts_error") or "")
            audio_played = bool(xres.get("audio_played"))
            xiaoai_mode = str(xres.get("xiaoai_mode") or "")
            xiaoai_est_sec = float(xres.get("xiaoai_est_sec") or 5.0)
            stale_xiaoai_audio = False
            cancelled_snap: dict[str, Any] | None = None
            with self._lock:
                if self._session_id != sid:
                    stale_xiaoai_audio = bool(audio_played and time.monotonic() >= self._xiaoai_active_until)
                    cancelled_snap = self._snapshot_session_locked()
                else:
                    self._audio_played = audio_played
                    self._xiaoai_mode = xiaoai_mode
                    if audio_played:
                        self._xiaoai_active_until = time.monotonic() + max(1.0, xiaoai_est_sec)
                    self._error = "" if ok else (err or "小爱音箱播报失败")
                    self._state = "done" if ok else "error"
                    self._updated_at = time.time()
                    self._seq += 1
            if cancelled_snap is not None:
                if stale_xiaoai_audio:
                    stop_xiaoai_speaker(self._client, self._xiaoai_cfg, logger=self._logger)
                return {"ok": False, "cancelled": True, "session_id": sid, "session": cancelled_snap}
            if self._is_active_session(sid):
                if ok:
                    self._emit_overlay(
                        "语音播报",
                        clean_text,
                        level="ok",
                        sub_tag=f"{self._xiaoai_label()} 播报",
                        duration_sec=float(self.voice_cfg.reply_duration_sec),
                        show_progress_bar=True,
                        show_overlay=show_overlay,
                    )
                else:
                    self._emit_overlay(
                        "语音播报失败",
                        err or "小爱音箱播报失败",
                        level="alert",
                        sub_tag="异常",
                        duration_sec=6.0,
                        show_progress_bar=True,
                        show_overlay=show_overlay,
                    )
            return {
                "ok": ok,
                "session_id": sid,
                "text": clean_text,
                "output_mode": eff_mode,
                "tts": {
                    "ok": ok,
                    "engine_id": self.voice_cfg.tts_engine_id,
                    "content_type": "",
                    "clip_id": "",
                    "clip_url": "",
                    "xiaoai_mode": xiaoai_mode,
                    "error": err,
                },
                "audio_played": audio_played,
                "error": "" if ok else (err or "小爱音箱播报失败"),
                "session": self._snapshot_session(),
            }

        if eff_mode == "off" and skip_local_tts:
            self._emit_overlay(
                "语音播报",
                clean_text,
                level="ok",
                sub_tag="仅文字",
                duration_sec=float(self.voice_cfg.reply_duration_sec),
                show_progress_bar=True,
                show_overlay=show_overlay,
            )
            return {
                "ok": True,
                "session_id": sid,
                "text": clean_text,
                "output_mode": eff_mode,
                "tts": {
                    "ok": False,
                    "engine_id": self.voice_cfg.tts_engine_id,
                    "content_type": "",
                    "clip_id": "",
                    "clip_url": "",
                    "error": "",
                },
                "audio_played": False,
                "error": "",
                "session": self._snapshot_session(),
            }

        tts_res = self._client.synthesize_tts(clean_text, language=language)
        if not self._is_active_session(sid):
            return {"ok": False, "cancelled": True, "session_id": sid, "session": self._snapshot_session()}

        clip_id = ""
        clip_url = ""
        audio_played = False
        err = tts_res.error
        tts_ct = tts_res.content_type
        play_finished = threading.Event()
        if tts_res.ok and tts_res.audio_bytes:
            norm_bytes, norm_ct, norm_ext = normalize_tts_audio(
                tts_res.audio_bytes,
                tts_res.content_type,
                tts_res.ext,
            )
            tts_ct = norm_ct
            try:
                clip_id = self._cache.put(norm_bytes, norm_ct, norm_ext)
                clip_url = f"/api/voice/clips/{clip_id}"
            except ValueError as exc:
                err = str(exc)

            eff_play = self.voice_cfg.mac_play if play_audio is None else bool(play_audio)
            if play_audio is None and eff_play and self.has_active_remote_audio():
                eff_play = False
            if eff_play:
                if not self._is_active_session(sid):
                    return {"ok": False, "cancelled": True, "session_id": sid, "session": self._snapshot_session()}

                def _on_play_done(target_sid: str = sid) -> None:
                    play_finished.set()
                    with self._lock:
                        if self._session_id == target_sid and self._state == "playing":
                            self._state = "done"
                            self._updated_at = time.time()
                            self._seq += 1

                audio_played = self._player.play(
                    norm_bytes,
                    norm_ext,
                    on_finished=_on_play_done,
                )

        stale_mac_audio = False
        cancelled_snap: dict[str, Any] | None = None
        with self._lock:
            if self._session_id != sid:
                stale_mac_audio = bool(audio_played and self._state != "playing")
                cancelled_snap = self._snapshot_session_locked()
            else:
                self._clip_id = clip_id
                self._clip_url = clip_url
                self._audio_played = audio_played
                self._error = "" if tts_res.ok else (err or "TTS 合成失败")
                self._state = (
                    ("playing" if (audio_played and not play_finished.is_set()) else "done")
                    if tts_res.ok
                    else "error"
                )
                self._updated_at = time.time()
                self._seq += 1
        if cancelled_snap is not None:
            if stale_mac_audio:
                self._player.stop()
            return {"ok": False, "cancelled": True, "session_id": sid, "session": cancelled_snap}

        if self._is_active_session(sid):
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
                "content_type": tts_ct,
                "clip_id": clip_id,
                "clip_url": clip_url,
                "error": err,
            },
            "audio_played": audio_played,
            "error": "" if tts_res.ok else (err or "TTS 合成失败"),
            "session": self._snapshot_session(),
        }

    def start_mic(self, *, output_mode: str | None = None) -> dict[str, Any]:
        if not self._client.is_configured():
            return {
                "ok": False,
                "action": "not_configured",
                "error": "Home Assistant API 未配置（请检查 config.yaml 中 ha_api）",
                "session": self._snapshot_session(),
            }

        clean_out = str(output_mode or "").strip().lower()
        eff_override = clean_out if clean_out in _VALID_OUTPUT_MODES else None
        with self._lock:
            if self._state in _BUSY_STATES or self._recorder.is_recording():
                return {
                    "ok": False,
                    "action": "busy",
                    "error": "正在处理语音，请稍候",
                    "session": self._snapshot_session_locked(),
                }
            was_playing_state = self._state == "playing"
            xiaoai_was_active = time.monotonic() < self._xiaoai_active_until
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
            self._xiaoai_mode = ""
            self._session_output_mode = eff_override
            self._error = ""
            self._updated_at = time.time()
            self._seq += 1

        # Stop any active playback before opening the mic so it won't capture speaker tail.
        player_was_playing = self._player.is_playing()
        self._player.stop()
        xiaoai_stopped = self._stop_xiaoai_quietly(force=False)
        interrupted_playback = bool(
            was_playing_state or player_was_playing or xiaoai_was_active or xiaoai_stopped
        )

        if not self._is_active_session(sid):
            return {
                "ok": False,
                "cancelled": True,
                "action": "cancelled",
                "interrupted_playback": interrupted_playback,
                "xiaoai_stopped": bool(xiaoai_stopped),
                "session": self._snapshot_session(),
            }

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
                updated_error = False
                with self._lock:
                    if self._session_id == target_sid:
                        self._state = "error"
                        self._level = 0
                        self._error = message
                        self._updated_at = time.time()
                        self._seq += 1
                        updated_error = True
                if updated_error:
                    self._emit_overlay(
                        "录音失败",
                        message,
                        level="warn",
                        sub_tag="录音异常",
                        duration_sec=6.0,
                        show_progress_bar=True,
                    )
                return
            self.process_audio(wav_bytes, output_mode=eff_override, session_id=target_sid)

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
            cleared = False
            with self._lock:
                if self._session_id == sid:
                    self._state = "idle"
                    self._updated_at = time.time()
                    self._seq += 1
                    cleared = True
            if cleared:
                self._clear_overlay()
            return {
                "ok": False,
                "action": "busy",
                "error": "麦克风已在录音中",
                "session": self._snapshot_session(),
            }
        if not self._is_active_session(sid):
            self._recorder.cancel()
            return {
                "ok": False,
                "cancelled": True,
                "action": "cancelled",
                "interrupted_playback": interrupted_playback,
                "xiaoai_stopped": bool(xiaoai_stopped),
                "session": self._snapshot_session(),
            }
        return {
            "ok": True,
            "action": "recording_started",
            "interrupted_playback": interrupted_playback,
            "xiaoai_stopped": bool(xiaoai_stopped),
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
        if cur_state == "playing" or self._player.is_playing() or self._is_xiaoai_active():
            self._player.stop()
            xiaoai_stopped = self._stop_xiaoai_quietly(force=False)
            with self._lock:
                if self._state == "playing":
                    self._state = "done"
                    self._updated_at = time.time()
                    self._seq += 1
            return {
                "ok": True,
                "action": "playback_stopped",
                "xiaoai_stopped": bool(xiaoai_stopped),
                "session": self._snapshot_session(),
            }
        return {
            "ok": True,
            "action": "idle",
            "session": self._snapshot_session(),
        }

    def stop_playback(self) -> dict[str, Any]:
        """Stop active playback immediately while preserving reply text and replay clip."""
        self._player.stop()
        xiaoai_stopped = self._stop_xiaoai_quietly(force=False)
        with self._lock:
            was_playing = self._state == "playing"
            if was_playing:
                self._state = "done"
                self._updated_at = time.time()
                self._seq += 1
        return {
            "ok": True,
            "stopped": bool(was_playing or xiaoai_stopped),
            "xiaoai_stopped": bool(xiaoai_stopped),
            "session": self._snapshot_session(),
        }

    def toggle_mic(self, *, output_mode: str | None = None) -> dict[str, Any]:
        with self._lock:
            cur_state = self._state
        if cur_state == "recording" or self._recorder.is_recording():
            return self.stop_mic()
        if cur_state in ("transcribing", "thinking", "synthesizing"):
            return {
                "ok": True,
                "action": "busy",
                "session": self._snapshot_session(),
            }
        # Idle, done, error, or speaking/playing (Mac afplay or XiaoAi Pro):
        # barge in by stopping any active playback and immediately starting recording.
        return self.start_mic(output_mode=output_mode)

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
        self._stop_xiaoai_quietly(force=False)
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
