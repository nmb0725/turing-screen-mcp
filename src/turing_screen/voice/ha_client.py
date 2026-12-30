"""Home Assistant native STT / Assist / TTS client using httpx."""

from __future__ import annotations

from dataclasses import dataclass
import threading
import time
from typing import Any, Sequence
from urllib.parse import urlparse

import httpx

from ..renderer.config import HaApiConfig, HaVoiceConfig

MAX_STT_AUDIO_BYTES = 5 * 1024 * 1024
MAX_TTS_AUDIO_BYTES = 4 * 1024 * 1024
_STT_METADATA_TTL_SEC = 300.0
_ASSIST_AGENT_TTL_SEC = 300.0


@dataclass(slots=True)
class AssistResult:
    ok: bool
    reply: str = ""
    response_type: str = ""
    agent_id: str = ""
    error: str = ""


@dataclass(slots=True)
class STTMetadata:
    entity_id: str
    languages: tuple[str, ...] = ("zh", "en")
    formats: tuple[str, ...] = ("wav",)
    codecs: tuple[str, ...] = ("pcm",)
    sample_rates: tuple[int, ...] = (16000,)
    bit_rates: tuple[int, ...] = (16,)
    channels: tuple[int, ...] = (1,)


@dataclass(slots=True)
class STTResult:
    ok: bool
    text: str = ""
    engine_id: str = ""
    language: str = ""
    error: str = ""


@dataclass(slots=True)
class TTSAudio:
    ok: bool
    audio_bytes: bytes = b""
    content_type: str = ""
    ext: str = ".mp3"
    engine_id: str = ""
    error: str = ""


def sanitize_voice_text(text: str, *, max_bytes: int = 1200) -> str:
    """Collapse whitespace/newlines into a single clean UTF-8 string capped by byte size."""
    normalized = " ".join(str(text or "").split()).strip()
    if not normalized or max_bytes <= 0:
        return ""
    encoded = normalized.encode("utf-8")
    if len(encoded) <= max_bytes:
        return normalized
    clipped = encoded[:max_bytes]
    return clipped.decode("utf-8", errors="ignore").strip()


def match_stt_language(preferred: str, supported: tuple[str, ...]) -> str:
    """Match a preferred BCP-47 language tag against STT engine-supported languages."""
    cleaned_supported = tuple(str(x).strip() for x in supported if str(x).strip())
    pref = str(preferred or "").strip()
    if not cleaned_supported:
        return pref.split("-")[0].lower() if pref else "zh"
    if not pref:
        return cleaned_supported[0]

    pref_low = pref.lower()
    for item in cleaned_supported:
        if item.lower() == pref_low:
            return item

    pref_base = pref_low.replace("_", "-").split("-", 1)[0]
    for item in cleaned_supported:
        item_base = item.lower().replace("_", "-").split("-", 1)[0]
        if item_base == pref_base:
            return item

    return cleaned_supported[0]


def guess_audio_content_type_and_ext(
    content_type: str,
    ref_path: str,
    audio_bytes: bytes,
) -> tuple[str, str]:
    """Infer audio MIME type and file extension from magic bytes, header, and URL path."""
    if len(audio_bytes) >= 12 and audio_bytes[:4] == b"RIFF" and audio_bytes[8:12] == b"WAVE":
        return "audio/wav", ".wav"
    if audio_bytes.startswith(b"ID3") or (
        len(audio_bytes) >= 2 and audio_bytes[0] == 0xFF and audio_bytes[1] in (0xFB, 0xF3, 0xF2)
    ):
        return "audio/mpeg", ".mp3"
    if audio_bytes.startswith(b"OggS"):
        return "audio/ogg", ".ogg"
    if audio_bytes.startswith(b"fLaC"):
        return "audio/flac", ".flac"

    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    ctype_map = {
        "audio/wav": ("audio/wav", ".wav"),
        "audio/x-wav": ("audio/wav", ".wav"),
        "audio/wave": ("audio/wav", ".wav"),
        "audio/mpeg": ("audio/mpeg", ".mp3"),
        "audio/mp3": ("audio/mpeg", ".mp3"),
        "audio/ogg": ("audio/ogg", ".ogg"),
        "audio/flac": ("audio/flac", ".flac"),
        "audio/mp4": ("audio/mp4", ".m4a"),
        "audio/aac": ("audio/aac", ".aac"),
    }
    if ctype in ctype_map:
        return ctype_map[ctype]

    path_low = urlparse(ref_path or "").path.lower()
    for ext, mime in (
        (".wav", "audio/wav"),
        (".mp3", "audio/mpeg"),
        (".ogg", "audio/ogg"),
        (".flac", "audio/flac"),
        (".m4a", "audio/mp4"),
        (".aac", "audio/aac"),
    ):
        if path_low.endswith(ext):
            return mime, ext

    return "audio/mpeg", ".mp3"


def _scrub_secret(text: str, secret: str) -> str:
    msg = str(text or "")
    tok = (secret or "").strip()
    if tok and tok in msg:
        msg = msg.replace(tok, "<REDACTED>")
    return msg


def _default_port_for_scheme(scheme: str, port: int | None) -> int:
    if port is not None:
        return port
    return 443 if scheme == "https" else 80


def detect_preferred_assist_agent(
    states: Sequence[dict[str, Any]],
    configured: str = "",
) -> str:
    """Resolve Assist conversation agent_id, auto-preferring an available custom LLM agent."""
    cfg = str(configured or "").strip()
    if cfg.lower() == "default":
        return ""
    if cfg and cfg.lower() != "auto":
        return cfg

    candidates: list[str] = []
    for item in states:
        if not isinstance(item, dict):
            continue
        eid = str(item.get("entity_id") or "").strip()
        if not eid.startswith("conversation.") or eid == "conversation.home_assistant":
            continue
        state_low = str(item.get("state") or "").strip().lower()
        if state_low in ("unavailable", "unknown"):
            continue
        candidates.append(eid)
    candidates.sort()
    return candidates[0] if candidates else ""


class HaVoiceClient:
    """Thin REST client for Home Assistant native STT, Assist, and TTS APIs."""

    def __init__(
        self,
        ha_cfg: HaApiConfig,
        voice_cfg: HaVoiceConfig,
        *,
        client: httpx.Client | None = None,
    ) -> None:
        self.ha_cfg = ha_cfg
        self.voice_cfg = voice_cfg
        self._owns_client = client is None
        self._client: httpx.Client | None = client
        self._client_lock = threading.Lock()
        self._meta_lock = threading.Lock()
        self._stt_meta_cache: dict[str, tuple[float, STTMetadata]] = {}
        self._agent_lock = threading.Lock()
        self._cached_auto_agent: tuple[float, str] | None = None

    def is_configured(self) -> bool:
        return bool(self.ha_cfg.enabled and (self.ha_cfg.url or "").strip() and (self.ha_cfg.token or "").strip())

    def _base_url(self) -> str:
        return (self.ha_cfg.url or "").rstrip("/")

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.ha_cfg.token}"}

    def _get_client(self) -> httpx.Client:
        with self._client_lock:
            if self._client is None:
                self._client = httpx.Client(
                    base_url=self._base_url(),
                    timeout=float(self.voice_cfg.assist_timeout_sec),
                    trust_env=False,
                    limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
                )
            return self._client

    def close(self) -> None:
        with self._client_lock:
            client = self._client
            if self._owns_client:
                self._client = None
        if self._owns_client and client is not None:
            try:
                client.close()
            except Exception:
                pass

    def _format_error(self, exc: Exception, prefix: str = "HA 请求失败") -> str:
        if isinstance(exc, httpx.HTTPStatusError):
            return _scrub_secret(
                f"HA HTTP {exc.response.status_code}: {exc.response.reason_phrase}",
                self.ha_cfg.token,
            ).strip()
        if isinstance(exc, httpx.TimeoutException):
            return f"{prefix}：请求超时"
        return _scrub_secret(f"{prefix}：{exc}", self.ha_cfg.token)

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        timeout: float,
    ) -> Any:
        if not self.is_configured():
            raise RuntimeError("HA URL or token not configured")
        headers = {
            **self._auth_headers(),
            "Accept": "application/json",
        }
        if payload is not None:
            headers["Content-Type"] = "application/json"
        resp = self._get_client().request(
            method,
            path,
            headers=headers,
            json=payload,
            timeout=float(timeout),
            follow_redirects=False,
        )
        resp.raise_for_status()
        if not resp.content:
            return {}
        return resp.json()

    def get_entity_state(
        self,
        entity_id: str,
        *,
        timeout: float = 5.0,
    ) -> tuple[dict[str, Any] | None, str]:
        """Fetch a single HA entity state dict via GET /api/states/{entity_id}."""
        eid = str(entity_id or "").strip()
        if not eid:
            return None, "实体 ID 为空"
        if not self.is_configured():
            return None, "Home Assistant API 未配置"
        try:
            data = self._request_json("GET", f"/api/states/{eid}", timeout=timeout)
        except Exception as exc:
            return None, self._format_error(exc, prefix=f"读取 {eid} 失败")
        if not isinstance(data, dict):
            return None, f"读取 {eid} 返回格式异常"
        return data, ""

    def call_service(
        self,
        domain: str,
        service: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float = 10.0,
    ) -> tuple[bool, str]:
        """Invoke a Home Assistant service via POST /api/services/{domain}/{service}."""
        dom = str(domain or "").strip()
        svc = str(service or "").strip()
        if not dom or not svc:
            return False, "HA 服务名无效"
        if not self.is_configured():
            return False, "Home Assistant API 未配置"
        try:
            self._request_json(
                "POST",
                f"/api/services/{dom}/{svc}",
                payload=dict(payload or {}),
                timeout=timeout,
            )
        except Exception as exc:
            return False, self._format_error(exc, prefix=f"调用 {dom}.{svc} 失败")
        return True, ""

    def resolve_assist_agent_id(self, agent_id: str | None = None) -> str:
        """Resolve configured/override agent_id, auto-detecting a custom LLM agent when empty or 'auto'."""
        eff = (self.voice_cfg.assist_agent_id if agent_id is None else agent_id).strip()
        if eff.lower() == "default":
            return ""
        if eff and eff.lower() != "auto":
            return eff
        if not self.is_configured():
            return ""

        now = time.monotonic()
        with self._agent_lock:
            cached = self._cached_auto_agent
            if cached is not None and (now - cached[0]) < _ASSIST_AGENT_TTL_SEC:
                return cached[1]
        try:
            states = self._request_json("GET", "/api/states", timeout=5.0)
        except Exception:
            return ""
        if not isinstance(states, list):
            return ""
        detected = detect_preferred_assist_agent(states, "")
        with self._agent_lock:
            self._cached_auto_agent = (now, detected)
        return detected

    def ask_assist(
        self,
        text: str,
        *,
        language: str | None = None,
        agent_id: str | None = None,
    ) -> AssistResult:
        clean_text = sanitize_voice_text(text, max_bytes=2000)
        eff_lang = (language or self.voice_cfg.language or "zh-CN").strip()
        if not clean_text:
            return AssistResult(ok=False, error="输入文本为空")
        if not self.is_configured():
            return AssistResult(ok=False, error="Home Assistant API 未配置")

        payload: dict[str, Any] = {
            "text": clean_text,
            "language": eff_lang,
        }
        resolved_agent = self.resolve_assist_agent_id(agent_id)
        if resolved_agent:
            payload["agent_id"] = resolved_agent

        try:
            body = self._request_json(
                "POST",
                "/api/conversation/process",
                payload=payload,
                timeout=float(self.voice_cfg.assist_timeout_sec),
            )
        except Exception as exc:
            err = self._format_error(exc, prefix="HA Assist 失败")
            return AssistResult(ok=False, reply="", response_type="error", agent_id=resolved_agent, error=err)

        response = body.get("response") if isinstance(body, dict) else None
        if not isinstance(response, dict):
            return AssistResult(
                ok=False,
                reply="",
                response_type="error",
                agent_id=resolved_agent,
                error="HA Assist 返回格式异常",
            )
        speech_obj = response.get("speech") or {}
        plain_obj = speech_obj.get("plain") if isinstance(speech_obj, dict) else {}
        reply = str((plain_obj or {}).get("speech") or "").strip()
        rtype = str(response.get("response_type") or "action_done")
        if not reply:
            reply = "已完成查询（无文本回复）"
        return AssistResult(ok=True, reply=reply, response_type=rtype, agent_id=resolved_agent)

    def get_stt_metadata(self, engine_id: str) -> STTMetadata | None:
        eid = (engine_id or "").strip()
        if not eid or not self.is_configured():
            return None
        now = time.monotonic()
        with self._meta_lock:
            cached = self._stt_meta_cache.get(eid)
            if cached is not None and (now - cached[0]) < _STT_METADATA_TTL_SEC:
                return cached[1]
        try:
            data = self._request_json("GET", f"/api/stt/{eid}", timeout=5.0)
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        meta = STTMetadata(
            entity_id=eid,
            languages=tuple(str(x) for x in (data.get("languages") or ()) if x) or ("zh", "en"),
            formats=tuple(str(x) for x in (data.get("formats") or ()) if x) or ("wav",),
            codecs=tuple(str(x) for x in (data.get("codecs") or ()) if x) or ("pcm",),
            sample_rates=tuple(int(x) for x in (data.get("sample_rates") or (16000,))),
            bit_rates=tuple(int(x) for x in (data.get("bit_rates") or (16,))),
            channels=tuple(int(x) for x in (data.get("channels") or (1,))),
        )
        with self._meta_lock:
            self._stt_meta_cache[eid] = (now, meta)
        return meta

    def transcribe_stt(
        self,
        wav_bytes: bytes,
        *,
        engine_id: str | None = None,
        language: str | None = None,
    ) -> STTResult:
        eid = (engine_id if engine_id is not None else self.voice_cfg.stt_engine_id).strip()
        if not eid:
            return STTResult(ok=False, error="未配置 HA STT 引擎")
        if not self.is_configured():
            return STTResult(ok=False, engine_id=eid, error="Home Assistant API 未配置")
        if not wav_bytes:
            return STTResult(ok=False, engine_id=eid, error="音频内容为空")
        if len(wav_bytes) > MAX_STT_AUDIO_BYTES:
            return STTResult(ok=False, engine_id=eid, error=f"音频超过 {MAX_STT_AUDIO_BYTES} 字节上限")

        meta = self.get_stt_metadata(eid)
        eff_lang = (language or self.voice_cfg.language or "zh-CN").strip()
        lang = match_stt_language(eff_lang, meta.languages if meta else ("zh", "en"))
        speech_hdr = (
            f"format=wav; codec=pcm; sample_rate=16000; bit_rate=16; channel=1; language={lang}"
        )
        headers = {
            **self._auth_headers(),
            "Content-Type": "audio/wav",
            "X-Speech-Content": speech_hdr,
            "Accept": "application/json",
        }
        try:
            # Lazy import avoids circular dependency (audio.py imports MAX_TTS_AUDIO_BYTES from ha_client.py).
            from .audio import ensure_ha_stt_safe_wav

            safe_wav = ensure_ha_stt_safe_wav(wav_bytes)
            resp = self._get_client().post(
                f"/api/stt/{eid}",
                content=safe_wav,
                headers=headers,
                timeout=float(self.voice_cfg.stt_timeout_sec),
                follow_redirects=False,
            )
            resp.raise_for_status()
            body = resp.json() if resp.content else {}
        except Exception as exc:
            return STTResult(
                ok=False,
                engine_id=eid,
                language=lang,
                error=self._format_error(exc, prefix="HA STT 失败"),
            )

        if not isinstance(body, dict):
            return STTResult(ok=False, engine_id=eid, language=lang, error="HA STT 返回格式异常")
        result_status = str(body.get("result") or "").lower()
        text = str(body.get("text") or "").strip()
        if result_status and result_status != "success":
            return STTResult(
                ok=False,
                text=text,
                engine_id=eid,
                language=lang,
                error=f"HA STT 返回 result={result_status}",
            )
        if not text:
            return STTResult(
                ok=False,
                engine_id=eid,
                language=lang,
                error="未识别到有效语音内容",
            )
        return STTResult(ok=True, text=text, engine_id=eid, language=lang)

    def _resolve_ha_audio_rel_path(self, audio_ref: str) -> str:
        raw = str(audio_ref or "").strip()
        if not raw:
            raise ValueError("HA TTS 返回的音频地址为空")
        parsed = urlparse(raw)
        if parsed.scheme or parsed.netloc:
            ha_parsed = urlparse(self._base_url())
            ha_scheme = ha_parsed.scheme.lower()
            ha_host = (ha_parsed.hostname or "").lower()
            ha_port = _default_port_for_scheme(ha_scheme, ha_parsed.port) if ha_scheme else None
            ref_scheme = parsed.scheme.lower()
            ref_host = (parsed.hostname or "").lower()
            ref_port = _default_port_for_scheme(ref_scheme, parsed.port) if ref_scheme else None
            if ref_scheme != ha_scheme or ref_host != ha_host or ref_port != ha_port:
                raise ValueError("Refused off-origin TTS audio URL")
        rel_path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        if not rel_path.startswith("/"):
            rel_path = "/" + rel_path
        return rel_path

    def _fetch_tts_proxy_bytes(self, audio_ref: str, max_bytes: int) -> tuple[bytes, str]:
        rel_path = self._resolve_ha_audio_rel_path(audio_ref)
        with self._get_client().stream(
            "GET",
            rel_path,
            headers=self._auth_headers(),
            timeout=float(self.voice_cfg.tts_timeout_sec),
            follow_redirects=False,
        ) as resp:
            if 300 <= resp.status_code < 400:
                raise ValueError("Refused redirect for TTS audio URL")
            resp.raise_for_status()
            buf = bytearray()
            for chunk in resp.iter_bytes():
                if not chunk:
                    continue
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise ValueError(f"TTS 音频超过 {max_bytes} 字节上限")
            ctype = resp.headers.get("content-type", "")
            return bytes(buf), ctype

    def synthesize_tts(
        self,
        text: str,
        *,
        engine_id: str | None = None,
        language: str | None = None,
        max_bytes: int = MAX_TTS_AUDIO_BYTES,
    ) -> TTSAudio:
        eid = (engine_id if engine_id is not None else self.voice_cfg.tts_engine_id).strip()
        if not eid:
            return TTSAudio(ok=False, error="未配置 HA TTS 引擎")
        if not self.is_configured():
            return TTSAudio(ok=False, engine_id=eid, error="Home Assistant API 未配置")
        clean = sanitize_voice_text(text, max_bytes=1200)
        if not clean:
            return TTSAudio(ok=False, engine_id=eid, error="播报文本为空")

        eff_lang = (language or self.voice_cfg.language or "zh-CN").strip()
        # Try without `language` first because wyoming-openai / tts.openai rejects extra language kwargs.
        payloads: list[dict[str, Any]] = [{"engine_id": eid, "message": clean}]
        if eff_lang:
            payloads.append({"engine_id": eid, "message": clean, "language": eff_lang})

        last_err = ""
        res_body: dict[str, Any] | None = None
        for payload in payloads:
            try:
                body = self._request_json(
                    "POST",
                    "/api/tts_get_url",
                    payload=payload,
                    timeout=float(self.voice_cfg.tts_timeout_sec),
                )
                if isinstance(body, dict) and (body.get("path") or body.get("url")):
                    res_body = body
                    break
                last_err = "HA tts_get_url 未返回音频路径"
            except Exception as exc:
                last_err = self._format_error(exc, prefix="HA TTS 失败")

        if res_body is None:
            return TTSAudio(ok=False, engine_id=eid, error=last_err or "TTS 合成失败")

        audio_ref = str(res_body.get("path") or res_body.get("url") or "")
        try:
            audio_bytes, raw_ct = self._fetch_tts_proxy_bytes(audio_ref, max_bytes)
        except Exception as exc:
            return TTSAudio(
                ok=False,
                engine_id=eid,
                error=self._format_error(exc, prefix="HA TTS 音频下载失败"),
            )

        if not audio_bytes:
            return TTSAudio(ok=False, engine_id=eid, error="HA TTS 返回空音频")

        ctype, ext = guess_audio_content_type_and_ext(raw_ct, audio_ref, audio_bytes)
        return TTSAudio(
            ok=True,
            audio_bytes=audio_bytes,
            content_type=ctype,
            ext=ext,
            engine_id=eid,
        )
