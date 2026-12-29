"""FastAPI local virtual screen preview server and interactive control UI."""

from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
import hmac
import io
import ipaddress
import json
from pathlib import Path
import time
from typing import Literal

from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse
from PIL import Image
from pydantic import BaseModel, Field

from .app import DisplayRuntime
from .desk import DEFAULT_QUICK_QUERIES, DeskMonitorCache, DeskOrcaPlugin, render_desk_console_html
from .mcp_server import LocalRuntimeBackend, create_mcp_server
from .renderer.config import DEFAULT_CONFIG_PATH, LOCAL_CONFIG_PATH, update_yaml_config_file
from .state import CardItem
from .voice import HaVoiceService
from .voice.audio import find_ffmpeg_bin
from .voice.ha_client import MAX_STT_AUDIO_BYTES

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost"})
_TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")


def _is_private_lan_host(host: str) -> bool:
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_link_local or ip.is_multicast:
        return False
    if ip.is_private:
        return True
    return isinstance(ip, ipaddress.IPv4Address) and ip in _TAILSCALE_CGNAT

try:
    from mcp.server.transport_security import TransportSecuritySettings
except ImportError:  # pragma: no cover
    TransportSecuritySettings = None  # type: ignore[assignment]


class PageRequest(BaseModel):
    page_id: str


class BrightnessRequest(BaseModel):
    brightness: int = Field(ge=0, le=100)


class PowerRequest(BaseModel):
    on: bool


class NoticeRequest(BaseModel):
    title: str = "测试通知"
    body: str = "来自浏览器虚拟屏预览的测试插播消息。"
    level: str = "info"
    duration_sec: float | None = Field(default=None, ge=0.0, le=3600.0)


class CardItemRequest(BaseModel):
    label: str
    value: str
    unit: str = ""
    color: str = ""


class CardRequest(BaseModel):
    title: str
    items: list[CardItemRequest] = Field(default_factory=list)
    chart_values: list[float] = Field(default_factory=list)
    footer: str = ""
    duration_sec: float = Field(default=15.0, ge=0.0, le=3600.0)


class ImageBase64Request(BaseModel):
    image_base64: str
    caption: str = ""
    duration_sec: float = Field(default=15.0, ge=0.0, le=3600.0)
    show_bar: bool | None = None
    fit: str = "contain"


class SensorRequest(BaseModel):
    key: str
    value: str
    unit: str | None = None
    label: str | None = None


class ControlRequest(BaseModel):
    page_id: str | None = None
    brightness: int | None = Field(default=None, ge=0, le=100)
    power: bool | None = None
    clear_overlay: bool = False
    auto_rotate: bool | None = None
    chart_theme: str | None = None


class SettingsRequest(BaseModel):
    stream_auto_wake: bool | None = None
    to_black_patch: bool | None = None
    brightness: int | None = Field(default=None, ge=0, le=100)
    ipad_enabled: bool | None = None
    media_auto_switch: bool | None = None
    media_return_delay_sec: int | None = Field(default=None, ge=0, le=300)
    camera_auto_overlay: bool | None = None
    camera_overlay_duration_sec: int | None = Field(default=None, ge=3, le=300)
    ai_hud_enabled: bool | None = None
    ai_hud_auto_switch: bool | None = None
    ai_hud_idle_return_sec: int | None = Field(default=None, ge=0, le=3600)
    ai_hud_auto_show_trends: bool | None = None
    ai_hud_auto_trends_duration_sec: int | None = Field(default=None, ge=3, le=300)
    codex_hud_enabled: bool | None = None
    codex_hud_auto_switch: bool | None = None
    codex_hud_idle_return_sec: int | None = Field(default=None, ge=0, le=3600)
    codex_hud_bot_mode: Literal["deprioritize", "ignore", "include"] | None = None
    dsh_hud_enabled: bool | None = None
    dsh_hud_auto_switch: bool | None = None
    dsh_hud_idle_return_sec: int | None = Field(default=None, ge=0, le=3600)
    dsh_hud_bot_mode: Literal["deprioritize", "ignore", "include"] | None = None
    ha_voice_enabled: bool | None = None
    ha_voice_mac_play: bool | None = None
    ha_voice_auto_overlay: bool | None = None
    ha_voice_allow_lan: bool | None = None
    ha_voice_reply_duration_sec: int | None = Field(default=None, ge=3, le=120)
    desk_console_enabled: bool | None = None
    desk_console_orca_enabled: bool | None = None
    notice_duration_sec: int | None = Field(default=None, ge=1, le=300)


class VoiceAskRequest(BaseModel):
    text: str = Field(..., min_length=1)
    language: str | None = None
    agent_id: str | None = None
    play_audio: bool | None = None
    show_overlay: bool | None = None


class VoiceTtsRequest(BaseModel):
    text: str = Field(..., min_length=1)
    language: str | None = None
    play_audio: bool | None = None
    show_overlay: bool | None = None


class VoiceStopRequest(BaseModel):
    submit: bool = False


class DeskAssistRequest(BaseModel):
    text: str = Field(..., min_length=1)
    language: str = "zh-CN"
    playback: Literal["browser", "mac", "off"] = "browser"


class DeskPlaybackRequest(BaseModel):
    mode: Literal["browser", "mac", "off"] = "browser"


class DeskMicStartRequest(BaseModel):
    target: Literal["ha", "orca"] = "ha"
    playback: Literal["browser", "mac", "off"] = "browser"


class DeskSuggestSelectRequest(BaseModel):
    orcaSessionId: str = ""


class DeskSuggestSendRequest(BaseModel):
    text: str = ""


def _require_voice_auth(
    request: Request,
    runtime: DisplayRuntime,
    *,
    allow_query_token: bool = False,
) -> None:
    client_host = (request.client.host if request.client else "").strip().lower()
    if client_host in _LOOPBACK_HOSTS:
        return
    expected = (runtime.config.ha_voice.api_token or "").strip()
    if expected:
        auth_header = request.headers.get("authorization", "").strip()
        provided = ""
        if auth_header.lower().startswith("bearer "):
            provided = auth_header[7:].strip()
        elif allow_query_token:
            provided = request.query_params.get("token", "").strip()
        if not provided or not hmac.compare_digest(provided, expected):
            raise HTTPException(status_code=401, detail="Unauthorized")
        return
    if runtime.config.ha_voice.allow_lan and _is_private_lan_host(client_host):
        return
    raise HTTPException(
        status_code=403,
        detail="HA voice LAN access requires ha_voice.api_token or ha_voice.allow_lan",
    )


def _is_voice_client_allowed(
    request: Request,
    runtime: DisplayRuntime,
    *,
    allow_query_token: bool = False,
) -> bool:
    try:
        _require_voice_auth(request, runtime, allow_query_token=allow_query_token)
        return True
    except HTTPException:
        return False


def _require_voice_service(
    runtime: DisplayRuntime,
    *,
    require_enabled: bool = True,
) -> HaVoiceService:
    svc = runtime.get_ha_voice_service()
    if svc is None:
        raise HTTPException(status_code=503, detail="HA voice service unavailable")
    if require_enabled and not runtime.config.ha_voice.enabled:
        raise HTTPException(
            status_code=503,
            detail="HA voice is disabled (enable ha_voice.enabled in config.yaml or /settings)",
        )
    return svc


def _require_desk_enabled(runtime: DisplayRuntime) -> None:
    if not runtime.config.desk_console.enabled:
        raise HTTPException(status_code=404, detail="Desk console is disabled in settings")


def _require_desk_monitor(runtime: DisplayRuntime) -> DeskMonitorCache:
    _require_desk_enabled(runtime)
    mon = runtime.get_desk_monitor()
    if mon is None:
        raise HTTPException(status_code=503, detail="Desk monitor unavailable")
    return mon


def _require_desk_orca_plugin(runtime: DisplayRuntime) -> DeskOrcaPlugin:
    _require_desk_enabled(runtime)
    if not runtime.config.desk_console.orca_enabled:
        raise HTTPException(
            status_code=503,
            detail="Orca remote plugin is disabled (enable desk_console.orca_enabled in /settings)",
        )
    plugin = runtime.get_desk_orca_plugin()
    if plugin is None:
        raise HTTPException(status_code=503, detail="Orca remote plugin unavailable")
    return plugin


def _desk_quick_queries(runtime: DisplayRuntime) -> list[dict[str, str]]:
    configured = runtime.config.desk_console.quick_queries
    return list(configured) if configured else list(DEFAULT_QUICK_QUERIES)


def _desk_mic_status(session: dict[str, object]) -> dict[str, object]:
    raw_text = session.get("stt_text") or session.get("query") or ""
    return {
        "state": str(session.get("state") or "idle"),
        "target": str(session.get("target") or "ha"),
        "session_id": str(session.get("session_id") or ""),
        "level": int(session.get("level") or 0),
        "elapsed_ms": int(session.get("elapsed_ms") or 0),
        "speech_detected": bool(session.get("speech_detected")),
        "text": str(raw_text),
        "reply": str(session.get("reply") or ""),
        "error": str(session.get("error") or ""),
        "updated_at": float(session.get("updated_at") or 0.0),
    }


def _desk_ha_state_payload(runtime: DisplayRuntime, voice_svc: HaVoiceService) -> dict[str, object]:
    status = voice_svc.get_status()
    session = status.get("session") or {}
    st = str(session.get("state") or "idle")
    query = str(session.get("query") or "")
    reply = str(session.get("reply") or "")
    err = str(session.get("error") or "")
    clip_id = str(session.get("clip_id") or "")
    updated_raw = float(session.get("updated_at") or 0.0)
    updated_str = (
        time.strftime("%H:%M:%S", time.localtime(updated_raw)) if updated_raw > 0.0 else ""
    )
    connected = bool(runtime.config.ha_api.enabled and runtime.config.ha_api.token)
    return {
        "seq": int(status.get("seq") or 1),
        "connected": connected,
        "source_type": "ha" if connected else "",
        "assist": {
            "status": st,
            "query": query,
            "reply": reply,
            "full_reply": reply or (err if st == "error" else ""),
            "tts_clip_id": clip_id,
            "tts_url": f"/api/desk/tts/{clip_id}" if clip_id else "",
            "tts_error": err if (reply and err) else "",
            "updated_at": updated_str,
        },
        "quick_queries": _desk_quick_queries(runtime),
    }


def _settings_payload(runtime: DisplayRuntime) -> dict[str, object]:
    cfg = runtime.config
    return {
        "stream_auto_wake": bool(cfg.display.streamdeck_auto_wake),
        "to_black_patch": bool(cfg.display.to_black_patch),
        "brightness": int(cfg.display.brightness),
        "ipad_enabled": bool(cfg.display.ipad_enabled),
        "media_auto_switch": bool(cfg.media.auto_switch),
        "media_return_delay_sec": int(round(float(cfg.media.return_delay_sec))),
        "camera_auto_overlay": bool(cfg.camera.auto_overlay),
        "camera_overlay_duration_sec": int(round(float(cfg.camera.duration_sec))),
        "ai_hud_enabled": bool(cfg.ai_hud.enabled),
        "ai_hud_auto_switch": bool(cfg.ai_hud.auto_switch),
        "ai_hud_idle_return_sec": int(round(float(cfg.ai_hud.idle_return_sec))),
        "ai_hud_auto_show_trends": bool(cfg.ai_hud.auto_show_trends),
        "ai_hud_auto_trends_duration_sec": int(round(float(cfg.ai_hud.auto_trends_duration_sec))),
        "codex_hud_enabled": bool(cfg.codex_hud.enabled),
        "codex_hud_auto_switch": bool(cfg.codex_hud.auto_switch),
        "codex_hud_idle_return_sec": int(round(float(cfg.codex_hud.idle_return_sec))),
        "codex_hud_bot_mode": str(cfg.codex_hud.bot_mode or "deprioritize"),
        "dsh_hud_enabled": bool(cfg.dsh_hud.enabled),
        "dsh_hud_auto_switch": bool(cfg.dsh_hud.auto_switch),
        "dsh_hud_idle_return_sec": int(round(float(cfg.dsh_hud.idle_return_sec))),
        "dsh_hud_bot_mode": str(cfg.dsh_hud.bot_mode or "deprioritize"),
        "ha_voice_enabled": bool(cfg.ha_voice.enabled),
        "ha_voice_mac_play": bool(cfg.ha_voice.mac_play),
        "ha_voice_auto_overlay": bool(cfg.ha_voice.auto_overlay),
        "ha_voice_allow_lan": bool(cfg.ha_voice.allow_lan),
        "ha_voice_reply_duration_sec": int(round(float(cfg.ha_voice.reply_duration_sec))),
        "desk_console_enabled": bool(cfg.desk_console.enabled),
        "desk_console_orca_enabled": bool(cfg.desk_console.orca_enabled),
        "notice_duration_sec": int(round(float(cfg.notice.duration_sec))),
    }


def _apply_settings(runtime: DisplayRuntime, values: dict[str, object]) -> dict[str, object]:
    cfg = runtime.config
    updates: dict[tuple[str, str], object] = {}
    needs_render = False
    needs_wake = False

    if "stream_auto_wake" in values:
        val = bool(values["stream_auto_wake"])
        cfg.display.streamdeck_auto_wake = val
        updates[("display", "streamdeck_auto_wake")] = val
    if "to_black_patch" in values:
        val = bool(values["to_black_patch"])
        updates[("display", "to_black_patch")] = val
    if "brightness" in values:
        val = max(0, min(100, int(values["brightness"])))
        cfg.display.brightness = val
        updates[("display", "brightness")] = val
    if "ipad_enabled" in values:
        val = bool(values["ipad_enabled"])
        cfg.display.ipad_enabled = val
        updates[("display", "ipad_enabled")] = val
    if "media_auto_switch" in values:
        val = bool(values["media_auto_switch"])
        cfg.media.auto_switch = val
        if not val:
            runtime.state.media_auto_suppressed = False
        updates[("media", "auto_switch")] = val
        needs_render = True
        needs_wake = True
    if "media_return_delay_sec" in values:
        val = max(0, min(300, int(values["media_return_delay_sec"])))
        cfg.media.return_delay_sec = float(val)
        updates[("media", "return_delay_sec")] = float(val)
        needs_wake = True
    if "camera_auto_overlay" in values:
        val = bool(values["camera_auto_overlay"])
        cfg.camera.auto_overlay = val
        updates[("camera", "auto_overlay")] = val
    if "camera_overlay_duration_sec" in values:
        val = max(3, min(300, int(values["camera_overlay_duration_sec"])))
        cfg.camera.duration_sec = float(val)
        updates[("camera", "duration_sec")] = float(val)
    if "ai_hud_enabled" in values:
        val = bool(values["ai_hud_enabled"])
        cfg.ai_hud.enabled = val
        updates[("ai_hud", "enabled")] = val
        needs_wake = True
    if "ai_hud_auto_switch" in values:
        val = bool(values["ai_hud_auto_switch"])
        cfg.ai_hud.auto_switch = val
        if not val:
            runtime.state.ai_auto_suppressed = False
            runtime.state.codex_auto_suppressed = False
            runtime.state.dsh_auto_suppressed = False
        updates[("ai_hud", "auto_switch")] = val
        needs_render = True
        needs_wake = True
    if "ai_hud_idle_return_sec" in values:
        val = max(0, min(3600, int(values["ai_hud_idle_return_sec"])))
        cfg.ai_hud.idle_return_sec = float(val)
        updates[("ai_hud", "idle_return_sec")] = float(val)
        needs_wake = True
    if "ai_hud_auto_show_trends" in values:
        val = bool(values["ai_hud_auto_show_trends"])
        cfg.ai_hud.auto_show_trends = val
        updates[("ai_hud", "auto_show_trends")] = val
        needs_wake = True
    if "ai_hud_auto_trends_duration_sec" in values:
        val = max(3, min(300, int(values["ai_hud_auto_trends_duration_sec"])))
        cfg.ai_hud.auto_trends_duration_sec = float(val)
        updates[("ai_hud", "auto_trends_duration_sec")] = float(val)
        needs_wake = True
    if "codex_hud_auto_switch" in values:
        val = bool(values["codex_hud_auto_switch"])
        cfg.codex_hud.auto_switch = val
        if not val:
            runtime.state.codex_auto_suppressed = False
        updates[("codex_hud", "auto_switch")] = val
        needs_wake = True
    if "codex_hud_idle_return_sec" in values:
        val = max(0, min(3600, int(values["codex_hud_idle_return_sec"])))
        cfg.codex_hud.idle_return_sec = float(val)
        updates[("codex_hud", "idle_return_sec")] = float(val)
        needs_wake = True
    if "codex_hud_enabled" in values:
        val = bool(values["codex_hud_enabled"])
        cfg.codex_hud.enabled = val
        updates[("codex_hud", "enabled")] = val
        needs_wake = True
    if "codex_hud_bot_mode" in values:
        val = str(values["codex_hud_bot_mode"] or "deprioritize").strip().lower()
        if val in ("deprioritize", "ignore", "include"):
            cfg.codex_hud.bot_mode = val
            updates[("codex_hud", "bot_mode")] = val
            needs_render = True
            needs_wake = True
    if "dsh_hud_auto_switch" in values:
        val = bool(values["dsh_hud_auto_switch"])
        cfg.dsh_hud.auto_switch = val
        if not val:
            runtime.state.dsh_auto_suppressed = False
        updates[("dsh_hud", "auto_switch")] = val
        needs_wake = True
    if "dsh_hud_idle_return_sec" in values:
        val = max(0, min(3600, int(values["dsh_hud_idle_return_sec"])))
        cfg.dsh_hud.idle_return_sec = float(val)
        updates[("dsh_hud", "idle_return_sec")] = float(val)
        needs_wake = True
    if "dsh_hud_enabled" in values:
        val = bool(values["dsh_hud_enabled"])
        cfg.dsh_hud.enabled = val
        updates[("dsh_hud", "enabled")] = val
        needs_wake = True
    if "dsh_hud_bot_mode" in values:
        val = str(values["dsh_hud_bot_mode"] or "deprioritize").strip().lower()
        if val in ("deprioritize", "ignore", "include"):
            cfg.dsh_hud.bot_mode = val
            updates[("dsh_hud", "bot_mode")] = val
            needs_render = True
            needs_wake = True
    if "ha_voice_enabled" in values:
        val = bool(values["ha_voice_enabled"])
        cfg.ha_voice.enabled = val
        updates[("ha_voice", "enabled")] = val
    if "ha_voice_mac_play" in values:
        val = bool(values["ha_voice_mac_play"])
        cfg.ha_voice.mac_play = val
        updates[("ha_voice", "mac_play")] = val
    if "ha_voice_auto_overlay" in values:
        val = bool(values["ha_voice_auto_overlay"])
        cfg.ha_voice.auto_overlay = val
        updates[("ha_voice", "auto_overlay")] = val
    if "ha_voice_allow_lan" in values:
        val = bool(values["ha_voice_allow_lan"])
        cfg.ha_voice.allow_lan = val
        updates[("ha_voice", "allow_lan")] = val
    if "ha_voice_reply_duration_sec" in values:
        val = max(3, min(120, int(values["ha_voice_reply_duration_sec"])))
        cfg.ha_voice.reply_duration_sec = float(val)
        updates[("ha_voice", "reply_duration_sec")] = float(val)
    if "desk_console_enabled" in values:
        val = bool(values["desk_console_enabled"])
        cfg.desk_console.enabled = val
        updates[("desk_console", "enabled")] = val
    if "desk_console_orca_enabled" in values:
        val = bool(values["desk_console_orca_enabled"])
        cfg.desk_console.orca_enabled = val
        updates[("desk_console", "orca_enabled")] = val
    if "notice_duration_sec" in values:
        val = max(1, min(300, int(values["notice_duration_sec"])))
        cfg.notice.duration_sec = float(val)
        updates[("notice", "duration_sec")] = float(val)

    if updates:
        target = cfg.source_path
        seed_from: Path | None = None
        if target is None or Path(target).resolve() == DEFAULT_CONFIG_PATH.resolve():
            target = LOCAL_CONFIG_PATH
            seed_from = DEFAULT_CONFIG_PATH
        update_yaml_config_file(target, updates, seed_from=seed_from)
        cfg.source_path = Path(target)

    if "ai_hud_enabled" in values:
        runtime.set_ai_hud_enabled(bool(values["ai_hud_enabled"]))
    if "codex_hud_enabled" in values:
        runtime.set_codex_hud_enabled(bool(values["codex_hud_enabled"]))
    if "codex_hud_bot_mode" in values:
        runtime.set_codex_bot_mode(str(values["codex_hud_bot_mode"]))
    if "dsh_hud_enabled" in values:
        runtime.set_dsh_hud_enabled(bool(values["dsh_hud_enabled"]))
    if "dsh_hud_bot_mode" in values:
        runtime.set_dsh_bot_mode(str(values["dsh_hud_bot_mode"]))
    if "ha_voice_enabled" in values:
        runtime.set_ha_voice_enabled(bool(values["ha_voice_enabled"]))
    if "desk_console_enabled" in values:
        runtime.set_desk_console_enabled(bool(values["desk_console_enabled"]))
    if "desk_console_orca_enabled" in values:
        runtime.set_desk_orca_enabled(bool(values["desk_console_orca_enabled"]))
    if "to_black_patch" in values:
        runtime.apply_to_black_patch(bool(values["to_black_patch"]))
    if "brightness" in values:
        runtime.set_brightness(int(cfg.display.brightness))
    elif needs_render:
        runtime.render_once(
            push_hardware=(runtime.state.hardware_connected and runtime.state.screen_on),
            sample_system=False,
        )
    if needs_wake:
        runtime.wake_loop()

    return _settings_payload(runtime)


class HaChartSeriesRequest(BaseModel):
    entity_id: str
    label: str = ""
    unit: str = ""
    color: str = ""
    decimals: int = 1
    min_span: float | None = None
    sub_entity_id: str | None = None
    sub_unit: str = ""
    sub_decimals: int | None = None
    sub_text: str = ""


class HaChartRequest(BaseModel):
    title: str = "传感器趋势"
    series: list[HaChartSeriesRequest] = Field(default_factory=list)
    hours: float = Field(default=24.0, ge=0.5, le=168.0)
    duration_sec: float = Field(default=30.0, ge=3.0, le=300.0)
    status_entity_id: str | None = None
    status_label: str = ""
    status_entity_id2: str | None = None
    status_label2: str = ""
    toggle: bool = True
    chart_key: str | None = None
    theme: str = ""


class HaCameraRequest(BaseModel):
    entity_id: str | None = None
    image_url: str | None = None
    caption: str = "门前画面"
    duration_sec: float | None = Field(default=None, ge=3.0, le=300.0)
    toggle: bool | None = None
    overlay_key: str | None = None
    automatic: bool = False


_INDEX_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Turing 3.5" · 虚拟屏预览</title>
  <style>
    :root { color-scheme: dark; }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      padding: 24px 16px 36px;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
      background: #0D111C;
      color: #F8FAFC;
      display: flex;
      justify-content: center;
    }
    .wrap { width: 100%; max-width: 920px; }
    .header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 14px;
      flex-wrap: wrap;
    }
    .title-row { display: flex; align-items: center; gap: 10px; }
    h1 { margin: 0; font-size: 20px; font-weight: 700; color: #F8FAFC; letter-spacing: -0.01em; }
    .pill {
      font-size: 11px;
      font-weight: 600;
      padding: 2px 8px;
      border-radius: 999px;
      color: #94A3B8;
      background: #151B2B;
      border: 1px solid #26324E;
    }
    .pill.ok {
      color: #34D399;
      background: rgba(52, 211, 153, 0.12);
      border-color: rgba(52, 211, 153, 0.32);
    }
    .pill.warn {
      color: #FBBF24;
      background: rgba(251, 191, 36, 0.12);
      border-color: rgba(251, 191, 36, 0.36);
    }
    .pill.err {
      color: #F87171;
      background: rgba(248, 113, 113, 0.12);
      border-color: rgba(248, 113, 113, 0.36);
    }
    .nav-links { display: flex; align-items: center; gap: 8px; }
    .nav-pill {
      color: #CBD5E1;
      text-decoration: none;
      font-size: 12px;
      font-weight: 600;
      background: #151B2B;
      border: 1px solid #26324E;
      border-radius: 999px;
      padding: 6px 12px;
      white-space: nowrap;
      transition: background .15s, border-color .15s;
    }
    .nav-pill:hover { background: #1E293B; border-color: #38BDF8; color: #F8FAFC; }
    .layout {
      display: flex;
      flex-wrap: wrap;
      gap: 14px;
      align-items: flex-start;
    }
    .bezel {
      background: #151B2B;
      border: 1px solid #26324E;
      border-radius: 10px;
      padding: 14px;
      display: flex;
      flex-direction: column;
      gap: 10px;
      flex: 0 1 510px;
    }
    #screen-img {
      width: 480px;
      max-width: 100%;
      height: auto;
      display: block;
      border-radius: 6px;
      border: 1px solid #1D273E;
      background: #000000;
    }
    .bezel-meta {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      font-size: 12px;
      color: #94A3B8;
      font-variant-numeric: tabular-nums;
    }
    .seq-tag {
      font-size: 11px;
      font-weight: 600;
      color: #CBD5E1;
      background: #101626;
      border: 1px solid #26324E;
      border-radius: 6px;
      padding: 2px 7px;
      white-space: nowrap;
    }
    .panel {
      flex: 1;
      min-width: 290px;
      background: #151B2B;
      border: 1px solid #26324E;
      border-left: 3px solid #38BDF8;
      border-radius: 10px;
      overflow: hidden;
    }
    .panel-sec { padding: 12px 15px; }
    .panel-sec + .panel-sec { border-top: 1px solid #1D273E; }
    .section-title {
      font-size: 12px;
      font-weight: 700;
      color: #CBD5E1;
      margin-bottom: 8px;
      display: flex;
      justify-content: space-between;
      align-items: center;
    }
    .status-grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 8px;
    }
    .stat-box {
      background: #101626;
      border: 1px solid #1D273E;
      border-radius: 8px;
      padding: 7px 10px;
    }
    .stat-k { color: #94A3B8; font-size: 11px; }
    .stat-v { color: #F8FAFC; font-size: 12.5px; font-weight: 600; margin-top: 2px; font-variant-numeric: tabular-nums; }
    .row { display: flex; gap: 7px; flex-wrap: wrap; align-items: center; }
    button {
      background: #101626;
      color: #CBD5E1;
      border: 1px solid #26324E;
      border-radius: 8px;
      padding: 6px 11px;
      cursor: pointer;
      font-size: 12px;
      font-weight: 600;
      font-family: inherit;
      transition: background .15s, border-color .15s;
    }
    button:hover { background: #1E293B; color: #F8FAFC; }
    button.active { background: #0284C7; border-color: #38BDF8; color: #F8FAFC; }
    .range-wrap { display: flex; align-items: center; gap: 8px; flex: 1; min-width: 140px; }
    .range-wrap input[type="range"] { flex: 1; accent-color: #38BDF8; cursor: pointer; }
    .range-val { font-size: 12.5px; font-weight: 700; color: #F8FAFC; min-width: 34px; text-align: right; font-variant-numeric: tabular-nums; }
    details.debug-box summary {
      font-size: 12px;
      font-weight: 600;
      color: #94A3B8;
      cursor: pointer;
      user-select: none;
      list-style: none;
      display: flex;
      align-items: center;
      justify-content: space-between;
    }
    details.debug-box summary::after { content: "展开"; font-size: 11px; color: #64748B; }
    details.debug-box[open] summary::after { content: "收起"; }
    .debug-body { display: flex; flex-direction: column; gap: 8px; margin-top: 10px; }
    input[type="text"], textarea, select {
      width: 100%;
      background: #0D111C;
      color: #F8FAFC;
      border: 1px solid #26324E;
      border-radius: 8px;
      padding: 6px 9px;
      font-size: 12.5px;
      font-family: inherit;
      outline: none;
    }
    input[type="text"]:focus, textarea:focus, select:focus { border-color: #38BDF8; }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="header">
      <div class="title-row">
        <h1>Turing 3.5" 虚拟屏预览</h1>
        <span class="pill" id="conn-pill">连接中</span>
      </div>
      <div class="nav-links">
        <a class="nav-pill" href="/desk">桌面中控</a>
        <a class="nav-pill" href="/ipad">iPad 副屏</a>
        <a class="nav-pill" href="/settings">功能设置</a>
      </div>
    </div>

    <div class="layout">
      <div class="bezel">
        <img id="screen-img" src="/preview/frame.png" width="480" height="320" alt="Virtual Screen" />
        <div class="bezel-meta">
          <span id="frame-meta">正在连接...</span>
          <span class="seq-tag" id="frame-seq-badge">#--</span>
        </div>
      </div>

      <div class="panel">
        <div class="panel-sec">
          <div class="section-title">运行状态</div>
          <div class="status-grid">
            <div class="stat-box"><div class="stat-k">硬件连接</div><div class="stat-v" id="st-hw">-</div></div>
            <div class="stat-box"><div class="stat-k">当前页面</div><div class="stat-v" id="st-page">-</div></div>
            <div class="stat-box"><div class="stat-k">背光状态</div><div class="stat-v" id="st-power">-</div></div>
            <div class="stat-box"><div class="stat-k">刷屏传输</div><div class="stat-v" id="st-perf">-</div></div>
          </div>
        </div>

        <div class="panel-sec">
          <div class="section-title">页面切换</div>
          <div class="row" id="page-buttons"></div>
        </div>

        <div class="panel-sec">
          <div class="section-title">背光与电源</div>
          <div class="row">
            <div class="range-wrap">
              <input id="br-slider" type="range" min="0" max="100" value="50" />
              <span class="range-val" id="br-label">50%</span>
            </div>
            <button id="btn-power-on">亮屏</button>
            <button id="btn-power-off">息屏</button>
            <button id="btn-clear">清插播</button>
          </div>
        </div>

        <div class="panel-sec">
          <details class="debug-box">
            <summary>调试 · 模拟插播通知 / 卡片</summary>
            <div class="debug-body">
              <input id="nt-title" type="text" value="门口有人按门铃" />
              <textarea id="nt-body" rows="2">快递员正在门口等待，请查看手机门禁或前门画面。</textarea>
              <div class="row">
                <select id="nt-level" style="flex:1">
                  <option value="info">普通通知 (info)</option>
                  <option value="warn">提醒 (warn)</option>
                  <option value="alert">告警 (alert)</option>
                </select>
                <button id="btn-notice" class="active">发送插播</button>
                <button id="btn-card">测试卡片</button>
              </div>
            </div>
          </details>
        </div>
      </div>
    </div>
  </div>

  <script>
    (function () {
      var imgEl = document.getElementById('screen-img');
      var brSlider = document.getElementById('br-slider');
      var brLabel = document.getElementById('br-label');
      var pillEl = document.getElementById('conn-pill');
      var seqEl = document.getElementById('frame-seq-badge');
      var currentPages = [];
      var lastSeq = -1;
      var lastEpoch = '';
      var pollTimer = null;
      var draggingSlider = false;

      function scheduleNext(ms) {
        if (pollTimer) clearTimeout(pollTimer);
        pollTimer = setTimeout(pollStatus, ms);
      }

      function loadFrameIfChanged(seq, epoch) {
        if (seq === lastSeq && epoch === lastEpoch) return;
        var loader = new Image();
        loader.onload = function () {
          loader.onload = null;
          loader.onerror = null;
          imgEl.src = loader.src;
          lastSeq = seq;
          lastEpoch = epoch;
        };
        loader.onerror = function () {
          loader.onload = null;
          loader.onerror = null;
        };
        loader.src = '/preview/frame.png?seq=' + encodeURIComponent(String(seq)) + '&e=' + encodeURIComponent(epoch || '');
      }

      async function postJson(url, payload) {
        await fetch(url, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: payload ? JSON.stringify(payload) : '{}'
        });
        scheduleNext(30);
      }

      async function pollStatus() {
        var nextDelay = 1000;
        try {
          var res = await fetch('/preview/status', { cache: 'no-store' });
          if (!res.ok) throw new Error('HTTP ' + res.status);
          var st = await res.json();

          pillEl.textContent = st.hardware_connected ? '硬件在线' : '虚拟预览';
          pillEl.className = 'pill ' + (st.hardware_connected ? 'ok' : 'warn');

          document.getElementById('st-hw').textContent = st.hardware_connected ? st.hardware_port : '未接真机';
          document.getElementById('st-page').textContent = st.overlay_active ? (st.active_page_id + ' [插播]') : st.active_page_id;
          document.getElementById('st-power').textContent = st.screen_on ? ('开启 (' + st.brightness + '%)') : '已息屏';
          if (st.last_present) {
            document.getElementById('st-perf').textContent =
              (st.last_present.bytes_sent / 1024).toFixed(1) + ' KB / ' + st.last_present.elapsed_ms + ' ms';
          } else {
            document.getElementById('st-perf').textContent = '虚拟渲染';
          }
          document.getElementById('frame-meta').textContent =
            st.system.hostname + ' · CPU ' + st.system.cpu_percent + '% · 内存 ' + st.system.mem_percent + '%';

          var seq = typeof st.frame_seq === 'number' ? st.frame_seq : 0;
          var epoch = typeof st.frame_epoch === 'string' ? st.frame_epoch : '';
          seqEl.textContent = '#' + seq;
          loadFrameIfChanged(seq, epoch);

          if (!draggingSlider) {
            brSlider.value = st.brightness;
            brLabel.textContent = st.brightness + '%';
          }

          var container = document.getElementById('page-buttons');
          if (JSON.stringify(currentPages) !== JSON.stringify(st.page_ids) || container.dataset.active !== st.active_page_id) {
            currentPages = st.page_ids;
            container.dataset.active = st.active_page_id;
            container.innerHTML = '';
            st.page_ids.forEach(function (pid) {
              var btn = document.createElement('button');
              btn.textContent = pid;
              if (pid === st.active_page_id) btn.className = 'active';
              btn.onclick = function () { postJson('/preview/page', { page_id: pid }); };
              container.appendChild(btn);
            });
          }
        } catch (e) {
          pillEl.textContent = '连接断开';
          pillEl.className = 'pill err';
          nextDelay = 2500;
        }
        scheduleNext(nextDelay);
      }

      brSlider.addEventListener('input', function () {
        draggingSlider = true;
        brLabel.textContent = brSlider.value + '%';
      });
      brSlider.addEventListener('change', function () {
        draggingSlider = false;
        postJson('/preview/brightness', { brightness: Number(brSlider.value) });
      });
      document.getElementById('btn-power-on').onclick = function () { postJson('/preview/power', { on: true }); };
      document.getElementById('btn-power-off').onclick = function () { postJson('/preview/power', { on: false }); };
      document.getElementById('btn-clear').onclick = function () { postJson('/preview/clear-overlay'); };
      document.getElementById('btn-notice').onclick = function () {
        postJson('/preview/demo-notice', {
          title: document.getElementById('nt-title').value,
          body: document.getElementById('nt-body').value,
          level: document.getElementById('nt-level').value,
          duration_sec: 8
        });
      };
      document.getElementById('btn-card').onclick = function () {
        postJson('/api/card', {
          title: 'AI 动态卡片示例',
          items: [
            { label: '构建状态', value: 'PASS', color: '#34D399' },
            { label: '耗时', value: '12.4', unit: 's', color: '#38BDF8' },
            { label: '任务队列', value: '3/3', color: '#A78BFA' },
            { label: '当前功耗', value: '312', unit: 'W', color: '#FBBF24' }
          ],
          chart_values: [18, 25, 42, 37, 55, 48, 30, 22],
          footer: '由 HTTP /api/card 或 MCP screen_render_card 生成',
          duration_sec: 8
        });
      };

      pollStatus();
    })();
  </script>
</body>
</html>
"""

_SETTINGS_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Turing 3.5" · 功能设置</title>
  <style>
    :root { color-scheme: dark; }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      padding: 24px 16px 36px;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
      background: #0D111C;
      color: #F8FAFC;
      display: flex;
      justify-content: center;
    }
    .wrap { width: 100%; max-width: 680px; }
    .header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 14px;
      flex-wrap: wrap;
    }
    .title-row { display: flex; align-items: center; gap: 10px; }
    h1 { margin: 0; font-size: 20px; font-weight: 700; color: #F8FAFC; letter-spacing: -0.01em; }
    .status-pill {
      font-size: 11px;
      font-weight: 600;
      padding: 2px 8px;
      border-radius: 999px;
      color: #34D399;
      background: rgba(52, 211, 153, 0.12);
      border: 1px solid rgba(52, 211, 153, 0.32);
    }
    .status-pill.dirty {
      color: #FBBF24;
      background: rgba(251, 191, 36, 0.12);
      border-color: rgba(251, 191, 36, 0.36);
    }
    .nav-links { display: flex; align-items: center; gap: 8px; }
    .nav-pill {
      color: #CBD5E1;
      text-decoration: none;
      font-size: 12px;
      font-weight: 600;
      background: #151B2B;
      border: 1px solid #26324E;
      border-radius: 999px;
      padding: 6px 12px;
      white-space: nowrap;
      transition: background .15s, border-color .15s, opacity .15s;
    }
    .nav-pill:hover { background: #1E293B; border-color: #38BDF8; color: #F8FAFC; }
    .nav-pill.dimmed { opacity: 0.4; pointer-events: none; }
    .card {
      background: #151B2B;
      border: 1px solid #26324E;
      border-radius: 10px;
      overflow: hidden;
    }
    .card.accent-cyan { border-left: 3px solid #38BDF8; }
    .card.accent-emerald { border-left: 3px solid #34D399; }
    .card + .card { margin-top: 12px; }
    .card-title {
      padding: 9px 16px;
      font-size: 12px;
      font-weight: 700;
      color: #CBD5E1;
      letter-spacing: 0.04em;
      background: #101626;
      border-bottom: 1px solid #1D273E;
    }
    .item {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
      padding: 12px 16px;
    }
    .item.sub-item {
      position: relative;
      padding-left: 38px;
      background: rgba(13, 17, 28, 0.35);
    }
    .item.sub-item::before {
      content: "";
      position: absolute;
      left: 22px;
      top: 10px;
      bottom: 10px;
      width: 2px;
      border-radius: 2px;
      background: #26324E;
    }
    .item + .item { border-top: 1px solid #1D273E; }
    .info { min-width: 0; flex: 1; }
    .name {
      font-size: 14px;
      font-weight: 600;
      color: #F8FAFC;
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .dot {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      flex: 0 0 auto;
    }
    .desc {
      margin-top: 3px;
      font-size: 12px;
      color: #94A3B8;
      line-height: 1.4;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .controls { display: flex; align-items: center; gap: 10px; flex: 0 0 auto; }
    .num-field {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      background: #0D111C;
      border: 1px solid #26324E;
      border-radius: 8px;
      padding: 4px 8px;
      font-size: 12px;
      color: #94A3B8;
      transition: border-color .15s, opacity .15s;
    }
    .num-field:focus-within { border-color: #38BDF8; }
    .num-field.invalid { border-color: #F87171; }
    .num-field input {
      width: 48px;
      border: 0;
      outline: 0;
      background: transparent;
      color: #F8FAFC;
      font-size: 13px;
      font-weight: 600;
      text-align: right;
      font-family: inherit;
      font-variant-numeric: tabular-nums;
      padding: 0;
    }
    .num-field input::-webkit-outer-spin-button,
    .num-field input::-webkit-inner-spin-button { -webkit-appearance: none; margin: 0; }
    .num-field input[type="number"] { -moz-appearance: textfield; appearance: textfield; }
    .num-field.disabled { opacity: 0.4; }
    .num-field.disabled input { pointer-events: none; }
    .select-field {
      display: inline-flex;
      align-items: center;
      background: #0D111C;
      border: 1px solid #26324E;
      border-radius: 8px;
      padding: 4px 8px;
      transition: border-color .15s, opacity .15s;
    }
    .select-field:focus-within { border-color: #38BDF8; }
    .select-field select {
      border: 0;
      outline: 0;
      background: transparent;
      color: #F8FAFC;
      font-size: 12px;
      font-weight: 600;
      font-family: inherit;
      cursor: pointer;
    }
    .select-field select option { background: #151B2B; color: #F8FAFC; }
    .select-field.disabled { opacity: 0.45; }
    .select-field.disabled select { pointer-events: none; }
    .range-wrap { display: flex; align-items: center; gap: 10px; }
    .range-wrap input[type="range"] {
      width: 136px;
      accent-color: #38BDF8;
      cursor: pointer;
    }
    .range-val {
      min-width: 38px;
      text-align: right;
      font-size: 13px;
      font-weight: 700;
      color: #F8FAFC;
      font-variant-numeric: tabular-nums;
    }
    .switch { position: relative; display: inline-block; width: 42px; height: 24px; flex: 0 0 auto; cursor: pointer; }
    .switch.disabled { opacity: 0.4; pointer-events: none; }
    .switch input { opacity: 0; width: 0; height: 0; position: absolute; }
    .track {
      position: absolute;
      inset: 0;
      border-radius: 999px;
      background: #24304A;
      border: 1px solid #26324E;
      transition: background .15s, border-color .15s;
    }
    .thumb {
      position: absolute;
      top: 2px;
      left: 2px;
      width: 18px;
      height: 18px;
      border-radius: 50%;
      background: #94A3B8;
      transition: transform .15s, background .15s;
    }
    .switch input:checked + .track { background: #0284C7; border-color: #38BDF8; }
    .switch input:checked + .track .thumb { transform: translateX(18px); background: #F8FAFC; }
    .action-bar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-top: 14px;
      padding: 0 2px;
    }
    .change-hint { font-size: 12px; color: #94A3B8; }
    .actions { display: flex; gap: 8px; }
    button {
      background: #151B2B;
      color: #CBD5E1;
      border: 1px solid #26324E;
      border-radius: 8px;
      padding: 7px 14px;
      cursor: pointer;
      font-size: 12.5px;
      font-weight: 600;
      font-family: inherit;
      transition: background .15s, border-color .15s, opacity .15s;
    }
    button:hover:not(:disabled) { background: #1E293B; color: #F8FAFC; }
    button:disabled { opacity: 0.45; cursor: default; }
    button.primary { background: #0284C7; border-color: #38BDF8; color: #F8FAFC; }
    button.primary:hover:not(:disabled) { background: #0369A1; }
    .toast {
      position: fixed;
      left: 50%;
      bottom: 24px;
      transform: translateX(-50%);
      background: #151B2B;
      border: 1px solid #38BDF8;
      color: #F8FAFC;
      padding: 9px 15px;
      border-radius: 10px;
      font-size: 12.5px;
      opacity: 0;
      pointer-events: none;
      transition: opacity .18s;
    }
    .toast.show { opacity: 1; }
    @media (max-width: 560px) {
      .item { flex-direction: column; align-items: stretch; gap: 10px; }
      .controls { justify-content: flex-end; }
      .desc { white-space: normal; }
      .action-bar { flex-direction: column; align-items: stretch; }
      .actions { justify-content: flex-end; }
    }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="header">
      <div class="title-row">
        <h1>功能设置</h1>
        <span class="status-pill" id="status-pill">已同步</span>
      </div>
      <div class="nav-links">
        <a class="nav-pill" href="/">← 预览</a>
        <a class="nav-pill" href="/desk">桌面中控</a>
        <a class="nav-pill" id="ipad-link" href="/ipad">iPad 副屏</a>
      </div>
    </div>

    <div class="card accent-cyan">
      <div class="card-title">自动联动</div>

      <div class="item">
        <div class="info">
          <div class="name"><span class="dot" style="background:#EF4444"></span>音乐播放自动插屏</div>
          <div class="desc">播歌自动切入，停播后按设定秒数退回主页</div>
        </div>
        <div class="controls">
          <label class="num-field" id="field-media_return_delay_sec">
            <input type="number" id="opt-media_return_delay_sec" min="0" max="300" step="1" data-enable-by="media_auto_switch" />
            <span>秒</span>
          </label>
          <label class="switch">
            <input type="checkbox" id="opt-media_auto_switch" />
            <span class="track"><span class="thumb"></span></span>
          </label>
        </div>
      </div>

      <div class="item">
        <div class="info">
          <div class="name"><span class="dot" style="background:#FBBF24"></span>摄像头自动插屏</div>
          <div class="desc">收到 HA 推送时自动弹出抓拍画面</div>
        </div>
        <div class="controls">
          <label class="num-field" id="field-camera_overlay_duration_sec">
            <input type="number" id="opt-camera_overlay_duration_sec" min="3" max="300" step="1" data-enable-by="camera_auto_overlay" />
            <span>秒</span>
          </label>
          <label class="switch">
            <input type="checkbox" id="opt-camera_auto_overlay" />
            <span class="track"><span class="thumb"></span></span>
          </label>
        </div>
      </div>

      <div class="item">
        <div class="info">
          <div class="name"><span class="dot" style="background:#A78BFA"></span>AI HUD 自动插屏（总开关）</div>
          <div class="desc">允许 AGY / DSH 执行时自动接管主屏，任务结束后按设定秒数展示柱状复盘页并退回主页</div>
        </div>
        <div class="controls">
          <label class="num-field" id="field-ai_hud_idle_return_sec">
            <input type="number" id="opt-ai_hud_idle_return_sec" min="0" max="3600" step="5" data-enable-by="ai_hud_auto_switch" />
            <span>秒</span>
          </label>
          <label class="switch">
            <input type="checkbox" id="opt-ai_hud_auto_switch" />
            <span class="track"><span class="thumb"></span></span>
          </label>
        </div>
      </div>

      <div class="item sub-item">
        <div class="info">
          <div class="name"><span class="dot" style="background:#38BDF8"></span>AGY 会话监控（独立开关）</div>
          <div class="desc">监控 Antigravity 会话状态，关闭后零采集且清空状态</div>
        </div>
        <div class="controls">
          <label class="switch">
            <input type="checkbox" id="opt-ai_hud_enabled" />
            <span class="track"><span class="thumb"></span></span>
          </label>
        </div>
      </div>

      <div class="item sub-item">
        <div class="info">
          <div class="name"><span class="dot" style="background:#E2E8F0"></span>Codex 会话监控（独立开关）</div>
          <div class="desc">增量读取 ~/.codex/sessions，关闭后零扫描且清空状态</div>
        </div>
        <div class="controls">
          <label class="select-field" id="field-codex_hud_bot_mode" title="Bot 会话显示策略">
            <select id="opt-codex_hud_bot_mode" data-enable-by="codex_hud_enabled">
              <option value="deprioritize">Bot 降权</option>
              <option value="ignore">忽略全部 Bot</option>
              <option value="include">显示全部 Bot</option>
            </select>
          </label>
          <label class="switch">
            <input type="checkbox" id="opt-codex_hud_enabled" />
            <span class="track"><span class="thumb"></span></span>
          </label>
        </div>
      </div>

      <div class="item sub-item">
        <div class="info">
          <div class="name"><span class="dot" style="background:#7C8CFF"></span>DSH 会话监控（独立开关）</div>
          <div class="desc">独立读取 ~/.dsh/sessions，关闭后零后台扫描且清空状态</div>
        </div>
        <div class="controls">
          <label class="select-field" id="field-dsh_hud_bot_mode" title="Bot 会话显示策略">
            <select id="opt-dsh_hud_bot_mode" data-enable-by="dsh_hud_enabled">
              <option value="deprioritize">仅主任务 Bot</option>
              <option value="ignore">忽略全部 Bot</option>
              <option value="include">显示全部 Bot</option>
            </select>
          </label>
          <label class="switch">
            <input type="checkbox" id="opt-dsh_hud_enabled" />
            <span class="track"><span class="thumb"></span></span>
          </label>
        </div>
      </div>

      <div class="item sub-item">
        <div class="info">
          <div class="name"><span class="dot" style="background:#A5B4FC"></span>任务结束自动显示趋势图</div>
          <div class="desc">任务完成后先显示增长趋势图，再展示柱状复盘页；关闭则直接展示柱状图</div>
        </div>
        <div class="controls">
          <label class="num-field" id="field-ai_hud_auto_trends_duration_sec">
            <input type="number" id="opt-ai_hud_auto_trends_duration_sec" min="3" max="300" step="1" data-enable-by="ai_hud_auto_show_trends" />
            <span>秒</span>
          </label>
          <label class="switch">
            <input type="checkbox" id="opt-ai_hud_auto_show_trends" />
            <span class="track"><span class="thumb"></span></span>
          </label>
        </div>
      </div>

      <div class="item">
        <div class="info">
          <div class="name"><span class="dot" style="background:#38BDF8"></span>Stream Deck 自动唤醒</div>
          <div class="desc">Mac 唤醒后自动检测并恢复异常连接</div>
        </div>
        <div class="controls">
          <label class="switch">
            <input type="checkbox" id="opt-stream_auto_wake" />
            <span class="track"><span class="thumb"></span></span>
          </label>
        </div>
      </div>

      <div class="item">
        <div class="info">
          <div class="name"><span class="dot" style="background:#34D399"></span>iPad 页面功能</div>
          <div class="desc">开放 /ipad 全屏副屏（兼容 iPad 2 Safari）</div>
        </div>
        <div class="controls">
          <label class="switch">
            <input type="checkbox" id="opt-ipad_enabled" />
            <span class="track"><span class="thumb"></span></span>
          </label>
        </div>
      </div>
    </div>

    <div class="card accent-emerald">
      <div class="card-title">显示与通知</div>

      <div class="item">
        <div class="info">
          <div class="name">默认亮度</div>
          <div class="desc">启动、唤醒及当前屏幕背光亮度</div>
        </div>
        <div class="controls">
          <div class="range-wrap">
            <input type="range" id="opt-brightness" min="0" max="100" step="1" />
            <span class="range-val" id="val-brightness">50%</span>
          </div>
        </div>
      </div>

      <div class="item">
        <div class="info">
          <div class="name">系统通知默认时长</div>
          <div class="desc">通知未指定时长时的默认停留秒数</div>
        </div>
        <div class="controls">
          <label class="num-field" id="field-notice_duration_sec">
            <input type="number" id="opt-notice_duration_sec" min="1" max="300" step="1" />
            <span>秒</span>
          </label>
        </div>
      </div>

      <div class="item">
        <div class="info">
          <div class="name">息屏硬件快清</div>
          <div class="desc">开启使用硬件快清 + 160×320 黑条；关闭改用保守整帧黑图</div>
        </div>
        <div class="controls">
          <label class="switch">
            <input type="checkbox" id="opt-to_black_patch" />
            <span class="track"><span class="thumb"></span></span>
          </label>
        </div>
      </div>
    </div>

    <div class="card accent-cyan">
      <div class="card-title">HA 语音助手</div>

      <div class="item">
        <div class="info">
          <div class="name"><span class="dot" style="background:#38BDF8"></span>启用 HA 语音助手</div>
          <div class="desc">复用 ha_api 连接 HA 原生 STT/Assist/固定声线 TTS（Stream Deck：/api/sd/voice/toggle）</div>
        </div>
        <div class="controls">
          <label class="switch">
            <input type="checkbox" id="opt-ha_voice_enabled" />
            <span class="track"><span class="thumb"></span></span>
          </label>
        </div>
      </div>

      <div class="item sub-item">
        <div class="info">
          <div class="name">Mac 本机播报</div>
          <div class="desc">收到 HA TTS 音频后通过 Mac 音箱（afplay）自动播报</div>
        </div>
        <div class="controls">
          <label class="switch">
            <input type="checkbox" id="opt-ha_voice_mac_play" data-enable-by="ha_voice_enabled" />
            <span class="track"><span class="thumb"></span></span>
          </label>
        </div>
      </div>

      <div class="item sub-item">
        <div class="info">
          <div class="name">小屏语音反馈卡片</div>
          <div class="desc">聆听中、思考中及 HA 回复自动弹出到小屏</div>
        </div>
        <div class="controls">
          <label class="switch">
            <input type="checkbox" id="opt-ha_voice_auto_overlay" data-enable-by="ha_voice_enabled" />
            <span class="track"><span class="thumb"></span></span>
          </label>
        </div>
      </div>

      <div class="item sub-item">
        <div class="info">
          <div class="name">允许局域网语音访问</div>
          <div class="desc">允许内网 Android / iPad 副屏触发语音与收听播报（配置 api_token 时仍强制鉴权）</div>
        </div>
        <div class="controls">
          <label class="switch">
            <input type="checkbox" id="opt-ha_voice_allow_lan" data-enable-by="ha_voice_enabled" />
            <span class="track"><span class="thumb"></span></span>
          </label>
        </div>
      </div>

      <div class="item sub-item">
        <div class="info">
          <div class="name">回复卡片停留时长</div>
          <div class="desc">HA 语音回复卡片在小屏上的显示秒数</div>
        </div>
        <div class="controls">
          <label class="num-field" id="field-ha_voice_reply_duration_sec">
            <input type="number" id="opt-ha_voice_reply_duration_sec" min="3" max="120" step="1" data-enable-by="ha_voice_enabled" />
            <span>秒</span>
          </label>
        </div>
      </div>
    </div>

    <div class="card accent-cyan">
      <div class="card-title">桌面中控台 (/desk)</div>

      <div class="item">
        <div class="info">
          <div class="name"><span class="dot" style="background:#ED926A"></span>启用桌面中控页 (/desk)</div>
          <div class="desc">小米 5 / 手机陶土橙触控中控页（免 PIN 直连，复用 ha_api 与 ha_voice）</div>
        </div>
        <div class="controls">
          <label class="switch">
            <input type="checkbox" id="opt-desk_console_enabled" />
            <span class="track"><span class="thumb"></span></span>
          </label>
        </div>
      </div>

      <div class="item sub-item">
        <div class="info">
          <div class="name">启用 Orca 遥控插件</div>
          <div class="desc">临时体验用的 Orca 会话与 Local Suggest Tab，Mosaico 到货后可随时关闭</div>
        </div>
        <div class="controls">
          <label class="switch">
            <input type="checkbox" id="opt-desk_console_orca_enabled" data-enable-by="desk_console_enabled" />
            <span class="track"><span class="thumb"></span></span>
          </label>
        </div>
      </div>
    </div>

    <div class="action-bar">
      <span class="change-hint" id="change-hint">写入 config.yaml 并实时生效</span>
      <div class="actions">
        <button type="button" id="btn-reset" disabled>重置</button>
        <button type="button" id="btn-save" class="primary" disabled>保存设置</button>
      </div>
    </div>
  </div>
  <div class="toast" id="toast"></div>

  <script>
    (function () {
      var INITIAL = __INITIAL_SETTINGS__;
      var keys = Object.keys(INITIAL);
      var hintEl = document.getElementById('change-hint');
      var pillEl = document.getElementById('status-pill');
      var ipadLinkEl = document.getElementById('ipad-link');
      var brValEl = document.getElementById('val-brightness');
      var resetBtn = document.getElementById('btn-reset');
      var saveBtn = document.getElementById('btn-save');
      var toastEl = document.getElementById('toast');
      var toastTimer = null;
      var saving = false;
      var dirtyCount = 0;

      function showToast(text) {
        toastEl.textContent = text;
        toastEl.classList.add('show');
        if (toastTimer) clearTimeout(toastTimer);
        toastTimer = setTimeout(function () { toastEl.classList.remove('show'); }, 2200);
      }

      function refreshFieldStates() {
        keys.forEach(function (key) {
          var input = document.getElementById('opt-' + key);
          if (!input) return;
          if (key === 'brightness' && brValEl) {
            brValEl.textContent = input.value + '%';
          }
          if (key === 'ipad_enabled' && ipadLinkEl) {
            ipadLinkEl.classList.toggle('dimmed', !input.checked);
          }
          if (input.dataset.enableBy) {
            var master = document.getElementById('opt-' + input.dataset.enableBy);
            var field = document.getElementById('field-' + key);
            var disabled = Boolean(master && !master.checked);
            input.disabled = disabled;
            if (field) field.classList.toggle('disabled', disabled);
          }
          var fieldBox = document.getElementById('field-' + key);
          if (fieldBox) fieldBox.classList.remove('invalid');
        });
      }

      function refreshChanges() {
        var changed = 0;
        keys.forEach(function (key) {
          var input = document.getElementById('opt-' + key);
          if (!input) return;
          if (typeof INITIAL[key] === 'boolean') {
            if (input.checked !== Boolean(INITIAL[key])) changed += 1;
          } else if (typeof INITIAL[key] === 'string') {
            if (String(input.value || '') !== String(INITIAL[key])) changed += 1;
          } else {
            var raw = String(input.value || '').trim();
            if (raw === '' || Number(raw) !== Number(INITIAL[key])) changed += 1;
          }
        });
        dirtyCount = changed;
        if (!saving) {
          resetBtn.disabled = changed === 0;
          saveBtn.disabled = changed === 0;
          pillEl.textContent = changed ? ('未保存 · ' + changed + ' 项') : '已同步';
          pillEl.className = 'status-pill' + (changed ? ' dirty' : '');
          hintEl.textContent = changed ? ('已修改 ' + changed + ' 项（Ctrl/Cmd+S 保存）') : '写入 config.yaml 并实时生效';
        }
      }

      function applyInitial() {
        keys.forEach(function (key) {
          var input = document.getElementById('opt-' + key);
          if (!input) return;
          if (typeof INITIAL[key] === 'boolean') {
            input.checked = Boolean(INITIAL[key]);
          } else {
            input.value = INITIAL[key];
          }
        });
        refreshFieldStates();
        refreshChanges();
      }

      function saveSettings() {
        if (saving || dirtyCount === 0) return;
        var payload = {};
        for (var i = 0; i < keys.length; i++) {
          var key = keys[i];
          var input = document.getElementById('opt-' + key);
          if (!input) continue;
          if (typeof INITIAL[key] === 'boolean') {
            payload[key] = input.checked;
            continue;
          }
          if (typeof INITIAL[key] === 'string') {
            payload[key] = String(input.value || '');
            continue;
          }
          var raw = String(input.value || '').trim();
          var num = Number(raw);
          var min = input.min !== '' ? Number(input.min) : -Infinity;
          var max = input.max !== '' ? Number(input.max) : Infinity;
          if (raw === '' || isNaN(num) || num < min || num > max) {
            var fieldBox = document.getElementById('field-' + key);
            if (fieldBox) fieldBox.classList.add('invalid');
            if (!input.disabled) input.focus();
            showToast('请检查数值范围（' + min + ' ~ ' + max + '）');
            return;
          }
          payload[key] = Math.round(num);
        }

        saving = true;
        saveBtn.disabled = true;
        resetBtn.disabled = true;
        hintEl.textContent = '保存中...';
        fetch('/api/settings', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        }).then(function (resp) {
          if (!resp.ok) throw new Error('HTTP ' + resp.status);
          return resp.json();
        }).then(function (data) {
          if (data.settings) INITIAL = data.settings;
          saving = false;
          applyInitial();
          showToast('设置已保存并生效');
        }).catch(function (err) {
          saving = false;
          refreshChanges();
          showToast('保存失败：' + err.message);
        });
      }

      keys.forEach(function (key) {
        var input = document.getElementById('opt-' + key);
        if (!input) return;
        var evt = (typeof INITIAL[key] === 'boolean' || typeof INITIAL[key] === 'string') ? 'change' : 'input';
        input.addEventListener(evt, function () {
          refreshFieldStates();
          refreshChanges();
        });
      });

      resetBtn.addEventListener('click', function () {
        applyInitial();
        showToast('已恢复初始状态');
      });

      saveBtn.addEventListener('click', saveSettings);

      document.addEventListener('keydown', function (e) {
        if ((e.metaKey || e.ctrlKey) && (e.key === 's' || e.key === 'S')) {
          e.preventDefault();
          saveSettings();
        }
      });

      applyInitial();
    })();
  </script>
</body>
</html>
"""

_KIOSK_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-status-bar-style" content="black" />
  <meta name="apple-mobile-web-app-title" content="Turing HUD" />
  <meta name="format-detection" content="telephone=no" />
  <title>Turing HUD · Kiosk</title>
  <style>
    html, body {
      margin: 0;
      padding: 0;
      width: 100%;
      height: 100%;
      overflow: hidden;
      background: #000000;
      color: #e2e8f0;
      -webkit-user-select: none;
      -webkit-touch-callout: none;
      -webkit-tap-highlight-color: rgba(0, 0, 0, 0);
      font-family: -apple-system, "Helvetica Neue", "PingFang SC", sans-serif;
    }
    #stage {
      position: fixed;
      top: 0;
      left: 0;
      right: 0;
      bottom: 0;
      background: #000000;
      overflow: hidden;
    }
    #screen-img {
      position: absolute;
      display: block;
      background: #000000;
      border: 0;
    }
    #sleep-mask {
      position: fixed;
      top: 0;
      left: 0;
      right: 0;
      bottom: 0;
      background: #000000;
      display: none;
      z-index: 20;
    }
    #conn-banner {
      position: fixed;
      top: 12px;
      left: 50%;
      margin-left: -120px;
      width: 240px;
      text-align: center;
      padding: 6px 10px;
      border-radius: 999px;
      background: rgba(15, 23, 42, 0.88);
      border: 1px solid #334155;
      color: #fbbf24;
      font-size: 13px;
      display: none;
      z-index: 30;
    }
    #hud-bar {
      position: fixed;
      left: 0;
      right: 0;
      bottom: 16px;
      text-align: center;
      display: none;
      z-index: 25;
    }
    #hud-panel {
      display: inline-block;
      background: rgba(15, 23, 42, 0.90);
      border: 1px solid #334155;
      border-radius: 14px;
      padding: 6px 8px;
    }
    .hud-btn {
      display: inline-block;
      margin: 4px 5px;
      padding: 10px 16px;
      font-size: 15px;
      border-radius: 10px;
      background: #1e293b;
      color: #f8fafc;
      border: 1px solid #475569;
      -webkit-appearance: none;
    }
    .hud-btn-warn {
      background: #7c2d12;
      border-color: #f59e0b;
    }
    .hud-btn-active {
      background: #0284c7;
      border-color: #38bdf8;
      color: #ffffff;
    }
  </style>
</head>
<body>
  <div id="stage">
    <img id="screen-img" alt="Turing Screen" />
  </div>
  <div id="sleep-mask"></div>
  <div id="conn-banner">连接中...</div>
  <audio id="voice-audio-el" preload="auto"></audio>
  <div id="hud-bar">
    <div id="hud-panel">
      <button type="button" class="hud-btn" id="btn-voice-toggle" data-action="voice" style="display:none">HA 语音</button>
      <button type="button" class="hud-btn" id="btn-voice-audio" data-action="voice-audio" style="display:none">手机播报:关</button>
      <button type="button" class="hud-btn" data-action="camera">门前镜头</button>
      <button type="button" class="hud-btn" data-page="night_clock">极简夜钟</button>
      <button type="button" class="hud-btn" data-url="/api/sd/page/next">切页</button>
      <button type="button" class="hud-btn" data-url="/api/sd/ai/cycle">AI 轮切</button>
      <button type="button" class="hud-btn" data-url="/api/sd/page/peek/desk_home">主页</button>
      <button type="button" class="hud-btn" data-url="/api/sd/overlay/clear">清插播</button>
      <button type="button" class="hud-btn hud-btn-warn" data-url="/api/sd/power/toggle">亮/息屏</button>
      <button type="button" class="hud-btn" data-action="refresh">刷新</button>
    </div>
  </div>
  <script>
    (function () {
      var imgEl = document.getElementById('screen-img');
      var stageEl = document.getElementById('stage');
      var sleepEl = document.getElementById('sleep-mask');
      var connEl = document.getElementById('conn-banner');
      var hudEl = document.getElementById('hud-bar');
      var hudButtons = hudEl.getElementsByTagName('button');
      var audioEl = document.getElementById('voice-audio-el');
      var voiceToggleBtn = document.getElementById('btn-voice-toggle');
      var voiceAudioBtn = document.getElementById('btn-voice-audio');

      function getParam(name) {
        var search = window.location.search || '';
        if (search.charAt(0) === '?') search = search.slice(1);
        if (!search) return null;
        var parts = search.split('&');
        for (var i = 0; i < parts.length; i++) {
          var pair = parts[i].split('=');
          if (decodeURIComponent(pair[0] || '') === name) {
            return decodeURIComponent((pair[1] || '').replace(/\\+/g, ' '));
          }
        }
        return null;
      }

      var rawInterval = parseInt(getParam('interval') || '800', 10);
      if (isNaN(rawInterval)) rawInterval = 800;
      var pollMs = Math.max(300, Math.min(10000, rawInterval));

      var rawReload = parseFloat(getParam('reload_hours') || '6');
      if (isNaN(rawReload) || rawReload < 0) rawReload = 6;
      var reloadMs = rawReload > 0 ? rawReload * 3600000 : 0;

      var bootAt = Date.now();
      var lastSeq = -1;
      var lastEpoch = '';
      var hasFrame = false;
      var screenOn = true;
      var hudVisible = false;
      var hudTimer = null;
      var pollTimer = null;
      var inFlight = false;
      var failCount = 0;
      var bannerHoldUntil = 0;
      var voiceToken = getParam('token') || '';
      var voiceBootstrapped = false;
      var lastVoiceClipId = '';
      var voiceAudioOn = false;
      var voiceState = 'idle';
      var SILENT_WAV = 'data:audio/wav;base64,UklGRigAAABXQVZFZm10IBIAAAABAAEARKwAAIhYAQACABAAAABkYXRhAgAAAAEA';

      function fitImage() {
        var vw = window.innerWidth || document.documentElement.clientWidth || 1024;
        var vh = window.innerHeight || document.documentElement.clientHeight || 768;
        var nw = imgEl.naturalWidth || 480;
        var nh = imgEl.naturalHeight || 320;
        var ratio = nw / nh;
        var w = vw;
        var h = Math.round(w / ratio);
        if (h > vh) {
          h = vh;
          w = Math.round(h * ratio);
        }
        imgEl.style.width = w + 'px';
        imgEl.style.height = h + 'px';
        imgEl.style.left = Math.round((vw - w) / 2) + 'px';
        imgEl.style.top = Math.round((vh - h) / 2) + 'px';
      }

      function scheduleNext(delay) {
        if (pollTimer) clearTimeout(pollTimer);
        pollTimer = setTimeout(pollMeta, delay);
      }

      function showBanner(msg) {
        connEl.textContent = msg;
        connEl.style.display = 'block';
      }

      function hideBanner() {
        if (Date.now() < bannerHoldUntil) return;
        connEl.style.display = 'none';
      }

      function setVoiceButtonState(state) {
        if (!voiceToggleBtn) return;
        voiceState = state || 'idle';
        if (voiceState === 'recording') {
          voiceToggleBtn.textContent = '录音中·点停';
          voiceToggleBtn.className = 'hud-btn hud-btn-warn';
        } else if (voiceState === 'transcribing' || voiceState === 'thinking' || voiceState === 'synthesizing') {
          voiceToggleBtn.textContent = '思考中...';
          voiceToggleBtn.className = 'hud-btn hud-btn-active';
        } else if (voiceState === 'playing') {
          voiceToggleBtn.textContent = '播报中·点停';
          voiceToggleBtn.className = 'hud-btn hud-btn-active';
        } else {
          voiceToggleBtn.textContent = 'HA 语音';
          voiceToggleBtn.className = 'hud-btn';
        }
      }

      function updateVoiceMeta(data) {
        var enabled = data.voice_enabled === true;
        if (voiceToggleBtn) voiceToggleBtn.style.display = enabled ? 'inline-block' : 'none';
        if (voiceAudioBtn) voiceAudioBtn.style.display = enabled ? 'inline-block' : 'none';
        if (!enabled) {
          setVoiceButtonState('idle');
          return;
        }
        setVoiceButtonState(typeof data.voice_state === 'string' ? data.voice_state : 'idle');
        var clipId = typeof data.voice_clip_id === 'string' ? data.voice_clip_id : '';
        var clipUrl = typeof data.voice_clip_url === 'string' ? data.voice_clip_url : '';
        if (!voiceBootstrapped) {
          lastVoiceClipId = clipId;
          voiceBootstrapped = true;
          return;
        }
        if (!voiceAudioOn) {
          if (clipId) lastVoiceClipId = clipId;
          return;
        }
        if (clipId && clipId !== lastVoiceClipId && clipUrl && audioEl) {
          lastVoiceClipId = clipId;
          var finalUrl = clipUrl;
          if (voiceToken) {
            finalUrl += (finalUrl.indexOf('?') >= 0 ? '&' : '?') + 'token=' + encodeURIComponent(voiceToken);
          }
          audioEl.src = finalUrl;
          try { audioEl.load(); } catch (err) {}
          var playRet;
          try {
            playRet = audioEl.play();
            if (playRet && typeof playRet.catch === 'function') {
              playRet.catch(function () {});
            }
          } catch (err) {}
        }
      }

      function resetHudTimer() {
        if (hudTimer) clearTimeout(hudTimer);
        hudTimer = setTimeout(function () {
          hudVisible = false;
          hudEl.style.display = 'none';
        }, 6000);
      }

      function toggleHud() {
        hudVisible = !hudVisible;
        hudEl.style.display = hudVisible ? 'block' : 'none';
        if (hudVisible) {
          resetHudTimer();
        } else if (hudTimer) {
          clearTimeout(hudTimer);
          hudTimer = null;
        }
      }

      function handleFailure(msg) {
        inFlight = false;
        failCount += 1;
        if (failCount >= 3) {
          showBanner(msg || '连接已断开，重连中...');
        }
        scheduleNext(Math.min(5000, 1500 + failCount * 500));
      }

      function loadFrame(seq, epoch, forceNow) {
        var loader = new Image();
        loader.onload = function () {
          loader.onload = null;
          loader.onerror = null;
          imgEl.src = loader.src;
          lastSeq = seq;
          lastEpoch = epoch;
          hasFrame = true;
          failCount = 0;
          hideBanner();
          fitImage();
          inFlight = false;
          scheduleNext(pollMs);
        };
        loader.onerror = function () {
          loader.onload = null;
          loader.onerror = null;
          handleFailure('画面加载失败，重试中...');
        };
        var q = 'seq=' + encodeURIComponent(String(seq)) + '&e=' + encodeURIComponent(epoch);
        if (forceNow) q += '&f=' + Date.now();
        loader.src = '/preview/frame.png?' + q;
      }

      function pollMeta() {
        if (inFlight) return;
        inFlight = true;
        var xhr = new XMLHttpRequest();
        var metaUrl = '/api/frame/meta?t=' + Date.now();
        if (voiceAudioOn) {
          metaUrl += '&audio=1';
          if (voiceToken) {
            metaUrl += '&token=' + encodeURIComponent(voiceToken);
          }
        }
        xhr.open('GET', metaUrl, true);
        xhr.timeout = 4000;
        xhr.onreadystatechange = function () {
          if (xhr.readyState !== 4) return;
          if (xhr.status === 200) {
            var data;
            try {
              data = JSON.parse(xhr.responseText);
            } catch (err) {
              handleFailure('状态解析失败，重试中...');
              return;
            }
            failCount = 0;
            hideBanner();
            screenOn = data.screen_on !== false;
            sleepEl.style.display = screenOn ? 'none' : 'block';
            setButtonActive(typeof data.active_page_id === 'string' ? data.active_page_id : '');
            updateVoiceMeta(data);

            if (reloadMs > 0 && (Date.now() - bootAt) >= reloadMs && screenOn && !hudVisible) {
              window.location.reload();
              return;
            }

            var seq = typeof data.frame_seq === 'number' ? data.frame_seq : 0;
            var epoch = typeof data.frame_epoch === 'string' ? data.frame_epoch : '';
            if (screenOn && (!hasFrame || seq !== lastSeq || epoch !== lastEpoch)) {
              loadFrame(seq, epoch, false);
              return;
            }
            inFlight = false;
            scheduleNext(screenOn ? pollMs : Math.max(pollMs, 2500));
          } else {
            handleFailure('连接异常 (' + xhr.status + ')，重连中...');
          }
        };
        xhr.ontimeout = function () {
          handleFailure('请求超时，重连中...');
        };
        xhr.onerror = function () {
          handleFailure('连接已断开，重连中...');
        };
        xhr.send(null);
      }

      function sendVoiceAudioHeartbeat(onFlag) {
        var xhr = new XMLHttpRequest();
        var url = '/api/frame/meta?audio=' + (onFlag ? '1' : '0') + '&t=' + Date.now();
        if (voiceToken) {
          url += '&token=' + encodeURIComponent(voiceToken);
        }
        xhr.open('GET', url, true);
        xhr.timeout = 4000;
        xhr.send(null);
      }

      function sendAction(url, opts) {
        var xhr = new XMLHttpRequest();
        xhr.open('GET', url + (url.indexOf('?') >= 0 ? '&' : '?') + 't=' + Date.now(), true);
        xhr.timeout = 4000;
        if (opts && opts.useVoiceAuth && voiceToken) {
          xhr.setRequestHeader('Authorization', 'Bearer ' + voiceToken);
        }
        xhr.onreadystatechange = function () {
          if (xhr.readyState !== 4) return;
          if (opts && opts.onAuthError && (xhr.status === 401 || xhr.status === 403)) {
            bannerHoldUntil = Date.now() + 3500;
            showBanner('请在 /settings 开启局域网语音权限');
            return;
          }
          if (!inFlight) {
            scheduleNext(80);
          }
        };
        xhr.send(null);
      }

      function setButtonActive(pageId) {
        for (var i = 0; i < hudButtons.length; i++) {
          var btn = hudButtons[i];
          var dataPage = btn.getAttribute ? btn.getAttribute('data-page') : null;
          if (!dataPage) continue;
          if (dataPage === pageId) {
            btn.className = btn.className + ' hud-btn-active';
          } else {
            btn.className = btn.className.replace(/\\s*hud-btn-active/g, '');
          }
        }
      }

      stageEl.onclick = function () {
        toggleHud();
      };
      sleepEl.onclick = function () {
        toggleHud();
      };
      hudEl.onclick = function (e) {
        if (e && e.stopPropagation) e.stopPropagation();
        var target = e ? (e.target || e.srcElement) : null;
        if (!target) return;
        var actionUrl = target.getAttribute ? target.getAttribute('data-url') : null;
        var actionType = target.getAttribute ? target.getAttribute('data-action') : null;
        var actionPage = target.getAttribute ? target.getAttribute('data-page') : null;
        if (actionType === 'voice') {
          resetHudTimer();
          if (audioEl && !audioEl.paused) {
            try { audioEl.pause(); } catch (err) {}
          }
          sendAction('/api/sd/voice/toggle', { useVoiceAuth: true, onAuthError: true });
          return;
        }
        if (actionType === 'voice-audio') {
          resetHudTimer();
          voiceAudioOn = !voiceAudioOn;
          if (voiceAudioOn) {
            if (voiceAudioBtn) {
              voiceAudioBtn.textContent = '手机播报:开';
              voiceAudioBtn.className = 'hud-btn hud-btn-active';
            }
            sendVoiceAudioHeartbeat(true);
            if (audioEl) {
              audioEl.src = SILENT_WAV;
              try {
                var unlockRet = audioEl.play();
                if (unlockRet && typeof unlockRet.catch === 'function') {
                  unlockRet.catch(function () {});
                }
              } catch (err) {}
            }
          } else {
            if (voiceAudioBtn) {
              voiceAudioBtn.textContent = '手机播报:关';
              voiceAudioBtn.className = 'hud-btn';
            }
            sendVoiceAudioHeartbeat(false);
            if (audioEl) {
              try { audioEl.pause(); } catch (err) {}
            }
          }
          return;
        }
        if (actionType === 'camera') {
          resetHudTimer();
          sendAction('/api/sd/camera/door');
          return;
        }
        if (actionPage) {
          resetHudTimer();
          sendAction('/api/sd/page/' + encodeURIComponent(actionPage));
          return;
        }
        if (actionType === 'refresh') {
          resetHudTimer();
          if (pollTimer) clearTimeout(pollTimer);
          window.location.reload();
          return;
        }
        if (actionUrl) {
          resetHudTimer();
          sendAction(actionUrl);
        }
      };

      window.onresize = fitImage;
      window.addEventListener('orientationchange', fitImage, false);
      imgEl.onload = fitImage;
      fitImage();
      pollMeta();
    })();
  </script>
</body>
</html>
"""


def _build_frame_response(runtime: DisplayRuntime, request: Request) -> Response:
    png, seq = runtime.get_latest_frame()
    epoch = runtime.get_frame_epoch()
    etag = f'"f-{epoch}-{seq}"'
    headers = {
        "Cache-Control": "no-cache",
        "ETag": etag,
        "X-Frame-Epoch": epoch,
        "X-Frame-Seq": str(seq),
    }
    inm = request.headers.get("if-none-match", "")
    if inm:
        candidates = [tag.strip() for tag in inm.split(",") if tag.strip()]
        if etag in candidates or f"W/{etag}" in candidates or "*" in candidates:
            return Response(status_code=304, headers=headers)
    return Response(content=png, media_type="image/png", headers=headers)


def _status_payload(runtime: DisplayRuntime) -> dict[str, object]:
    payload = runtime.state.snapshot_status()
    payload["frame_seq"] = runtime.get_frame_seq()
    payload["frame_epoch"] = runtime.get_frame_epoch()
    return payload


def create_app(runtime: DisplayRuntime, manage_lifecycle: bool = True) -> FastAPI:
    """Create FastAPI preview application bound to DisplayRuntime."""
    mcp_server = create_mcp_server(LocalRuntimeBackend(runtime))
    mcp_kwargs: dict[str, object] = {
        "streamable_http_path": "/mcp",
        "stateless_http": True,
        "json_response": True,
    }
    if TransportSecuritySettings is not None:
        mcp_kwargs["transport_security"] = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    mcp_subapp = mcp_server.streamable_http_app(**mcp_kwargs)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if manage_lifecycle:
            runtime.start()
        try:
            async with mcp_server.session_manager.run():
                yield
        finally:
            if manage_lifecycle:
                runtime.stop()

    app = FastAPI(title="Turing 3.5 Virtual Screen Preview", lifespan=lifespan)
    app.state.runtime = runtime
    app.state.mcp_server = mcp_server

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        return HTMLResponse(_INDEX_HTML)

    @app.get("/ipad", response_class=HTMLResponse)
    def ipad() -> HTMLResponse:
        if not runtime.config.display.ipad_enabled:
            raise HTTPException(status_code=404, detail="iPad page disabled in settings")
        return HTMLResponse(_KIOSK_HTML)

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page() -> HTMLResponse:
        html = _SETTINGS_HTML.replace(
            "__INITIAL_SETTINGS__",
            json.dumps(_settings_payload(runtime), ensure_ascii=False),
        )
        return HTMLResponse(html)

    @app.get("/api/settings")
    def get_settings() -> dict[str, object]:
        return {"settings": _settings_payload(runtime)}

    @app.post("/api/settings")
    def save_settings(req: SettingsRequest) -> dict[str, object]:
        values = req.model_dump(exclude_none=True)
        try:
            settings = _apply_settings(runtime, values)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Failed to save settings: {exc}") from exc
        return {"ok": True, "settings": settings}

    @app.get("/api/frame/meta")
    def get_frame_meta(request: Request, audio: int | None = None) -> JSONResponse:
        voice_svc = runtime.get_ha_voice_service()
        voice_enabled = bool(runtime.config.ha_voice.enabled and voice_svc is not None)
        voice_state = "idle"
        voice_clip_id = ""
        voice_clip_url = ""
        if voice_enabled and voice_svc is not None:
            if audio in (0, 1) and _is_voice_client_allowed(request, runtime, allow_query_token=True):
                voice_svc.note_remote_audio_heartbeat(audio == 1)
            session = voice_svc.get_status().get("session") or {}
            voice_state = str(session.get("state") or "idle")
            voice_clip_id = str(session.get("clip_id") or "")
            voice_clip_url = str(session.get("clip_url") or "")
        return JSONResponse(
            {
                "frame_seq": runtime.get_frame_seq(),
                "frame_epoch": runtime.get_frame_epoch(),
                "screen_on": runtime.state.screen_on,
                "active_page_id": runtime.state.active_page_id,
                "overlay_active": runtime.state.get_active_overlay() is not None,
                "voice_enabled": voice_enabled,
                "voice_state": voice_state,
                "voice_clip_id": voice_clip_id,
                "voice_clip_url": voice_clip_url,
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/preview/frame.png")
    def get_frame(request: Request) -> Response:
        return _build_frame_response(runtime, request)

    @app.get("/preview/status")
    def get_status() -> dict[str, object]:
        return _status_payload(runtime)

    @app.post("/preview/page")
    def set_page(req: PageRequest) -> dict[str, str]:
        try:
            active = runtime.set_page(req.page_id)
            return {"active_page_id": active}
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/preview/brightness")
    def set_brightness(req: BrightnessRequest) -> dict[str, int]:
        val = runtime.set_brightness(req.brightness)
        return {"brightness": val}

    @app.post("/preview/power")
    def set_power(req: PowerRequest) -> dict[str, bool]:
        on = runtime.set_power(req.on)
        return {"screen_on": on}

    @app.post("/preview/demo-notice")
    def trigger_demo_notice(req: NoticeRequest) -> dict[str, bool]:
        runtime.show_notice(
            title=req.title,
            body=req.body,
            level=req.level,
            duration_sec=req.duration_sec,
        )
        return {"ok": True}

    @app.post("/preview/clear-overlay")
    def clear_overlay() -> dict[str, bool]:
        runtime.clear_overlay()
        return {"ok": True}

    # --- Public Remote Display & Stream Deck HTTP API ---

    @app.get("/api/status")
    def api_status() -> dict[str, object]:
        return _status_payload(runtime)

    @app.get("/api/codex/state")
    def api_codex_state(refresh: bool = False) -> dict[str, object]:
        if refresh and runtime.config.codex_hud.enabled:
            try:
                runtime.poll_codex_context_once(force=True)
            except Exception:
                pass
        cfg = runtime.config.codex_hud
        ctx = runtime.state.get_codex_context()
        return {
            "enabled": bool(cfg.enabled),
            "auto_switch": bool(cfg.auto_switch),
            "bot_mode": str(cfg.bot_mode),
            "collector_ok": runtime.state.codex_collector_ok,
            "last_error": runtime.state.codex_last_error,
            "codex": {
                "conversation_id": ctx.conversation_id,
                "repo_label": ctx.repo_label,
                "model_badge": ctx.model_badge,
                "used_tokens": ctx.used_tokens,
                "max_tokens": ctx.max_tokens,
                "used_percent": ctx.used_percent,
                "cache_hit_percent": ctx.cache_hit_percent,
                "thinking_ratio_percent": ctx.thinking_ratio_percent,
                "request_count": ctx.request_count,
                "tool_count": ctx.tool_count,
                "turn_count": ctx.turn_count,
                "compaction_count": ctx.compaction_count,
                "status": ctx.status,
                "phase": ctx.phase,
                "phase_detail": ctx.phase_detail,
                "is_bot": ctx.is_bot,
                "bot_name": ctx.bot_name,
                "context_history": list(ctx.context_history),
                "categories": [
                    {
                        "label": c.label,
                        "tokens": c.tokens,
                        "percent": c.percent,
                        "color": c.color,
                    }
                    for c in ctx.categories
                ],
                "recent_activity": [
                    {
                        "label": a.label,
                        "detail": a.detail,
                        "status": a.status,
                        "duration_ms": a.duration_ms,
                    }
                    for a in ctx.recent_activity
                ],
            },
        }

    @app.get("/api/dsh/state")
    def api_dsh_state(refresh: bool = False) -> dict[str, object]:
        if refresh and runtime.config.dsh_hud.enabled:
            try:
                runtime.poll_dsh_context_once(force=True)
            except Exception:
                pass
        cfg = runtime.config.dsh_hud
        return {
            "enabled": bool(cfg.enabled),
            "auto_switch": bool(cfg.auto_switch),
            "bot_mode": str(cfg.bot_mode),
            "collector_ok": runtime.state.dsh_collector_ok,
            "last_error": runtime.state.dsh_last_error,
            "dsh": runtime.state.get_dsh_context().to_dict(),
        }

    @app.get("/api/frame.png")
    def api_frame(request: Request) -> Response:
        return _build_frame_response(runtime, request)

    @app.post("/api/notify")
    def api_notify(req: NoticeRequest) -> dict[str, bool]:
        runtime.show_notice(
            title=req.title,
            body=req.body,
            level=req.level,
            duration_sec=req.duration_sec,
        )
        return {"ok": True}

    @app.post("/api/card")
    def api_card(req: CardRequest) -> dict[str, bool]:
        items = [
            CardItem(label=i.label, value=i.value, unit=i.unit, color=i.color)
            for i in req.items
        ]
        runtime.show_card(
            title=req.title,
            items=items,
            chart_values=req.chart_values,
            footer=req.footer,
            duration_sec=req.duration_sec,
        )
        return {"ok": True}

    @app.post("/api/image")
    async def api_image_upload(
        file: UploadFile = File(...),
        caption: str = Form(default=""),
        duration_sec: float = Form(default=15.0),
        show_bar: bool | None = Form(default=None),
        fit: str = Form(default="contain"),
    ) -> dict[str, bool]:
        fit_mode = fit.strip().lower()
        if fit_mode not in ("contain", "cover"):
            raise HTTPException(status_code=400, detail=f"Unsupported fit mode: {fit}")
        raw = await file.read()
        try:
            img = Image.open(io.BytesIO(raw)).convert("RGB")
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid image file: {exc}") from exc
        runtime.show_image(img, caption=caption, duration_sec=duration_sec, show_bar=show_bar, fit=fit_mode)
        return {"ok": True}

    @app.post("/api/image/base64")
    def api_image_base64(req: ImageBase64Request) -> dict[str, bool]:
        fit_mode = req.fit.strip().lower()
        if fit_mode not in ("contain", "cover"):
            raise HTTPException(status_code=400, detail=f"Unsupported fit mode: {req.fit}")
        b64 = req.image_base64.strip()
        if "," in b64 and b64.startswith("data:"):
            b64 = b64.split(",", 1)[1]
        try:
            raw = base64.b64decode(b64)
            img = Image.open(io.BytesIO(raw)).convert("RGB")
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid base64 image: {exc}") from exc
        runtime.show_image(
            img,
            caption=req.caption,
            duration_sec=req.duration_sec,
            show_bar=req.show_bar,
            fit=fit_mode,
        )
        return {"ok": True}

    @app.post("/api/sensor")
    def api_sensor(req: SensorRequest) -> dict[str, bool]:
        runtime.set_sensor(req.key, req.value, unit=req.unit, label=req.label)
        return {"ok": True}

    @app.post("/api/control")
    def api_control(req: ControlRequest) -> dict[str, object]:
        if req.clear_overlay:
            runtime.clear_overlay()
        if req.page_id is not None:
            try:
                runtime.set_page(req.page_id)
            except ValueError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
        if req.brightness is not None:
            runtime.set_brightness(req.brightness)
        if req.power is not None:
            runtime.set_power(req.power)
        if req.auto_rotate is not None:
            runtime.state.auto_rotate = req.auto_rotate
        if req.chart_theme is not None:
            try:
                runtime.set_chart_theme(req.chart_theme)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        return runtime.state.snapshot_status()

    # Silent GET endpoints for Elgato Stream Deck native Website (openInBrowser=false) actions
    @app.get("/api/sd/page/peek/{page_id}")
    def sd_page_peek(page_id: str) -> dict[str, object]:
        try:
            active = runtime.toggle_page(page_id, page_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {
            "ok": True,
            "active_page_id": active,
            "media_auto_suppressed": runtime.state.media_auto_suppressed,
            "ai_auto_suppressed": runtime.state.ai_auto_suppressed,
            "overlay_active": runtime.state.get_active_overlay() is not None,
            "peeking": runtime.state.return_snapshot is not None,
            "peek_remaining_sec": runtime.state.get_peek_remaining_sec(),
        }

    @app.get("/api/sd/page/{page_id}")
    def sd_page(page_id: str, a: str = "desk_home", b: str = "event_feed") -> dict[str, object]:
        if page_id == "next":
            active = runtime.next_page()
        elif page_id == "prev":
            active = runtime.prev_page()
        elif page_id == "toggle":
            try:
                active = runtime.toggle_page(a, b)
            except ValueError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            return {
                "ok": True,
                "active_page_id": active,
                "media_auto_suppressed": runtime.state.media_auto_suppressed,
                "ai_auto_suppressed": runtime.state.ai_auto_suppressed,
                "overlay_active": runtime.state.get_active_overlay() is not None,
                "peeking": runtime.state.return_snapshot is not None,
            }
        else:
            try:
                active = runtime.set_page(page_id)
            except ValueError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"ok": True, "active_page_id": active}

    @app.get("/api/sd/power/{action}")
    def sd_power(action: str) -> dict[str, object]:
        act = action.strip().lower()
        if act == "on":
            on = runtime.set_power(True)
        elif act == "off":
            on = runtime.set_power(False)
        elif act == "toggle":
            on = runtime.set_power(not runtime.state.screen_on)
        else:
            raise HTTPException(status_code=400, detail=f"Unsupported power action: {action}")
        return {"ok": True, "screen_on": on}

    @app.get("/api/sd/brightness/{level}")
    def sd_brightness(level: str) -> dict[str, object]:
        lv = level.strip().lower()
        if lv == "up":
            val = runtime.set_brightness(min(100, runtime.state.brightness + 15))
        elif lv == "down":
            val = runtime.set_brightness(max(5, runtime.state.brightness - 15))
        else:
            try:
                num = int(lv)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"Invalid brightness level: {level}") from exc
            if not 0 <= num <= 100:
                raise HTTPException(status_code=400, detail=f"Brightness out of range 0..100: {num}")
            val = runtime.set_brightness(num)
        return {"ok": True, "brightness": val}

    @app.get("/api/sd/overlay/clear")
    def sd_clear_overlay() -> dict[str, bool]:
        runtime.clear_overlay()
        return {"ok": True}

    @app.get("/api/sd/chart_theme/{mode}")
    def sd_chart_theme(mode: str) -> dict[str, object]:
        m = mode.strip().lower()
        if m == "toggle":
            active = runtime.toggle_chart_theme(show_feedback=True)
            return {"ok": True, "chart_theme": active}
        try:
            active = runtime.set_chart_theme(m)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "chart_theme": active}

    @app.get("/api/sd/notify")
    def sd_notify(
        title: str = "Stream Deck",
        body: str = "",
        level: str = "info",
        duration_sec: float | None = None,
    ) -> dict[str, bool]:
        runtime.show_notice(
            title=title,
            body=body,
            level=level,
            duration_sec=(
                None
                if duration_sec is None
                else max(1.0, min(300.0, float(duration_sec)))
            ),
        )
        return {"ok": True}

    @app.get("/api/sd/card/status")
    def sd_card_status() -> dict[str, bool]:
        st = runtime.state.snapshot_status()
        sys_info = st.get("system", {})
        sensors = st.get("sensors", {})
        items = [
            CardItem(label="Mac CPU", value=str(sys_info.get("cpu_percent", "--")), unit="%"),
            CardItem(label="Mac 内存", value=str(sys_info.get("mem_percent", "--")), unit="%"),
            CardItem(
                label="PC1 负载",
                value=f"{sensors.get('pc1_cpu', '--')}/{sensors.get('pc1_gpu', '--')}",
                unit="%",
            ),
            CardItem(
                label="室外天气",
                value=f"{sensors.get('weather_temp', '--')}° {sensors.get('weather_desc', '--')}",
                unit="",
            ),
            CardItem(label="儿童房", value=str(sensors.get("kids_temp", "--")), unit="°C"),
            CardItem(label="弱电箱", value=str(sensors.get("rack_temp", "--")), unit="°C"),
        ]
        runtime.show_card(
            title="桌面状态速览",
            items=items,
            footer="Triggered by Stream Deck",
            duration_sec=12.0,
        )
        return {"ok": True}

    @app.post("/api/chart/ha")
    def api_chart_ha(req: HaChartRequest) -> dict[str, object]:
        try:
            return runtime.show_ha_history_chart(
                title=req.title,
                series_specs=[s.model_dump() for s in req.series],
                hours=req.hours,
                duration_sec=req.duration_sec,
                status_entity_id=req.status_entity_id,
                status_label=req.status_label,
                status_entity_id2=req.status_entity_id2,
                status_label2=req.status_label2,
                toggle=req.toggle,
                chart_key=req.chart_key,
                theme=req.theme,
                async_fetch=False,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/sd/chart/ha")
    def sd_chart_ha(
        entity_id: str,
        entity_id2: str = "",
        entity_id3: str = "",
        title: str = "传感器趋势",
        label1: str = "数值1",
        unit1: str = "",
        color1: str = "#38BDF8",
        decimals1: int = 1,
        label2: str = "数值2",
        unit2: str = "",
        color2: str = "#2DD4BF",
        decimals2: int = 0,
        label3: str = "数值3",
        unit3: str = "",
        color3: str = "#A78BFA",
        decimals3: int = 1,
        hours: float = 24.0,
        duration_sec: float = 30.0,
        status_entity_id: str = "",
        status_label: str = "",
        status_entity_id2: str = "",
        status_label2: str = "",
        toggle: bool = True,
        chart_key: str = "",
        theme: str = "",
    ) -> dict[str, object]:
        specs: list[dict[str, object]] = [
            {
                "entity_id": entity_id,
                "label": label1,
                "unit": unit1,
                "color": color1,
                "decimals": decimals1,
            }
        ]
        if entity_id2.strip():
            specs.append(
                {
                    "entity_id": entity_id2,
                    "label": label2,
                    "unit": unit2,
                    "color": color2,
                    "decimals": decimals2,
                }
            )
        if entity_id3.strip():
            specs.append(
                {
                    "entity_id": entity_id3,
                    "label": label3,
                    "unit": unit3,
                    "color": color3,
                    "decimals": decimals3,
                }
            )
        try:
            return runtime.show_ha_history_chart(
                title=title,
                series_specs=specs,
                hours=hours,
                duration_sec=duration_sec,
                status_entity_id=status_entity_id or None,
                status_label=status_label,
                status_entity_id2=status_entity_id2 or None,
                status_label2=status_label2,
                toggle=toggle,
                chart_key=chart_key or None,
                theme=theme,
                async_fetch=True,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/camera/ha")
    def api_camera_ha(req: HaCameraRequest) -> dict[str, object]:
        try:
            if req.image_url:
                return runtime.show_camera_url(
                    image_url=req.image_url,
                    caption=req.caption,
                    duration_sec=req.duration_sec,
                    toggle=(False if req.toggle is None else req.toggle),
                    overlay_key=req.overlay_key,
                    async_fetch=False,
                    automatic=req.automatic,
                )
            if req.entity_id:
                return runtime.show_ha_camera_snapshot(
                    entity_id=req.entity_id,
                    caption=req.caption,
                    duration_sec=(20.0 if req.duration_sec is None else req.duration_sec),
                    toggle=(True if req.toggle is None else req.toggle),
                    overlay_key=req.overlay_key,
                    async_fetch=False,
                    automatic=req.automatic,
                )
            raise ValueError("entity_id or image_url is required")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/sd/camera/ha")
    def sd_camera_ha(
        entity_id: str,
        caption: str = "门前画面",
        duration_sec: float = 20.0,
        toggle: bool = True,
        overlay_key: str = "",
    ) -> dict[str, object]:
        try:
            return runtime.show_ha_camera_snapshot(
                entity_id=entity_id,
                caption=caption,
                duration_sec=duration_sec,
                toggle=toggle,
                overlay_key=overlay_key or None,
                async_fetch=True,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/sd/camera/door")
    def sd_camera_door(
        caption: str = "门前画面",
        duration_sec: float | None = None,
        toggle: bool = True,
    ) -> dict[str, object]:
        """One-tap front-door camera snapshot for the iPad nav bar (uses camera.entity_id from config)."""
        camera_cfg = getattr(runtime.config, "camera", None)
        entity_id = getattr(camera_cfg, "entity_id", "") or ""
        if not entity_id.strip():
            raise HTTPException(status_code=404, detail="camera.entity_id is not configured")
        try:
            return runtime.show_ha_camera_snapshot(
                entity_id=entity_id,
                caption=caption,
                duration_sec=(float(camera_cfg.duration_sec) if duration_sec is None else duration_sec),
                toggle=toggle,
                overlay_key="camera:door",
                async_fetch=True,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/sd/ai/trends")
    def sd_ai_trends(
        duration_sec: float = 30.0,
        toggle: bool = True,
    ) -> dict[str, object]:
        return runtime.show_ai_trends(duration_sec=duration_sec, toggle=toggle)

    @app.get("/api/sd/dsh/trends")
    def sd_dsh_trends(
        duration_sec: float = 30.0,
        toggle: bool = True,
    ) -> dict[str, object]:
        return runtime.show_dsh_trends(duration_sec=duration_sec, toggle=toggle)

    @app.get("/api/sd/ai/cycle")
    def sd_ai_cycle(duration_sec: float = 30.0) -> dict[str, object]:
        return runtime.cycle_ai_view(duration_sec=duration_sec)

    # --- Home Assistant Native Voice API (loopback open; LAN requires ha_voice.api_token) ---

    @app.get("/api/voice/status")
    def api_voice_status(request: Request) -> dict[str, object]:
        _require_voice_auth(request, runtime)
        svc = _require_voice_service(runtime, require_enabled=False)
        return svc.get_status()

    @app.post("/api/voice/ask")
    def api_voice_ask(request: Request, req: VoiceAskRequest) -> dict[str, object]:
        _require_voice_auth(request, runtime)
        svc = _require_voice_service(runtime, require_enabled=True)
        return svc.ask_text(
            req.text,
            language=req.language,
            agent_id=req.agent_id,
            play_audio=req.play_audio,
            show_overlay=req.show_overlay,
        )

    @app.post("/api/voice/audio")
    async def api_voice_audio(
        request: Request,
        language: str | None = None,
        agent_id: str | None = None,
        play_audio: bool | None = None,
        show_overlay: bool | None = None,
    ) -> dict[str, object]:
        _require_voice_auth(request, runtime)
        svc = _require_voice_service(runtime, require_enabled=True)
        content_type = (request.headers.get("content-type") or "").lower()
        cl_raw = request.headers.get("content-length")
        if cl_raw:
            try:
                if int(cl_raw) > MAX_STT_AUDIO_BYTES + 65536 and "multipart/form-data" in content_type:
                    raise HTTPException(status_code=413, detail="Audio payload exceeds size limit")
                if int(cl_raw) > MAX_STT_AUDIO_BYTES and "multipart/form-data" not in content_type:
                    raise HTTPException(status_code=413, detail="Audio payload exceeds size limit")
            except ValueError:
                pass

        if "multipart/form-data" in content_type:
            form = await request.form()
            upload = form.get("file")
            if upload is None or not hasattr(upload, "read"):
                raise HTTPException(status_code=400, detail="Missing multipart 'file' field")
            raw = await upload.read(MAX_STT_AUDIO_BYTES + 1)
        else:
            raw = await request.body()

        if len(raw) > MAX_STT_AUDIO_BYTES:
            raise HTTPException(status_code=413, detail="Audio payload exceeds size limit")
        if not raw:
            raise HTTPException(status_code=400, detail="Audio payload is empty")

        return await asyncio.to_thread(
            svc.process_audio,
            raw,
            language=language,
            agent_id=agent_id,
            play_audio=play_audio,
            show_overlay=show_overlay,
        )

    @app.post("/api/voice/tts")
    def api_voice_tts(request: Request, req: VoiceTtsRequest) -> dict[str, object]:
        _require_voice_auth(request, runtime)
        svc = _require_voice_service(runtime, require_enabled=True)
        return svc.speak_text(
            req.text,
            language=req.language,
            play_audio=req.play_audio,
            show_overlay=req.show_overlay,
        )

    @app.get("/api/voice/clips/{clip_id}")
    def api_voice_clip(request: Request, clip_id: str) -> Response:
        _require_voice_auth(request, runtime, allow_query_token=True)
        svc = _require_voice_service(runtime, require_enabled=False)
        found = svc.get_clip(clip_id)
        if found is None:
            raise HTTPException(status_code=404, detail="Audio clip not found")
        audio_bytes, content_type, _ext = found
        return Response(
            content=audio_bytes,
            media_type=content_type,
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/voice/stop")
    def api_voice_stop(request: Request, req: VoiceStopRequest | None = None) -> dict[str, object]:
        _require_voice_auth(request, runtime)
        svc = _require_voice_service(runtime, require_enabled=True)
        if req is not None and req.submit:
            return svc.stop_mic()
        return svc.cancel()

    @app.get("/api/sd/voice/toggle")
    def sd_voice_toggle(request: Request) -> dict[str, object]:
        _require_voice_auth(request, runtime)
        svc = _require_voice_service(runtime, require_enabled=True)
        return svc.toggle_mic()

    @app.get("/api/sd/voice/start")
    def sd_voice_start(request: Request) -> dict[str, object]:
        _require_voice_auth(request, runtime)
        svc = _require_voice_service(runtime, require_enabled=True)
        return svc.start_mic()

    @app.get("/api/sd/voice/stop")
    def sd_voice_stop(request: Request) -> dict[str, object]:
        _require_voice_auth(request, runtime)
        svc = _require_voice_service(runtime, require_enabled=True)
        return svc.stop_mic()

    @app.get("/api/sd/voice/cancel")
    def sd_voice_cancel(request: Request) -> dict[str, object]:
        _require_voice_auth(request, runtime)
        svc = _require_voice_service(runtime, require_enabled=True)
        return svc.cancel()

    # --- LAN Touch Desk Console (/desk, intentionally open without PIN/cookie auth) ---

    @app.get("/desk", response_class=HTMLResponse)
    def desk_page() -> HTMLResponse:
        _require_desk_enabled(runtime)
        html = render_desk_console_html(
            orca_enabled=bool(runtime.config.desk_console.orca_enabled),
            quick_queries=_desk_quick_queries(runtime),
        )
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    @app.get("/api/desk/health")
    def api_desk_health() -> dict[str, object]:
        voice_svc = runtime.get_ha_voice_service()
        ha_configured = bool(runtime.config.ha_api.enabled and runtime.config.ha_api.token)
        mic_state = (
            _desk_mic_status(voice_svc.get_status().get("session") or {})
            if voice_svc is not None
            else _desk_mic_status({})
        )
        return {
            "ok": True,
            "ha_configured": ha_configured,
            "desk_enabled": bool(runtime.config.desk_console.enabled),
            "orca_enabled": bool(runtime.config.desk_console.orca_enabled),
            "voice_available": voice_svc is not None,
            "ffmpeg_available": bool(find_ffmpeg_bin()),
            "mic": mic_state,
        }

    @app.get("/api/desk/monitor")
    def api_desk_monitor(since: str | None = None, refresh: int = 0) -> Response:
        mon = _require_desk_monitor(runtime)
        force = refresh == 1
        if not force and since is not None:
            try:
                cur_seq = mon.current_seq()
                if cur_seq > 0 and int(since) >= cur_seq:
                    return Response(status_code=304, headers={"ETag": f'"{cur_seq}"'})
            except ValueError:
                pass
        snap = mon.get_snapshot(force=force)
        return JSONResponse(snap, headers={"ETag": f'"{snap["seq"]}"', "Cache-Control": "no-store"})

    @app.get("/api/desk/camera/{entity_id}")
    def api_desk_camera(entity_id: str) -> Response:
        mon = _require_desk_monitor(runtime)
        code, ctype, data = mon.fetch_camera_snapshot(entity_id)
        return Response(
            content=data,
            status_code=code,
            media_type=ctype,
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/desk/ha/state")
    def api_desk_ha_state(
        since: str | None = None,
        refresh: int = 0,
        audio: int | None = None,
    ) -> Response:
        _require_desk_enabled(runtime)
        voice_svc = _require_voice_service(runtime, require_enabled=False)
        if audio in (0, 1):
            voice_svc.note_remote_audio_heartbeat(audio == 1)
        cur_seq = voice_svc.get_seq()
        if refresh != 1 and since is not None:
            try:
                if int(since) >= cur_seq:
                    return Response(status_code=304, headers={"ETag": f'"{cur_seq}"'})
            except ValueError:
                pass
        payload = _desk_ha_state_payload(runtime, voice_svc)
        return JSONResponse(
            payload,
            headers={"ETag": f'"{payload["seq"]}"', "Cache-Control": "no-store"},
        )

    @app.post("/api/desk/ha/playback")
    def api_desk_ha_playback(req: DeskPlaybackRequest) -> dict[str, object]:
        _require_desk_enabled(runtime)
        voice_svc = _require_voice_service(runtime, require_enabled=False)
        voice_svc.note_remote_audio_heartbeat(req.mode == "browser")
        return {"ok": True, "mode": req.mode}

    @app.post("/api/desk/ha/assist")
    async def api_desk_ha_assist(req: DeskAssistRequest) -> dict[str, object]:
        _require_desk_enabled(runtime)
        voice_svc = _require_voice_service(runtime, require_enabled=False)
        if req.playback == "browser":
            voice_svc.note_remote_audio_heartbeat(True)
            play_audio = False
        elif req.playback == "mac":
            voice_svc.note_remote_audio_heartbeat(False)
            play_audio = True
        else:
            voice_svc.note_remote_audio_heartbeat(False)
            play_audio = False
        result = await asyncio.to_thread(
            voice_svc.ask_text,
            req.text,
            language=req.language,
            play_audio=play_audio,
        )
        result = dict(result)
        result["state"] = _desk_ha_state_payload(runtime, voice_svc)
        return result

    @app.get("/api/desk/tts/{clip_id}")
    def api_desk_tts_clip(clip_id: str) -> Response:
        _require_desk_enabled(runtime)
        voice_svc = _require_voice_service(runtime, require_enabled=False)
        found = voice_svc.get_clip(clip_id)
        if found is None:
            raise HTTPException(status_code=404, detail="Audio clip not found")
        audio_bytes, content_type, _ext = found
        return Response(
            content=audio_bytes,
            media_type=content_type,
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/desk/mic/status")
    def api_desk_mic_status() -> dict[str, object]:
        _require_desk_enabled(runtime)
        voice_svc = _require_voice_service(runtime, require_enabled=False)
        return _desk_mic_status(voice_svc.get_status().get("session") or {})

    @app.post("/api/desk/mic/start")
    def api_desk_mic_start(req: DeskMicStartRequest) -> JSONResponse:
        _require_desk_enabled(runtime)
        voice_svc = _require_voice_service(runtime, require_enabled=False)
        if req.target == "orca":
            plugin = _require_desk_orca_plugin(runtime)
            res = voice_svc.start_mic_custom(target="orca", on_audio=plugin.transcribe_for_draft)
        else:
            voice_svc.note_remote_audio_heartbeat(req.playback == "browser")
            res = voice_svc.start_mic()
        ok = bool(res.get("ok"))
        status_code = 200 if ok else (503 if res.get("action") == "not_configured" else 409)
        return JSONResponse(
            {
                "ok": ok,
                "session_id": str(res.get("session_id") or ""),
                "error": str(res.get("error") or ""),
                "status": _desk_mic_status(res.get("session") or {}),
            },
            status_code=status_code,
        )

    @app.post("/api/desk/mic/stop")
    def api_desk_mic_stop() -> dict[str, object]:
        _require_desk_enabled(runtime)
        voice_svc = _require_voice_service(runtime, require_enabled=False)
        res = voice_svc.stop_mic()
        return {
            "ok": bool(res.get("ok")),
            "action": str(res.get("action") or ""),
            "status": _desk_mic_status(res.get("session") or {}),
        }

    # --- Optional Orca Remote + Local Suggest plugin endpoints (/api/desk/orca/*, /api/desk/suggest/*) ---

    @app.get("/api/desk/orca/state")
    def api_desk_orca_state(since: str | None = None) -> Response:
        plugin = _require_desk_orca_plugin(runtime)
        code, data = plugin.get_orca_state(since=since)
        if code == 304:
            return Response(status_code=304)
        return JSONResponse(data or {}, status_code=code, headers={"Cache-Control": "no-store"})

    @app.post("/api/desk/orca/{action:path}")
    async def api_desk_orca_action(action: str, request: Request) -> JSONResponse:
        plugin = _require_desk_orca_plugin(runtime)
        body: dict[str, object] = {}
        raw = await request.body()
        if raw.strip():
            try:
                parsed = json.loads(raw.decode("utf-8"))
                if not isinstance(parsed, dict):
                    return JSONResponse({"ok": False, "error": "JSON object required"}, status_code=400)
                body = parsed
            except (UnicodeDecodeError, json.JSONDecodeError):
                return JSONResponse({"ok": False, "error": "Invalid JSON payload"}, status_code=400)
        code, data = await asyncio.to_thread(plugin.post_orca, action, body)
        return JSONResponse(data, status_code=code, headers={"Cache-Control": "no-store"})

    @app.get("/api/desk/suggest/state")
    def api_desk_suggest_state(since: str | None = None, refresh: int = 0) -> Response:
        plugin = _require_desk_orca_plugin(runtime)
        code, data = plugin.get_suggest_state(since=since, refresh=(refresh == 1))
        if code == 304:
            return Response(status_code=304)
        return JSONResponse(data or {}, status_code=code, headers={"Cache-Control": "no-store"})

    @app.post("/api/desk/suggest/refresh")
    async def api_desk_suggest_refresh() -> JSONResponse:
        plugin = _require_desk_orca_plugin(runtime)
        code, data = await asyncio.to_thread(plugin.refresh_suggest)
        return JSONResponse(data, status_code=code, headers={"Cache-Control": "no-store"})

    @app.post("/api/desk/suggest/select")
    async def api_desk_suggest_select(req: DeskSuggestSelectRequest) -> JSONResponse:
        plugin = _require_desk_orca_plugin(runtime)
        code, data = await asyncio.to_thread(plugin.select_suggest_session, req.orcaSessionId)
        return JSONResponse(data, status_code=code, headers={"Cache-Control": "no-store"})

    @app.post("/api/desk/suggest/send")
    async def api_desk_suggest_send(req: DeskSuggestSendRequest) -> JSONResponse:
        plugin = _require_desk_orca_plugin(runtime)
        code, data = await asyncio.to_thread(plugin.send_suggest, req.text)
        return JSONResponse(data, status_code=code, headers={"Cache-Control": "no-store"})

    # Mount Streamable HTTP MCP server at /mcp (aligned with Stream Deck MCP http://127.0.0.1:29001/mcp)
    app.mount("/", mcp_subapp)
    return app
