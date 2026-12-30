"""Zero-token local Antigravity session collector backed by agy-powertools parseSessionData."""

from __future__ import annotations

from collections import deque
from dataclasses import replace
import glob
import hashlib
import json
import logging
import os
from pathlib import Path
import queue
import re
import stat
import subprocess
import threading
import time
from typing import Any

from ..renderer.config import AiHudConfig
from ..state import (
    AiActivityItem,
    AiContextCategory,
    AiContextState,
    AiTaskItem,
)

_LOGGER = logging.getLogger(__name__)

_BUCKET_SPECS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("对话消息", "#7DD3FC", ("chat messages", "messages", "输入上下文", "input")),
    ("工具与 MCP", "#A78BFA", ("tools", "mcp tools")),
    ("系统与规则", "#7C93C9", ("system prompt", "rules")),
    ("技能与插件", "#C4B5FD", ("skills", "subagents", "plugins")),
)

_NODE_EXTRACT_SCRIPT = """
import { pathToFileURL } from 'node:url';
const [, parserFile, convId, appDataDir] = process.argv;
const mod = await import(pathToFileURL(parserFile).href);
const opts = { includeSessions: false, includeToolDetails: false };
if (appDataDir) opts.appDataDir = appDataDir;
const data = mod.parseSessionData(convId || '', opts);
const turns = Array.isArray(data?.turns) ? data.turns : [];
const requests = Array.isArray(data?.requests) ? data.requests : [];
const lastReq = requests.length ? requests[requests.length - 1] : null;
const out = {
  conversationId: data?.conversationId || convId || '',
  modelName: data?.modelName || '',
  latestResponseModel: data?.latestResponseModel || '',
  workspace: data?.workspace || null,
  workspaceDetails: data?.workspaceDetails || null,
  contextWindow: data?.contextWindow ? {
    usedTokens: data.contextWindow.usedTokens ?? 0,
    maxTokens: data.contextWindow.maxTokens ?? null,
    reportedMaxTokens: data.contextWindow.reportedMaxTokens ?? null,
    usedPercent: data.contextWindow.usedPercent ?? null,
    categories: Array.isArray(data.contextWindow.categories)
      ? data.contextWindow.categories.map(c => ({
          key: c?.key || '',
          label: c?.label || '',
          tokens: c?.tokens ?? 0,
          percent: c?.percent ?? 0,
          tone: c?.tone || '',
        }))
      : [],
  } : null,
  telemetry: data?.telemetry || null,
  latestRequestCacheHitPercent: lastReq?.cacheHitPercent ?? null,
  contextHistory: turns.map(t => Number(t?.contextTokens || 0)).filter(v => v > 0).slice(-24),
  progress: data?.progress || null,
};
process.stdout.write(JSON.stringify(out));
""".strip()

_NODE_WORKER_SCRIPT = """
import { createInterface } from 'node:readline';
import { pathToFileURL } from 'node:url';
const parserFile = process.argv[1];
const mod = await import(pathToFileURL(parserFile).href);
const extract = (data, convId) => {
  const turns = Array.isArray(data?.turns) ? data.turns : [];
  const requests = Array.isArray(data?.requests) ? data.requests : [];
  const lastReq = requests.length ? requests[requests.length - 1] : null;
  return {
    conversationId: data?.conversationId || convId || '',
    modelName: data?.modelName || '',
    latestResponseModel: data?.latestResponseModel || '',
    workspace: data?.workspace || null,
    workspaceDetails: data?.workspaceDetails || null,
    contextWindow: data?.contextWindow ? {
      usedTokens: data.contextWindow.usedTokens ?? 0,
      maxTokens: data.contextWindow.maxTokens ?? null,
      reportedMaxTokens: data.contextWindow.reportedMaxTokens ?? null,
      usedPercent: data.contextWindow.usedPercent ?? null,
      categories: Array.isArray(data.contextWindow.categories)
        ? data.contextWindow.categories.map(c => ({
            key: c?.key || '',
            label: c?.label || '',
            tokens: c?.tokens ?? 0,
            percent: c?.percent ?? 0,
            tone: c?.tone || '',
          }))
        : [],
    } : null,
    telemetry: data?.telemetry || null,
    latestRequestCacheHitPercent: lastReq?.cacheHitPercent ?? null,
    contextHistory: turns.map(t => Number(t?.contextTokens || 0)).filter(v => v > 0).slice(-24),
    progress: data?.progress || null,
  };
};
const rl = createInterface({ input: process.stdin, crlfDelay: Infinity });
for await (const line of rl) {
  if (!line.trim()) continue;
  let req;
  try {
    req = JSON.parse(line);
  } catch (err) {
    process.stdout.write(JSON.stringify({ id: null, ok: false, error: `Invalid request JSON: ${err?.message || err}` }) + '\\n');
    continue;
  }
  const id = req?.id ?? null;
  try {
    const convId = String(req?.convId || '');
    const appDataDir = String(req?.appDataDir || '');
    const opts = { includeSessions: false, includeToolDetails: false };
    if (appDataDir) opts.appDataDir = appDataDir;
    const data = mod.parseSessionData(convId, opts);
    process.stdout.write(JSON.stringify({ id, ok: true, data: extract(data, convId) }) + '\\n');
  } catch (err) {
    process.stdout.write(JSON.stringify({ id, ok: false, error: String(err?.message || err) }) + '\\n');
  }
}
""".strip()

_VALID_SESSION_SUFFIXES = (".db-wal", ".db", ".pb", ".sqlite")


def _needs_translation(text: str) -> bool:
    """Return True only for text containing ASCII letters and no CJK characters."""
    if not text:
        return False
    has_ascii_alpha = False
    for ch in text:
        if "\u4e00" <= ch <= "\u9fff":
            return False
        if ("a" <= ch <= "z") or ("A" <= ch <= "Z"):
            has_ascii_alpha = True
    return has_ascii_alpha


class PowertoolsTranslateCache:
    """Zero-network read-only lookup over agy-powertools thinking-translate-cache.json."""

    def __init__(self, plugin_data_dir: Path) -> None:
        self._plugin_data_dir = plugin_data_dir
        self._settings_stamp: tuple[int, int] | None = None
        self._settings: tuple[str, str, str, str] = ("free", "", "", "zh-CN")
        self._cache_stamp: tuple[int, int] | None = None
        self._entries: dict[str, str] = {}

    @property
    def cache_path(self) -> Path:
        return self._plugin_data_dir / "thinking-translate-cache.json"

    @property
    def settings_path(self) -> Path:
        return self._plugin_data_dir / "settings.json"

    @staticmethod
    def _hash_parts(parts: list[str]) -> str:
        raw = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _reload_settings_if_needed(self) -> None:
        try:
            st = self.settings_path.stat()
        except OSError:
            self._settings_stamp = None
            self._settings = ("free", "", "", "zh-CN")
            return
        stamp = (st.st_mtime_ns, st.st_size)
        if stamp == self._settings_stamp:
            return
        self._settings_stamp = stamp
        try:
            data = json.loads(self.settings_path.read_text(encoding="utf-8"))
        except Exception:
            self._settings = ("free", "", "", "zh-CN")
            return
        if not isinstance(data, dict):
            self._settings = ("free", "", "", "zh-CN")
            return
        engine = "ai" if data.get("betaThinkingEngine") == "ai" else "free"
        raw_ref = str(data.get("betaAiTranslateModel") or data.get("betaAiModel") or "").strip()
        model_name = raw_ref.split("::", 1)[1].strip() if "::" in raw_ref else raw_ref
        effort = str(data.get("betaAiTranslateEffort") or "").strip()
        raw_lang = str(data.get("betaTranslateTargetLang") or data.get("language") or "zh-CN").strip()
        low_lang = raw_lang.lower()
        if low_lang.startswith("zh-tw"):
            target_lang = "zh-TW"
        elif low_lang.startswith("zh"):
            target_lang = "zh-CN"
        else:
            target_lang = raw_lang or "zh-CN"
        self._settings = (engine, model_name, effort, target_lang)

    def _reload_cache_if_needed(self) -> None:
        try:
            st = self.cache_path.stat()
        except OSError:
            self._cache_stamp = None
            self._entries = {}
            return
        stamp = (st.st_mtime_ns, st.st_size)
        if stamp == self._cache_stamp:
            return
        self._cache_stamp = stamp
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
        except Exception:
            self._entries = {}
            return
        raw_entries = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(raw_entries, list):
            self._entries = {}
            return
        entries: dict[str, str] = {}
        for item in raw_entries:
            if not isinstance(item, list) or len(item) != 2:
                continue
            key, entry = item
            if not isinstance(key, str) or not key or not isinstance(entry, dict):
                continue
            val = entry.get("value")
            if isinstance(val, str):
                stripped = val.strip()
                if stripped:
                    entries[key] = stripped
        self._entries = entries

    def translate_text(self, text: str) -> str:
        if not _needs_translation(text):
            return text
        self._reload_settings_if_needed()
        self._reload_cache_if_needed()
        if not self._entries:
            return text

        engine, model_name, effort, target_lang = self._settings
        candidates: list[list[str]] = []
        if engine == "ai" and model_name:
            model_key = json.dumps([model_name, effort], ensure_ascii=False, separators=(",", ":"))
            candidates.append(["ai", model_key, target_lang, "summary", text])
            candidates.append(["ai", model_key, target_lang, text])
        candidates.append(["free", "", target_lang, text])

        for parts in candidates:
            hit = self._entries.get(self._hash_parts(parts))
            if hit:
                return hit
        return text


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or isinstance(value, bool):
            return default
        return int(round(float(value)))
    except (TypeError, ValueError):
        return default


def _safe_float(value: Any, default: float | None = None) -> float | None:
    try:
        if value is None or isinstance(value, bool):
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def format_model_badge(model_name: str, latest_response_model: str = "") -> str:
    """Format a full model name into a compact HUD badge (e.g. 'G4 Neon', 'G4 Hydrogen')."""
    raw = str(model_name or latest_response_model or "").strip()
    if not raw or raw == "未知模型":
        raw = str(latest_response_model or "").strip()
    if not raw:
        return ""
    m_orch = re.match(r"^orchestrator\s*\(([^)]+)\)", raw, flags=re.IGNORECASE)
    if m_orch:
        inner = m_orch.group(1).strip()
        if inner:
            return f"Orch·{inner}"[:16].strip()
    clean = re.sub(r"\s*\([^)]*\)\s*", " ", raw).strip()
    clean = re.sub(r"-(?:high|xhigh|medium|low|trial|n)$", "", clean, flags=re.IGNORECASE).strip()

    m_g4 = re.match(r"^gemini[\s-]+4[\s-]+([a-z0-9]+)", clean, flags=re.IGNORECASE)
    if m_g4:
        variant = m_g4.group(1)
        return f"G4 {variant[:1].upper()}{variant[1:].lower()}"

    m_gv = re.match(r"^gemini[\s-]+(\d+(?:\.\d+)?)[\s-]+(pro|flash)", clean, flags=re.IGNORECASE)
    if m_gv:
        ver, tier = m_gv.group(1), m_gv.group(2)
        return f"G{ver} {tier[:1].upper()}{tier[1:].lower()}"

    m_claude = re.match(r"^claude[\s-]+([a-z0-9.\-]+)", clean, flags=re.IGNORECASE)
    if m_claude:
        tail = m_claude.group(1).replace("-", " ")
        return f"Claude {tail}"[:16].strip()

    return clean[:16].strip()


def aggregate_context_categories(
    raw_categories: list[dict[str, Any]] | None,
    *,
    max_tokens: int,
    used_tokens: int,
) -> list[AiContextCategory]:
    """Aggregate parseSessionData contextWindow.categories into 4 fixed Chinese buckets plus fallback '其他'."""
    totals: dict[str, int] = {spec[0]: 0 for spec in _BUCKET_SPECS}
    other_tokens = 0

    for item in raw_categories or []:
        if not isinstance(item, dict):
            continue
        tone = str(item.get("tone") or "").strip().lower()
        key = str(item.get("key") or "").strip().lower()
        label = str(item.get("label") or "").strip()
        label_low = label.lower()
        if tone == "free" or key == "free" or label_low in ("free", "剩余空间"):
            continue
        tokens = max(0, _safe_int(item.get("tokens"), 0))
        if tokens <= 0:
            continue

        matched_bucket: str | None = None
        for bucket_name, _, aliases in _BUCKET_SPECS:
            if label_low in aliases or key in aliases:
                matched_bucket = bucket_name
                break
        if matched_bucket is None:
            combined = f"{label_low} {key}"
            if "mcp" in combined or "tool" in combined:
                matched_bucket = "工具与 MCP"
            elif "system" in combined or "rule" in combined:
                matched_bucket = "系统与规则"
            elif "skill" in combined or "plugin" in combined or "subagent" in combined:
                matched_bucket = "技能与插件"
            elif "message" in combined or "chat" in combined or "history" in combined or "input" in combined:
                matched_bucket = "对话消息"
        if matched_bucket is None:
            other_tokens += tokens
        else:
            totals[matched_bucket] += tokens

    denom = float(max_tokens if max_tokens > 0 else max(used_tokens, 1))
    result: list[AiContextCategory] = []
    for bucket_name, color, _ in _BUCKET_SPECS:
        tok = totals[bucket_name]
        pct = round(tok / denom * 100.0, 1) if tok > 0 else 0.0
        result.append(AiContextCategory(label=bucket_name, tokens=tok, percent=pct, color=color))
    if other_tokens > 0:
        result.append(
            AiContextCategory(
                label="其他",
                tokens=other_tokens,
                percent=round(other_tokens / denom * 100.0, 1),
                color="#94A3B8",
            )
        )

    result.sort(key=lambda c: c.tokens, reverse=True)
    return result


_AGY_META_TOOLS = frozenset({"update_steps", "update_focus", "exit_plan_mode", "task_boundary"})

_AGY_TOOL_ZH_MAP: dict[str, str] = {
    "run_command": "执行命令",
    "command_status": "执行命令",
    "bash": "执行命令",
    "read_file": "研读文件",
    "view_file": "研读文件",
    "view_file_outline": "研读文件",
    "view_code_item": "研读文件",
    "list_dir": "研读文件",
    "edit_file": "修改文件",
    "write_file": "修改文件",
    "replace_file_content": "修改文件",
    "multi_replace_file_content": "修改文件",
    "grep_search": "检索代码",
    "find_by_name": "检索代码",
    "batch_search": "检索代码",
    "mcp_agy-fast_fast_batch_search": "检索代码",
    "mcp_agy-fast_fast_apply_edits": "批量修改文件",
    "mcp_agy-fast_fast_run_checks": "运行批量检查",
    "mcp_agy-fast_fast_quick_outline": "读取文件大纲",
    "mcp_agy-fast_fast_read_slices": "读取代码片段",
    "search_web": "联网检索",
    "invoke_subagent": "调用子代理",
    "send_message": "发送代理消息",
    "ask_question": "等待人工确认",
    "run_workflow": "运行工作流",
    "swarm": "协同工作组",
}

_AGY_READ_TOOLS = frozenset({"read_file", "view_file", "view_file_outline", "view_code_item", "list_dir"})
_AGY_EDIT_TOOLS = frozenset({"edit_file", "write_file", "replace_file_content", "multi_replace_file_content"})
_AGY_SEARCH_TOOLS = frozenset({"grep_search", "find_by_name", "search_web", "batch_search"})
_AGY_CMD_TOOLS = frozenset({"run_command", "command_status", "bash"})


def _is_agy_meta_tool(name: str) -> bool:
    raw = str(name or "").strip().lower()
    if not raw:
        return False
    if raw in _AGY_META_TOOLS:
        return True
    tail = re.split(r"[:.]", raw)[-1]
    return tail in _AGY_META_TOOLS


def _parse_json_obj(raw: str) -> dict[str, Any] | None:
    s = str(raw or "").strip()
    if not (s.startswith("{") and s.endswith("}")):
        return None
    try:
        parsed = json.loads(s)
    except (json.JSONDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _maybe_json_list(val: Any) -> list[Any]:
    if isinstance(val, list):
        return val
    if isinstance(val, str):
        s = val.strip()
        if s.startswith("["):
            try:
                parsed = json.loads(s)
            except (json.JSONDecodeError, ValueError):
                return []
            return parsed if isinstance(parsed, list) else []
    return []


def _short_file_name(path_str: str) -> str:
    s = str(path_str or "").strip().strip("\"'").replace("\\", "/").rstrip("/")
    if not s:
        return ""
    return Path(s).name or s


def _compact_command(cmd: str, max_len: int = 64) -> str:
    first_line = ""
    for line in str(cmd or "").splitlines():
        stripped = line.strip()
        if stripped:
            first_line = stripped
            break
    compact = re.sub(r"\s+", " ", first_line).strip()
    if len(compact) > max_len:
        return compact[: max(1, max_len - 1)].rstrip() + "…"
    return compact


def _friendly_agy_tool_name(raw_name: str) -> str:
    raw = str(raw_name or "").strip()
    low = raw.lower()
    if not low:
        return "调用工具"
    if low in _AGY_TOOL_ZH_MAP:
        return _AGY_TOOL_ZH_MAP[low]
    if low.startswith("mcp_"):
        return raw[4:].replace("_", " ").strip() or "调用工具"
    return raw


def _format_agy_activity_item(raw_label: str, raw_detail: str, group_key: str = "") -> str:
    """Format a raw AGY tool call into a single DSH-style prefix-free human summary."""
    lbl = str(raw_label or "").strip()
    lbl_low = lbl.lower()
    det = str(raw_detail or "").strip()
    gk = str(group_key or "").strip().lower()

    args = _parse_json_obj(det)
    if args is not None:
        summary_val = args.get("toolSummary") or args.get("description")
        if isinstance(summary_val, str) and summary_val.strip():
            return _compact_command(summary_val)

        edits = _maybe_json_list(args.get("edits"))
        if edits:
            files = [
                _short_file_name(str(e.get("path")))
                for e in edits
                if isinstance(e, dict) and e.get("path")
            ]
            files = [f for f in files if f]
            if len(files) == 1:
                return f"修改 {files[0]}"
            if len(files) > 1:
                return f"修改 {files[0]} 等 {len(files)} 文件"

        queries = _maybe_json_list(args.get("queries"))
        if queries:
            pat = ""
            for q in queries:
                if isinstance(q, dict) and str(q.get("pattern") or "").strip():
                    pat = _compact_command(str(q.get("pattern")))
                    break
            if pat:
                suffix = f" (+{len(queries) - 1})" if len(queries) > 1 else ""
                return f"检索 {pat}{suffix}"

        commands = _maybe_json_list(args.get("commands"))
        if commands:
            first = ""
            for c in commands:
                if isinstance(c, dict):
                    first = str(c.get("name") or "").strip() or _compact_command(str(c.get("command") or ""))
                    if first:
                        break
                elif isinstance(c, str) and c.strip():
                    first = _compact_command(c)
                    break
            if first:
                suffix = f" (+{len(commands) - 1})" if len(commands) > 1 else ""
                return f"{first}{suffix}"

        paths = [str(p).strip() for p in _maybe_json_list(args.get("paths")) if str(p or "").strip()]
        if paths:
            if len(paths) == 1:
                return f"研读 {_short_file_name(paths[0])}"
            return f"研读 {len(paths)} 个文件"

        role = args.get("Role") or args.get("role")
        if isinstance(role, str) and role.strip():
            return f"子代理 · {_compact_command(role)}"

        query = args.get("query") or args.get("Query")
        if isinstance(query, str) and query.strip():
            prefix = "联网" if "web" in lbl_low else "检索"
            return f"{prefix} {_compact_command(query)}"

        cmd = args.get("CommandLine") or args.get("command")
        if isinstance(cmd, str) and cmd.strip():
            return _compact_command(cmd)

        path_val = args.get("Path") or args.get("path") or args.get("TargetFile") or args.get("AbsolutePath")
        if isinstance(path_val, str) and path_val.strip():
            fn = _short_file_name(path_val)
            is_edit = gk == "edits" or "edit" in lbl_low or "write" in lbl_low or "replace" in lbl_low
            return f"{'修改' if is_edit else '研读'} {fn}"

        return _friendly_agy_tool_name(lbl)

    if gk == "reads" or lbl_low in _AGY_READ_TOOLS:
        fn = _short_file_name(det if lbl_low in _AGY_READ_TOOLS else lbl)
        return f"研读 {fn}" if fn else "研读文件"

    if gk == "edits" or lbl_low in _AGY_EDIT_TOOLS:
        fn = _short_file_name(det if lbl_low in _AGY_EDIT_TOOLS else lbl)
        return f"修改 {fn}" if fn else "修改文件"

    if gk == "searches" or lbl_low in _AGY_SEARCH_TOOLS:
        if "web" in lbl_low:
            target = det if lbl_low == "search_web" else lbl
            return f"联网 {_compact_command(target)}" if target else "联网检索"
        target = det if (lbl_low in _AGY_SEARCH_TOOLS or lbl_low.startswith("mcp_")) else lbl
        if ("/" in target or "\\" in target) and " " not in target:
            target = _short_file_name(target)
        return f"检索 {_compact_command(target)}" if target else "检索代码"

    if gk == "commands" or lbl_low in _AGY_CMD_TOOLS:
        if lbl_low not in _AGY_CMD_TOOLS:
            return _compact_command(lbl)
        if det:
            return _compact_command(det)
        return "执行命令"

    if lbl_low in _AGY_TOOL_ZH_MAP:
        return _AGY_TOOL_ZH_MAP[lbl_low]
    if lbl_low.startswith("mcp_"):
        return _friendly_agy_tool_name(lbl)
    return _compact_command(lbl)


def parse_session_payload(payload: dict[str, Any], *, updated_at: float | None = None) -> AiContextState:
    """Convert raw parseSessionData JSON output into an AiContextState snapshot."""
    if not isinstance(payload, dict):
        return AiContextState()

    conv_id = str(payload.get("conversationId") or "").strip()
    ws_details = payload.get("workspaceDetails") if isinstance(payload.get("workspaceDetails"), dict) else {}
    ws = payload.get("workspace") if isinstance(payload.get("workspace"), dict) else {}
    ws_list = ws_details.get("workspaces") if isinstance(ws_details.get("workspaces"), list) else []
    first_ws = ws_list[0] if ws_list and isinstance(ws_list[0], dict) else {}

    repo_name = str(
        ws_details.get("name")
        or first_ws.get("name")
        or ws.get("name")
        or ""
    ).strip()
    branch = str(ws_details.get("recordedBranch") or first_ws.get("recordedBranch") or "").strip()
    if repo_name and branch:
        repo_label = f"{repo_name} · {branch}"
    else:
        repo_label = repo_name or branch or "Antigravity"

    model_badge = format_model_badge(
        str(payload.get("modelName") or ""),
        str(payload.get("latestResponseModel") or ""),
    )

    ctx = payload.get("contextWindow") if isinstance(payload.get("contextWindow"), dict) else {}
    used_tokens = max(0, _safe_int(ctx.get("usedTokens"), 0))
    max_tokens = max(0, _safe_int(ctx.get("maxTokens"), 0))
    if max_tokens <= 0:
        max_tokens = max(0, _safe_int(ctx.get("reportedMaxTokens"), 0))
    if max_tokens <= 0:
        used_pct: float | None = None
    else:
        used_pct = _safe_float(ctx.get("usedPercent"), None)
        if used_pct is None:
            used_pct = round(used_tokens / max_tokens * 100.0, 1)
        used_pct = max(0.0, float(used_pct))

    categories = aggregate_context_categories(
        ctx.get("categories") if isinstance(ctx.get("categories"), list) else [],
        max_tokens=max_tokens,
        used_tokens=used_tokens,
    )

    tel = payload.get("telemetry") if isinstance(payload.get("telemetry"), dict) else {}
    cache_hit = _safe_float(tel.get("cacheHitPercent"), None)

    latest_cache_hit = _safe_float(payload.get("latestRequestCacheHitPercent"), None)
    if latest_cache_hit is None:
        reqs = payload.get("requests")
        if isinstance(reqs, list) and reqs and isinstance(reqs[-1], dict):
            latest_cache_hit = _safe_float(reqs[-1].get("cacheHitPercent"), None)

    latest_tps = _safe_float(tel.get("latestTps"), None)
    avg_tps = _safe_float(tel.get("tps"), None)
    avg_ttft_ms = _safe_float(tel.get("avgTtftMs"), None)
    total_cache_read_tokens = max(0, _safe_int(tel.get("cacheReadTokens"), 0))
    thinking_tokens = max(0, _safe_int(tel.get("thinkingTokens"), 0))
    output_tokens = max(0, _safe_int(tel.get("outputTokens"), 0))
    thinking_ratio: float | None = None
    if thinking_tokens + output_tokens > 0:
        thinking_ratio = round(thinking_tokens / (thinking_tokens + output_tokens) * 100.0, 1)

    request_count = max(0, _safe_int(tel.get("requestCount"), 0))
    tool_count = max(0, _safe_int(tel.get("toolCount"), 0))
    turn_count = max(0, _safe_int(tel.get("turnCount"), 0))
    step_count = max(0, _safe_int(tel.get("stepCount"), 0))
    llm_ms = max(0.0, _safe_float(tel.get("modelTimeMs"), 0.0) or 0.0)
    tool_ms = max(0.0, _safe_float(tel.get("toolTimeMs"), 0.0) or 0.0)

    raw_hist = payload.get("contextHistory")
    if not isinstance(raw_hist, list):
        turns = payload.get("turns")
        if isinstance(turns, list):
            raw_hist = [t.get("contextTokens", 0) for t in turns if isinstance(t, dict)]
        else:
            raw_hist = []
    context_history = [v for v in (_safe_int(x, 0) for x in raw_hist) if v > 0][-24:]

    prog = payload.get("progress") if isinstance(payload.get("progress"), dict) else {}
    status = str(prog.get("status") or "idle").strip().lower() or "idle"
    phase = str(prog.get("phase") or "").strip().lower()
    phase_detail = str(prog.get("phaseDetail") or "").strip()
    elapsed_ms = _safe_float(prog.get("elapsedMs"), None)
    phase_elapsed_ms = _safe_float(prog.get("phaseElapsedMs"), None)
    prog_tool_count = _safe_int(prog.get("toolCount"), -1)
    if prog_tool_count >= 0:
        tool_count = max(tool_count, prog_tool_count)

    tasks: list[AiTaskItem] = []
    for item in prog.get("tasks") or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        raw_st = str(item.get("status") or "pending").strip().lower()
        if raw_st in ("complete", "done"):
            norm_st = "complete"
        elif raw_st in ("running", "in_progress"):
            norm_st = "running"
        elif raw_st in ("skipped", "failed"):
            norm_st = raw_st
        else:
            norm_st = "pending"
        tasks.append(AiTaskItem(title=title, status=norm_st))

    total = max(0, _safe_int(prog.get("total"), len(tasks)))
    completed = max(0, _safe_int(prog.get("completed"), sum(1 for t in tasks if t.status == "complete")))
    percent = _safe_float(prog.get("percent"), None)
    if percent is None and total > 0:
        percent = round(completed / total * 100.0, 1)
    tasks_stale = bool(prog.get("stale", False))

    recent_activity: list[AiActivityItem] = []
    for item in prog.get("recentActivity") or []:
        if not isinstance(item, dict):
            continue
        raw_label = str(item.get("label") or item.get("toolName") or "").strip()
        raw_tool_name = str(item.get("toolName") or "").strip()
        if _is_agy_meta_tool(raw_tool_name or raw_label):
            continue
        if not raw_label:
            continue
        raw_detail = str(item.get("detail") or "").strip()
        group_key = str(item.get("groupKey") or "").strip()
        summary = _format_agy_activity_item(raw_label, raw_detail, group_key)
        recent_activity.append(
            AiActivityItem(
                label=summary,
                detail="",
                status=str(item.get("status") or "complete").strip().lower() or "complete",
                duration_ms=_safe_float(item.get("durationMs"), None),
            )
        )
    recent_activity = recent_activity[-4:]

    if phase == "tool":
        pd_low = phase_detail.lower()
        if not phase_detail or pd_low in _AGY_TOOL_ZH_MAP or pd_low.startswith("mcp_"):
            running_item = next(
                (a for a in reversed(recent_activity) if a.status == "running"),
                None,
            )
            if running_item is not None and running_item.label:
                phase_detail = running_item.label
            elif phase_detail:
                phase_detail = _friendly_agy_tool_name(phase_detail)

    retry_count = max(0, _safe_int(prog.get("retryCount"), 0))
    retry_summary = prog.get("retrySummary") if isinstance(prog.get("retrySummary"), dict) else {}
    retry_reason_zh = str(retry_summary.get("zh") or prog.get("retryError") or "").strip()
    silent_ms = _safe_float(prog.get("silentMs"), None)
    active_subagents = max(0, _safe_int(prog.get("activeSubagentCount"), 0))
    task_title = str(prog.get("title") or prog.get("focus") or "").strip()

    return AiContextState(
        conversation_id=conv_id,
        repo_label=repo_label,
        model_badge=model_badge,
        used_tokens=used_tokens,
        max_tokens=max_tokens,
        used_percent=used_pct,
        categories=categories,
        cache_hit_percent=cache_hit,
        latest_cache_hit_percent=latest_cache_hit,
        latest_tps=latest_tps,
        avg_ttft_ms=avg_ttft_ms,
        thinking_ratio_percent=thinking_ratio,
        request_count=request_count,
        tool_count=tool_count,
        turn_count=turn_count,
        context_history=context_history,
        status=status,
        phase=phase,
        phase_detail=phase_detail,
        elapsed_ms=elapsed_ms,
        phase_elapsed_ms=phase_elapsed_ms,
        tasks=tasks,
        completed=completed,
        total=total,
        percent=percent,
        tasks_stale=tasks_stale,
        recent_activity=recent_activity,
        retry_count=retry_count,
        retry_reason_zh=retry_reason_zh,
        silent_ms=silent_ms,
        active_subagents=active_subagents,
        task_title=task_title,
        updated_at=time.monotonic() if updated_at is None else float(updated_at),
        step_count=step_count,
        llm_ms=llm_ms,
        tool_ms=tool_ms,
        total_cache_read_tokens=total_cache_read_tokens,
        avg_tps=avg_tps,
    )


def _extract_conversation_id(filename: str) -> str | None:
    if not filename or filename.startswith(".") or filename.endswith("-shm"):
        return None
    for suffix in _VALID_SESSION_SUFFIXES:
        if filename.endswith(suffix):
            stem = filename[: -len(suffix)]
            if re.match(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}$", stem):
                return stem
            return None
    return None


class AiContextCollector:
    """Two-stage zero-spin local collector for Antigravity session health."""

    def __init__(self, config: AiHudConfig) -> None:
        self.config = config
        self._last_conv_id: str = ""
        self._last_conv_dir: Path | None = None
        self._last_app_data_dir: Path | None = None
        self._last_stamp: tuple[Any, ...] | None = None
        self._last_status: str = ""
        self._warned_reason: str = ""
        self._fail_streak: int = 0
        self._backoff_until: float = 0.0
        self._last_error: str = ""
        self._last_success_at: float = 0.0
        self._last_dir_mtime_ns: int = -1
        self._last_dir_mtimes: dict[Path, int] = {}
        self._last_full_scan_at: float = 0.0
        self._full_scan_interval_sec: float = 15.0
        self._last_state: AiContextState | None = None
        self._last_parse_mono: float = 0.0
        self._last_tick_mono: float = 0.0
        self._worker_lock = threading.Lock()
        self._worker_proc: subprocess.Popen[str] | None = None
        self._worker_rx_queue: queue.Queue[str | None] | None = None
        self._worker_stderr_tail: deque[str] = deque(maxlen=20)
        self._worker_req_id: int = 0
        self._worker_parser_key: tuple[str, int] | None = None
        self._worker_last_used_mono: float = 0.0
        # Wall-clock budget for one node parser worker round-trip. Kept as an
        # instance attribute so tests on slow/loaded CI runners can widen it.
        self._worker_timeout_sec: float = 5.0
        self._translate_cache = PowertoolsTranslateCache(
            self.app_data_dir / "plugin_data" / "agy-powertools"
        )

    @property
    def fail_streak(self) -> int:
        return self._fail_streak

    @property
    def last_error(self) -> str:
        return self._last_error

    @property
    def last_success_at(self) -> float:
        return self._last_success_at

    @property
    def is_healthy(self) -> bool:
        return self._fail_streak < 3

    @property
    def conversations_dir(self) -> Path:
        return Path(os.path.expanduser(self.config.conversations_dir))

    @property
    def parser_path(self) -> Path:
        return Path(os.path.expanduser(self.config.powertools_parser_path))

    @property
    def app_data_dir(self) -> Path:
        return self.conversations_dir.parent

    def _warn_once(self, reason_key: str, message: str) -> None:
        if self._warned_reason != reason_key:
            self._warned_reason = reason_key
            _LOGGER.warning(message)

    def _record_failure(self, now_mono: float) -> None:
        self._fail_streak = min(self._fail_streak + 1, 6)
        delay = min(60.0, 5.0 * (2 ** (self._fail_streak - 1)))
        self._backoff_until = now_mono + delay

    def _iter_conversation_dirs(self) -> list[Path]:
        """Return primary conversations_dir plus any existing directories matching extra_conversations_globs."""
        dirs: list[Path] = []
        seen: set[str] = set()

        def _add_if_new(path: Path) -> None:
            try:
                key = os.path.normcase(str(path.resolve()))
            except OSError:
                key = os.path.normcase(str(path))
            if key not in seen:
                seen.add(key)
                dirs.append(path)

        _add_if_new(self.conversations_dir)
        for pattern in getattr(self.config, "extra_conversations_globs", ()) or ():
            expanded = os.path.expanduser(str(pattern or "").strip())
            if not expanded:
                continue
            for match in sorted(glob.glob(expanded)):
                candidate = Path(match)
                if candidate.is_dir():
                    _add_if_new(candidate)
        return dirs

    def _build_brain_stamp(self, conv_id: str, app_data_dir: Path | None = None) -> list[int]:
        parts: list[int] = []
        base_app_dir = self.app_data_dir if app_data_dir is None else app_data_dir
        brain_dir = base_app_dir / "brain" / conv_id
        logs_dir = brain_dir / ".system_generated" / "logs"
        for extra in (
            logs_dir / "transcript.jsonl",
            logs_dir / "telemetry.jsonl",
            logs_dir / "powertools-telemetry.jsonl",
            brain_dir / "task.md",
        ):
            try:
                est = extra.stat()
                parts.extend((est.st_mtime_ns, est.st_size))
            except OSError:
                parts.extend((0, 0))
        return parts

    def _scan_latest_session(
        self,
        *,
        now_mono: float | None = None,
        force_full: bool = False,
    ) -> tuple[str, Path, tuple[Any, ...]] | None:
        """Level 1 mtime gate with active-session stat fast path. Returns (conversation_id, app_data_dir, stamp) or None."""
        now_m = time.monotonic() if now_mono is None else float(now_mono)

        if (
            not force_full
            and self._last_conv_id
            and self._last_conv_dir is not None
            and self._last_app_data_dir is not None
            and self._last_dir_mtimes
            and (now_m - self._last_full_scan_at) < self._full_scan_interval_sec
        ):
            dirs_unchanged = True
            for cdir, prev_mtime in self._last_dir_mtimes.items():
                try:
                    if not os.path.isdir(cdir) or cdir.stat().st_mtime_ns != prev_mtime:
                        dirs_unchanged = False
                        break
                except OSError:
                    dirs_unchanged = False
                    break

            if dirs_unchanged:
                fast_files: list[tuple[int, int]] = []
                for suffix in _VALID_SESSION_SUFFIXES:
                    fpath = self._last_conv_dir / f"{self._last_conv_id}{suffix}"
                    try:
                        fst = fpath.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if not stat.S_ISREG(fst.st_mode):
                        continue
                    fast_files.append((fst.st_mtime_ns, fst.st_size))
                if fast_files:
                    stamp_parts: list[Any] = [str(self._last_app_data_dir)]
                    for mtime_ns, size in sorted(fast_files):
                        stamp_parts.extend((mtime_ns, size))
                    stamp_parts.extend(self._build_brain_stamp(self._last_conv_id, self._last_app_data_dir))
                    return (self._last_conv_id, self._last_app_data_dir, tuple(stamp_parts))

        best_id = ""
        best_mtime_ns = -1
        best_cdir: Path | None = None
        best_files_by_id: dict[str, list[tuple[int, int]]] = {}
        dir_mtimes: dict[Path, int] = {}

        for conv_dir in self._iter_conversation_dirs():
            try:
                dir_st = conv_dir.stat()
            except OSError:
                continue
            if not os.path.isdir(conv_dir):
                continue
            dir_mtimes[conv_dir] = dir_st.st_mtime_ns
            files_by_id: dict[str, list[tuple[int, int]]] = {}
            try:
                with os.scandir(conv_dir) as it:
                    for entry in it:
                        conv_id = _extract_conversation_id(entry.name)
                        if not conv_id:
                            continue
                        try:
                            if not entry.is_file(follow_symlinks=False):
                                continue
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        files_by_id.setdefault(conv_id, []).append((st.st_mtime_ns, st.st_size))
                        if st.st_mtime_ns > best_mtime_ns:
                            best_mtime_ns = st.st_mtime_ns
                            best_id = conv_id
                            best_cdir = conv_dir
                            best_files_by_id = files_by_id
            except OSError:
                continue

        if not best_id or best_cdir is None:
            return None

        best_app_dir = best_cdir.parent
        self._last_dir_mtimes = dir_mtimes
        self._last_dir_mtime_ns = dir_mtimes.get(best_cdir, -1)
        self._last_conv_dir = best_cdir
        self._last_full_scan_at = now_m

        stamp_parts = [str(best_app_dir)]
        for mtime_ns, size in sorted(best_files_by_id.get(best_id, [])):
            stamp_parts.extend((mtime_ns, size))
        stamp_parts.extend(self._build_brain_stamp(best_id, best_app_dir))
        return (best_id, best_app_dir, tuple(stamp_parts))

    def _close_worker_locked(self) -> None:
        proc = self._worker_proc
        self._worker_proc = None
        self._worker_rx_queue = None
        self._worker_parser_key = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        pass
            else:
                proc.wait(timeout=0.5)
        except OSError:
            pass
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def close(self) -> None:
        """Terminate the persistent Node parser worker if running."""
        with self._worker_lock:
            self._close_worker_locked()

    def _maybe_reap_idle_worker(self, now_mono: float) -> None:
        idle_limit = float(getattr(self.config, "worker_idle_timeout_sec", 120.0) or 120.0)
        if self._worker_proc is None or self._worker_last_used_mono <= 0.0:
            return
        if (now_mono - self._worker_last_used_mono) >= idle_limit:
            self.close()

    def _ensure_worker_locked(self, parser: Path) -> bool:
        try:
            resolved_str = str(parser.resolve())
            mtime_ns = parser.stat().st_mtime_ns
        except OSError as exc:
            self._last_error = f"agy-powertools session-parser.mjs stat failed: {exc}"
            self._warn_once("missing_parser", self._last_error)
            self._close_worker_locked()
            return False

        key = (resolved_str, mtime_ns)
        if (
            self._worker_proc is not None
            and self._worker_proc.poll() is None
            and self._worker_parser_key == key
            and self._worker_rx_queue is not None
        ):
            return True

        self._close_worker_locked()
        self._worker_stderr_tail.clear()
        cmd = [
            self.config.node_path or "node",
            "--input-type=module",
            "-e",
            _NODE_WORKER_SCRIPT,
            resolved_str,
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except FileNotFoundError:
            self._last_error = f"Node binary not found: {self.config.node_path!r}"
            self._warn_once("missing_node", self._last_error)
            return False
        except OSError as exc:
            self._last_error = f"Failed to start parseSessionData worker: {exc}"
            self._warn_once("os_error", self._last_error)
            return False

        rx_queue: queue.Queue[str | None] = queue.Queue()
        stderr_tail = self._worker_stderr_tail

        def _stdout_reader(stdout_pipe: Any, q: queue.Queue[str | None]) -> None:
            try:
                for line in stdout_pipe:
                    q.put(line)
            except Exception:
                pass
            finally:
                q.put(None)

        def _stderr_drainer(stderr_pipe: Any, tail: deque[str]) -> None:
            try:
                for line in stderr_pipe:
                    stripped = line.strip()
                    if stripped:
                        tail.append(stripped)
            except Exception:
                pass

        if proc.stdout is not None:
            threading.Thread(
                target=_stdout_reader,
                args=(proc.stdout, rx_queue),
                name="turing-agy-worker-out",
                daemon=True,
            ).start()
        if proc.stderr is not None:
            threading.Thread(
                target=_stderr_drainer,
                args=(proc.stderr, stderr_tail),
                name="turing-agy-worker-err",
                daemon=True,
            ).start()

        self._worker_proc = proc
        self._worker_rx_queue = rx_queue
        self._worker_parser_key = key
        return True

    def _invoke_parser_worker(
        self,
        conversation_id: str,
        app_data_dir: Path | None = None,
        *,
        now_mono: float | None = None,
    ) -> dict[str, Any] | None:
        parser = self.parser_path
        if not parser.is_file():
            self.close()
            self._last_error = f"agy-powertools session-parser.mjs not found: {parser}"
            self._warn_once("missing_parser", self._last_error)
            return None

        target_app_dir = self.app_data_dir if app_data_dir is None else app_data_dir
        app_dir_str = str(target_app_dir.resolve()) if target_app_dir.exists() else ""
        now_m = time.monotonic() if now_mono is None else float(now_mono)

        with self._worker_lock:
            if not self._ensure_worker_locked(parser):
                return None
            proc = self._worker_proc
            rx_queue = self._worker_rx_queue
            if proc is None or proc.stdin is None or rx_queue is None:
                self._close_worker_locked()
                return None

            self._worker_req_id += 1
            req_id = self._worker_req_id
            req_line = json.dumps(
                {"id": req_id, "convId": conversation_id, "appDataDir": app_dir_str},
                ensure_ascii=False,
            ) + "\n"
            try:
                proc.stdin.write(req_line)
                proc.stdin.flush()
            except OSError as exc:
                self._last_error = f"parseSessionData worker write failed: {exc}"
                self._warn_once("worker_write_error", self._last_error)
                self._close_worker_locked()
                return None

            deadline = time.monotonic() + float(self._worker_timeout_sec)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._last_error = "parseSessionData worker timed out after 5s"
                    self._warn_once("timeout", self._last_error)
                    self._close_worker_locked()
                    return None
                try:
                    raw_line = rx_queue.get(timeout=remaining)
                except queue.Empty:
                    self._last_error = "parseSessionData worker timed out after 5s"
                    self._warn_once("timeout", self._last_error)
                    self._close_worker_locked()
                    return None
                if raw_line is None:
                    err_tail = self._worker_stderr_tail[-1] if self._worker_stderr_tail else "unexpected EOF"
                    self._last_error = f"parseSessionData worker exited: {err_tail}"
                    self._warn_once("worker_eof", self._last_error)
                    self._close_worker_locked()
                    return None
                try:
                    resp = json.loads(raw_line)
                except json.JSONDecodeError as exc:
                    self._last_error = f"Invalid JSON from parseSessionData worker: {exc}"
                    self._warn_once("bad_json", self._last_error)
                    self._close_worker_locked()
                    return None
                if not isinstance(resp, dict):
                    self._last_error = "Invalid payload type from parseSessionData worker"
                    self._warn_once("bad_type", self._last_error)
                    self._close_worker_locked()
                    return None
                if resp.get("id") != req_id:
                    continue
                self._worker_last_used_mono = now_m
                if not resp.get("ok"):
                    err_msg = str(resp.get("error") or "unknown error")
                    self._last_error = f"parseSessionData failed: {err_msg}"
                    self._warn_once("worker_error", self._last_error)
                    return None
                parsed = resp.get("data")
                if not isinstance(parsed, dict):
                    self._last_error = "Invalid payload type from parseSessionData"
                    self._warn_once("bad_type", self._last_error)
                    return None
                self._warned_reason = ""
                self._last_error = ""
                return parsed

    def _invoke_parser_oneshot(self, conversation_id: str, app_data_dir: Path | None = None) -> dict[str, Any] | None:
        parser = self.parser_path
        if not parser.is_file():
            self._last_error = f"agy-powertools session-parser.mjs not found: {parser}"
            self._warn_once("missing_parser", self._last_error)
            return None

        target_app_dir = self.app_data_dir if app_data_dir is None else app_data_dir
        cmd = [
            self.config.node_path or "node",
            "--input-type=module",
            "-e",
            _NODE_EXTRACT_SCRIPT,
            str(parser.resolve()),
            conversation_id,
            str(target_app_dir.resolve()) if target_app_dir.exists() else "",
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=float(self._worker_timeout_sec),
                check=False,
            )
        except FileNotFoundError:
            self._last_error = f"Node binary not found: {self.config.node_path!r}"
            self._warn_once("missing_node", self._last_error)
            return None
        except subprocess.TimeoutExpired:
            self._last_error = "parseSessionData timed out after 5s"
            self._warn_once("timeout", self._last_error)
            return None
        except UnicodeDecodeError as exc:
            self._last_error = f"Failed to decode parseSessionData output: {exc}"
            self._warn_once("decode_error", self._last_error)
            return None
        except OSError as exc:
            self._last_error = f"Failed to run parseSessionData: {exc}"
            self._warn_once("os_error", self._last_error)
            return None

        if proc.returncode != 0:
            err_tail = (proc.stderr or "").strip().splitlines()[-1:] or ["unknown error"]
            self._last_error = f"parseSessionData exited {proc.returncode}: {err_tail[0]}"
            self._warn_once("nonzero", self._last_error)
            return None

        try:
            parsed = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            self._last_error = f"Invalid JSON from parseSessionData: {exc}"
            self._warn_once("bad_json", self._last_error)
            return None

        if not isinstance(parsed, dict):
            self._last_error = "Invalid payload type from parseSessionData"
            self._warn_once("bad_type", self._last_error)
            return None
        self._warned_reason = ""
        self._last_error = ""
        return parsed

    def _invoke_parser(
        self,
        conversation_id: str,
        app_data_dir: Path | None = None,
        *,
        now_mono: float | None = None,
    ) -> dict[str, Any] | None:
        if getattr(self.config, "persistent_worker", True):
            return self._invoke_parser_worker(conversation_id, app_data_dir=app_data_dir, now_mono=now_mono)
        return self._invoke_parser_oneshot(conversation_id, app_data_dir=app_data_dir)

    def poll(self, *, force: bool = False, now_mono: float | None = None) -> AiContextState | None:
        """Check for session changes and parse only when mtime changed or periodic reparse expires."""
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        self._maybe_reap_idle_worker(now_m)
        if not force and now_m < self._backoff_until:
            return None

        scanned = self._scan_latest_session(now_mono=now_m, force_full=force)
        if scanned is None:
            return None

        conv_id, app_data_dir, stamp = scanned
        same_stamp = (
            conv_id == self._last_conv_id
            and app_data_dir == self._last_app_data_dir
            and stamp == self._last_stamp
        )
        if same_stamp and not force:
            if self._last_status != "running":
                self._maybe_reap_idle_worker(now_m)
                return None
            reparse_sec = max(3.0, float(getattr(self.config, "running_reparse_interval_sec", 30.0) or 30.0))
            if (
                self._last_state is not None
                and (now_m - self._last_parse_mono) < reparse_sec
            ):
                delta_ms = max(0.0, (now_m - self._last_tick_mono) * 1000.0)
                self._last_tick_mono = now_m
                st = self._last_state
                ticked = replace(
                    st,
                    elapsed_ms=None if st.elapsed_ms is None else st.elapsed_ms + delta_ms,
                    phase_elapsed_ms=None if st.phase_elapsed_ms is None else st.phase_elapsed_ms + delta_ms,
                    silent_ms=None if st.silent_ms is None else st.silent_ms + delta_ms,
                    updated_at=now_m,
                )
                self._last_state = ticked
                return ticked

        payload = self._invoke_parser(conv_id, app_data_dir=app_data_dir, now_mono=now_m)
        if payload is None:
            self._record_failure(now_m)
            return None

        self._fail_streak = 0
        self._backoff_until = 0.0
        self._last_error = ""
        self._last_success_at = now_m
        state = parse_session_payload(payload, updated_at=now_m)
        if state.task_title:
            state.task_title = self._translate_cache.translate_text(state.task_title)
        if state.tasks:
            state.tasks = [
                AiTaskItem(
                    title=self._translate_cache.translate_text(t.title),
                    status=t.status,
                )
                for t in state.tasks
            ]
        self._last_conv_id = conv_id
        self._last_app_data_dir = app_data_dir
        self._last_stamp = stamp
        self._last_status = state.status
        self._last_state = state
        self._last_parse_mono = now_m
        self._last_tick_mono = now_m
        return state
