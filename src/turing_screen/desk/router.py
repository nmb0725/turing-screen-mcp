"""Standalone FastAPI APIRouter for the /desk LAN touch console."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any, Literal

from fastapi import APIRouter, Body, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from ..voice.audio import find_ffmpeg_bin
from ..voice.ha_client import MAX_STT_AUDIO_BYTES
from .ha_rooms import DeskRoomsStore
from .html import (
    render_desk_console_html,
    render_desk_ipad2_html,
    render_desk_mic_test_html,
    render_desk_touch_icon_png,
)
from .orca_hub import DeskOrcaHub
from .voice_bridge import DeskVoiceBridge

if TYPE_CHECKING:
    from ..plugins.desk_console import DeskConsolePlugin


class DeskAssistRequest(BaseModel):
    text: str = Field(..., min_length=1)
    language: str = "zh-CN"
    playback: Literal["off", "ipad", "mac", "xiaoai"] = "off"


class DeskVoiceAskRequest(BaseModel):
    text: str = Field(..., min_length=1)
    language: str = "zh-CN"
    playback: Literal["off", "ipad", "mac", "xiaoai"] = "ipad"


class DeskMacMicStartRequest(BaseModel):
    target: Literal["ha", "orca"] = "ha"
    playback: Literal["off", "ipad", "mac", "xiaoai"] = "ipad"
    language: str = "zh-CN"


class DeskVoiceStopRequest(BaseModel):
    playback: str = ""


class DeskXiaoaiVoiceRequest(BaseModel):
    use_tts: bool


class DeskXiaoaiSpeakRequest(BaseModel):
    text: str = Field(..., min_length=1)


class DeskMacMicStopRequest(BaseModel):
    job_id: str = ""
    cancel: bool = False


class DeskMicReportRequest(BaseModel):
    report: str = Field(..., min_length=1, max_length=20000)
    meta: dict[str, Any] = Field(default_factory=dict)


class DeskSuggestSelectRequest(BaseModel):
    orcaSessionId: str = ""


class DeskSuggestSendRequest(BaseModel):
    text: str = ""
    env: str = "local"


class DeskIpad2PhotoRequest(BaseModel):
    image_data_url: str = Field(..., min_length=16)
    caption: str = Field(default="", max_length=2000)


class DeskIpad2DeepReviewRequest(BaseModel):
    agent: str = Field(default="", max_length=40)
    scope: str = Field(default="", max_length=600)
    effort: str = Field(default="", max_length=24)


class DeskIpad2HelperSendRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=2000)


class DeskHaToggleRequest(BaseModel):
    entity_id: str = Field(..., min_length=3)
    action: Literal["toggle", "turn_on", "turn_off"] = "toggle"


def _resolve_desk_plugin(source: Any) -> DeskConsolePlugin:
    if hasattr(source, "get_plugin_manager"):
        plugin = source.get_plugin_manager().get("desk_console")
        if plugin is None:
            raise RuntimeError("desk_console plugin is not registered")
        return plugin
    return source


def _require_desk_enabled(plugin: DeskConsolePlugin) -> None:
    if not plugin.is_enabled():
        raise HTTPException(status_code=404, detail="Desk console is disabled in settings")


def _require_desk_rooms(plugin: DeskConsolePlugin) -> DeskRoomsStore:
    _require_desk_enabled(plugin)
    rooms = plugin.get_rooms()
    if rooms is None:
        raise HTTPException(status_code=503, detail="Desk rooms store unavailable")
    return rooms


def _require_desk_orca_hub(plugin: DeskConsolePlugin) -> DeskOrcaHub:
    _require_desk_enabled(plugin)
    if not plugin.is_orca_enabled():
        raise HTTPException(
            status_code=503,
            detail="Orca remote plugin is disabled (enable desk_console.orca_enabled in /settings)",
        )
    hub = plugin.get_orca_hub()
    if hub is None:
        raise HTTPException(status_code=503, detail="Orca hub unavailable")
    return hub


def _require_desk_voice(plugin: DeskConsolePlugin) -> DeskVoiceBridge:
    _require_desk_enabled(plugin)
    voice = plugin.get_voice()
    if voice is None:
        raise HTTPException(status_code=503, detail="Desk voice bridge unavailable")
    return voice


def create_desk_router(source: DeskConsolePlugin | Any) -> APIRouter:
    """Create the open LAN touch desk console router (/desk, /api/desk/*)."""
    runtime = _resolve_desk_plugin(source)
    router = APIRouter()

    @router.get("/desk", response_class=HTMLResponse)
    def desk_page() -> HTMLResponse:
        _require_desk_enabled(runtime)
        xiaoai_enabled, xiaoai_label = runtime.get_xiaoai_display()
        html = render_desk_console_html(
            orca_enabled=runtime.is_orca_enabled(),
            quick_queries=runtime.get_quick_queries(),
            xiaoai_enabled=xiaoai_enabled,
            xiaoai_label=xiaoai_label,
        )
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    @router.get("/desk/mic-test", response_class=HTMLResponse)
    def desk_mic_test_page() -> HTMLResponse:
        _require_desk_enabled(runtime)
        return HTMLResponse(
            render_desk_mic_test_html(),
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/desk/ipad2", response_class=HTMLResponse)
    def desk_ipad2_page() -> HTMLResponse:
        _require_desk_enabled(runtime)
        return HTMLResponse(
            render_desk_ipad2_html(orca_enabled=runtime.is_orca_enabled()),
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/desk/manifest.webmanifest")
    def desk_manifest() -> Response:
        _require_desk_enabled(runtime)
        manifest = {
            "name": "HA 中控台",
            "short_name": "HA 中控",
            "start_url": "/desk",
            "scope": "/desk",
            "display": "standalone",
            "orientation": "landscape",
            "background_color": "#f1efe8",
            "theme_color": "#f1efe8",
            "icons": [
                {
                    "src": "/desk/apple-touch-icon-152.png",
                    "sizes": "152x152",
                    "type": "image/png",
                },
                {
                    "src": "/desk/apple-touch-icon.png",
                    "sizes": "180x180",
                    "type": "image/png",
                },
            ],
        }
        return Response(
            content=json.dumps(manifest, ensure_ascii=False),
            media_type="application/manifest+json",
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/desk/apple-touch-icon.png")
    def desk_apple_touch_icon() -> Response:
        _require_desk_enabled(runtime)
        return Response(
            content=render_desk_touch_icon_png(180),
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @router.get("/desk/apple-touch-icon-152.png")
    def desk_apple_touch_icon_152() -> Response:
        _require_desk_enabled(runtime)
        return Response(
            content=render_desk_touch_icon_png(152),
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @router.get("/api/desk/health")
    def api_desk_health() -> dict[str, object]:
        voice = runtime.get_voice()
        return {
            "ok": True,
            "ha_configured": runtime.is_ha_configured(),
            "desk_enabled": runtime.is_enabled(),
            "orca_enabled": runtime.is_orca_enabled(),
            "voice_available": voice is not None,
            "ffmpeg_available": bool(find_ffmpeg_bin()),
            "voice": voice.capabilities() if voice is not None else None,
        }

    @router.get("/api/desk/rooms")
    async def api_desk_rooms(since: str | None = None, refresh: int = 0) -> Response:
        rooms = _require_desk_rooms(runtime)
        force = refresh == 1
        snap = await asyncio.to_thread(
            rooms.get_rooms_snapshot,
            force=force,
            refresh_registry=force,
        )
        cur_seq = int(snap.get("seq") or 0)
        if not force and since is not None:
            try:
                if cur_seq > 0 and int(since) >= cur_seq:
                    return Response(status_code=304, headers={"ETag": f'"{cur_seq}"'})
            except ValueError:
                pass
        return JSONResponse(snap, headers={"ETag": f'"{cur_seq}"', "Cache-Control": "no-store"})

    @router.post("/api/desk/ha/toggle")
    async def api_desk_ha_toggle(req: DeskHaToggleRequest) -> JSONResponse:
        rooms = _require_desk_rooms(runtime)
        code, data = await asyncio.to_thread(rooms.toggle_entity, req.entity_id, req.action)
        return JSONResponse(data, status_code=code, headers={"Cache-Control": "no-store"})

    @router.get("/api/desk/camera/{entity_id}")
    async def api_desk_camera(entity_id: str, cached: int = 0) -> Response:
        rooms = _require_desk_rooms(runtime)
        code, ctype, data, extra_headers = await asyncio.to_thread(
            rooms.fetch_camera_snapshot,
            entity_id,
            cached_only=(cached == 1),
        )
        headers = {"Cache-Control": "no-store"}
        headers.update(extra_headers)
        return Response(
            content=data,
            status_code=code,
            media_type=ctype,
            headers=headers,
        )

    @router.post("/api/desk/ha/assist")
    async def api_desk_ha_assist(req: DeskAssistRequest) -> JSONResponse:
        voice = _require_desk_voice(runtime)
        result = await asyncio.to_thread(
            voice.ask_ha_text,
            req.text,
            language=req.language,
            playback=req.playback,
        )
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    # --- Isolated /desk voice, stateless STT, and playback endpoints ---

    @router.post("/api/desk/voice/ha-ask")
    async def api_desk_voice_ha_ask(req: DeskVoiceAskRequest) -> JSONResponse:
        voice = _require_desk_voice(runtime)
        result = await asyncio.to_thread(
            voice.ask_ha_text,
            req.text,
            language=req.language,
            playback=req.playback,
        )
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @router.post("/api/desk/voice/ha-audio")
    async def api_desk_voice_ha_audio(
        request: Request,
        playback: str = "ipad",
        language: str = "zh-CN",
    ) -> JSONResponse:
        voice = _require_desk_voice(runtime)
        raw = await request.body()
        if not raw:
            return JSONResponse(
                {"ok": False, "error": "音频内容为空"},
                status_code=400,
                headers={"Cache-Control": "no-store"},
            )
        if len(raw) > MAX_STT_AUDIO_BYTES:
            return JSONResponse(
                {"ok": False, "error": f"音频超过 {MAX_STT_AUDIO_BYTES} 字节上限"},
                status_code=413,
                headers={"Cache-Control": "no-store"},
            )
        result = await asyncio.to_thread(
            voice.ask_ha_audio,
            raw,
            content_type=request.headers.get("content-type", ""),
            language=language,
            playback=playback,
        )
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @router.post("/api/desk/voice/transcribe")
    async def api_desk_voice_transcribe(
        request: Request,
        language: str = "zh",
    ) -> JSONResponse:
        voice = _require_desk_voice(runtime)
        raw = await request.body()
        if not raw:
            return JSONResponse(
                {"ok": False, "text": "", "error": "音频内容为空"},
                status_code=400,
                headers={"Cache-Control": "no-store"},
            )
        if len(raw) > MAX_STT_AUDIO_BYTES:
            return JSONResponse(
                {"ok": False, "text": "", "error": f"音频超过 {MAX_STT_AUDIO_BYTES} 字节上限"},
                status_code=413,
                headers={"Cache-Control": "no-store"},
            )
        result = await asyncio.to_thread(
            voice.transcribe_audio,
            raw,
            content_type=request.headers.get("content-type", ""),
            language=language,
            prefer_orca_asr=True,
        )
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @router.get("/api/desk/voice/clips/{clip_id}")
    def api_desk_voice_clip(clip_id: str) -> Response:
        voice = _require_desk_voice(runtime)
        item = voice.get_clip(clip_id)
        if item is None:
            raise HTTPException(status_code=404, detail="Clip not found")
        audio_bytes, content_type, _ext = item
        return Response(
            content=audio_bytes,
            media_type=content_type or "audio/mpeg",
            headers={"Cache-Control": "no-store"},
        )

    @router.post("/api/desk/voice/stop")
    async def api_desk_voice_stop(
        req: DeskVoiceStopRequest | None = Body(default=None),
    ) -> JSONResponse:
        voice = _require_desk_voice(runtime)
        pb = req.playback if req is not None else ""
        data = await asyncio.to_thread(voice.stop_playback, playback=pb)
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @router.get("/api/desk/voice/xiaoai-voice")
    async def api_desk_voice_xiaoai_voice_get() -> JSONResponse:
        voice = _require_desk_voice(runtime)
        data = await asyncio.to_thread(voice.get_xiaoai_voice_state)
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @router.post("/api/desk/voice/xiaoai-voice")
    async def api_desk_voice_xiaoai_voice_post(req: DeskXiaoaiVoiceRequest) -> JSONResponse:
        voice = _require_desk_voice(runtime)
        data = await asyncio.to_thread(voice.set_xiaoai_voice_mode, req.use_tts)
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @router.post("/api/desk/voice/xiaoai-speak")
    async def api_desk_voice_xiaoai_speak(req: DeskXiaoaiSpeakRequest) -> JSONResponse:
        voice = _require_desk_voice(runtime)
        data = await asyncio.to_thread(voice.replay_on_xiaoai, req.text)
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @router.post("/api/desk/voice/mac-mic/start")
    async def api_desk_voice_mac_mic_start(req: DeskMacMicStartRequest) -> JSONResponse:
        voice = _require_desk_voice(runtime)
        if req.target == "orca":
            _require_desk_orca_hub(runtime)
        code, data = await asyncio.to_thread(
            voice.start_mac_mic,
            target=req.target,
            playback=req.playback,
            language=req.language,
        )
        return JSONResponse(data, status_code=code, headers={"Cache-Control": "no-store"})

    @router.post("/api/desk/voice/mac-mic/stop")
    async def api_desk_voice_mac_mic_stop(req: DeskMacMicStopRequest) -> JSONResponse:
        voice = _require_desk_voice(runtime)
        data = await asyncio.to_thread(
            voice.stop_mac_mic,
            job_id=req.job_id,
            cancel=req.cancel,
        )
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @router.get("/api/desk/voice/mac-mic/jobs/{job_id}")
    def api_desk_voice_mac_mic_job(job_id: str) -> JSONResponse:
        voice = _require_desk_voice(runtime)
        code, data = voice.get_mac_job(job_id)
        return JSONResponse(data, status_code=code, headers={"Cache-Control": "no-store"})

    @router.post("/api/desk/voice/mic-report")
    def api_desk_voice_mic_report_post(req: DeskMicReportRequest) -> JSONResponse:
        voice = _require_desk_voice(runtime)
        data = voice.save_mic_test_report(req.report, req.meta)
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @router.get("/api/desk/voice/mic-report")
    def api_desk_voice_mic_report_get() -> JSONResponse:
        voice = _require_desk_voice(runtime)
        data = voice.get_mic_test_report()
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    # --- Optional Local Suggest + Orca Conversations endpoints ---

    @router.get("/api/desk/orca/environments")
    async def api_desk_orca_environments(refresh: int = 0) -> JSONResponse:
        hub = _require_desk_orca_hub(runtime)
        code, data = await asyncio.to_thread(hub.list_environments, force=(refresh == 1))
        return JSONResponse(data, status_code=code, headers={"Cache-Control": "no-store"})

    @router.get("/api/desk/orca/conversations")
    async def api_desk_orca_conversations(
        limit: int = 8,
        refresh: int = 0,
        env: str = "local",
    ) -> JSONResponse:
        hub = _require_desk_orca_hub(runtime)
        code, data = await asyncio.to_thread(
            hub.list_conversations,
            limit=limit,
            force=(refresh == 1),
            env=env,
        )
        return JSONResponse(data, status_code=code, headers={"Cache-Control": "no-store"})

    @router.get("/api/desk/orca/conversations/{session_id}")
    async def api_desk_orca_conversation_detail(
        session_id: str,
        limit: int = 16,
        env: str = "local",
    ) -> JSONResponse:
        hub = _require_desk_orca_hub(runtime)
        code, data = await asyncio.to_thread(
            hub.read_conversation,
            session_id,
            limit=limit,
            env=env,
        )
        return JSONResponse(data, status_code=code, headers={"Cache-Control": "no-store"})

    @router.post("/api/desk/orca/conversations/{session_id}/send")
    async def api_desk_orca_conversation_send(
        session_id: str,
        req: DeskSuggestSendRequest,
        env: str | None = None,
    ) -> JSONResponse:
        hub = _require_desk_orca_hub(runtime)
        eff_env = env if env is not None else req.env
        code, data = await asyncio.to_thread(
            hub.send_conversation_reply,
            session_id,
            req.text,
            env=eff_env,
        )
        return JSONResponse(data, status_code=code, headers={"Cache-Control": "no-store"})

    @router.post("/api/desk/orca/conversations/{session_id}/compact")
    async def api_desk_orca_conversation_compact(session_id: str) -> JSONResponse:
        hub = _require_desk_orca_hub(runtime)
        code, data = await asyncio.to_thread(hub.compact_conversation, session_id)
        return JSONResponse(data, status_code=code, headers={"Cache-Control": "no-store"})

    @router.post("/api/desk/orca/conversations/{session_id}/clear")
    async def api_desk_orca_conversation_clear(session_id: str) -> JSONResponse:
        hub = _require_desk_orca_hub(runtime)
        code, data = await asyncio.to_thread(hub.clear_conversation, session_id)
        return JSONResponse(data, status_code=code, headers={"Cache-Control": "no-store"})

    @router.get("/api/desk/ipad2/conversations/{session_id}")
    async def api_desk_ipad2_conversation_detail(
        session_id: str,
        limit: int = 100,
        before: str | None = None,
        if_key: str | None = None,
        list_ts: int | None = None,
        env: str = "local",
    ) -> JSONResponse:
        hub = _require_desk_orca_hub(runtime)
        code, data = await asyncio.to_thread(
            hub.read_conversation_reader,
            session_id,
            limit=limit,
            before=before,
            if_key=if_key,
            list_ts=list_ts,
            env=env,
        )
        return JSONResponse(data, status_code=code, headers={"Cache-Control": "no-store"})

    @router.post("/api/desk/ipad2/conversations/{session_id}/photo")
    async def api_desk_ipad2_conversation_photo(
        session_id: str,
        req: DeskIpad2PhotoRequest,
    ) -> JSONResponse:
        hub = _require_desk_orca_hub(runtime)
        code, data = await asyncio.to_thread(
            hub.save_and_send_annotation,
            session_id,
            req.image_data_url,
            caption=req.caption,
        )
        return JSONResponse(data, status_code=code, headers={"Cache-Control": "no-store"})

    @router.get("/api/desk/ipad2/media/{token}")
    async def api_desk_ipad2_media(
        token: str,
        mode: str = "thumb",
        t: str | None = None,
    ) -> Response:
        _ = t
        hub = _require_desk_orca_hub(runtime)
        code, payload, media_type, err = await asyncio.to_thread(
            hub.read_chat_media,
            token,
            mode=mode,
        )
        if code != 200 or payload is None:
            return JSONResponse(
                {"ok": False, "error": err or "Media unavailable"},
                status_code=code,
                headers={"Cache-Control": "no-store"},
            )
        return Response(
            content=payload,
            media_type=media_type,
            headers={
                "Cache-Control": "private, max-age=3600",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.post("/api/desk/ipad2/conversations/{session_id}/tidy")
    async def api_desk_ipad2_conversation_tidy(session_id: str) -> JSONResponse:
        hub = _require_desk_orca_hub(runtime)
        code, data = await asyncio.to_thread(hub.trigger_tidy, session_id)
        return JSONResponse(data, status_code=code, headers={"Cache-Control": "no-store"})

    @router.post("/api/desk/ipad2/conversations/{session_id}/deep-review")
    async def api_desk_ipad2_conversation_deep_review(
        session_id: str,
        req: DeskIpad2DeepReviewRequest,
    ) -> JSONResponse:
        hub = _require_desk_orca_hub(runtime)
        code, data = await asyncio.to_thread(
            hub.launch_deep_review,
            session_id,
            agent=req.agent,
            scope=req.scope,
            effort=req.effort,
        )
        return JSONResponse(data, status_code=code, headers={"Cache-Control": "no-store"})

    @router.get("/api/desk/ipad2/conversations/{session_id}/helper")
    async def api_desk_ipad2_conversation_helper_get(session_id: str) -> JSONResponse:
        hub = _require_desk_orca_hub(runtime)
        code, data = await asyncio.to_thread(hub.get_helper_config, session_id)
        return JSONResponse(data, status_code=code, headers={"Cache-Control": "no-store"})

    @router.post("/api/desk/ipad2/conversations/{session_id}/helper")
    async def api_desk_ipad2_conversation_helper_send(
        session_id: str,
        req: DeskIpad2HelperSendRequest,
    ) -> JSONResponse:
        hub = _require_desk_orca_hub(runtime)
        code, data = await asyncio.to_thread(hub.dispatch_helper, session_id, req.text)
        return JSONResponse(data, status_code=code, headers={"Cache-Control": "no-store"})

    @router.get("/api/desk/suggest/state")
    async def api_desk_suggest_state(since: str | None = None, refresh: int = 0) -> Response:
        hub = _require_desk_orca_hub(runtime)
        code, data = await asyncio.to_thread(
            hub.get_suggest_state,
            since=since,
            refresh=(refresh == 1),
        )
        if code == 304:
            return Response(status_code=304)
        return JSONResponse(data or {}, status_code=code, headers={"Cache-Control": "no-store"})

    @router.post("/api/desk/suggest/refresh")
    async def api_desk_suggest_refresh() -> JSONResponse:
        hub = _require_desk_orca_hub(runtime)
        code, data = await asyncio.to_thread(hub.refresh_suggest)
        return JSONResponse(data, status_code=code, headers={"Cache-Control": "no-store"})

    @router.post("/api/desk/suggest/select")
    async def api_desk_suggest_select(req: DeskSuggestSelectRequest) -> JSONResponse:
        hub = _require_desk_orca_hub(runtime)
        code, data = await asyncio.to_thread(hub.select_suggest_session, req.orcaSessionId)
        return JSONResponse(data, status_code=code, headers={"Cache-Control": "no-store"})

    return router
