"""Isolated voice bridge for the /desk LAN touch console.

Keeps /desk audio capture, stateless Orca dictation, and explicit per-request
playback routing ("ipad" | "mac" | "xiaoai" | "off") completely decoupled from
HaVoiceService so Stream Deck (/api/sd/voice/*) and /ipad are never affected.
"""

from __future__ import annotations

from collections import OrderedDict
import json
import logging
import re
import secrets
import threading
import time
from typing import Any, Callable

from ..renderer.config import DeskConsoleConfig, HaApiConfig, HaVoiceConfig
from ..voice.audio import (
    MacAudioPlayer,
    MacMicRecorder,
    TTSAudioCache,
    find_afplay_bin,
    find_ffmpeg_bin,
    inspect_wav_pcm,
    normalize_tts_audio,
    transcode_to_wav_16k_mono,
)
from ..voice.ha_client import MAX_STT_AUDIO_BYTES, HaVoiceClient
from .orca_hub import transcribe_openai_wav

_LOGGER = logging.getLogger(__name__)

VALID_PLAYBACK_MODES = frozenset({"ipad", "mac", "xiaoai", "off"})
VALID_MAC_TARGETS = frozenset({"ha", "orca"})
MIN_SPEECH_DURATION_SEC = 0.2
MIN_SPEECH_PEAK = 32
MAX_JOBS_KEPT = 12
MAX_MIC_REPORT_CHARS = 16384
_CLIP_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{4,64}$")
_JOB_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{4,64}$")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_MD_CODE_BLOCK_RE = re.compile(r"```[\s\S]*?```")
_MD_HEADING_RE = re.compile(r"(?m)^\s*#+\s*")
_MD_BULLET_RE = re.compile(r"(?m)^\s*[-*•]\s+")
_NEWLINE_RE = re.compile(r"\r?\n+")
_MULTI_COMMA_RE = re.compile(r"，{2,}")
_MULTI_SPACE_RE = re.compile(r"\s{2,}")
_TRIM_EDGE_RE = re.compile(r"^[\s，]+|[\s，]+$")


def clean_xiaoai_speech_text(text: str, *, max_chars: int = 500) -> str:
    """Strip Markdown formatting so a speaker reads replies naturally."""
    s = str(text or "")
    s = _MD_LINK_RE.sub(r"\1", s)
    s = _MD_CODE_BLOCK_RE.sub("", s)
    s = s.replace("**", "").replace("__", "").replace("`", "")
    s = _MD_HEADING_RE.sub("", s)
    s = _MD_BULLET_RE.sub("", s)
    s = s.replace("*", "")
    s = _NEWLINE_RE.sub("，", s)
    s = _MULTI_COMMA_RE.sub("，", s)
    s = _MULTI_SPACE_RE.sub(" ", s)
    s = _TRIM_EDGE_RE.sub("", s)
    if max_chars > 0 and len(s) > max_chars:
        s = s[:max_chars].strip()
    return s


def _normalize_playback(raw: str | None, *, default: str = "ipad") -> str:
    val = str(raw or "").strip().lower()
    if val in VALID_PLAYBACK_MODES:
        return val
    return default


class DeskVoiceBridge:
    """Standalone voice coordinator for /desk with zero HaVoiceService mutation."""

    def __init__(
        self,
        ha_cfg: HaApiConfig,
        voice_cfg: HaVoiceConfig,
        desk_cfg: DeskConsoleConfig,
        *,
        ha_client: HaVoiceClient | None = None,
        mac_player: MacAudioPlayer | None = None,
        mac_recorder: MacMicRecorder | None = None,
        cache: TTSAudioCache | None = None,
        external_mic_busy_fn: Callable[[], bool] | None = None,
        on_stop_external_playback: Callable[[], bool | None] | None = None,
        openai_transcribe_fn: Callable[..., dict[str, Any]] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.ha_cfg = ha_cfg
        self.voice_cfg = voice_cfg
        self.desk_cfg = desk_cfg
        self._logger = logger or _LOGGER
        self._owns_ha_client = ha_client is None
        self._ha_client = ha_client or HaVoiceClient(ha_cfg, voice_cfg)
        self._player = mac_player or MacAudioPlayer(logger=self._logger)
        self._recorder = mac_recorder or MacMicRecorder(logger=self._logger)
        self._cache = cache or TTSAudioCache(max_clips=6)
        self._external_mic_busy_fn = external_mic_busy_fn
        self._on_stop_external_playback = on_stop_external_playback
        self._openai_transcribe_fn = openai_transcribe_fn or transcribe_openai_wav

        self._lock = threading.Lock()
        self._jobs: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._cancelled_jobs: set[str] = set()
        self._active_job_id = ""
        self._job_counter = 0
        self._mic_report: dict[str, Any] | None = None
        self._mic_report_seq = 0
        self._xiaoai_active_until = 0.0

    def _orca_asr_configured(self) -> bool:
        return bool((self.desk_cfg.orca_asr_url or "").strip())

    def _tts_configured(self) -> bool:
        return bool((self.voice_cfg.tts_engine_id or "").strip())

    def _xiaoai_label(self) -> str:
        return str(self.desk_cfg.xiaoai_label or "小爱Pro").strip() or "小爱Pro"

    def _xiaoai_configured(self) -> bool:
        return bool(
            self.desk_cfg.xiaoai_enabled
            and (
                (self.desk_cfg.xiaoai_play_notify_entity_id or "").strip()
                or (self.desk_cfg.xiaoai_media_player_entity_id or "").strip()
            )
        )

    def _xiaoai_use_tts_configurable(self) -> bool:
        return bool(
            self._xiaoai_configured()
            and (self.desk_cfg.xiaoai_use_tts_entity_id or "").strip()
        )

    def _is_xiaoai_active(self) -> bool:
        with self._lock:
            return time.monotonic() < self._xiaoai_active_until

    def _set_xiaoai_active(self, est_sec: float) -> None:
        with self._lock:
            self._xiaoai_active_until = time.monotonic() + max(1.0, float(est_sec))

    def _stop_xiaoai_quietly(self, *, force: bool = False) -> bool:
        if not self._xiaoai_configured() or not self._ha_client.is_configured():
            return False
        with self._lock:
            active = time.monotonic() < self._xiaoai_active_until
            if not force and not active:
                return False
            self._xiaoai_active_until = 0.0
        stop_notify = (self.desk_cfg.xiaoai_stop_notify_entity_id or "").strip()
        media_player = (self.desk_cfg.xiaoai_media_player_entity_id or "").strip()
        stopped = False
        if stop_notify:
            ok, err = self._ha_client.call_service(
                "notify",
                "send_message",
                {"entity_id": stop_notify, "message": '["闭嘴", true]'},
                timeout=5.0,
            )
            if ok:
                stopped = True
            elif err:
                self._logger.debug("XiaoAi stop notify failed: %s", err)
        if media_player:
            ok, err = self._ha_client.call_service(
                "media_player",
                "media_pause",
                {"entity_id": media_player},
                timeout=5.0,
            )
            if ok:
                stopped = True
            elif err:
                self._logger.debug("XiaoAi media_pause failed: %s", err)
        return stopped

    def get_xiaoai_voice_state(self) -> dict[str, Any]:
        """Read the HA custom-voice input_boolean backing the XiaoAi Pro switch."""
        label = self._xiaoai_label()
        eid = (self.desk_cfg.xiaoai_use_tts_entity_id or "").strip()
        if not self._xiaoai_configured() or not eid:
            return {
                "ok": False,
                "entity_id": eid,
                "state": "",
                "use_tts": False,
                "label": label,
                "error": "未配置 HA 自定义声线开关实体",
            }
        state_obj, err = self._ha_client.get_entity_state(eid, timeout=5.0)
        if state_obj is None:
            return {
                "ok": False,
                "entity_id": eid,
                "state": "",
                "use_tts": False,
                "label": label,
                "error": err or "读取 HA 声线开关失败",
            }
        raw_state = str(state_obj.get("state") or "").strip().lower()
        return {
            "ok": True,
            "entity_id": eid,
            "state": raw_state,
            "use_tts": raw_state == "on",
            "label": label,
            "error": "",
        }

    def set_xiaoai_voice_mode(self, use_tts: bool) -> dict[str, Any]:
        """Toggle the HA custom-voice input_boolean directly (single source of truth)."""
        label = self._xiaoai_label()
        eid = (self.desk_cfg.xiaoai_use_tts_entity_id or "").strip()
        desired = bool(use_tts)
        if not self._xiaoai_configured() or not eid:
            return {
                "ok": False,
                "entity_id": eid,
                "state": "",
                "use_tts": desired,
                "label": label,
                "error": "未配置 HA 自定义声线开关实体",
            }
        svc = "turn_on" if desired else "turn_off"
        ok, err = self._ha_client.call_service(
            "input_boolean",
            svc,
            {"entity_id": eid},
            timeout=8.0,
        )
        if not ok:
            return {
                "ok": False,
                "entity_id": eid,
                "state": "",
                "use_tts": desired,
                "label": label,
                "error": err or "切换 HA 声线开关失败",
            }
        return {
            "ok": True,
            "entity_id": eid,
            "state": "on" if desired else "off",
            "use_tts": desired,
            "label": label,
            "error": "",
        }

    def speak_on_xiaoai(
        self,
        reply_text: str,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Speak reply text via HA XiaoAi Pro without changing speaker volume or mute."""
        empty_res: dict[str, Any] = {
            "tts_ok": False,
            "clip_id": "",
            "clip_url": "",
            "content_type": "",
            "audio_played": False,
            "xiaoai_mode": "",
            "xiaoai_est_sec": 0.0,
            "tts_error": "",
        }
        if not self._xiaoai_configured():
            return {**empty_res, "tts_error": "未配置小爱音箱播报"}
        if not self._ha_client.is_configured():
            return {**empty_res, "tts_error": "Home Assistant API 未配置"}
        clean_text = clean_xiaoai_speech_text(reply_text)
        if not clean_text:
            return {**empty_res, "tts_error": "无可播报的文本"}
        if cancel_check is not None and cancel_check():
            return {**empty_res, "cancelled": True}

        play_notify = (self.desk_cfg.xiaoai_play_notify_entity_id or "").strip()
        media_player = (self.desk_cfg.xiaoai_media_player_entity_id or "").strip()
        use_tts_eid = (self.desk_cfg.xiaoai_use_tts_entity_id or "").strip()

        use_tts = False
        if use_tts_eid:
            state_obj, state_err = self._ha_client.get_entity_state(use_tts_eid, timeout=5.0)
            if state_obj is not None:
                use_tts = str(state_obj.get("state") or "").strip().lower() == "on"
            elif play_notify:
                self._logger.debug("Fallback to native XiaoAi voice (state read failed): %s", state_err)
                use_tts = False
            else:
                return {**empty_res, "tts_error": state_err or "无法读取 HA 自定义声线开关"}
        elif not play_notify and media_player:
            use_tts = True

        if cancel_check is not None and cancel_check():
            return {**empty_res, "cancelled": True}

        mode = "ha_tts" if use_tts else "native"
        if use_tts:
            if not media_player:
                return {**empty_res, "xiaoai_mode": mode, "tts_error": "未配置小爱 media_player 实体"}
            if not self._tts_configured():
                return {**empty_res, "xiaoai_mode": mode, "tts_error": "未配置 HA TTS 引擎"}
            # Do NOT pass `language`: wyoming-openai / tts.openai rejects extra language kwargs.
            ok, err = self._ha_client.call_service(
                "tts",
                "speak",
                {
                    "entity_id": self.voice_cfg.tts_engine_id.strip(),
                    "media_player_entity_id": media_player,
                    "message": clean_text[:600],
                    "cache": True,
                },
                timeout=float(self.voice_cfg.tts_timeout_sec),
            )
        else:
            if not play_notify:
                return {**empty_res, "xiaoai_mode": mode, "tts_error": "未配置小爱播报 notify 实体"}
            ok, err = self._ha_client.call_service(
                "notify",
                "send_message",
                {
                    "entity_id": play_notify,
                    "message": json.dumps([clean_text[:240]], ensure_ascii=False),
                },
                timeout=10.0,
            )

        if not ok:
            return {
                **empty_res,
                "xiaoai_mode": mode,
                "tts_error": err or "小爱音箱播报失败",
            }

        est_sec = round(min(60.0, max(5.0, len(clean_text) * 0.28 + 3.5)), 1)
        self._set_xiaoai_active(est_sec)
        return {
            "tts_ok": True,
            "clip_id": "",
            "clip_url": "",
            "content_type": "",
            "audio_played": True,
            "xiaoai_mode": mode,
            "xiaoai_est_sec": est_sec,
            "tts_error": "",
        }

    def replay_on_xiaoai(self, text: str) -> dict[str, Any]:
        """Replay a reply text directly on the configured XiaoAi Pro speaker."""
        info = self.speak_on_xiaoai(text)
        ok = bool(info.get("tts_ok"))
        return {
            "ok": ok,
            "playback": "xiaoai",
            "error": "" if ok else str(info.get("tts_error") or "小爱音箱播报失败"),
            **info,
            "updated_at": time.strftime("%H:%M:%S"),
        }

    def capabilities(self) -> dict[str, Any]:
        return {
            "ha_configured": bool(self._ha_client.is_configured()),
            "tts_configured": bool(self._ha_client.is_configured() and self._tts_configured()),
            "mac_mic_available": bool(find_ffmpeg_bin()),
            "mac_play_available": bool(find_afplay_bin()),
            "orca_asr_configured": self._orca_asr_configured(),
            "xiaoai_configured": self._xiaoai_configured(),
            "xiaoai_label": self._xiaoai_label(),
            "xiaoai_use_tts_configurable": self._xiaoai_use_tts_configurable(),
        }

    def _stop_external_playback(self) -> bool:
        if self._on_stop_external_playback is None:
            return False
        try:
            return bool(self._on_stop_external_playback())
        except Exception:
            self._logger.debug("External playback stop callback failed", exc_info=True)
            return False

    def _is_external_mic_busy(self) -> bool:
        if self._external_mic_busy_fn is None:
            return False
        try:
            return bool(self._external_mic_busy_fn())
        except Exception:
            return False

    def _is_job_cancelled(self, job_id: str) -> bool:
        with self._lock:
            return job_id in self._cancelled_jobs

    def _prepare_wav_for_stt(
        self,
        raw_bytes: bytes,
        content_type: str = "",
    ) -> tuple[bytes | None, dict[str, Any], str]:
        if not raw_bytes:
            return None, {}, "音频内容为空"
        if len(raw_bytes) > MAX_STT_AUDIO_BYTES:
            return None, {}, f"音频超过 {MAX_STT_AUDIO_BYTES} 字节上限"
        try:
            wav_bytes = transcode_to_wav_16k_mono(raw_bytes, content_type=content_type)
        except ValueError as exc:
            return None, {}, str(exc)
        info = inspect_wav_pcm(wav_bytes)
        dur = float(info.get("duration_sec") or 0.0)
        peak = int(info.get("peak") or 0)
        nonzero = int(info.get("nonzero_samples") or 0)
        if dur < MIN_SPEECH_DURATION_SEC:
            return None, info, "录音时间太短，请说完后再停止"
        if nonzero == 0 or peak < MIN_SPEECH_PEAK:
            return (
                None,
                info,
                "未检测到有效人声（音频几乎为静音，请检查话筒权限或切到 Mac 话筒）",
            )
        return wav_bytes, info, ""

    def _synthesize_for_playback(
        self,
        reply_text: str,
        *,
        playback: str,
        language: str | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        eff_playback = _normalize_playback(playback, default="off")
        if eff_playback == "off":
            return {
                "tts_ok": False,
                "clip_id": "",
                "clip_url": "",
                "content_type": "",
                "audio_played": False,
                "xiaoai_mode": "",
                "xiaoai_est_sec": 0.0,
                "tts_error": "",
            }
        if eff_playback == "xiaoai":
            return self.speak_on_xiaoai(reply_text, cancel_check=cancel_check)
        if not self._tts_configured():
            return {
                "tts_ok": False,
                "clip_id": "",
                "clip_url": "",
                "content_type": "",
                "audio_played": False,
                "xiaoai_mode": "",
                "xiaoai_est_sec": 0.0,
                "tts_error": "未配置 HA TTS 引擎",
            }
        tts_res = self._ha_client.synthesize_tts(reply_text, language=language)
        if cancel_check is not None and cancel_check():
            return {
                "tts_ok": False,
                "clip_id": "",
                "clip_url": "",
                "content_type": "",
                "audio_played": False,
                "xiaoai_mode": "",
                "xiaoai_est_sec": 0.0,
                "tts_error": "",
                "cancelled": True,
            }
        if not tts_res.ok or not tts_res.audio_bytes:
            return {
                "tts_ok": False,
                "clip_id": "",
                "clip_url": "",
                "content_type": tts_res.content_type,
                "audio_played": False,
                "xiaoai_mode": "",
                "xiaoai_est_sec": 0.0,
                "tts_error": tts_res.error or "TTS 合成失败",
            }
        norm_bytes, norm_ct, norm_ext = normalize_tts_audio(
            tts_res.audio_bytes,
            tts_res.content_type,
            tts_res.ext,
        )
        clip_id = ""
        clip_url = ""
        tts_error = ""
        try:
            clip_id = self._cache.put(norm_bytes, norm_ct, norm_ext)
            clip_url = f"/api/desk/voice/clips/{clip_id}"
        except ValueError as exc:
            tts_error = str(exc)

        audio_played = False
        if eff_playback == "mac" and (cancel_check is None or not cancel_check()):
            self._stop_external_playback()
            audio_played = bool(self._player.play(norm_bytes, norm_ext))

        return {
            "tts_ok": bool(clip_id or audio_played),
            "clip_id": clip_id,
            "clip_url": clip_url,
            "content_type": norm_ct,
            "audio_played": audio_played,
            "xiaoai_mode": "",
            "xiaoai_est_sec": 0.0,
            "tts_error": tts_error,
        }

    def ask_ha_text(
        self,
        text: str,
        *,
        language: str | None = None,
        playback: str = "off",
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        clean_text = str(text or "").strip()
        eff_playback = _normalize_playback(playback, default="off")
        now_str = time.strftime("%H:%M:%S")
        if not clean_text:
            return {
                "ok": False,
                "query": "",
                "reply": "",
                "error": "输入文本为空",
                "playback": eff_playback,
                "tts_ok": False,
                "content_type": "",
                "clip_id": "",
                "clip_url": "",
                "audio_played": False,
                "xiaoai_mode": "",
                "xiaoai_est_sec": 0.0,
                "tts_error": "",
                "updated_at": now_str,
            }
        if not self._ha_client.is_configured():
            return {
                "ok": False,
                "query": clean_text,
                "reply": "",
                "error": "Home Assistant API 未配置",
                "playback": eff_playback,
                "tts_ok": False,
                "content_type": "",
                "clip_id": "",
                "clip_url": "",
                "audio_played": False,
                "xiaoai_mode": "",
                "xiaoai_est_sec": 0.0,
                "tts_error": "",
                "updated_at": now_str,
            }

        assist_res = self._ha_client.ask_assist(clean_text, language=language)
        if cancel_check is not None and cancel_check():
            return {
                "ok": False,
                "cancelled": True,
                "query": clean_text,
                "reply": "",
                "error": "已取消",
                "playback": eff_playback,
                "tts_ok": False,
                "content_type": "",
                "clip_id": "",
                "clip_url": "",
                "audio_played": False,
                "xiaoai_mode": "",
                "xiaoai_est_sec": 0.0,
                "tts_error": "",
                "updated_at": time.strftime("%H:%M:%S"),
            }
        if not assist_res.ok:
            return {
                "ok": False,
                "query": clean_text,
                "reply": "",
                "error": assist_res.error or "HA Assist 请求失败",
                "playback": eff_playback,
                "tts_ok": False,
                "content_type": "",
                "clip_id": "",
                "clip_url": "",
                "audio_played": False,
                "xiaoai_mode": "",
                "xiaoai_est_sec": 0.0,
                "tts_error": "",
                "updated_at": time.strftime("%H:%M:%S"),
            }

        tts_info = self._synthesize_for_playback(
            assist_res.reply,
            playback=eff_playback,
            language=language,
            cancel_check=cancel_check,
        )
        if tts_info.get("cancelled"):
            return {
                "ok": False,
                "cancelled": True,
                "query": clean_text,
                "reply": assist_res.reply,
                "error": "已取消",
                "playback": eff_playback,
                "tts_ok": False,
                "content_type": "",
                "clip_id": "",
                "clip_url": "",
                "audio_played": False,
                "xiaoai_mode": "",
                "xiaoai_est_sec": 0.0,
                "tts_error": "",
                "updated_at": time.strftime("%H:%M:%S"),
            }
        return {
            "ok": True,
            "query": clean_text,
            "reply": assist_res.reply,
            "error": "",
            "playback": eff_playback,
            "tts_ok": bool(tts_info["tts_ok"]),
            "content_type": str(tts_info["content_type"]),
            "clip_id": str(tts_info["clip_id"]),
            "clip_url": str(tts_info["clip_url"]),
            "audio_played": bool(tts_info["audio_played"]),
            "xiaoai_mode": str(tts_info.get("xiaoai_mode") or ""),
            "xiaoai_est_sec": float(tts_info.get("xiaoai_est_sec") or 0.0),
            "tts_error": str(tts_info["tts_error"]),
            "updated_at": time.strftime("%H:%M:%S"),
        }

    def transcribe_audio(
        self,
        raw_bytes: bytes,
        *,
        content_type: str = "",
        language: str | None = None,
        prefer_orca_asr: bool = True,
    ) -> dict[str, Any]:
        wav_bytes, info, prep_err = self._prepare_wav_for_stt(raw_bytes, content_type=content_type)
        dur = round(float(info.get("duration_sec") or 0.0), 3)
        peak = int(info.get("peak") or 0)
        if prep_err or wav_bytes is None:
            return {
                "ok": False,
                "text": "",
                "error": prep_err or "音频处理失败",
                "source": "",
                "duration_sec": dur,
                "peak": peak,
            }

        if prefer_orca_asr and self._orca_asr_configured():
            eff_lang = (language or self.desk_cfg.orca_asr_language or "zh").strip()
            res = self._openai_transcribe_fn(
                wav_bytes,
                url=self.desk_cfg.orca_asr_url,
                model=self.desk_cfg.orca_asr_model or "asr",
                language=eff_lang,
                api_key=self.desk_cfg.orca_asr_api_key or "",
                timeout_sec=float(self.desk_cfg.orca_asr_timeout_sec or 30.0),
            )
            txt = str((res or {}).get("text") or "").strip()
            ok = bool((res or {}).get("ok") and txt)
            return {
                "ok": ok,
                "text": txt,
                "error": "" if ok else str((res or {}).get("error") or "未识别到有效文字"),
                "source": "orca_asr",
                "duration_sec": dur,
                "peak": peak,
            }

        if not self._ha_client.is_configured():
            return {
                "ok": False,
                "text": "",
                "error": "Home Assistant API 未配置",
                "source": "",
                "duration_sec": dur,
                "peak": peak,
            }
        stt_res = self._ha_client.transcribe_stt(wav_bytes, language=language)
        ok = bool(stt_res.ok and stt_res.text)
        return {
            "ok": ok,
            "text": stt_res.text,
            "error": "" if ok else (stt_res.error or "未识别到有效文字"),
            "source": "ha_stt",
            "duration_sec": dur,
            "peak": peak,
        }

    def ask_ha_audio(
        self,
        raw_bytes: bytes,
        *,
        content_type: str = "",
        language: str | None = None,
        playback: str = "ipad",
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        eff_playback = _normalize_playback(playback, default="ipad")
        stt = self.transcribe_audio(
            raw_bytes,
            content_type=content_type,
            language=language,
            prefer_orca_asr=False,
        )
        if not stt["ok"]:
            return {
                "ok": False,
                "stt_text": "",
                "query": "",
                "reply": "",
                "error": stt["error"],
                "playback": eff_playback,
                "tts_ok": False,
                "content_type": "",
                "clip_id": "",
                "clip_url": "",
                "audio_played": False,
                "xiaoai_mode": "",
                "xiaoai_est_sec": 0.0,
                "tts_error": "",
                "duration_sec": stt["duration_sec"],
                "updated_at": time.strftime("%H:%M:%S"),
            }
        if cancel_check is not None and cancel_check():
            return {
                "ok": False,
                "cancelled": True,
                "stt_text": stt["text"],
                "query": stt["text"],
                "reply": "",
                "error": "已取消",
                "playback": eff_playback,
                "tts_ok": False,
                "content_type": "",
                "clip_id": "",
                "clip_url": "",
                "audio_played": False,
                "xiaoai_mode": "",
                "xiaoai_est_sec": 0.0,
                "tts_error": "",
                "duration_sec": stt["duration_sec"],
                "updated_at": time.strftime("%H:%M:%S"),
            }
        result = self.ask_ha_text(
            stt["text"],
            language=language,
            playback=eff_playback,
            cancel_check=cancel_check,
        )
        result["stt_text"] = stt["text"]
        result["duration_sec"] = stt["duration_sec"]
        return result

    def get_clip(self, clip_id: str) -> tuple[bytes, str, str] | None:
        clean = str(clip_id or "").strip()
        if not _CLIP_ID_RE.fullmatch(clean):
            return None
        return self._cache.get(clean)

    def stop_playback(self, *, playback: str = "") -> dict[str, Any]:
        local_was_playing = self._player.is_playing()
        self._player.stop()
        ext_stopped = self._stop_external_playback()
        force_xiaoai = str(playback or "").strip().lower() == "xiaoai"
        xiaoai_stopped = self._stop_xiaoai_quietly(force=force_xiaoai)
        return {
            "ok": True,
            "stopped": bool(local_was_playing or ext_stopped or xiaoai_stopped),
            "xiaoai_stopped": bool(xiaoai_stopped),
        }

    def _update_job(self, job_id: str, **updates: Any) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job.update(updates)
            job["updated_at"] = time.strftime("%H:%M:%S")
            if updates.get("state") in ("done", "error", "cancelled") and self._active_job_id == job_id:
                self._active_job_id = ""

    def start_mac_mic(
        self,
        *,
        target: str = "ha",
        playback: str = "ipad",
        language: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        clean_target = str(target or "").strip().lower()
        if clean_target not in VALID_MAC_TARGETS:
            return 400, {"ok": False, "error": "Invalid target"}
        eff_playback = "off" if clean_target == "orca" else _normalize_playback(playback, default="ipad")

        if self._is_external_mic_busy():
            return 409, {"ok": False, "error": "Mac 麦克风正被 Stream Deck 语音占用，请稍候"}

        if clean_target == "ha" and not self._ha_client.is_configured():
            return 503, {"ok": False, "error": "Home Assistant API 未配置"}
        if clean_target == "orca" and not self._orca_asr_configured() and not self._ha_client.is_configured():
            return 503, {"ok": False, "error": "ASR 服务与 Home Assistant API 均未配置"}

        with self._lock:
            active_id = self._active_job_id
            active_state = self._jobs.get(active_id, {}).get("state") if active_id else ""
            if (active_id and active_state in ("recording", "processing")) or self._recorder.is_recording():
                return 409, {"ok": False, "error": "Mac 麦克风正在录音或处理中，请稍候"}
            self._job_counter += 1
            job_id = f"djob_{self._job_counter}_{secrets.token_hex(3)}"
            job = {
                "job_id": job_id,
                "target": clean_target,
                "playback": eff_playback,
                "state": "recording",
                "level": 0,
                "elapsed_ms": 0,
                "speech_detected": False,
                "text": "",
                "query": "",
                "reply": "",
                "clip_id": "",
                "clip_url": "",
                "content_type": "",
                "tts_ok": False,
                "tts_error": "",
                "audio_played": False,
                "xiaoai_mode": "",
                "xiaoai_est_sec": 0.0,
                "error": "",
                "updated_at": time.strftime("%H:%M:%S"),
            }
            self._jobs[job_id] = job
            while len(self._jobs) > MAX_JOBS_KEPT:
                evicted_id, _ = self._jobs.popitem(last=False)
                self._cancelled_jobs.discard(evicted_id)
            self._active_job_id = job_id

        # Stop any active playback before opening the mic to avoid speaker tail pickup.
        self._player.stop()
        self._stop_external_playback()
        self._stop_xiaoai_quietly(force=False)

        def _on_progress(target_id: str, level: int, elapsed_ms: int, speech_detected: bool) -> None:
            with self._lock:
                cur = self._jobs.get(target_id)
                if cur is None or cur.get("state") != "recording":
                    return
                cur["level"] = int(level)
                cur["elapsed_ms"] = int(elapsed_ms)
                cur["speech_detected"] = bool(speech_detected)

        def _on_complete(
            target_id: str,
            wav_bytes: bytes | None,
            err: str | None,
            cancelled: bool,
        ) -> None:
            if cancelled or self._is_job_cancelled(target_id):
                self._update_job(target_id, state="cancelled", level=0, error="")
                return
            if err or not wav_bytes:
                self._update_job(
                    target_id,
                    state="error",
                    level=0,
                    error=err or "未录到有效音频",
                )
                return
            self._update_job(target_id, state="processing", level=0)
            if clean_target == "orca":
                stt_res = self.transcribe_audio(
                    wav_bytes,
                    content_type="audio/wav",
                    language=language or self.desk_cfg.orca_asr_language,
                    prefer_orca_asr=True,
                )
                if self._is_job_cancelled(target_id):
                    self._update_job(target_id, state="cancelled", level=0, error="")
                    return
                if not stt_res["ok"]:
                    self._update_job(target_id, state="error", error=stt_res["error"])
                    return
                self._update_job(target_id, state="done", text=stt_res["text"], error="")
                return

            ha_res = self.ask_ha_audio(
                wav_bytes,
                content_type="audio/wav",
                language=language or self.voice_cfg.language,
                playback=eff_playback,
                cancel_check=lambda: self._is_job_cancelled(target_id),
            )
            if ha_res.get("cancelled") or self._is_job_cancelled(target_id):
                self._update_job(target_id, state="cancelled", level=0, error="")
                return
            if not ha_res["ok"]:
                self._update_job(
                    target_id,
                    state="error",
                    text=str(ha_res.get("stt_text") or ""),
                    query=str(ha_res.get("query") or ""),
                    error=str(ha_res.get("error") or "HA 请求失败"),
                )
                return
            self._update_job(
                target_id,
                state="done",
                text=str(ha_res.get("stt_text") or ""),
                query=str(ha_res.get("query") or ""),
                reply=str(ha_res.get("reply") or ""),
                clip_id=str(ha_res.get("clip_id") or ""),
                clip_url=str(ha_res.get("clip_url") or ""),
                content_type=str(ha_res.get("content_type") or ""),
                tts_ok=bool(ha_res.get("tts_ok")),
                tts_error=str(ha_res.get("tts_error") or ""),
                audio_played=bool(ha_res.get("audio_played")),
                xiaoai_mode=str(ha_res.get("xiaoai_mode") or ""),
                xiaoai_est_sec=float(ha_res.get("xiaoai_est_sec") or 0.0),
                error="",
            )

        started = self._recorder.start(
            job_id,
            max_record_sec=float(self.voice_cfg.max_record_sec or 20.0),
            vad_enabled=bool(self.voice_cfg.vad_enabled),
            vad_silence_ms=int(self.voice_cfg.vad_silence_ms or 1400),
            vad_initial_timeout_ms=int(self.voice_cfg.vad_initial_timeout_ms or 8000),
            mic_device=self.voice_cfg.mic_device,
            on_progress=_on_progress,
            on_complete=_on_complete,
        )
        if not started:
            self._update_job(job_id, state="error", error="Mac 麦克风启动失败（设备忙）")
            return 409, {"ok": False, "error": "Mac 麦克风启动失败（设备忙）"}
        return 200, {"ok": True, "job_id": job_id, "job": self._copy_job(job_id)}

    def stop_mac_mic(self, *, job_id: str = "", cancel: bool = False) -> dict[str, Any]:
        with self._lock:
            target_id = str(job_id or "").strip() or self._active_job_id
            if cancel and target_id:
                self._cancelled_jobs.add(target_id)
                cur = self._jobs.get(target_id)
                if cur is not None:
                    cur["state"] = "cancelled"
                    cur["level"] = 0
                    cur["updated_at"] = time.strftime("%H:%M:%S")
                if self._active_job_id == target_id:
                    self._active_job_id = ""
        if cancel:
            self._recorder.cancel()
            return {"ok": True, "action": "cancelled", "job_id": target_id}
        stopped = self._recorder.stop()
        return {
            "ok": True,
            "action": "stopping" if stopped else "idle",
            "job_id": target_id,
        }

    def _copy_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job) if job is not None else None

    def get_mac_job(self, job_id: str) -> tuple[int, dict[str, Any]]:
        clean = str(job_id or "").strip()
        if not _JOB_ID_RE.fullmatch(clean):
            return 400, {"ok": False, "error": "Invalid job_id"}
        snap = self._copy_job(clean)
        if snap is None:
            return 404, {"ok": False, "error": "Job not found"}
        return 200, {"ok": True, "job": snap}

    def stop_all(self) -> None:
        self.stop_mac_mic(cancel=True)
        self._player.stop()

    def save_mic_test_report(
        self,
        report: str,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Store the latest manual /desk/mic-test report in memory without writing logs."""
        clean = str(report or "").strip()[:MAX_MIC_REPORT_CHARS]
        received_at = time.strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            self._mic_report_seq += 1
            seq = self._mic_report_seq
            self._mic_report = {
                "seq": seq,
                "received_at": received_at,
                "report": clean,
                "meta": dict(meta or {}),
            }
        return {
            "ok": True,
            "seq": seq,
            "received_at": received_at,
            "chars": len(clean),
        }

    def get_mic_test_report(self) -> dict[str, Any]:
        """Return the latest in-memory /desk/mic-test report."""
        with self._lock:
            rec = dict(self._mic_report) if self._mic_report is not None else None
        if rec is None:
            return {
                "ok": True,
                "has_report": False,
                "seq": 0,
                "received_at": "",
                "report": "",
                "meta": {},
            }
        return {"ok": True, "has_report": True, **rec}

    def shutdown(self) -> None:
        self.stop_all()
        try:
            self._recorder.shutdown(timeout=2.0)
        except Exception:
            pass
        if self._owns_ha_client and hasattr(self._ha_client, "close"):
            try:
                self._ha_client.close()
            except Exception:
                pass
