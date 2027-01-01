"""On-demand Orca conversation hub and Local Suggest client (zero background polling)."""

from __future__ import annotations

import base64
import binascii
from collections import OrderedDict
import hashlib
import hmac
import io
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import threading
import time
from typing import Any, Callable
from urllib.parse import quote, unquote, urlparse

import httpx
from PIL import Image, ImageOps, ImageSequence

from ..renderer.config import DeskConsoleConfig
from .reader_md import render_markdown_to_html, render_message_blocks_html

_LOGGER = logging.getLogger(__name__)


def _scrub_secret(msg: str, secret: str) -> str:
    if secret and secret in msg:
        return msg.replace(secret, "<REDACTED>")
    return msg


def transcribe_openai_wav(
    wav_bytes: bytes,
    *,
    url: str,
    model: str = "asr",
    language: str = "zh",
    api_key: str = "",
    timeout_sec: float = 30.0,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Send WAV bytes to an OpenAI-compatible `/audio/transcriptions` endpoint."""
    base = (url or "").strip().rstrip("/")
    if not base:
        return {"ok": False, "text": "", "error": "ASR URL 未配置"}
    if not wav_bytes:
        return {"ok": False, "text": "", "error": "音频内容为空"}

    endpoint = base if base.endswith("/audio/transcriptions") else f"{base}/audio/transcriptions"
    fields: dict[str, str] = {"model": (model or "asr").strip() or "asr"}
    eff_lang = (language or "").strip()
    if eff_lang:
        fields["language"] = eff_lang
    headers: dict[str, str] = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    owns_client = client is None
    http = client or httpx.Client(timeout=max(5.0, float(timeout_sec)), trust_env=False)
    try:
        resp = http.post(
            endpoint,
            headers=headers,
            data=fields,
            files={"file": ("voice.wav", wav_bytes, "audio/wav")},
            timeout=max(5.0, float(timeout_sec)),
        )
        if resp.status_code >= 400:
            detail = _scrub_secret(resp.text[:240], api_key)
            return {"ok": False, "text": "", "error": f"ASR HTTP {resp.status_code}: {detail}"}
        data = resp.json()
        text = str((data or {}).get("text") or "").strip() if isinstance(data, dict) else ""
        if not text:
            return {"ok": False, "text": "", "error": "未识别到有效文字"}
        return {"ok": True, "text": text, "error": ""}
    except Exception as exc:
        return {"ok": False, "text": "", "error": _scrub_secret(str(exc), api_key)}
    finally:
        if owns_client:
            try:
                http.close()
            except Exception:
                pass


class LocalSuggestClient:
    """Thread-safe on-demand TTL client for local.local-suggest (no background thread)."""

    def __init__(
        self,
        *,
        plugin_key: str = "local.local-suggest",
        ttl_sec: float = 3.0,
        runner: Callable[[list[str], float], tuple[int, str, str]] | None = None,
        clock_fn: Callable[[], float] = time.time,
        logger: logging.Logger | None = None,
    ) -> None:
        self.plugin_key = plugin_key or "local.local-suggest"
        self.ttl_sec = max(1.0, float(ttl_sec))
        self._runner = runner or self._default_runner
        self._clock_fn = clock_fn
        self._logger = logger or _LOGGER
        self._lock = threading.Lock()
        self._fetch_lock = threading.Lock()
        self._seq = 1
        self._last_ts = 0.0
        self._ever_polled = False
        self._state: dict[str, Any] = self._offline_payload("等待连接 Local Suggest...")

    @staticmethod
    def _offline_payload(error: str = "") -> dict[str, Any]:
        return {
            "available": False,
            "status": "idle",
            "model": "",
            "suggestions": [],
            "quickPrompts": [],
            "notice": "",
            "workspaceName": "",
            "branch": "",
            "dirtyTotal": 0,
            "workspaceKey": "",
            "activeSessionId": "",
            "sessions": [],
            "contextPercent": None,
            "contextLabel": "",
            "contextAction": None,
            "helperModel": "",
            "helperQuickPrompts": [],
            "helperTarget": None,
            "error": error,
        }

    @staticmethod
    def _default_runner(cmd: list[str], timeout_sec: float) -> tuple[int, str, str]:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        return int(proc.returncode), proc.stdout or "", proc.stderr or ""

    def _call(
        self,
        method: str,
        data: dict[str, Any] | None = None,
        *,
        timeout_ms: int = 5000,
    ) -> tuple[bool, Any, str]:
        orca_bin = os.environ.get("ORCA_CLI_COMMAND") or "orca"
        cmd = [
            orca_bin,
            "plugin",
            "dev",
            "request",
            self.plugin_key,
            method,
            "--json",
            "--timeout-ms",
            str(timeout_ms),
        ]
        if data is not None:
            cmd.extend(["--data", json.dumps(data, ensure_ascii=False)])
        try:
            rc, stdout, stderr = self._runner(cmd, (timeout_ms / 1000.0) + 3.0)
        except Exception as exc:
            return False, None, f"orca CLI 调用失败: {exc}"
        if rc != 0:
            msg = (stderr or stdout or f"exit {rc}").strip().splitlines()[0][:160]
            return False, None, msg
        try:
            parsed = json.loads(stdout)
        except json.JSONDecodeError:
            return False, None, "Local Suggest 返回非 JSON"
        if not isinstance(parsed, dict) or not parsed.get("ok"):
            err = str((parsed or {}).get("error") or "Local Suggest 请求失败")
            return False, None, err
        result_wrap = parsed.get("result")
        if isinstance(result_wrap, dict) and "result" in result_wrap:
            return True, result_wrap["result"], ""
        return True, result_wrap, ""

    @staticmethod
    def _normalize_snapshot(raw: Any) -> dict[str, Any]:
        if not isinstance(raw, dict):
            return LocalSuggestClient._offline_payload("Local Suggest 快照异常")
        ws = raw.get("workspace") if isinstance(raw.get("workspace"), dict) else {}
        ctx = raw.get("contextUsage") if isinstance(raw.get("contextUsage"), dict) else {}
        raw_sugg = raw.get("suggestions") if isinstance(raw.get("suggestions"), list) else []
        suggestions = [str(s).strip() for s in raw_sugg if isinstance(s, str) and s.strip()][:3]
        raw_qp = raw.get("quickPrompts") if isinstance(raw.get("quickPrompts"), list) else []
        quick_prompts = [str(s).strip() for s in raw_qp if isinstance(s, str) and s.strip()][:4]
        raw_sessions = raw.get("sessions") if isinstance(raw.get("sessions"), list) else []
        sessions: list[dict[str, Any]] = []
        for s in raw_sessions[:10]:
            if not isinstance(s, dict):
                continue
            sid = str(s.get("orcaSessionId") or "").strip()
            if not sid:
                continue
            sessions.append(
                {
                    "orcaSessionId": sid,
                    "agent": str(s.get("agent") or ""),
                    "label": str(s.get("label") or sid[:8]),
                    "active": bool(s.get("active")),
                }
            )
        pct = ctx.get("usedPercent") if ctx.get("available") else None
        ctx_pct: float | None = round(float(pct), 1) if isinstance(pct, (int, float)) else None
        raw_ctx_action = raw.get("contextAction")
        ctx_action: dict[str, str] | None = None
        if isinstance(raw_ctx_action, dict):
            cmd = str(raw_ctx_action.get("command") or "").strip()
            if cmd:
                ctx_action = {
                    "command": cmd,
                    "label": str(raw_ctx_action.get("label") or "压缩").strip() or "压缩",
                    "confirmLabel": str(raw_ctx_action.get("confirmLabel") or "确认压缩?").strip() or "确认压缩?",
                    "agent": str(raw_ctx_action.get("agent") or "").strip(),
                }
        helper_model = str(raw.get("helperModel") or "").strip()
        raw_hqp = raw.get("helperQuickPrompts") if isinstance(raw.get("helperQuickPrompts"), list) else []
        helper_qp = [str(s).strip() for s in raw_hqp if isinstance(s, str) and s.strip()][:8]
        raw_ht = raw.get("helperTarget")
        helper_target: dict[str, str] | None = None
        if isinstance(raw_ht, dict):
            helper_target = {
                "model": str(raw_ht.get("model") or "").strip(),
                "mode": str(raw_ht.get("mode") or "").strip(),
                "resolvedSessionId": str(raw_ht.get("resolvedSessionId") or "").strip(),
                "resolvedLabel": str(raw_ht.get("resolvedLabel") or "").strip(),
                "resolvedState": str(raw_ht.get("resolvedState") or "").strip(),
                "unavailableReason": str(raw_ht.get("unavailableReason") or "").strip(),
            }
        return {
            "available": True,
            "status": str(raw.get("status") or "idle"),
            "model": str(raw.get("model") or ""),
            "suggestions": suggestions,
            "quickPrompts": quick_prompts,
            "notice": str(raw.get("notice") or ""),
            "workspaceName": str(ws.get("workspaceName") or ""),
            "branch": str(ws.get("branch") or ""),
            "dirtyTotal": int(ws.get("dirtyTotal") or 0),
            "workspaceKey": str(raw.get("workspaceKey") or ""),
            "activeSessionId": str(raw.get("activeSessionId") or ""),
            "sessions": sessions,
            "contextPercent": ctx_pct,
            "contextLabel": str(ctx.get("modelLabel") or ""),
            "contextAction": ctx_action,
            "helperModel": helper_model,
            "helperQuickPrompts": helper_qp,
            "helperTarget": helper_target,
            "error": "",
        }

    def _snapshot_locked(self) -> dict[str, Any]:
        snap = dict(self._state)
        snap["seq"] = self._seq
        snap["suggestions"] = list(self._state.get("suggestions") or [])
        snap["quickPrompts"] = list(self._state.get("quickPrompts") or [])
        snap["sessions"] = [dict(s) for s in (self._state.get("sessions") or [])]
        snap["helperQuickPrompts"] = list(self._state.get("helperQuickPrompts") or [])
        ht = self._state.get("helperTarget")
        snap["helperTarget"] = dict(ht) if isinstance(ht, dict) else None
        return snap

    def _update_state(self, next_state: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            was_avail = bool(self._state.get("available"))
            now_avail = bool(next_state.get("available"))
            if self._ever_polled and was_avail != now_avail:
                self._logger.warning(
                    "Local Suggest %s%s",
                    "connected" if now_avail else "disconnected",
                    "" if now_avail else f": {next_state.get('error', '')}",
                )
            changed = (next_state != self._state) or (not self._ever_polled)
            self._state = next_state
            self._ever_polled = True
            self._last_ts = float(self._clock_fn())
            if changed:
                self._seq += 1
            return self._snapshot_locked()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self._snapshot_locked()

    def current_seq(self) -> int:
        with self._lock:
            return self._seq

    def health_summary(self) -> dict[str, Any]:
        with self._lock:
            return {
                "available": bool(self._state.get("available")),
                "status": str(self._state.get("status") or "idle"),
                "suggestions_count": len(self._state.get("suggestions") or []),
            }

    def reset(self) -> None:
        with self._lock:
            self._last_ts = 0.0
            self._ever_polled = False
            self._state = self._offline_payload("等待连接 Local Suggest...")
            self._seq += 1

    def poll_once(self) -> dict[str, Any]:
        with self._fetch_lock:
            ok, raw, err = self._call("suggest.get", None, timeout_ms=5000)
            if not ok:
                return self._update_state(self._offline_payload(err))
            return self._update_state(self._normalize_snapshot(raw))

    def get_state(
        self,
        *,
        since: str | None = None,
        force: bool = False,
    ) -> tuple[int, dict[str, Any] | None]:
        now = float(self._clock_fn())
        with self._lock:
            is_stale = (
                force
                or not self._ever_polled
                or self._last_ts <= 0.0
                or (now - self._last_ts) >= self.ttl_sec
            )
        if is_stale:
            snap = self.poll_once()
        else:
            snap = self.snapshot()

        if not force and since is not None:
            try:
                if int(since) >= int(snap["seq"]):
                    return 304, None
            except ValueError:
                pass
        return 200, snap

    def refresh_predictions(self) -> tuple[int, dict[str, Any]]:
        with self._fetch_lock:
            ok, raw, err = self._call("suggest.refresh", None, timeout_ms=20000)
            if not ok:
                return 503, {"ok": False, "error": err, "state": self.snapshot()}
            snap = self._update_state(self._normalize_snapshot(raw))
            return 200, {"ok": True, "state": snap}

    def select_session(self, session_id: str) -> tuple[int, dict[str, Any]]:
        clean = (session_id or "").strip()
        if not clean:
            return 400, {"ok": False, "error": "orcaSessionId is required"}
        with self._fetch_lock:
            ok, raw, err = self._call("suggest.selectSession", {"orcaSessionId": clean}, timeout_ms=8000)
            if not ok:
                return 503, {"ok": False, "error": err}
            if isinstance(raw, dict) and raw.get("ok") is False:
                return 400, {"ok": False, "error": str(raw.get("message") or "切换会话失败")}
            snap = self._update_state(self._normalize_snapshot(raw))
            return 200, {"ok": True, "state": snap}

    def send_text(self, text: str) -> tuple[int, dict[str, Any]]:
        clean = (text or "").strip()
        if not clean:
            return 400, {"ok": False, "error": "内容为空"}
        snap = self.snapshot()
        if not snap.get("available") or not snap.get("workspaceKey"):
            snap = self.poll_once()
        ws_key = str(snap.get("workspaceKey") or "")
        if not ws_key:
            return 503, {
                "ok": False,
                "error": snap.get("error") or "未找到当前聚焦工作区",
            }
        payload: dict[str, Any] = {
            "text": clean,
            "expectedWorkspaceKey": ws_key,
        }
        active_sid = str(snap.get("activeSessionId") or "")
        if active_sid:
            payload["expectedSessionId"] = active_sid
        ok, raw, err = self._call("suggest.send", payload, timeout_ms=15000)
        if not ok:
            return 503, {"ok": False, "error": err}
        if isinstance(raw, dict) and raw.get("ok") is False:
            return 409, {
                "ok": False,
                "error": str(raw.get("message") or "发送失败"),
                "suggest": self.poll_once(),
            }
        msg = str((raw or {}).get("message") or "已发送") if isinstance(raw, dict) else "已发送"
        return 200, {
            "ok": True,
            "via": "suggest",
            "message": msg,
            "suggest": self.poll_once(),
        }

    def trigger_context_action(self, command: str | None = None) -> tuple[int, dict[str, Any]]:
        snap = self.snapshot()
        if not snap.get("available") or not snap.get("workspaceKey"):
            snap = self.poll_once()
        ws_key = str(snap.get("workspaceKey") or "")
        if not ws_key:
            return 503, {
                "ok": False,
                "error": snap.get("error") or "未找到当前聚焦工作区",
            }
        action = snap.get("contextAction") if isinstance(snap.get("contextAction"), dict) else {}
        cmd = str(command or action.get("command") or "/compact").strip() or "/compact"
        payload: dict[str, Any] = {
            "command": cmd,
            "expectedWorkspaceKey": ws_key,
        }
        active_sid = str(snap.get("activeSessionId") or "")
        if active_sid:
            payload["expectedSessionId"] = active_sid
        ok, raw, err = self._call("suggest.contextAction", payload, timeout_ms=15000)
        if not ok:
            return 503, {"ok": False, "error": err}
        if isinstance(raw, dict) and raw.get("ok") is False:
            return 409, {
                "ok": False,
                "error": str(raw.get("message") or "压缩失败"),
                "suggest": self.poll_once(),
            }
        msg = str((raw or {}).get("message") or f"已触发 {cmd}") if isinstance(raw, dict) else f"已触发 {cmd}"
        return 200, {
            "ok": True,
            "via": "suggest_context_action",
            "command": cmd,
            "message": msg,
            "suggest": self.poll_once(),
        }

    def send_helper(
        self,
        text: str,
        *,
        expected_workspace_key: str = "",
    ) -> tuple[int, dict[str, Any]]:
        clean = (text or "").strip()
        if not clean:
            return 400, {"ok": False, "error": "内容为空"}
        snap = self.snapshot()
        if not snap.get("available") or not snap.get("workspaceKey"):
            snap = self.poll_once()
        ws_key = str(expected_workspace_key or snap.get("workspaceKey") or "").strip()
        if not ws_key:
            return 503, {
                "ok": False,
                "error": snap.get("error") or "未找到当前聚焦工作区",
            }
        ok, raw, err = self._call(
            "suggest.sendHelper",
            {"text": clean, "expectedWorkspaceKey": ws_key},
            timeout_ms=28000,
        )
        if not ok:
            return 503, {"ok": False, "error": err}
        if isinstance(raw, dict) and raw.get("ok") is False:
            return 409, {
                "ok": False,
                "error": str(raw.get("message") or "轻量会话发送失败"),
                "suggest": self.poll_once(),
            }
        msg = str((raw or {}).get("message") or "已派发到轻量会话") if isinstance(raw, dict) else "已派发到轻量会话"
        next_snap = self.poll_once()
        ht = next_snap.get("helperTarget") if isinstance(next_snap.get("helperTarget"), dict) else {}
        resolved_sid = str(ht.get("resolvedSessionId") or "").strip()
        return 200, {
            "ok": True,
            "via": "suggest_helper",
            "message": msg,
            "session_id": resolved_sid,
            "suggest": next_snap,
        }


class DeskOrcaHub:
    """On-demand Orca conversation manager synced with Local Suggest."""

    _SESSION_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{6,80}$")
    _AGENT_ID_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
    _ENV_SELECTOR_RE = re.compile(r"^[a-zA-Z0-9._:-]{1,80}$")
    _SKILL_NATIVE_PREFIX: dict[str, str] = {
        "antigravity": "/",
        "codex": "$",
        "pi": "/skill:",
    }
    _DR_EFFORT_FALLBACKS: dict[str, tuple[str, ...]] = {
        "low": ("low", "minimal", "medium"),
        "medium": ("medium", "high", "low"),
        "high": ("high", "max", "xhigh", "medium"),
        "xhigh": ("xhigh", "max", "high"),
        "max": ("max", "xhigh", "high"),
    }
    _DEFAULT_HELPER_PROMPTS: tuple[str, ...] = ("检查改动并 commit", "推送当前分支 (push)")
    _AGENT_BADGES: dict[str, str] = {
        "antigravity": "AGY",
        "codex": "Codex",
        "pi": "Pi",
        "claude": "Claude",
        "dsh": "DSH",
    }
    _EFFORT_LABELS: dict[str, str] = {
        "low": "低",
        "medium": "中",
        "high": "高",
        "xhigh": "极高",
        "max": "Max",
        "ultra": "Ultra",
        "persistent": "持续",
        "default": "默认",
        "": "默认",
    }
    _KNOWN_MODEL_LABELS: dict[str, str] = {
        "gemini-pro-orchestrator-neon": "Orchestrator (Neon)",
        "gemini-pro-orchestrator-carbon": "Orchestrator (Carbon)",
        "gemini-helium": "Helium",
        "gemini-4-hydrogen": "Hydrogen",
        "claude-sonnet-5-5": "Claude Sonnet 5.5",
        "claude-opus-4-6": "Claude Opus 4.6",
    }
    _ORCA_DOMAIN_DB = os.path.expanduser("~/Library/Application Support/orca/agent-session-domain.db")
    _IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"})
    _MEDIA_TOKEN_RE = re.compile(r"^[0-9a-f]{24}$")
    _MEDIA_MAX_FILE_BYTES = 40 * 1024 * 1024
    _MEDIA_TOKEN_LIMIT = 2048
    _MEDIA_CACHE_MAX_ITEMS = 128
    _MEDIA_CACHE_MAX_BYTES = 32 * 1024 * 1024
    _GIF_MAX_DECODED_BYTES = 20 * 1024 * 1024

    def __init__(
        self,
        cfg: DeskConsoleConfig,
        *,
        suggest: LocalSuggestClient | None = None,
        agent_runner: Callable[[list[str], float], tuple[int, str, str]] | None = None,
        session_options_fn: Callable[[list[str]], dict[str, dict[str, str]]] | None = None,
        domain_db_path: str | Path | None = None,
        annotations_dir: str | Path | None = None,
        clock_fn: Callable[[], float] = time.time,
        logger: logging.Logger | None = None,
    ) -> None:
        self.cfg = cfg
        self._clock_fn = clock_fn
        self._logger = logger or _LOGGER
        self.suggest = suggest or LocalSuggestClient(
            plugin_key=cfg.orca_suggest_plugin_key,
            ttl_sec=cfg.orca_suggest_poll_sec,
            clock_fn=clock_fn,
            logger=self._logger,
        )
        self._agent_runner = agent_runner or LocalSuggestClient._default_runner
        self._custom_options_fn = session_options_fn is not None
        self._session_options_fn = session_options_fn or self._read_orca_session_options
        self._domain_db_path = Path(domain_db_path) if domain_db_path is not None else Path(self._ORCA_DOMAIN_DB)
        self._annotations_dir = (
            Path(annotations_dir)
            if annotations_dir is not None
            else (Path(__file__).resolve().parent / "annotations")
        )
        self._model_catalog_lock = threading.Lock()
        self._model_catalog_ts = 0.0
        self._model_catalog: dict[str, str] = {}
        self._agent_models_catalog: dict[str, dict[str, Any]] = {}
        self._conv_lock = threading.Lock()
        self._env_cache_ts = 0.0
        self._env_cache: list[dict[str, Any]] = []
        self._conv_caches: dict[str, tuple[float, int, list[dict[str, Any]]]] = {}
        self._helper_sessions: dict[str, tuple[str, str, str]] = {}
        self._boot_id = secrets.token_hex(4)
        self._media_secret = secrets.token_bytes(16)
        self._media_lock = threading.Lock()
        self._media_tokens: OrderedDict[str, Path] = OrderedDict()
        self._media_cache: OrderedDict[tuple[str, int, int, str], tuple[bytes, str]] = OrderedDict()
        self._media_cache_bytes = 0

    def is_enabled(self) -> bool:
        return bool(self.cfg.orca_enabled)

    def start(self) -> None:
        """No-op: Orca hub fetches strictly on demand with zero background threads."""
        return None

    def stop(self) -> None:
        self.suggest.reset()

    def set_enabled(self, enabled: bool, *, active: bool | None = None) -> None:
        self.cfg.orca_enabled = bool(enabled)
        is_active = self.cfg.orca_enabled if active is None else bool(active)
        if not is_active:
            self.suggest.reset()
            with self._conv_lock:
                self._env_cache_ts = 0.0
                self._conv_caches.clear()

    @classmethod
    def _normalize_env(cls, raw_env: str | None) -> tuple[str, str]:
        clean = str(raw_env or "").strip()
        if not clean or clean.lower() == "local":
            return "local", ""
        if clean.startswith("-") or not cls._ENV_SELECTOR_RE.fullmatch(clean):
            return "", "Invalid environment"
        return clean, ""

    @staticmethod
    def _format_env_short_label(name: str) -> str:
        clean = str(name or "").strip()
        if not clean or clean.lower() == "local":
            return "本机"
        if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", clean):
            return clean.rsplit(".", 1)[-1]
        return clean[:12]

    def _invalidate_conv_cache(self, env: str = "local") -> None:
        with self._conv_lock:
            existing = self._conv_caches.get(env)
            if existing is not None:
                self._conv_caches[env] = (0.0, existing[1], existing[2])

    def list_environments(self, *, force: bool = False) -> tuple[int, dict[str, Any]]:
        local_entry: dict[str, Any] = {
            "id": "local",
            "name": "本机",
            "short_label": "本机",
            "host_platform": "local",
            "is_local": True,
        }
        now = float(self._clock_fn())
        with self._conv_lock:
            if not force and self._env_cache_ts > 0.0 and (now - self._env_cache_ts) < 60.0:
                return 200, {"ok": True, "environments": [dict(x) for x in self._env_cache]}

        ok, result, _err = self._run_orca_json(["environment", "list", "--json"], timeout_sec=5.0)
        envs: list[dict[str, Any]] = [local_entry]
        seen = {"local"}
        if ok and isinstance(result, dict):
            raw_envs = [e for e in (result.get("environments") or []) if isinstance(e, dict)]
            raw_envs.sort(
                key=lambda e: int(e.get("lastUsedAt") or e.get("updatedAt") or 0),
                reverse=True,
            )
            for entry in raw_envs:
                raw_name = str(entry.get("name") or "").strip()
                raw_id = str(entry.get("id") or "").strip()
                selector = ""
                for raw_cand in (raw_name, raw_id):
                    if not raw_cand or raw_cand.lower() == "local":
                        continue
                    cand, err_msg = self._normalize_env(raw_cand)
                    if not err_msg and cand:
                        selector = cand
                        break
                if not selector:
                    continue
                key = selector.lower()
                if key in seen:
                    continue
                seen.add(key)
                display_name = raw_name or selector
                envs.append(
                    {
                        "id": selector,
                        "name": display_name,
                        "short_label": self._format_env_short_label(display_name),
                        "host_platform": str(entry.get("hostPlatform") or "").strip(),
                        "is_local": False,
                    }
                )
            with self._conv_lock:
                self._env_cache = envs
                self._env_cache_ts = float(self._clock_fn())
        return 200, {"ok": True, "environments": [dict(x) for x in envs]}

    def get_suggest_state(
        self,
        *,
        since: str | None = None,
        refresh: bool = False,
    ) -> tuple[int, dict[str, Any] | None]:
        if not self.cfg.orca_suggest_enabled:
            return 200, LocalSuggestClient._offline_payload("Suggest 未启用")
        return self.suggest.get_state(since=since, force=refresh)

    def refresh_suggest(self) -> tuple[int, dict[str, Any]]:
        if not self.cfg.orca_suggest_enabled:
            return 503, {"ok": False, "error": "Suggest 未启用"}
        return self.suggest.refresh_predictions()

    def select_suggest_session(self, session_id: str) -> tuple[int, dict[str, Any]]:
        if not self.cfg.orca_suggest_enabled:
            return 503, {"ok": False, "error": "Suggest 未启用"}
        clean_id = self._clean_session_id(session_id)
        if not self._SESSION_ID_RE.fullmatch(clean_id):
            return 400, {"ok": False, "error": "Invalid session_id"}
        return self.suggest.select_session(clean_id)

    @staticmethod
    def _clean_session_id(raw: str) -> str:
        sid = (raw or "").strip()
        if sid.startswith("orca_session_id:"):
            sid = sid[len("orca_session_id:"):].strip()
        return sid

    def _format_rel_time(self, updated_ms: int) -> str:
        if not updated_ms or updated_ms <= 0:
            return ""
        ts = updated_ms / 1000.0 if updated_ms > 1e11 else float(updated_ms)
        diff = max(0.0, float(self._clock_fn()) - ts)
        if diff < 60:
            return "刚刚"
        if diff < 3600:
            return f"{int(diff // 60)}m"
        if diff < 86400:
            return f"{int(diff // 3600)}h"
        if diff < 172800:
            return "昨天"
        return time.strftime("%m-%d", time.localtime(ts))

    def _run_orca_json(self, args: list[str], timeout_sec: float) -> tuple[bool, Any, str]:
        orca_bin = os.environ.get("ORCA_CLI_COMMAND") or "orca"
        cmd = [orca_bin] + args
        try:
            rc, stdout, stderr = self._agent_runner(cmd, timeout_sec)
        except Exception as exc:
            return False, None, f"orca CLI 调用失败: {exc}"
        if rc != 0:
            msg = (stderr or stdout or f"exit {rc}").strip().splitlines()[0][:160]
            return False, None, msg
        try:
            parsed = json.loads(stdout)
        except json.JSONDecodeError:
            return False, None, "orca CLI 返回非 JSON"
        if not isinstance(parsed, dict) or not parsed.get("ok"):
            return False, None, str((parsed or {}).get("error") or "orca CLI 请求失败")
        return True, parsed.get("result"), ""

    @classmethod
    def _parse_model_option(cls, raw_val: Any) -> str:
        if raw_val is None:
            return ""
        text = str(raw_val).strip()
        if not text:
            return ""
        if text.startswith("["):
            try:
                arr = json.loads(text)
                if isinstance(arr, list) and arr:
                    parts = [str(p).strip() for p in arr if str(p).strip()]
                    return "/".join(parts)
            except (json.JSONDecodeError, TypeError):
                pass
        return text

    @classmethod
    def _read_orca_session_options(cls, session_ids: list[str]) -> dict[str, dict[str, str]]:
        clean_ids = [sid for sid in session_ids if sid]
        if not clean_ids or not os.path.isfile(cls._ORCA_DOMAIN_DB):
            return {}
        out: dict[str, dict[str, str]] = {}
        con: sqlite3.Connection | None = None
        try:
            db_uri = f"file:{quote(cls._ORCA_DOMAIN_DB)}?mode=ro"
            con = sqlite3.connect(db_uri, uri=True, timeout=1.0)
            placeholders = ",".join("?" for _ in clean_ids)
            rows = con.execute(
                f"SELECT session_id, record_json FROM agent_session_records WHERE session_id IN ({placeholders})",
                clean_ids,
            ).fetchall()
            for sid, record_raw in rows:
                if not record_raw:
                    continue
                try:
                    rec = json.loads(record_raw)
                except json.JSONDecodeError:
                    continue
                opts = rec.get("options") if isinstance(rec, dict) and isinstance(rec.get("options"), dict) else {}
                model = cls._parse_model_option(opts.get("model"))
                effort = str(
                    opts.get("effort")
                    or opts.get("reasoningEffort")
                    or opts.get("thinkingLevel")
                    or ""
                ).strip().lower()
                out[str(sid)] = {"model": model, "effort": effort}
        except Exception:
            return {}
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass
        return out

    def _refresh_model_catalogs(self) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
        now = float(self._clock_fn())
        with self._model_catalog_lock:
            if self._model_catalog_ts > 0.0 and (now - self._model_catalog_ts) < 600.0:
                return dict(self._model_catalog), dict(self._agent_models_catalog)
        ok, result, _err = self._run_orca_json(["agent", "models", "--json"], timeout_sec=12.0)
        label_catalog: dict[str, str] = {}
        agent_catalog: dict[str, dict[str, Any]] = {}
        if ok and isinstance(result, list):
            for entry in result:
                if not isinstance(entry, dict):
                    continue
                agent_id = str(entry.get("agent") or "").strip().lower()
                default_model = str(entry.get("defaultModel") or "").strip()
                models_info: list[dict[str, Any]] = []
                for m in entry.get("models") or []:
                    if not isinstance(m, dict):
                        continue
                    mid = str(m.get("id") or "").strip()
                    label = str(m.get("label") or "").strip()
                    if not mid:
                        continue
                    if label:
                        label_catalog[mid] = label
                    efforts: list[str] = []
                    for e in m.get("efforts") or []:
                        val = e.get("value") if isinstance(e, dict) else e
                        clean_val = str(val or "").strip().lower()
                        if clean_val:
                            efforts.append(clean_val)
                    models_info.append({"id": mid, "efforts": efforts})
                if agent_id:
                    agent_catalog[agent_id] = {
                        "default_model": default_model,
                        "models": models_info,
                    }
        with self._model_catalog_lock:
            if label_catalog or not self._model_catalog:
                self._model_catalog = label_catalog
            if agent_catalog or not self._agent_models_catalog:
                self._agent_models_catalog = agent_catalog
            self._model_catalog_ts = float(self._clock_fn())
            return dict(self._model_catalog), dict(self._agent_models_catalog)

    def _get_model_catalog(self) -> dict[str, str]:
        if self._custom_options_fn:
            return {}
        label_catalog, _agent_catalog = self._refresh_model_catalogs()
        return label_catalog

    def _get_agent_models_catalog(self) -> dict[str, dict[str, Any]]:
        _label_catalog, agent_catalog = self._refresh_model_catalogs()
        return agent_catalog

    def _resolve_launch_model_and_effort(
        self,
        agent_id: str,
        req_effort: str,
        *,
        source_model: str = "",
    ) -> tuple[str, str, str]:
        if not req_effort:
            return "", "", ""
        agent_entry = self._get_agent_models_catalog().get(agent_id) or {}
        models = agent_entry.get("models") or []
        effort_models = [m for m in models if isinstance(m, dict) and m.get("efforts")]
        if not effort_models:
            if source_model:
                return source_model, req_effort, ""
            return "", "", "无法获取目标引擎可用模型，请选择「默认」深度重试"

        chosen: dict[str, Any] | None = None
        if source_model:
            for m in effort_models:
                mid = str(m.get("id") or "")
                if mid == source_model or self._parse_model_option(mid) == source_model:
                    chosen = m
                    break
        if chosen is None:
            def_model = str(agent_entry.get("default_model") or "").strip()
            if def_model:
                for m in effort_models:
                    if str(m.get("id") or "") == def_model:
                        chosen = m
                        break
        if chosen is None:
            chosen = effort_models[0]

        supported = [str(e).strip().lower() for e in (chosen.get("efforts") or [])]
        candidates = self._DR_EFFORT_FALLBACKS.get(req_effort, (req_effort,))
        resolved_effort = next((effort for effort in candidates if effort in supported), supported[0])
        return str(chosen.get("id") or ""), resolved_effort, ""

    @classmethod
    def _format_model_label(cls, raw_model: str, catalog: dict[str, str]) -> str:
        clean = (raw_model or "").strip()
        if not clean:
            return ""
        if clean in catalog:
            return catalog[clean]
        if clean in cls._KNOWN_MODEL_LABELS:
            return cls._KNOWN_MODEL_LABELS[clean]
        if "/" in clean:
            tail = clean.rsplit("/", 1)[-1].strip()
            if tail in catalog:
                return catalog[tail]
            if tail in cls._KNOWN_MODEL_LABELS:
                return cls._KNOWN_MODEL_LABELS[tail]
            return tail or clean
        return clean

    @classmethod
    def _enrich_model_fields(
        cls,
        raw_model: str,
        raw_effort: str,
        catalog: dict[str, str],
    ) -> dict[str, str]:
        model = (raw_model or "").strip()
        effort = (raw_effort or "").strip().lower()
        return {
            "model": model,
            "model_label": cls._format_model_label(model, catalog),
            "effort": effort,
            "effort_label": cls._EFFORT_LABELS.get(effort, effort),
        }

    def _batch_read_sqlite_context_percents(self, session_ids: list[str]) -> dict[str, float]:
        clean_ids = [sid for sid in session_ids if sid]
        db_path = self._domain_db_path
        if not clean_ids or not db_path or not db_path.is_file():
            return {}
        out: dict[str, float] = {}
        con: sqlite3.Connection | None = None
        try:
            db_uri = f"file:{quote(str(db_path))}?mode=ro"
            con = sqlite3.connect(db_uri, uri=True, timeout=1.0)
            placeholders = ",".join("?" for _ in clean_ids)
            head_rows = con.execute(
                f"SELECT session_id, epoch FROM journal_chat_state "
                f"WHERE session_id IN ({placeholders}) AND epoch IS NOT NULL",
                clean_ids,
            ).fetchall()
            for sid, epoch in head_rows:
                if not sid or not epoch:
                    continue
                cw_row = con.execute(
                    "SELECT payload_json FROM journal_items "
                    "WHERE session_id = ? AND epoch = ? AND hidden = 0 AND context_window = 1 "
                    "ORDER BY sequence DESC, sequence_index DESC, ordinal DESC LIMIT 1",
                    (str(sid), str(epoch)),
                ).fetchone()
                if not cw_row or not cw_row[0]:
                    continue
                try:
                    cw_payload = json.loads(cw_row[0])
                except json.JSONDecodeError:
                    continue
                body = cw_payload.get("body") if isinstance(cw_payload, dict) else {}
                if isinstance(body, dict):
                    pct = self._extract_context_percent_from_usage(body.get("contextUsage"))
                    if pct is not None:
                        out[str(sid)] = pct
        except Exception:
            return {}
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass
        return out

    @staticmethod
    def _resolve_project_and_branch(worktree_id: str, raw_workspace: str) -> tuple[str, str]:
        wt = str(worktree_id or "").strip()
        ws = str(raw_workspace or "").strip()
        if "::" in wt:
            wt_path = wt.split("::", 1)[1].strip().replace("\\", "/").rstrip("/")
            base = os.path.basename(wt_path) if wt_path else ""
            if base:
                if ws and base.lower() == ws.lower():
                    if "/worktrees/" in wt_path:
                        parent = os.path.basename(os.path.dirname(wt_path))
                        if parent and parent.lower() != "worktrees":
                            return parent, ws
                    return base, ""
                return base, ws
        return ws, ""

    def list_conversations(
        self,
        *,
        limit: int = 8,
        force: bool = False,
        env: str = "local",
    ) -> tuple[int, dict[str, Any]]:
        norm_env, env_err = self._normalize_env(env)
        if env_err:
            return 400, {"ok": False, "error": env_err, "conversations": []}
        clamped = max(1, min(20, int(limit)))
        now = float(self._clock_fn())
        with self._conv_lock:
            entry = self._conv_caches.get(norm_env)
            if entry is not None and not force and entry[0] > 0.0 and (now - entry[0]) < 3.0:
                cached = list(entry[2])
                seq = entry[1]
                waiting_n = sum(1 for c in cached if c["state"] == "waiting")
                working_n = sum(1 for c in cached if c["state"] == "working")
                return 200, {
                    "ok": True,
                    "env": norm_env,
                    "seq": seq,
                    "conversations": cached[:clamped],
                    "waiting_count": waiting_n,
                    "working_count": working_n,
                }

        ok, result, err = self._run_orca_json(
            ["agent", "list", "--environment", norm_env, "--json"],
            timeout_sec=6.0,
        )
        if not ok:
            return 503, {"ok": False, "env": norm_env, "error": err, "conversations": []}

        raw_agents = result.get("agents") if isinstance(result, dict) else []
        sids = [
            str(item.get("orcaSessionId") or "").strip()
            for item in (raw_agents or [])
            if isinstance(item, dict) and str(item.get("orcaSessionId") or "").strip()
        ]
        if norm_env == "local":
            try:
                opts_map = self._session_options_fn(sids) or {}
            except Exception:
                opts_map = {}
            ctx_map = self._batch_read_sqlite_context_percents(sids)
            catalog = self._get_model_catalog()
        else:
            opts_map = {}
            ctx_map = {}
            catalog = {}

        items: list[dict[str, Any]] = []
        for item in raw_agents or []:
            if not isinstance(item, dict):
                continue
            sid = str(item.get("orcaSessionId") or "").strip()
            if not sid:
                continue
            raw_state = str(item.get("state") or item.get("mainAgentState") or "done").lower()
            if raw_state in ("waiting", "blocked"):
                st_norm, st_label, rank = "waiting", "待回复", 0
            elif raw_state == "working":
                st_norm, st_label, rank = "working", "运行中", 1
            else:
                st_norm, st_label, rank = "done", "已完成", 2
            agent_raw = str(item.get("agent") or "").strip()
            worktree_id = str(item.get("worktreeId") or "").strip()
            workspace = str(item.get("workspace") or "").strip()
            project_name, branch_name = self._resolve_project_and_branch(worktree_id, workspace)
            title = str(item.get("title") or "").strip() or project_name or workspace or sid[:8]
            snippet = " ".join(str(item.get("lastAssistantMessage") or "").split())[:120]
            updated_raw = item.get("updatedAt") or 0
            try:
                updated_ms = int(updated_raw)
            except (TypeError, ValueError):
                updated_ms = 0
            sopt = opts_map.get(sid) or {}
            model_fields = self._enrich_model_fields(
                str(sopt.get("model") or ""),
                str(sopt.get("effort") or ""),
                catalog,
            )
            items.append(
                {
                    "_rank": rank,
                    "id": sid,
                    "env": norm_env,
                    "kind": str(item.get("kind") or "chat"),
                    "agent": self._AGENT_BADGES.get(agent_raw.lower(), agent_raw or "Agent"),
                    "agent_id": agent_raw.lower(),
                    "worktree_id": worktree_id,
                    "context_percent": ctx_map.get(sid),
                    "state": st_norm,
                    "state_label": st_label,
                    "workspace": project_name or title,
                    "branch": branch_name,
                    "title": title,
                    "snippet": snippet,
                    "updated_at": updated_ms,
                    "time_label": self._format_rel_time(updated_ms),
                    **model_fields,
                }
            )
        items.sort(key=lambda x: (x["_rank"], -x["updated_at"]))
        for entry_item in items:
            entry_item.pop("_rank", None)

        with self._conv_lock:
            prev_entry = self._conv_caches.get(norm_env)
            prev_seq = prev_entry[1] if prev_entry is not None else 0
            prev_items = prev_entry[2] if prev_entry is not None else []
            seq = prev_seq + 1 if (items != prev_items or prev_seq == 0) else prev_seq
            ts_now = float(self._clock_fn())
            self._conv_caches[norm_env] = (ts_now, seq, items)

        waiting_n = sum(1 for c in items if c["state"] == "waiting")
        working_n = sum(1 for c in items if c["state"] == "working")
        return 200, {
            "ok": True,
            "env": norm_env,
            "seq": seq,
            "conversations": items[:clamped],
            "waiting_count": waiting_n,
            "working_count": working_n,
        }

    def read_conversation(
        self,
        session_id: str,
        *,
        limit: int = 16,
        env: str = "local",
        truncate_chars: int | None = 2400,
        max_messages: int | None = 10,
    ) -> tuple[int, dict[str, Any]]:
        clean_id = self._clean_session_id(session_id)
        if not self._SESSION_ID_RE.fullmatch(clean_id):
            return 400, {"ok": False, "error": "Invalid session_id"}
        norm_env, env_err = self._normalize_env(env)
        if env_err:
            return 400, {"ok": False, "error": env_err}
        clamped = max(1, min(100, int(limit)))
        ok, result, err = self._run_orca_json(
            [
                "agent",
                "read",
                f"orca_session_id:{clean_id}",
                "--environment",
                norm_env,
                "--limit",
                str(clamped),
                "--json",
            ],
            timeout_sec=8.0,
        )
        if not ok:
            return 503, {"ok": False, "env": norm_env, "error": err, "messages": []}

        entries = result.get("entries") if isinstance(result, dict) else []
        messages: list[dict[str, Any]] = []
        for entry in entries or []:
            if not isinstance(entry, dict) or entry.get("kind") != "message":
                continue
            text = str(entry.get("text") or "").strip()
            if not text:
                continue
            role = "user" if str(entry.get("role") or "").lower() == "user" else "assistant"
            truncated = bool(truncate_chars is not None and truncate_chars > 0 and len(text) > truncate_chars)
            out_text = (text[:truncate_chars] + "…") if truncated else text
            messages.append(
                {
                    "role": role,
                    "text": out_text,
                    "truncated": truncated,
                }
            )
        if max_messages is not None and max_messages > 0:
            messages = messages[-max_messages:]
        agent_raw = str((result or {}).get("agent") or "").strip() if isinstance(result, dict) else ""
        if norm_env == "local":
            try:
                sopt = (self._session_options_fn([clean_id]) or {}).get(clean_id) or {}
            except Exception:
                sopt = {}
            catalog = self._get_model_catalog()
        else:
            sopt = {}
            catalog = {}
        model_fields = self._enrich_model_fields(
            str(sopt.get("model") or ""),
            str(sopt.get("effort") or ""),
            catalog,
        )
        return 200, {
            "ok": True,
            "id": clean_id,
            "env": norm_env,
            "kind": str((result or {}).get("kind") or "chat") if isinstance(result, dict) else "chat",
            "agent": self._AGENT_BADGES.get(agent_raw.lower(), agent_raw or "Agent"),
            "state": str((result or {}).get("state") or "") if isinstance(result, dict) else "",
            "messages": messages,
            **model_fields,
        }

    def compact_conversation(self, session_id: str) -> tuple[int, dict[str, Any]]:
        clean_id = self._clean_session_id(session_id)
        if not self._SESSION_ID_RE.fullmatch(clean_id):
            return 400, {"ok": False, "error": "Invalid session_id"}
        if self.cfg.orca_suggest_enabled:
            snap = self.suggest.snapshot()
            if str(snap.get("activeSessionId") or "") != clean_id:
                sel_code, sel_res = self.suggest.select_session(clean_id)
                if sel_code == 200 and isinstance(sel_res.get("state"), dict):
                    snap = sel_res["state"]
            ctx_action = snap.get("contextAction")
            if (
                snap.get("available")
                and str(snap.get("activeSessionId") or "") == clean_id
                and isinstance(ctx_action, dict)
                and ctx_action.get("command")
            ):
                code, res = self.suggest.trigger_context_action(str(ctx_action["command"]))
                if res.get("ok"):
                    self._invalidate_conv_cache("local")
                return code, res
        return self.send_conversation_reply(clean_id, "/compact")

    def clear_conversation(self, session_id: str) -> tuple[int, dict[str, Any]]:
        clean_id = self._clean_session_id(session_id)
        if not self._SESSION_ID_RE.fullmatch(clean_id):
            return 400, {"ok": False, "error": "Invalid session_id"}
        if self.cfg.orca_suggest_enabled:
            snap = self.suggest.snapshot()
            if str(snap.get("activeSessionId") or "") != clean_id:
                sel_code, sel_res = self.suggest.select_session(clean_id)
                if sel_code == 200 and isinstance(sel_res.get("state"), dict):
                    snap = sel_res["state"]
            if snap.get("available") and str(snap.get("activeSessionId") or "") == clean_id:
                code, res = self.suggest.trigger_context_action("/clear")
                if res.get("ok"):
                    self._invalidate_conv_cache("local")
                    return code, res
        return self.send_conversation_reply(clean_id, "/clear")

    @classmethod
    def _normalize_worktree_selector(cls, raw: str) -> str:
        wt = str(raw or "").strip()
        if not wt:
            return ""
        if wt.startswith(("id:", "folder:", "path:", "identity:", "branch:", "name:")):
            return wt
        if "::" in wt:
            return f"id:{wt}"
        if os.path.isabs(wt):
            return f"path:{wt}"
        return wt

    @classmethod
    def _extract_launched_session_id(cls, result: Any) -> str:
        candidates: list[dict[str, Any]] = []
        if isinstance(result, dict):
            candidates.append(result)
            for key in ("outcome", "launch", "session", "agent", "chat", "receipt", "data"):
                nested = result.get(key)
                if isinstance(nested, dict):
                    candidates.append(nested)
                    if key == "launch" and isinstance(nested.get("outcome"), dict):
                        candidates.append(nested["outcome"])
            places = result.get("places")
            if isinstance(places, list) and places and isinstance(places[0], dict):
                candidates.append(places[0])
        for obj in candidates:
            if str(obj.get("kind") or "").strip().lower() == "terminal":
                continue
            for key in ("handle", "orcaSessionId", "sessionId", "session_id"):
                raw_sid = obj.get(key)
                if raw_sid is None:
                    continue
                cleaned = cls._clean_session_id(str(raw_sid))
                if cls._SESSION_ID_RE.fullmatch(cleaned):
                    return cleaned
        return ""

    @classmethod
    def _build_skill_prompt(cls, agent_id: str, skill: str, scope: str = "") -> str:
        clean_agent = str(agent_id or "").strip().lower()
        clean_skill = str(skill or "").strip()
        clean_scope = " ".join(str(scope or "").strip().split())[:500]
        prefix = cls._SKILL_NATIVE_PREFIX.get(clean_agent)
        if prefix:
            cmd = f"{prefix}{clean_skill}"
            return f"{cmd} {clean_scope}" if clean_scope else cmd
        if clean_skill == "tidy":
            return "请使用 tidy 技能，对当前未提交改动做一次轻重整。"
        base = "请使用 deep-review 技能，先执行第一阶段只读审计并输出编号重构清单。"
        return f"{base}审查范围：{clean_scope}" if clean_scope else base

    def _resolve_session_source(
        self,
        clean_id: str,
        *,
        need_worktree: bool,
        need_agent: bool,
    ) -> tuple[str, str, str, str]:
        source_worktree = ""
        source_agent = ""
        source_workspace = ""
        source_model = ""

        with self._conv_lock:
            local_items = (self._conv_caches.get("local") or (0.0, 0, []))[2]
            for item in local_items:
                if item.get("id") == clean_id:
                    source_worktree = str(item.get("worktree_id") or "").strip()
                    source_agent = str(item.get("agent_id") or "").strip().lower()
                    source_workspace = str(item.get("workspace") or "").strip()
                    source_model = str(item.get("model") or "").strip()
                    break

        if (need_worktree and not source_worktree) or (need_agent and not source_agent):
            ok_show, show_res, _show_err = self._run_orca_json(
                ["agent", "show", f"orca_session_id:{clean_id}", "--environment", "local", "--json"],
                timeout_sec=6.0,
            )
            if ok_show and isinstance(show_res, dict):
                places = show_res.get("places")
                info = places[0] if (isinstance(places, list) and places and isinstance(places[0], dict)) else show_res
                if not source_worktree:
                    source_worktree = str(info.get("worktreeId") or show_res.get("worktreeId") or "").strip()
                if not source_agent:
                    source_agent = str(info.get("agent") or show_res.get("agent") or "").strip().lower()
                if not source_workspace:
                    raw_ws = str(info.get("workspace") or show_res.get("workspace") or "").strip()
                    proj_ws, _br = self._resolve_project_and_branch(source_worktree, raw_ws)
                    source_workspace = proj_ws or raw_ws

        if ((need_worktree and not source_worktree) or (need_agent and not source_agent) or not source_model) and self._domain_db_path and self._domain_db_path.is_file():
            con: sqlite3.Connection | None = None
            try:
                db_uri = f"file:{quote(str(self._domain_db_path))}?mode=ro"
                con = sqlite3.connect(db_uri, uri=True, timeout=1.0)
                rec_row = con.execute(
                    "SELECT record_json FROM agent_session_records WHERE session_id = ?",
                    (clean_id,),
                ).fetchone()
                if rec_row and rec_row[0]:
                    rec = json.loads(rec_row[0])
                    if isinstance(rec, dict):
                        launch_dir = str(rec.get("launchDirectory") or "").strip().rstrip("/\\")
                        if not source_worktree and launch_dir:
                            source_worktree = launch_dir
                        if not source_workspace and launch_dir:
                            source_workspace = os.path.basename(launch_dir)
                        if not source_agent:
                            source_agent = str(rec.get("provider") or "").strip().lower()
                        if not source_model:
                            opts = rec.get("options") if isinstance(rec.get("options"), dict) else {}
                            source_model = self._parse_model_option(opts.get("model"))
            except Exception:
                pass
            finally:
                if con is not None:
                    try:
                        con.close()
                    except Exception:
                        pass

        return source_worktree, source_agent, source_workspace, source_model

    def trigger_tidy(self, session_id: str) -> tuple[int, dict[str, Any]]:
        clean_id = self._clean_session_id(session_id)
        if not self._SESSION_ID_RE.fullmatch(clean_id):
            return 400, {"ok": False, "error": "Invalid session_id"}
        _wt, source_agent, _ws, _model = self._resolve_session_source(
            clean_id,
            need_worktree=False,
            need_agent=True,
        )
        prompt = self._build_skill_prompt(source_agent, "tidy")
        code, res = self.send_conversation_reply(clean_id, prompt)
        payload = dict(res)
        payload["agent"] = source_agent
        payload["prompt"] = prompt
        return code, payload

    def launch_deep_review(
        self,
        session_id: str,
        *,
        agent: str = "",
        scope: str = "",
        effort: str = "",
    ) -> tuple[int, dict[str, Any]]:
        clean_id = self._clean_session_id(session_id)
        if not self._SESSION_ID_RE.fullmatch(clean_id):
            return 400, {"ok": False, "error": "Invalid session_id"}
        req_agent = str(agent or "").strip().lower()
        if req_agent and not self._AGENT_ID_RE.fullmatch(req_agent):
            return 400, {"ok": False, "error": "Invalid agent"}
        req_effort = str(effort or "").strip().lower()
        if req_effort and req_effort not in self._DR_EFFORT_FALLBACKS:
            return 400, {"ok": False, "error": "Invalid effort"}

        source_worktree, source_agent, source_workspace, source_model = self._resolve_session_source(
            clean_id,
            need_worktree=True,
            need_agent=not req_agent,
        )

        selector = self._normalize_worktree_selector(source_worktree)
        if not selector:
            return 400, {"ok": False, "error": "无法确定当前会话所属工作区"}

        chosen_agent = req_agent or source_agent
        if not chosen_agent or not self._AGENT_ID_RE.fullmatch(chosen_agent):
            return 400, {"ok": False, "error": "无法确定审查引擎"}

        launch_model = ""
        launch_effort = ""
        if req_effort:
            eff_source_model = source_model if chosen_agent == source_agent else ""
            launch_model, launch_effort, err_msg = self._resolve_launch_model_and_effort(
                chosen_agent,
                req_effort,
                source_model=eff_source_model,
            )
            if err_msg:
                return 400, {"ok": False, "error": err_msg}

        prompt = self._build_skill_prompt(chosen_agent, "deep-review", scope)
        before_ids = {
            str(item.get("id") or "")
            for item in self._list_worktree_sessions(selector)
            if item.get("id")
        }
        launch_cmd = [
            "agent",
            "launch",
            "--agent",
            chosen_agent,
            "--worktree",
            selector,
            "--surface",
            "chat",
            "--prompt",
            prompt,
            "--environment",
            "local",
            "--json",
        ]
        if launch_model and launch_effort:
            launch_cmd.extend(["--model", launch_model, "--effort", launch_effort])
        ok_launch, launch_res, launch_err = self._run_orca_json(launch_cmd, timeout_sec=20.0)
        if not ok_launch:
            return 503, {"ok": False, "error": launch_err or "启动深度审查会话失败"}

        new_sid = self._reconcile_launched_session_id(
            selector,
            chosen_agent,
            self._extract_launched_session_id(launch_res),
            before_ids,
        )
        self._invalidate_conv_cache("local")
        return 200, {
            "ok": True,
            "new_session_id": new_sid,
            "agent": chosen_agent,
            "agent_label": self._AGENT_BADGES.get(chosen_agent, chosen_agent),
            "workspace": source_workspace,
            "worktree": selector,
            "model": launch_model,
            "effort": launch_effort,
            "prompt": prompt,
        }

    @classmethod
    def _parse_helper_route(cls, raw_spec: str) -> tuple[str, str]:
        trimmed = str(raw_spec or "").strip()
        if not trimmed:
            return "dsh", ""
        if trimmed.lower() == "@default":
            return "", ""
        if trimmed.startswith("@"):
            match = re.match(r"^@([^/]+)(?:/(.+))?$", trimmed)
            if not match:
                return "dsh", ""
            agent = match.group(1).strip().lower()
            if not cls._AGENT_ID_RE.fullmatch(agent):
                return "dsh", ""
            raw_model = match.group(2)
            if raw_model is None:
                return agent, ""
            model = raw_model.strip()
            if not model or re.search(r"\s", model) or model.startswith("/") or model.endswith("/"):
                return "dsh", ""
            return agent, model
        return "dsh", trimmed

    @staticmethod
    def _format_helper_model_label(agent: str, model_id: str) -> str:
        if agent and model_id:
            return f"{agent} · {model_id}"
        if agent:
            return agent
        if model_id:
            return model_id
        return "默认轻量引擎"

    @staticmethod
    def _is_session_in_focused_suggest(session_id: str, snap: dict[str, Any]) -> bool:
        if not snap or not snap.get("available") or not snap.get("workspaceKey"):
            return False
        if str(snap.get("activeSessionId") or "") == session_id:
            return True
        for item in snap.get("sessions") or []:
            if isinstance(item, dict) and str(item.get("orcaSessionId") or "") == session_id:
                return True
        return False

    def _read_suggest_snapshot(self) -> dict[str, Any]:
        if not self.cfg.orca_suggest_enabled:
            return {}
        _code, snap = self.suggest.get_state()
        return snap if isinstance(snap, dict) else {}

    def _list_worktree_sessions(self, selector: str) -> list[dict[str, Any]]:
        if not selector:
            return []
        self.list_conversations(limit=20, force=True)
        with self._conv_lock:
            local_items = (self._conv_caches.get("local") or (0.0, 0, []))[2]
            return [
                dict(item)
                for item in local_items
                if str(item.get("kind") or "chat").lower() == "chat"
                and self._normalize_worktree_selector(str(item.get("worktree_id") or "")) == selector
            ]

    def _reconcile_launched_session_id(
        self,
        selector: str,
        expected_agent: str,
        cand_sid: str,
        before_ids: set[str],
    ) -> str:
        clean_cand = self._clean_session_id(cand_sid)
        cand_valid = bool(self._SESSION_ID_RE.fullmatch(clean_cand))
        after_wt = self._list_worktree_sessions(selector) if selector else []
        if cand_valid and any(item.get("id") == clean_cand for item in after_wt):
            return clean_cand
        new_matches = [
            item
            for item in after_wt
            if item.get("id")
            and str(item.get("id")) not in before_ids
            and (not expected_agent or str(item.get("agent_id") or "").lower() == expected_agent)
        ]
        if new_matches:
            best = max(new_matches, key=lambda x: int(x.get("updated_at") or 0))
            best_sid = str(best.get("id") or "")
            if self._SESSION_ID_RE.fullmatch(best_sid):
                return best_sid
        return clean_cand if cand_valid else ""

    def _find_reusable_helper_session(
        self,
        selector: str,
        helper_agent: str,
        helper_model_id: str,
    ) -> tuple[str, str, set[str]]:
        if not selector:
            return "", "", set()
        same_wt = self._list_worktree_sessions(selector)
        open_ids = {str(item.get("id") or "") for item in same_wt if item.get("id")}
        with self._conv_lock:
            saved = self._helper_sessions.get(selector)
            if saved is not None:
                saved_sid, saved_agent, saved_model = saved
                if saved_agent == helper_agent and saved_model == helper_model_id:
                    for item in same_wt:
                        if item.get("id") == saved_sid:
                            return str(saved_sid), str(item.get("title") or ""), open_ids
                    self._helper_sessions.pop(selector, None)
        if helper_agent and helper_model_id:
            norm_target = self._parse_model_option(helper_model_id).lower()
            matches: list[dict[str, Any]] = []
            for item in same_wt:
                if str(item.get("agent_id") or "").lower() != helper_agent:
                    continue
                item_model = str(item.get("model") or "").strip()
                if not item_model:
                    continue
                if (
                    item_model.lower() == helper_model_id.lower()
                    or self._parse_model_option(item_model).lower() == norm_target
                ):
                    matches.append(item)
            if matches:
                best = max(matches, key=lambda x: int(x.get("updated_at") or 0))
                return str(best.get("id") or ""), str(best.get("title") or ""), open_ids
        return "", "", open_ids

    def get_helper_config(self, session_id: str) -> tuple[int, dict[str, Any]]:
        clean_id = self._clean_session_id(session_id)
        if not self._SESSION_ID_RE.fullmatch(clean_id):
            return 400, {"ok": False, "error": "Invalid session_id"}
        snap = self._read_suggest_snapshot()
        source_worktree, _agent, source_workspace, _model = self._resolve_session_source(
            clean_id,
            need_worktree=True,
            need_agent=False,
        )
        selector = self._normalize_worktree_selector(source_worktree)
        raw_model = str(snap.get("helperModel") or "").strip()
        helper_agent, helper_model_id = self._parse_helper_route(raw_model)
        quick_prompts = list(snap.get("helperQuickPrompts") or []) or list(self._DEFAULT_HELPER_PROMPTS)
        is_focused = self._is_session_in_focused_suggest(clean_id, snap)
        target_info = (
            snap.get("helperTarget")
            if is_focused and isinstance(snap.get("helperTarget"), dict)
            else None
        )
        target_sid = str((target_info or {}).get("resolvedSessionId") or "").strip()
        resolved_lbl = str((target_info or {}).get("resolvedLabel") or "").strip()
        reusable_sid, reusable_title, open_ids = self._find_reusable_helper_session(
            selector,
            helper_agent,
            helper_model_id,
        )
        suggest_label = f"复用 orca-suggest（{resolved_lbl}）" if resolved_lbl else "复用 orca-suggest 轻量会话"
        if is_focused and target_sid and target_sid in open_ids:
            route_mode = "suggest_helper"
            resolved_sid = target_sid
            route_label = suggest_label
        elif reusable_sid:
            route_mode = "reuse_helper"
            resolved_sid = reusable_sid
            short_title = reusable_title[:14]
            route_label = f"复用已有轻量会话（{short_title}）" if short_title else "复用已有轻量会话"
        elif is_focused:
            route_mode = "suggest_helper"
            resolved_sid = ""
            route_label = suggest_label
        else:
            route_mode = "isolated_launch"
            resolved_sid = ""
            route_label = "按本工作区独立拉起（防误操作）"
        return 200, {
            "ok": True,
            "workspace": source_workspace,
            "worktree": selector,
            "helper_model": raw_model,
            "helper_agent": helper_agent,
            "helper_model_id": helper_model_id,
            "model_label": self._format_helper_model_label(helper_agent, helper_model_id),
            "quick_prompts": quick_prompts,
            "route_mode": route_mode,
            "route_label": route_label,
            "resolved_session_id": resolved_sid,
            "suggest_available": bool(snap.get("available")),
        }

    def dispatch_helper(self, session_id: str, text: str) -> tuple[int, dict[str, Any]]:
        clean_id = self._clean_session_id(session_id)
        if not self._SESSION_ID_RE.fullmatch(clean_id):
            return 400, {"ok": False, "error": "Invalid session_id"}
        clean_text = str(text or "").strip()[:2000]
        if not clean_text:
            return 400, {"ok": False, "error": "指令内容为空"}

        source_worktree, _agent, source_workspace, _model = self._resolve_session_source(
            clean_id,
            need_worktree=True,
            need_agent=False,
        )
        selector = self._normalize_worktree_selector(source_worktree)
        snap = self._read_suggest_snapshot()
        raw_model = str(snap.get("helperModel") or "").strip()
        helper_agent, helper_model_id = self._parse_helper_route(raw_model)
        is_focused = self.cfg.orca_suggest_enabled and self._is_session_in_focused_suggest(clean_id, snap)
        target_info = (
            snap.get("helperTarget")
            if is_focused and isinstance(snap.get("helperTarget"), dict)
            else None
        )
        target_sid = str((target_info or {}).get("resolvedSessionId") or "").strip()
        reusable_sid, reusable_title, before_ids = self._find_reusable_helper_session(
            selector,
            helper_agent,
            helper_model_id,
        )

        def _record_helper(sid: str) -> None:
            if selector and sid:
                with self._conv_lock:
                    self._helper_sessions[selector] = (sid, helper_agent, helper_model_id)

        def _helper_ok(via: str, sid: str, message: str) -> tuple[int, dict[str, Any]]:
            return 200, {
                "ok": True,
                "via": via,
                "session_id": sid,
                "agent": helper_agent,
                "agent_label": self._AGENT_BADGES.get(helper_agent, helper_agent or "Agent"),
                "workspace": source_workspace,
                "message": message,
                "prompt": clean_text,
            }

        def _try_suggest(fallback_sid: str = "") -> tuple[int, dict[str, Any]] | None:
            s_code, s_res = self.suggest.send_helper(
                clean_text,
                expected_workspace_key=str(snap["workspaceKey"]),
            )
            if s_code != 200 or not s_res.get("ok"):
                return None
            ret_sid = self._reconcile_launched_session_id(
                selector,
                helper_agent,
                str(s_res.get("session_id") or "") or fallback_sid,
                before_ids,
            )
            _record_helper(ret_sid)
            self._invalidate_conv_cache("local")
            return _helper_ok(
                "suggest_helper",
                ret_sid,
                str(s_res.get("message") or "已派发到轻量会话"),
            )

        has_live_suggest_target = bool(is_focused and target_sid and target_sid in before_ids)
        if has_live_suggest_target:
            res = _try_suggest(target_sid)
            if res is not None:
                return res

        if reusable_sid:
            r_code, r_res = self.send_conversation_reply(reusable_sid, clean_text)
            if r_code == 200 and r_res.get("ok"):
                _record_helper(reusable_sid)
                short_title = reusable_title[:12]
                return _helper_ok(
                    "reuse_helper",
                    reusable_sid,
                    f"已发往已有轻量会话（{short_title}）" if short_title else "已发往已有轻量会话",
                )
            if selector:
                with self._conv_lock:
                    self._helper_sessions.pop(selector, None)

        if is_focused and not has_live_suggest_target:
            res = _try_suggest()
            if res is not None:
                return res

        if not selector:
            return 400, {"ok": False, "error": "无法确定当前会话所属工作区"}

        if not helper_agent:
            ok_inst, inst_res, _inst_err = self._run_orca_json(["agent", "installed", "--json"], timeout_sec=6.0)
            agents_list = inst_res.get("agents") if (ok_inst and isinstance(inst_res, dict)) else []
            for entry in agents_list or []:
                if isinstance(entry, dict) and entry.get("default") and entry.get("id"):
                    cand = str(entry["id"]).strip().lower()
                    if self._AGENT_ID_RE.fullmatch(cand):
                        helper_agent = cand
                        break
            if not helper_agent:
                helper_agent = "dsh"

        launch_cmd = [
            "agent",
            "launch",
            "--agent",
            helper_agent,
            "--worktree",
            selector,
            "--surface",
            "chat",
            "--prompt",
            clean_text,
            "--environment",
            "local",
            "--json",
        ]
        if helper_model_id:
            launch_cmd.extend(["--model", helper_model_id])
        ok_launch, launch_res, launch_err = self._run_orca_json(launch_cmd, timeout_sec=25.0)
        if not ok_launch:
            return 503, {"ok": False, "error": launch_err or "拉起轻量会话失败"}

        new_sid = self._reconcile_launched_session_id(
            selector,
            helper_agent,
            self._extract_launched_session_id(launch_res),
            before_ids,
        )
        _record_helper(new_sid)
        self._invalidate_conv_cache("local")
        return _helper_ok("isolated_launch", new_sid, "已独立拉起轻量会话并发送")

    def send_conversation_reply(
        self,
        session_id: str,
        text: str,
        *,
        env: str = "local",
    ) -> tuple[int, dict[str, Any]]:
        clean_id = self._clean_session_id(session_id)
        if not self._SESSION_ID_RE.fullmatch(clean_id):
            return 400, {"ok": False, "error": "Invalid session_id"}
        norm_env, env_err = self._normalize_env(env)
        if env_err:
            return 400, {"ok": False, "error": env_err}
        clean_text = (text or "").strip()
        if not clean_text:
            return 400, {"ok": False, "error": "回复内容为空"}

        ok, _result, err = self._run_orca_json(
            [
                "agent",
                "send",
                f"orca_session_id:{clean_id}",
                "--text",
                clean_text,
                "--environment",
                norm_env,
                "--json",
            ],
            timeout_sec=15.0,
        )
        if ok:
            self._invalidate_conv_cache(norm_env)
            return 200, {
                "ok": True,
                "via": "agent_send",
                "message": "已发送至会话",
                "id": clean_id,
                "env": norm_env,
            }

        if norm_env == "local" and self.cfg.orca_suggest_enabled:
            snap = self.suggest.snapshot()
            if str(snap.get("activeSessionId") or "") == clean_id:
                s_code, s_res = self.suggest.send_text(clean_text)
                if s_res.get("ok"):
                    self._invalidate_conv_cache("local")
                    return s_code, s_res

        return 503, {"ok": False, "env": norm_env, "error": err or "发送失败"}

    @staticmethod
    def _extract_context_percent_from_usage(cu: Any) -> float | None:
        if not isinstance(cu, dict):
            return None
        used = cu.get("used") if isinstance(cu.get("used"), dict) else {}
        window = cu.get("window") if isinstance(cu.get("window"), dict) else {}
        kind = str(used.get("kind") or "").strip().lower()
        pct: float | None = None
        if kind == "report":
            raw_pct = used.get("percentage")
            if isinstance(raw_pct, (int, float)):
                pct = float(raw_pct)
            else:
                u_tok = used.get("usedTokens")
                w_tok = used.get("windowTokens") or window.get("tokens")
                if isinstance(u_tok, (int, float)) and isinstance(w_tok, (int, float)) and w_tok > 0:
                    pct = (float(u_tok) / float(w_tok)) * 100.0
        elif kind == "estimate":
            usage = used.get("usage") if isinstance(used.get("usage"), dict) else {}
            w_tok = window.get("tokens") or used.get("windowTokens")
            if isinstance(w_tok, (int, float)) and w_tok > 0:
                total_tok = 0.0
                for key in (
                    "inputTokens",
                    "cacheReadInputTokens",
                    "cacheCreationInputTokens",
                    "outputTokens",
                ):
                    val = usage.get(key)
                    if isinstance(val, (int, float)):
                        total_tok += float(val)
                pct = (total_tok / float(w_tok)) * 100.0
        if pct is None:
            return None
        clamped = max(0.0, min(100.0, pct))
        return round(clamped, 1)

    @staticmethod
    def _parse_before_cursor(raw_before: str | None) -> tuple[int, int, int] | None:
        clean = str(raw_before or "").strip()
        if not clean:
            return None
        parts = clean.split(":")
        if len(parts) != 3:
            return None
        try:
            return int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            return None

    def _format_msg_time(self, raw_ts: Any) -> str:
        if not isinstance(raw_ts, (int, float)) or raw_ts <= 0:
            return ""
        ts = float(raw_ts) / 1000.0 if raw_ts > 1e11 else float(raw_ts)
        now_lt = time.localtime(float(self._clock_fn()))
        msg_lt = time.localtime(ts)
        if (now_lt.tm_year, now_lt.tm_yday) == (msg_lt.tm_year, msg_lt.tm_yday):
            return time.strftime("%H:%M", msg_lt)
        return time.strftime("%m-%d %H:%M", msg_lt)

    def _resolve_chat_media_path(self, raw_ref: str, base_dir: str = "") -> Path | None:
        ref = str(raw_ref or "").strip()
        if ref.startswith("<") and ref.endswith(">"):
            ref = ref[1:-1].strip()
        if not ref:
            return None
        lower_ref = ref.lower()
        if lower_ref.startswith(("http://", "https://", "data:", "javascript:", "mailto:")):
            return None
        if lower_ref.startswith("file:"):
            parsed = urlparse(ref)
            if parsed.netloc not in ("", "localhost"):
                return None
            path_str = unquote(parsed.path or "")
        else:
            path_str = ref.split("?", 1)[0].split("#", 1)[0]
        if path_str.startswith("~/"):
            path_str = os.path.expanduser(path_str)
        if not path_str:
            return None

        if os.path.isabs(path_str):
            cand = Path(path_str)
            if not cand.exists() and "%" in path_str:
                cand = Path(unquote(path_str))
            real = cand.resolve(strict=False)
        else:
            if not base_dir:
                return None
            base = Path(base_dir).resolve(strict=False)
            cand = (base / path_str).resolve(strict=False)
            if not cand.exists() and "%" in path_str:
                cand = (base / unquote(path_str)).resolve(strict=False)
            if not cand.is_relative_to(base):
                return None
            real = cand

        if real.suffix.lower() not in self._IMAGE_EXTS:
            return None
        try:
            if not real.is_file():
                return None
            st = real.stat()
        except OSError:
            return None
        if st.st_size <= 0 or st.st_size > self._MEDIA_MAX_FILE_BYTES:
            return None
        return real

    def _register_chat_media(self, raw_ref: str, base_dir: str = "") -> dict[str, Any] | None:
        real = self._resolve_chat_media_path(raw_ref, base_dir=base_dir)
        if real is None:
            return None
        try:
            mtime_sec = int(real.stat().st_mtime)
        except OSError:
            return None
        token = hmac.new(self._media_secret, str(real).encode("utf-8"), hashlib.sha256).hexdigest()[:24]
        with self._media_lock:
            self._media_tokens[token] = real
            self._media_tokens.move_to_end(token)
            while len(self._media_tokens) > self._MEDIA_TOKEN_LIMIT:
                self._media_tokens.popitem(last=False)
        is_gif = real.suffix.lower() == ".gif"
        view_mode = "gif" if is_gif else "view"
        return {
            "thumb_url": f"/api/desk/ipad2/media/{token}?mode=thumb&t={mtime_sec}",
            "view_url": f"/api/desk/ipad2/media/{token}?mode={view_mode}&t={mtime_sec}",
            "is_gif": is_gif,
            "name": real.name,
        }

    @staticmethod
    def _flatten_to_rgb(img: Image.Image) -> Image.Image:
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        return bg

    @classmethod
    def _render_static_jpeg(cls, im: Image.Image, *, mode: str) -> bytes:
        if getattr(im, "n_frames", 1) > 1:
            im.seek(0)
        transposed = ImageOps.exif_transpose(im)
        rgb = cls._flatten_to_rgb(transposed)
        w, h = rgb.size
        if mode == "thumb":
            if h > w * 2.5:
                new_w = max(1, min(w, 360))
                new_h = max(1, int(round(h * (new_w / float(w)))))
                if new_w < w:
                    rgb = rgb.resize((new_w, new_h), Image.Resampling.LANCZOS)
                crop_h = max(1, min(new_h, 420))
                if crop_h < new_h:
                    rgb = rgb.crop((0, 0, rgb.size[0], crop_h))
            else:
                rgb.thumbnail((420, 460), Image.Resampling.LANCZOS)
            quality = 80
        else:
            if h > w * 2.0:
                scale = min(1.0, 900.0 / max(1, w), 3000.0 / max(1, h))
                nw = max(1, int(round(w * scale)))
                nh = max(1, int(round(h * scale)))
                if scale < 1.0:
                    rgb = rgb.resize((nw, nh), Image.Resampling.LANCZOS)
            else:
                rgb.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
            quality = 85
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=quality, optimize=True)
        return buf.getvalue()

    def _render_budgeted_gif(self, real_path: Path, file_size: int, im: Image.Image) -> tuple[bytes, str]:
        n_frames = int(getattr(im, "n_frames", 1) or 1)
        if n_frames <= 1:
            return self._render_static_jpeg(im, mode="view"), "image/jpeg"
        w, h = im.size
        if (
            max(w, h) <= 520
            and (w * h * 4 * n_frames) <= self._GIF_MAX_DECODED_BYTES
            and file_size <= 1_500_000
        ):
            return real_path.read_bytes(), "image/gif"

        max_edge = 520
        max_frames = 40
        step = 1 if n_frames <= max_frames else math.ceil(n_frames / max_frames)
        kept_est = max(1, math.ceil(n_frames / step))
        scale = min(1.0, float(max_edge) / float(max(1, max(w, h))))
        est_decoded = (w * scale) * (h * scale) * 4.0 * kept_est
        if est_decoded > self._GIF_MAX_DECODED_BYTES:
            scale *= math.sqrt(float(self._GIF_MAX_DECODED_BYTES) / est_decoded)
        nw = max(1, int(round(w * scale)))
        nh = max(1, int(round(h * scale)))

        frames: list[Image.Image] = []
        durations: list[int] = []
        loop = int(im.info.get("loop", 0) or 0)
        acc_dur = 0
        for idx, frame in enumerate(ImageSequence.Iterator(im)):
            try:
                raw_dur = int(frame.info.get("duration", 100) or 100)
            except (TypeError, ValueError):
                raw_dur = 100
            acc_dur += max(10, raw_dur)
            if idx % step == 0:
                rgba = frame.convert("RGBA")
                if scale < 1.0:
                    rgba = rgba.resize((nw, nh), Image.Resampling.BILINEAR)
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[3])
                pal = bg.quantize(colors=128, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE)
                frames.append(pal)
                durations.append(max(40, acc_dur))
                acc_dur = 0
        if durations and acc_dur > 0:
            durations[-1] += acc_dur
        if not frames:
            im.seek(0)
            return self._render_static_jpeg(im, mode="view"), "image/jpeg"
        buf = io.BytesIO()
        frames[0].save(
            buf,
            format="GIF",
            save_all=True,
            append_images=frames[1:],
            duration=durations,
            loop=loop,
            optimize=True,
        )
        return buf.getvalue(), "image/gif"

    def read_chat_media(self, token: str, *, mode: str = "thumb") -> tuple[int, bytes | None, str, str]:
        clean_tok = str(token or "").strip().lower()
        if not self._MEDIA_TOKEN_RE.fullmatch(clean_tok):
            return 400, None, "", "Invalid media token"
        clean_mode = str(mode or "thumb").strip().lower()
        if clean_mode not in ("thumb", "view", "gif"):
            return 400, None, "", "Invalid media mode"
        with self._media_lock:
            real_path = self._media_tokens.get(clean_tok)
            if real_path is not None:
                self._media_tokens.move_to_end(clean_tok)
        if real_path is None:
            return 404, None, "", "Media not found"
        try:
            if not real_path.is_file():
                return 404, None, "", "Media not found"
            st = real_path.stat()
        except OSError:
            return 404, None, "", "Media not found"
        if st.st_size <= 0:
            return 404, None, "", "Media not found"
        if st.st_size > self._MEDIA_MAX_FILE_BYTES:
            return 413, None, "", "Media too large"

        cache_key = (str(real_path), int(st.st_mtime_ns), int(st.st_size), clean_mode)
        with self._media_lock:
            cached = self._media_cache.get(cache_key)
            if cached is not None:
                self._media_cache.move_to_end(cache_key)
                return 200, cached[0], cached[1], ""

        try:
            with Image.open(real_path) as im:
                if clean_mode == "gif":
                    out_bytes, ctype = self._render_budgeted_gif(real_path, int(st.st_size), im)
                else:
                    out_bytes = self._render_static_jpeg(im, mode=clean_mode)
                    ctype = "image/jpeg"
        except Exception:
            self._logger.debug("Chat media render failed for %s (mode=%s)", real_path, clean_mode, exc_info=True)
            return 415, None, "", "Unable to decode image"

        if len(out_bytes) <= 6 * 1024 * 1024:
            with self._media_lock:
                prev = self._media_cache.pop(cache_key, None)
                if prev is not None:
                    self._media_cache_bytes -= len(prev[0])
                self._media_cache[cache_key] = (out_bytes, ctype)
                self._media_cache_bytes += len(out_bytes)
                while (
                    len(self._media_cache) > self._MEDIA_CACHE_MAX_ITEMS
                    or self._media_cache_bytes > self._MEDIA_CACHE_MAX_BYTES
                ):
                    _old_k, old_v = self._media_cache.popitem(last=False)
                    self._media_cache_bytes -= len(old_v[0])
        return 200, out_bytes, ctype, ""

    def _read_sqlite_conversation(
        self,
        session_id: str,
        *,
        limit: int = 100,
        before: str | None = None,
        if_key: str | None = None,
        list_ts: int | None = None,
    ) -> dict[str, Any] | None:
        db_path = self._domain_db_path
        if not db_path or not db_path.is_file():
            return None
        cursor_vals = self._parse_before_cursor(before)
        con: sqlite3.Connection | None = None
        try:
            db_uri = f"file:{quote(str(db_path))}?mode=ro"
            con = sqlite3.connect(db_uri, uri=True, timeout=1.5)
            try:
                head = con.execute(
                    "SELECT epoch, workspace_id FROM journal_chat_state WHERE session_id = ? AND epoch IS NOT NULL",
                    (session_id,),
                ).fetchone()
            except sqlite3.OperationalError:
                head = con.execute(
                    "SELECT epoch, '' FROM journal_chat_state WHERE session_id = ? AND epoch IS NOT NULL",
                    (session_id,),
                ).fetchone()
            if not head or not head[0]:
                return None
            epoch = str(head[0])
            head_workspace_id = str(head[1] or "")

            is_working = False
            try:
                wk_row = con.execute(
                    "SELECT 1 FROM journal_items "
                    "WHERE session_id = ? AND epoch = ? AND hidden = 0 "
                    "AND (lifecycle_state IN ('running', 'pending') OR live_work = 1) "
                    "LIMIT 1",
                    (session_id, epoch),
                ).fetchone()
                is_working = wk_row is not None
            except sqlite3.OperationalError:
                is_working = False

            tip_row = con.execute(
                "SELECT sequence, sequence_index, ordinal, LENGTH(COALESCE(payload_json, '')) "
                "FROM journal_items "
                "WHERE session_id = ? AND epoch = ? AND hidden = 0 "
                "AND kind = 'message' AND root = 1 AND message_role IN ('user', 'assistant') "
                "ORDER BY sequence DESC, sequence_index DESC, ordinal DESC "
                "LIMIT 1",
                (session_id, epoch),
            ).fetchone()
            if tip_row:
                tip_sig = f"{int(tip_row[0])}:{int(tip_row[1])}:{int(tip_row[2])}:{int(tip_row[3] or 0)}"
            else:
                tip_sig = "empty"
            sync_key = f"{self._boot_id}|{epoch}|{tip_sig}|{1 if is_working else 0}"
            global_activity_at = 0
            other_updated_ids: list[str] = []
            try:
                g_row = con.execute("SELECT MAX(last_activity_at) FROM journal_chat_state").fetchone()
                if g_row and g_row[0]:
                    global_activity_at = int(g_row[0])
                if list_ts is not None and int(list_ts) > 0:
                    upd_rows = con.execute(
                        "SELECT session_id FROM journal_chat_state "
                        "WHERE session_id != ? AND last_activity_at > ? "
                        "ORDER BY last_activity_at DESC LIMIT 20",
                        (session_id, int(list_ts)),
                    ).fetchall()
                    other_updated_ids = [str(r[0]) for r in upd_rows if r and r[0]]
            except sqlite3.OperationalError:
                global_activity_at = 0
                other_updated_ids = []
            if cursor_vals is None and if_key and if_key.strip() == sync_key:
                return {
                    "id": session_id,
                    "unchanged": True,
                    "sync_key": sync_key,
                    "is_working": is_working,
                    "global_activity_at": global_activity_at,
                    "other_updated_count": len(other_updated_ids),
                    "other_updated_ids": other_updated_ids,
                    "source": "sqlite",
                }

            rec_row = con.execute(
                "SELECT record_json FROM agent_session_records WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            provider = ""
            title = ""
            workspace = ""
            base_dir = ""
            raw_model = ""
            raw_effort = ""
            if rec_row and rec_row[0]:
                try:
                    rec = json.loads(rec_row[0])
                except json.JSONDecodeError:
                    rec = {}
                if isinstance(rec, dict):
                    provider = str(rec.get("provider") or "").strip()
                    title = str(rec.get("conversationName") or "").strip()
                    launch_dir = str(rec.get("launchDirectory") or "").strip().rstrip("/\\")
                    base_dir = launch_dir
                    if not base_dir:
                        loc = rec.get("location") if isinstance(rec.get("location"), dict) else {}
                        for ws_raw in (loc.get("workspaceId"), head_workspace_id):
                            ws_str = str(ws_raw or "").strip()
                            if "::" in ws_str:
                                cand_dir = ws_str.split("::", 1)[1].strip().rstrip("/\\")
                                if cand_dir and os.path.isabs(cand_dir):
                                    base_dir = cand_dir
                                    break
                    workspace = os.path.basename(base_dir) if base_dir else ""
                    opts = rec.get("options") if isinstance(rec.get("options"), dict) else {}
                    raw_model = self._parse_model_option(opts.get("model"))
                    raw_effort = str(
                        opts.get("effort")
                        or opts.get("reasoningEffort")
                        or opts.get("thinkingLevel")
                        or ""
                    ).strip().lower()
            if not base_dir and "::" in head_workspace_id:
                cand_dir = head_workspace_id.split("::", 1)[1].strip().rstrip("/\\")
                if cand_dir and os.path.isabs(cand_dir):
                    base_dir = cand_dir
                    if not workspace:
                        workspace = os.path.basename(base_dir)

            ctx_pct: float | None = None
            cw_row = con.execute(
                "SELECT payload_json FROM journal_items "
                "WHERE session_id = ? AND epoch = ? AND hidden = 0 AND context_window = 1 "
                "ORDER BY sequence DESC, sequence_index DESC, ordinal DESC LIMIT 1",
                (session_id, epoch),
            ).fetchone()
            if cw_row and cw_row[0]:
                try:
                    cw_payload = json.loads(cw_row[0])
                    body = cw_payload.get("body") if isinstance(cw_payload, dict) else {}
                    if isinstance(body, dict):
                        ctx_pct = self._extract_context_percent_from_usage(body.get("contextUsage"))
                except json.JSONDecodeError:
                    ctx_pct = None

            counts = con.execute(
                "SELECT "
                "SUM(CASE WHEN kind = 'message' AND root = 1 AND message_role IN ('user', 'assistant') THEN 1 ELSE 0 END), "
                "SUM(CASE WHEN NOT (kind = 'message' AND root = 1 AND message_role IN ('user', 'assistant')) THEN 1 ELSE 0 END) "
                "FROM journal_items WHERE session_id = ? AND epoch = ? AND hidden = 0",
                (session_id, epoch),
            ).fetchone()
            total_messages = int((counts and counts[0]) or 0)
            filtered_count = int((counts and counts[1]) or 0)

            where_extra = ""
            params: list[Any] = [session_id, epoch]
            if cursor_vals is not None:
                c_seq, c_idx, c_ord = cursor_vals
                where_extra = (
                    " AND (sequence < ? OR (sequence = ? AND (sequence_index < ? "
                    "OR (sequence_index = ? AND ordinal < ?))))"
                )
                params.extend([c_seq, c_seq, c_idx, c_idx, c_ord])
            params.append(limit + 1)

            rows = con.execute(
                "SELECT item_id, sequence, sequence_index, ordinal, message_role, payload_json "
                "FROM journal_items "
                "WHERE session_id = ? AND epoch = ? AND hidden = 0 "
                "AND kind = 'message' AND root = 1 AND message_role IN ('user', 'assistant')"
                f"{where_extra} "
                "ORDER BY sequence DESC, sequence_index DESC, ordinal DESC "
                "LIMIT ?",
                params,
            ).fetchall()

            has_more = len(rows) > limit
            sliced = rows[:limit]
            sliced.reverse()

            def _media_resolver(ref: str) -> dict[str, Any] | None:
                return self._register_chat_media(ref, base_dir=base_dir)

            messages: list[dict[str, Any]] = []
            for item_id, seq, seq_idx, ordinal, msg_role, payload_raw in sliced:
                try:
                    payload = json.loads(payload_raw) if payload_raw else {}
                except json.JSONDecodeError:
                    payload = {}
                body = payload.get("body") if isinstance(payload, dict) and isinstance(payload.get("body"), dict) else {}
                blocks = body.get("blocks") if isinstance(body.get("blocks"), list) else None
                fallback_text = str(body.get("text") or "") if isinstance(body, dict) else ""
                rendered_html = render_message_blocks_html(
                    blocks,
                    fallback_text=fallback_text,
                    media_resolver=_media_resolver,
                )
                if not rendered_html:
                    continue
                seq_key = f"{int(seq)}:{int(seq_idx)}:{int(ordinal)}"
                role = "user" if str(msg_role or "").lower() == "user" else "assistant"
                messages.append(
                    {
                        "id": str(item_id or seq_key),
                        "role": role,
                        "time_label": self._format_msg_time(payload.get("observedAt") if isinstance(payload, dict) else None),
                        "html": rendered_html,
                        "seq_key": seq_key,
                    }
                )

            next_before = messages[0]["seq_key"] if (has_more and messages) else ""
            latest_key = messages[-1]["seq_key"] if messages else ""
            return {
                "id": session_id,
                "agent": self._AGENT_BADGES.get(provider.lower(), provider or "Agent"),
                "title": title,
                "workspace": workspace,
                "model": raw_model,
                "effort": raw_effort,
                "context_percent": ctx_pct,
                "total_messages": total_messages,
                "filtered_count": filtered_count,
                "has_more": has_more,
                "next_before": next_before,
                "latest_key": latest_key,
                "unchanged": False,
                "sync_key": sync_key,
                "is_working": is_working,
                "global_activity_at": global_activity_at,
                "other_updated_count": len(other_updated_ids),
                "other_updated_ids": other_updated_ids,
                "messages": messages,
                "source": "sqlite",
            }
        except Exception:
            self._logger.debug("SQLite reader failed for session %s", session_id, exc_info=True)
            return None
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass

    def read_conversation_reader(
        self,
        session_id: str,
        *,
        limit: int = 100,
        before: str | None = None,
        if_key: str | None = None,
        list_ts: int | None = None,
        env: str = "local",
    ) -> tuple[int, dict[str, Any]]:
        clean_id = self._clean_session_id(session_id)
        if not self._SESSION_ID_RE.fullmatch(clean_id):
            return 400, {"ok": False, "error": "Invalid session_id"}
        norm_env, env_err = self._normalize_env(env)
        if env_err:
            return 400, {"ok": False, "error": env_err}
        clamped = max(10, min(200, int(limit)))

        def _fallback_suggest_ctx_pct() -> Any:
            if not self.cfg.orca_suggest_enabled:
                return None
            snap = self.suggest.snapshot()
            if snap.get("available") and str(snap.get("activeSessionId") or "") == clean_id:
                return snap.get("contextPercent")
            return None

        if norm_env == "local":
            sql_res = self._read_sqlite_conversation(
                clean_id,
                limit=clamped,
                before=before,
                if_key=if_key,
                list_ts=list_ts,
            )
            if sql_res is not None:
                if sql_res.get("unchanged"):
                    return 200, {"ok": True, "env": "local", **sql_res}
                catalog = self._get_model_catalog()
                model_fields = self._enrich_model_fields(
                    str(sql_res.get("model") or ""),
                    str(sql_res.get("effort") or ""),
                    catalog,
                )
                ctx_pct = sql_res.get("context_percent")
                if ctx_pct is None:
                    ctx_pct = _fallback_suggest_ctx_pct()
                sql_res.update(model_fields)
                sql_res["context_percent"] = ctx_pct
                return 200, {"ok": True, "env": "local", **sql_res}

        # Remote hosts or unindexed local sessions read via Orca CLI without truncation
        cli_limit = 100 if norm_env != "local" else min(100, clamped)
        code, cli_res = self.read_conversation(
            clean_id,
            limit=cli_limit,
            env=norm_env,
            truncate_chars=None,
            max_messages=None,
        )
        if code != 200 or not cli_res.get("ok"):
            return code, cli_res
        cli_media_resolver = (
            (lambda ref: self._register_chat_media(ref, base_dir=""))
            if norm_env == "local"
            else None
        )
        fb_msgs: list[dict[str, Any]] = []
        raw_pairs: list[tuple[str, str]] = []
        for idx, msg in enumerate(cli_res.get("messages") or []):
            text = str(msg.get("text") or "")
            rendered = render_markdown_to_html(text, media_resolver=cli_media_resolver)
            if not rendered:
                continue
            role = "user" if msg.get("role") == "user" else "assistant"
            seq_key = f"0:0:{idx}"
            fb_msgs.append(
                {
                    "id": f"cli_{idx}",
                    "role": role,
                    "time_label": "",
                    "html": rendered,
                    "seq_key": seq_key,
                }
            )
            raw_pairs.append((role, text))
        if len(fb_msgs) > clamped:
            fb_msgs = fb_msgs[-clamped:]
            raw_pairs = raw_pairs[-clamped:]

        all_hasher = hashlib.sha1()
        for role, text in raw_pairs:
            all_hasher.update(role.encode("utf-8", "ignore"))
            all_hasher.update(b"\x00")
            all_hasher.update(text.encode("utf-8", "ignore"))
            all_hasher.update(b"\x01")
        if raw_pairs:
            last_role, last_text = raw_pairs[-1]
            last_hash = hashlib.sha1(f"{last_role}\x00{last_text}".encode("utf-8", "ignore")).hexdigest()[:10]
            latest_key = f"cli:{len(fb_msgs)}:{last_hash}"
            all_hash = all_hasher.hexdigest()[:10]
        else:
            latest_key = ""
            all_hash = "empty"

        is_working = str(cli_res.get("state") or "").lower() == "working"
        source_tag = "remote_cli" if norm_env != "local" else "cli_fallback"
        sync_key = f"cli|{self._boot_id}|{norm_env}|{latest_key}|{all_hash}|{1 if is_working else 0}"
        if not before and if_key and if_key.strip() == sync_key:
            return 200, {
                "ok": True,
                "id": clean_id,
                "env": norm_env,
                "unchanged": True,
                "sync_key": sync_key,
                "is_working": is_working,
                "global_activity_at": 0,
                "other_updated_count": 0,
                "other_updated_ids": [],
                "source": source_tag,
            }

        cached_title = ""
        cached_workspace = ""
        with self._conv_lock:
            cache_entry = self._conv_caches.get(norm_env)
            if cache_entry is not None:
                for item in cache_entry[2]:
                    if item.get("id") == clean_id:
                        cached_title = str(item.get("title") or "")
                        cached_workspace = str(item.get("workspace") or "")
                        break

        ctx_pct = _fallback_suggest_ctx_pct() if norm_env == "local" else None
        return 200, {
            "ok": True,
            "id": clean_id,
            "env": norm_env,
            "agent": cli_res.get("agent") or "Agent",
            "title": cached_title,
            "workspace": cached_workspace,
            "model": cli_res.get("model") or "",
            "model_label": cli_res.get("model_label") or "",
            "effort": cli_res.get("effort") or "",
            "effort_label": cli_res.get("effort_label") or "默认",
            "context_percent": ctx_pct,
            "total_messages": len(fb_msgs),
            "filtered_count": 0,
            "has_more": False,
            "next_before": "",
            "latest_key": latest_key,
            "unchanged": False,
            "sync_key": sync_key,
            "is_working": is_working,
            "global_activity_at": 0,
            "other_updated_count": 0,
            "other_updated_ids": [],
            "messages": fb_msgs,
            "source": source_tag,
        }

    def save_and_send_annotation(
        self,
        session_id: str,
        image_data_url: str,
        *,
        caption: str = "",
        max_bytes: int = 4 * 1024 * 1024,
        max_keep: int = 60,
    ) -> tuple[int, dict[str, Any]]:
        clean_id = self._clean_session_id(session_id)
        if not self._SESSION_ID_RE.fullmatch(clean_id):
            return 400, {"ok": False, "error": "Invalid session_id"}

        raw_url = str(image_data_url or "").strip()
        if not raw_url:
            return 400, {"ok": False, "error": "图片内容为空"}
        if raw_url.startswith("data:"):
            m = re.match(r"^data:image/(?:jpeg|jpg|png);base64,", raw_url, flags=re.IGNORECASE)
            if not m:
                return 400, {"ok": False, "error": "仅支持 JPEG / PNG 图片"}
            b64_payload = raw_url[m.end():].strip()
        else:
            b64_payload = raw_url

        max_b64_len = int(max_bytes * 1.45)
        if not b64_payload or len(b64_payload) > max_b64_len:
            return 413, {"ok": False, "error": f"图片超过 {max_bytes // (1024 * 1024)}MB 上限"}

        try:
            raw_bytes = base64.b64decode(b64_payload, validate=True)
        except (binascii.Error, ValueError):
            return 400, {"ok": False, "error": "图片编码无效"}

        if not raw_bytes:
            return 400, {"ok": False, "error": "图片内容为空"}
        if len(raw_bytes) > max_bytes:
            return 413, {"ok": False, "error": f"图片超过 {max_bytes // (1024 * 1024)}MB 上限"}

        if raw_bytes.startswith(b"\xff\xd8\xff"):
            ext = "jpg"
        elif raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            ext = "png"
        else:
            return 400, {"ok": False, "error": "仅支持 JPEG / PNG 图片"}

        try:
            with Image.open(io.BytesIO(raw_bytes)) as img:
                _w, _h = img.size
                img.verify()
        except Exception:
            return 400, {"ok": False, "error": "无法解析图片内容"}

        out_dir = self._annotations_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(float(self._clock_fn())))
        filename = f"{stamp}_{secrets.token_hex(3)}.{ext}"
        saved_path = (out_dir / filename).resolve()
        saved_path.write_bytes(raw_bytes)

        # Prune oldest annotation files beyond max_keep
        try:
            existing = [
                p for p in out_dir.iterdir()
                if p.is_file() and p.suffix.lower() in (".jpg", ".png")
            ]
            if len(existing) > max_keep:
                existing.sort(key=lambda p: (p.stat().st_mtime, p.name))
                for stale in existing[: len(existing) - max_keep]:
                    try:
                        stale.unlink()
                    except OSError:
                        pass
        except OSError:
            pass

        clean_caption = str(caption or "").strip()
        msg_text = f"请查看我用 iPad 标注的图片：{saved_path}"
        if clean_caption:
            msg_text += f"\n附言：{clean_caption}"

        code, send_res = self.send_conversation_reply(clean_id, msg_text)
        payload = dict(send_res)
        payload["image_path"] = str(saved_path)
        payload["filename"] = filename
        payload["bytes"] = len(raw_bytes)
        return code, payload
