"""Stateless Home Assistant XiaoAi Pro speaker helpers shared by /desk and HaVoiceService."""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import re
from typing import Any, Callable

from .ha_client import HaVoiceClient

_LOGGER = logging.getLogger(__name__)

_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_MD_CODE_BLOCK_RE = re.compile(r"```[\s\S]*?```")
_MD_HEADING_RE = re.compile(r"(?m)^\s*#+\s*")
_MD_BULLET_RE = re.compile(r"(?m)^\s*[-*•]\s+")
_NEWLINE_RE = re.compile(r"\r?\n+")
_MULTI_COMMA_RE = re.compile(r"，{2,}")
_MULTI_SPACE_RE = re.compile(r"\s{2,}")
_TRIM_EDGE_RE = re.compile(r"^[\s，]+|[\s，]+$")


@dataclass(slots=True)
class XiaoaiSpeakerConfig:
    """Declarative HA entity bindings for a XiaoAi speaker output target."""

    enabled: bool = False
    label: str = "小爱Pro"
    play_notify_entity_id: str = ""
    stop_notify_entity_id: str = ""
    media_player_entity_id: str = ""
    use_tts_entity_id: str = ""

    def display_label(self) -> str:
        return str(self.label or "小爱Pro").strip() or "小爱Pro"

    def is_configured(self) -> bool:
        return bool(
            self.enabled
            and (
                (self.play_notify_entity_id or "").strip()
                or (self.media_player_entity_id or "").strip()
            )
        )

    def use_tts_configurable(self) -> bool:
        return bool(self.is_configured() and (self.use_tts_entity_id or "").strip())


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


def estimate_xiaoai_duration_sec(clean_text: str) -> float:
    """Estimate spoken duration in seconds for a cleaned Chinese/mixed reply."""
    return round(min(60.0, max(5.0, len(clean_text) * 0.28 + 3.5)), 1)


def speak_on_xiaoai_speaker(
    ha_client: HaVoiceClient,
    speaker_cfg: XiaoaiSpeakerConfig,
    reply_text: str,
    *,
    tts_engine_id: str = "",
    tts_timeout_sec: float = 30.0,
    cancel_check: Callable[[], bool] | None = None,
    logger: logging.Logger | None = None,
) -> dict[str, Any]:
    """Speak reply text via HA XiaoAi Pro without modifying speaker volume or mute."""
    log = logger or _LOGGER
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
    if not speaker_cfg.is_configured():
        return {**empty_res, "tts_error": "未配置小爱音箱播报"}
    if not ha_client.is_configured():
        return {**empty_res, "tts_error": "Home Assistant API 未配置"}
    clean_text = clean_xiaoai_speech_text(reply_text)
    if not clean_text:
        return {**empty_res, "tts_error": "无可播报的文本"}
    if cancel_check is not None and cancel_check():
        return {**empty_res, "cancelled": True}

    play_notify = (speaker_cfg.play_notify_entity_id or "").strip()
    media_player = (speaker_cfg.media_player_entity_id or "").strip()
    use_tts_eid = (speaker_cfg.use_tts_entity_id or "").strip()

    use_tts = False
    if use_tts_eid:
        state_obj, state_err = ha_client.get_entity_state(use_tts_eid, timeout=5.0)
        if state_obj is not None:
            use_tts = str(state_obj.get("state") or "").strip().lower() == "on"
        elif play_notify:
            log.debug("Fallback to native XiaoAi voice (state read failed): %s", state_err)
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
        engine_id = str(tts_engine_id or "").strip()
        if not engine_id:
            return {**empty_res, "xiaoai_mode": mode, "tts_error": "未配置 HA TTS 引擎"}
        # Do NOT pass `language`: wyoming-openai / tts.openai rejects extra language kwargs.
        ok, err = ha_client.call_service(
            "tts",
            "speak",
            {
                "entity_id": engine_id,
                "media_player_entity_id": media_player,
                "message": clean_text[:600],
                "cache": True,
            },
            timeout=float(tts_timeout_sec),
        )
    else:
        if not play_notify:
            return {**empty_res, "xiaoai_mode": mode, "tts_error": "未配置小爱播报 notify 实体"}
        ok, err = ha_client.call_service(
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

    est_sec = estimate_xiaoai_duration_sec(clean_text)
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


def stop_xiaoai_speaker(
    ha_client: HaVoiceClient,
    speaker_cfg: XiaoaiSpeakerConfig,
    *,
    logger: logging.Logger | None = None,
) -> bool:
    """Stop active XiaoAi playback via stop directive and media_pause without touching volume."""
    if not speaker_cfg.is_configured() or not ha_client.is_configured():
        return False
    log = logger or _LOGGER
    stop_notify = (speaker_cfg.stop_notify_entity_id or "").strip()
    media_player = (speaker_cfg.media_player_entity_id or "").strip()
    stopped = False
    if stop_notify:
        ok, err = ha_client.call_service(
            "notify",
            "send_message",
            {"entity_id": stop_notify, "message": '["闭嘴", true]'},
            timeout=5.0,
        )
        if ok:
            stopped = True
        elif err:
            log.debug("XiaoAi stop notify failed: %s", err)
    if media_player:
        ok, err = ha_client.call_service(
            "media_player",
            "media_pause",
            {"entity_id": media_player},
            timeout=5.0,
        )
        if ok:
            stopped = True
        elif err:
            log.debug("XiaoAi media_pause failed: %s", err)
    return stopped
