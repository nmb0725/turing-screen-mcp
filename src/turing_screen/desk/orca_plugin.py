"""Optional Orca voice remote + Local Suggest plugin for /desk (disabled by default)."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
from typing import Any, Callable

import httpx

from ..renderer.config import DeskConsoleConfig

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


class OrcaProxyClient:
    """Thin proxy to the local Orca Voice Remote plugin (proxy bypassed)."""

    def __init__(self, base_url: str = "http://127.0.0.1:17492", timeout_sec: float = 10.0) -> None:
        self.base_url = (base_url or "http://127.0.0.1:17492").rstrip("/")
        self.timeout_sec = max(2.0, float(timeout_sec))
        self._client_lock = threading.Lock()
        self._client: httpx.Client | None = None

    def _get_client(self) -> httpx.Client:
        with self._client_lock:
            if self._client is None:
                self._client = httpx.Client(timeout=self.timeout_sec, trust_env=False)
            return self._client

    def close(self) -> None:
        with self._client_lock:
            client = self._client
            self._client = None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    @staticmethod
    def offline_state() -> dict[str, Any]:
        return {
            "offline": True,
            "seq": 0,
            "status": "idle",
            "draft": "",
            "lastSent": "",
            "error": "Orca 插件未启用（请在 Orca 插件设置开启 Mosaico Voice Remote）",
            "followFocus": True,
            "targetIndex": 0,
            "targetCycleCount": 0,
            "selectedTargetId": "",
            "target": None,
            "targets": [],
        }

    def get_state(self, since: str | None = None) -> tuple[int, dict[str, Any] | None]:
        url = f"{self.base_url}/api/v1/remote/state"
        params = {"since": since} if (since is not None and since.isdigit()) else None
        try:
            resp = self._get_client().get(url, params=params, timeout=3.0)
            if resp.status_code == 304:
                return 304, None
            if resp.status_code >= 400:
                return 200, self.offline_state()
            data = resp.json()
            if isinstance(data, dict):
                data.setdefault("offline", False)
                return int(resp.status_code), data
            return 200, self.offline_state()
        except Exception:
            return 200, self.offline_state()

    def post_json(self, path: str, payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        url = f"{self.base_url}{path}"
        try:
            resp = self._get_client().post(url, json=payload or {}, timeout=self.timeout_sec)
            try:
                data = resp.json()
            except Exception:
                data = {"ok": False, "error": f"Orca 插件返回 HTTP {resp.status_code}"}
            if isinstance(data, dict):
                data.setdefault("offline", False)
                return int(resp.status_code), data
            return int(resp.status_code), {"ok": False, "error": "Orca 插件返回非对象响应"}
        except Exception:
            return 503, {
                "ok": False,
                "offline": True,
                "error": "Orca 插件未启用",
            }


class SuggestBridge:
    """Thread-safe bridge to the running local.local-suggest Orca dev plugin."""

    def __init__(
        self,
        *,
        plugin_key: str = "local.local-suggest",
        poll_interval_sec: float = 3.0,
        runner: Callable[[list[str], float], tuple[int, str, str]] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.plugin_key = plugin_key or "local.local-suggest"
        self.poll_interval_sec = max(1.0, float(poll_interval_sec))
        self._runner = runner or self._default_runner
        self._logger = logger or _LOGGER
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._poll_thread: threading.Thread | None = None
        self._seq = 1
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
            return SuggestBridge._offline_payload("Local Suggest 快照异常")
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
            "error": "",
        }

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
            elif not self._ever_polled and not now_avail:
                self._logger.warning("Local Suggest initial check failed: %s", next_state.get("error", ""))
            changed = (next_state != self._state) or (not self._ever_polled)
            self._state = next_state
            self._ever_polled = True
            if changed:
                self._seq += 1
            return self._snapshot_locked()

    def _snapshot_locked(self) -> dict[str, Any]:
        snap = dict(self._state)
        snap["seq"] = self._seq
        snap["suggestions"] = list(self._state.get("suggestions") or [])
        snap["quickPrompts"] = list(self._state.get("quickPrompts") or [])
        snap["sessions"] = [dict(s) for s in (self._state.get("sessions") or [])]
        return snap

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

    def start_polling(self) -> None:
        if self._poll_thread is not None and self._poll_thread.is_alive():
            return
        self._stop_event.clear()
        self.poll_once()
        self._poll_thread = threading.Thread(
            target=self._poll_loop,
            name="desk-suggest-poller",
            daemon=True,
        )
        self._poll_thread.start()

    def stop_polling(self) -> None:
        self._stop_event.set()
        if self._poll_thread is not None:
            self._poll_thread.join(timeout=2.0)
            self._poll_thread = None

    def _poll_loop(self) -> None:
        while not self._stop_event.wait(self.poll_interval_sec):
            self.poll_once()

    def poll_once(self) -> dict[str, Any]:
        ok, raw, err = self._call("suggest.get", None, timeout_ms=5000)
        if not ok:
            return self._update_state(self._offline_payload(err))
        return self._update_state(self._normalize_snapshot(raw))

    def refresh_predictions(self) -> tuple[int, dict[str, Any]]:
        ok, raw, err = self._call("suggest.refresh", None, timeout_ms=20000)
        if not ok:
            return 503, {"ok": False, "error": err, "state": self.snapshot()}
        snap = self._update_state(self._normalize_snapshot(raw))
        return 200, {"ok": True, "state": snap}

    def select_session(self, session_id: str) -> tuple[int, dict[str, Any]]:
        clean = (session_id or "").strip()
        if not clean:
            return 400, {"ok": False, "error": "orcaSessionId is required"}
        ok, raw, err = self._call("suggest.selectSession", {"orcaSessionId": clean}, timeout_ms=8000)
        if not ok:
            return 503, {"ok": False, "error": err}
        if isinstance(raw, dict) and raw.get("ok") is False:
            return 400, {"ok": False, "error": str(raw.get("message") or "切换会话失败")}
        snap = self._update_state(self._normalize_snapshot(raw))
        return 200, {"ok": True, "state": snap}

    def cycle_session(self) -> tuple[int, dict[str, Any]]:
        snap = self.snapshot()
        sessions = snap.get("sessions") or []
        if not sessions:
            snap = self.poll_once()
            sessions = snap.get("sessions") or []
        if not sessions:
            return 200, {"ok": False, "via": "suggest", "error": "当前无可用会话", "suggest": snap}
        active_id = str(snap.get("activeSessionId") or "")
        idx = -1
        for i, item in enumerate(sessions):
            if item.get("orcaSessionId") == active_id:
                idx = i
                break
        next_idx = (idx + 1) % len(sessions)
        next_id = str(sessions[next_idx]["orcaSessionId"])
        code, res = self.select_session(next_id)
        if res.get("ok"):
            return code, {"ok": True, "via": "suggest", "suggest": res.get("state")}
        return code, res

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


_ORCA_ACTION_PATHS: dict[str, str] = {
    "draft": "/api/v1/remote/draft",
    "send": "/api/v1/remote/send",
    "clear": "/api/v1/remote/clear",
    "refresh": "/api/v1/remote/refresh",
    "target/next": "/api/v1/remote/target/next",
    "target/select": "/api/v1/remote/target/select",
    "target/follow": "/api/v1/remote/target/follow",
}


class DeskOrcaPlugin:
    """Lifecycle-managed optional Orca Voice Remote + Local Suggest plugin."""

    def __init__(
        self,
        cfg: DeskConsoleConfig,
        *,
        fallback_stt_fn: Callable[[bytes], dict[str, Any]] | None = None,
        proxy: OrcaProxyClient | None = None,
        suggest: SuggestBridge | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.cfg = cfg
        self._fallback_stt_fn = fallback_stt_fn
        self._logger = logger or _LOGGER
        self.proxy = proxy or OrcaProxyClient(base_url=cfg.orca_url)
        self.suggest = suggest or SuggestBridge(
            plugin_key=cfg.orca_suggest_plugin_key,
            poll_interval_sec=cfg.orca_suggest_poll_sec,
            logger=self._logger,
        )

    def is_enabled(self) -> bool:
        return bool(self.cfg.orca_enabled)

    def start(self) -> None:
        if self.cfg.orca_enabled and self.cfg.orca_suggest_enabled:
            self.suggest.start_polling()

    def stop(self) -> None:
        self.suggest.stop_polling()
        self.proxy.close()

    def set_enabled(self, enabled: bool, *, active: bool | None = None) -> None:
        self.cfg.orca_enabled = bool(enabled)
        should_poll = self.cfg.orca_enabled if active is None else bool(active)
        if should_poll and self.cfg.orca_suggest_enabled:
            self.suggest.start_polling()
        else:
            self.suggest.stop_polling()

    def transcribe_for_draft(self, wav_bytes: bytes) -> dict[str, Any]:
        """Transcribe WAV via configured OpenAI ASR URL or HA STT fallback and stage draft."""
        if self.cfg.orca_asr_url:
            res = transcribe_openai_wav(
                wav_bytes,
                url=self.cfg.orca_asr_url,
                model=self.cfg.orca_asr_model,
                language=self.cfg.orca_asr_language,
                api_key=self.cfg.orca_asr_api_key,
                timeout_sec=self.cfg.orca_asr_timeout_sec,
            )
        elif self._fallback_stt_fn is not None:
            res = self._fallback_stt_fn(wav_bytes)
        else:
            return {"ok": False, "text": "", "error": "未配置 Orca ASR 或 HA STT"}

        text = str((res or {}).get("text") or "").strip()
        if not (res or {}).get("ok") or not text:
            return {
                "ok": False,
                "text": "",
                "error": str((res or {}).get("error") or "未识别到有效文字"),
            }
        try:
            self.proxy.post_json("/api/v1/remote/draft", {"text": text, "stage": True})
        except Exception:
            pass
        return {"ok": True, "text": text, "error": ""}

    def get_orca_state(self, since: str | None = None) -> tuple[int, dict[str, Any] | None]:
        return self.proxy.get_state(since=since)

    def post_orca(self, action: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        target_path = _ORCA_ACTION_PATHS.get(action)
        if not target_path:
            return 404, {"ok": False, "error": f"Unknown Orca action: {action}"}
        payload = body or {}
        code, data = self.proxy.post_json(target_path, payload)
        if (
            code == 503
            and data.get("offline")
            and self.cfg.orca_suggest_enabled
        ):
            if action == "send":
                return self.suggest.send_text(str(payload.get("text") or ""))
            if action == "target/next":
                return self.suggest.cycle_session()
        return code, data

    def get_suggest_state(
        self,
        *,
        since: str | None = None,
        refresh: bool = False,
    ) -> tuple[int, dict[str, Any] | None]:
        if not self.cfg.orca_suggest_enabled:
            return 200, SuggestBridge._offline_payload("Suggest 未启用")
        if refresh:
            return 200, self.suggest.poll_once()
        cur_seq = self.suggest.current_seq()
        if since is not None:
            try:
                if int(since) >= cur_seq:
                    return 304, None
            except ValueError:
                pass
        return 200, self.suggest.snapshot()

    def refresh_suggest(self) -> tuple[int, dict[str, Any]]:
        if not self.cfg.orca_suggest_enabled:
            return 503, {"ok": False, "error": "Suggest 未启用"}
        return self.suggest.refresh_predictions()

    def select_suggest_session(self, session_id: str) -> tuple[int, dict[str, Any]]:
        if not self.cfg.orca_suggest_enabled:
            return 503, {"ok": False, "error": "Suggest 未启用"}
        return self.suggest.select_session(session_id)

    def send_suggest(self, text: str) -> tuple[int, dict[str, Any]]:
        if not self.cfg.orca_suggest_enabled:
            return 503, {"ok": False, "error": "Suggest 未启用"}
        return self.suggest.send_text(text)
