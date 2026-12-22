"""Zero-token incremental JSONL collector for local Codex CLI/Desktop rollout logs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any

from .dsh_context import decode_jsonl_lines, resolve_git_branch, summarize_tool_args
from ..renderer.config import CodexHudConfig
from ..state import AiActivityItem, AiContextCategory, AiContextState

_LOGGER = logging.getLogger(__name__)

_TOOL_TYPES = frozenset({"function_call", "custom_tool_call", "web_search_call", "local_shell_call"})
_ROLLOUT_ID_RE = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$",
    re.IGNORECASE,
)
_BUCKET_META: tuple[tuple[str, str, str], ...] = (
    ("对话消息", "#7DD3FC", "用户消息"),
    ("工具结果", "#A78BFA", "工具结果"),
    ("系统提示词", "#7C93C9", "系统提示词"),
    ("其他输入", "#C4B5FD", "其他输入"),
)


def _to_nonneg_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        if value >= 0 and value == value and abs(value) != float("inf"):
            return int(round(value))
    return None


def _to_pos_int(value: Any) -> int | None:
    val = _to_nonneg_int(value)
    return val if (val is not None and val > 0) else None


def _parse_iso_ms(value: Any) -> int:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value <= 0:
            return 0
        # Seconds vs milliseconds heuristic
        return int(round(value * 1000.0)) if value < 1e12 else int(round(value))
    if not isinstance(value, str) or not value.strip():
        return 0
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        return int(round(datetime.fromisoformat(raw).timestamp() * 1000.0))
    except ValueError:
        return 0


def _utf8_bytes(text: str) -> int:
    return len(text.encode("utf-8"))


def _text_bytes(content: Any) -> int:
    if isinstance(content, str):
        return _utf8_bytes(content)
    if not isinstance(content, list):
        return 0
    total = 0
    for part in content:
        if isinstance(part, str):
            total += _utf8_bytes(part)
        elif isinstance(part, dict):
            txt = part.get("text")
            if isinstance(txt, str):
                total += _utf8_bytes(txt)
    return total


def _first_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list) and content:
        first = content[0]
        if isinstance(first, str):
            return first
        if isinstance(first, dict) and isinstance(first.get("text"), str):
            return first["text"]
    return ""


def _hash_text(text: str) -> tuple[int, str]:
    raw = text.encode("utf-8")
    return len(raw), hashlib.sha256(raw).hexdigest()


def _input_weights() -> dict[str, int]:
    return {"系统提示词": 0, "用户消息": 0, "工具结果": 0, "其他输入": 0}


def format_codex_model_badge(model: str) -> str:
    """Format a Codex model name into a compact HUD badge (max 16 chars)."""
    raw = str(model or "").strip()
    if not raw:
        return "Codex"
    m_gpt = re.match(r"^gpt-([0-9]+(?:\.[0-9]+)?)-([a-z0-9.\-]+)$", raw, flags=re.IGNORECASE)
    if m_gpt:
        ver, tail = m_gpt.group(1), m_gpt.group(2)
        parts = [p[:1].upper() + p[1:] if p else p for p in tail.split("-")]
        badge = f"GPT-{ver} {' '.join(parts)}"
        return badge[:16].strip()
    if raw.lower().startswith("gpt-"):
        return ("GPT-" + raw[4:])[:16].strip()
    return raw[:16].strip()


def detect_codex_workspace(cwd: str, git_branch: str = "") -> tuple[str, str, bool, str]:
    """Derive `(repo_name, repo_label, is_bot, bot_name)` from Codex `cwd`."""
    norm_cwd = str(cwd or "").replace("\\", "/").strip()
    m_bot = re.search(r"/\.orca/bots/([^/]+)(?:/|$)", norm_cwd)
    if m_bot:
        bot_name = m_bot.group(1).strip()
        return bot_name, f"Bot · {bot_name}", True, bot_name
    repo_name = Path(norm_cwd).name if norm_cwd else ""
    branch = str(git_branch or "").strip() or (resolve_git_branch(cwd) if cwd else "")
    if repo_name and branch:
        return repo_name, f"{repo_name} · {branch}", False, ""
    return repo_name, (repo_name or branch or "Codex"), False, ""


def estimate_input_buckets(
    weights: dict[str, int],
    prompt_tokens: int,
    *,
    max_tokens: int,
    used_tokens: int,
) -> list[AiContextCategory]:
    """Proportionally allocate `prompt_tokens` into 4 HUD categories without mutating `weights`."""
    if prompt_tokens <= 0:
        return []
    copied = {
        "用户消息": max(0, int(weights.get("用户消息", 0))),
        "工具结果": max(0, int(weights.get("工具结果", 0))),
        "系统提示词": max(0, int(weights.get("系统提示词", 0))),
        "其他输入": max(0, int(weights.get("其他输入", 0))),
    }
    raw_sum = sum(copied.values())
    if raw_sum <= 0:
        return []
    min_weight = prompt_tokens * 4
    if min_weight > raw_sum:
        copied["其他输入"] += min_weight - raw_sum
    denom_w = float(max(raw_sum, min_weight))

    # Cumulative rounding guarantees bucket sum equals prompt_tokens exactly.
    order = ("用户消息", "工具结果", "系统提示词", "其他输入")
    allocated: dict[str, int] = {}
    cum = 0.0
    assigned = 0
    for key in order:
        cum += copied[key]
        end = int(round(prompt_tokens * cum / denom_w))
        allocated[key] = max(0, end - assigned)
        assigned = end

    pct_denom = float(max_tokens if max_tokens > 0 else max(used_tokens, 1))
    result: list[AiContextCategory] = []
    for label, color, weight_key in _BUCKET_META:
        tok = allocated[weight_key]
        pct = round(tok / pct_denom * 100.0, 1) if tok > 0 else 0.0
        result.append(AiContextCategory(label=label, tokens=tok, percent=pct, color=color))
    result.sort(key=lambda c: c.tokens, reverse=True)
    return result


def _extract_quoted_literal(text: str, start: int = 0) -> tuple[str, int] | None:
    """Extract the first JS string/template literal starting at or after `start`."""
    n = len(text)
    i = start
    while i < n and text[i] not in ("`", "'", '"'):
        i += 1
    if i >= n:
        return None
    quote = text[i]
    i += 1
    buf: list[str] = []
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "n":
                buf.append("\n")
            elif nxt == "t":
                buf.append("\t")
            elif nxt == "r":
                buf.append("\r")
            else:
                buf.append(nxt)
            i += 2
            continue
        if ch == quote:
            return "".join(buf), i + 1
        buf.append(ch)
        i += 1
    return "".join(buf), n


def _extract_all_cmd_strings(text: str) -> list[str]:
    cmds: list[str] = []
    for m in re.finditer(r"cmd\s*:\s*", text):
        lit = _extract_quoted_literal(text, m.end())
        if lit and lit[0].strip():
            cmds.append(lit[0].strip())
    return cmds


def _split_shell_segments(cmd: str) -> list[str]:
    """Split a shell command on top-level `;` or `&&` outside quotes."""
    parts: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if ch == "\\" and quote != "'" and i + 1 < n:
            buf.append(ch)
            buf.append(cmd[i + 1])
            i += 2
            continue
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == ";":
            seg = "".join(buf).strip()
            if seg:
                parts.append(seg)
            buf.clear()
            i += 1
            continue
        if ch == "&" and i + 1 < n and cmd[i + 1] == "&":
            seg = "".join(buf).strip()
            if seg:
                parts.append(seg)
            buf.clear()
            i += 2
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _shorten_path_token(tok: str) -> str:
    stripped = tok.strip("'\"")
    if "/" not in stripped or stripped.startswith(("http://", "https://")):
        return tok
    if stripped.startswith("./") or stripped.startswith("/") or stripped.startswith("~") or stripped.startswith("$"):
        base = stripped.rstrip("/").rsplit("/", 1)[-1]
        return base or tok
    # Relative multi-segment path like src/turing_screen/app.py
    if re.search(r"\.[A-Za-z0-9]{1,8}$", stripped):
        return stripped.rsplit("/", 1)[-1]
    return tok


def _clean_shell_segment(seg: str) -> str:
    s = seg.strip()
    # Replace heredoc bodies with marker so display stays single-line
    s = re.split(r"<<['\"]?\w+['\"]?", s, maxsplit=1)[0].strip()
    # Normalize known dynamic placeholders
    s = re.sub(r'"?\$ORCA_CLI_COMMAND"?', "orca", s)
    s = re.sub(r"\$\{load\([^)]*\)\}/[^\s]*?/bin/([A-Za-z0-9._-]+)", r"\1", s)
    s = re.sub(r"\$\{load\([^)]*\)\}(?:/[^\s]*)?", lambda m: _shorten_path_token(m.group(0)), s)
    # Strip trailing redirections and common truncation pipes
    s = re.sub(r"\s*\|\s*(?:head|tail)(?:\s+-n?\s*\d+)?\s*$", "", s)
    s = re.sub(r"\s*(?:2>&1|1>&2|>/dev/null|2>/dev/null)\s*$", "", s)
    # Strip leading env var assignments like FOO="bar" cmd ...
    while True:
        m = re.match(r"""^[A-Za-z_][A-Za-z0-9_]*=(?:"[^"]*"|'[^']*'|\S+)\s+(.*)$""", s)
        if not m:
            break
        s = m.group(1).strip()
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _summarize_shell_command(raw_cmd: str) -> tuple[str, str]:
    """Turn a raw shell command (possibly compound) into prefix-free human summary `(summary, '')`."""
    first_line = str(raw_cmd or "").strip()
    if not first_line:
        return ("执行命令", "")
    # Keep first line if multiline unless compound statements are on line 1
    segments = _split_shell_segments(first_line.splitlines()[0] if "\n" in first_line and "&&" not in first_line.splitlines()[0] and ";" not in first_line.splitlines()[0] else first_line)
    meaningful: list[str] = []
    for seg in segments:
        cleaned = _clean_shell_segment(seg)
        if not cleaned:
            continue
        # Drop pure env assignments (VAR=...) and bare `cd ...`
        if re.match(r"""^[A-Za-z_][A-Za-z0-9_]*=(?:"[^"]*"|'[^']*'|\S+)$""", cleaned):
            continue
        if re.match(r"^cd\s+\S+$", cleaned):
            continue
        meaningful.append(cleaned)
    if not meaningful:
        return (first_line.splitlines()[0][:120], "")

    primary = meaningful[0]
    extra = len(meaningful) - 1
    suffix = f" +{extra}" if extra > 0 else ""

    # 1. sed -n '397,425p' path/to/file.ts
    m_sed = re.match(r"""^sed\s+-n\s+['"]?(\d+(?:,\d+)?)p(?:;[^'"]*)?['"]?\s+(\S+)""", primary)
    if m_sed:
        rng = m_sed.group(1).replace(",", "–")
        fname = _shorten_path_token(m_sed.group(2))
        return (f"研读 {fname} {rng}{suffix}"[:120], "")

    # 2. cat / head / tail <file>
    m_read = re.match(r"^(?:cat|head|tail)(?:\s+-\S+(?:\s+\d+)?)*\s+(\S+)", primary)
    if m_read and not m_read.group(1).startswith("|"):
        fname = _shorten_path_token(m_read.group(1))
        return (f"研读 {fname}{suffix}"[:120], "")

    # 3. rg / grep search
    if re.match(r"^(?:rg|grep)\b", primary):
        tokens = primary.split()
        pat = ""
        skip_next = False
        for tok in tokens[1:]:
            if skip_next:
                skip_next = False
                continue
            if tok in ("-e", "-g", "-m", "-A", "-B", "-C", "--glob", "--max-count"):
                if tok == "-e":
                    skip_next = False
                    continue
                skip_next = True
                continue
            if tok.startswith("-"):
                continue
            pat = tok.strip("'\"")
            break
        if pat:
            return (f'检索 "{pat}"{suffix}'[:120], "")
        return (f"检索 {primary}{suffix}"[:120], "")

    # 4. General shell command: shorten path tokens
    compact_toks = [_shorten_path_token(t) for t in primary.split()]
    compact = " ".join(compact_toks)
    return (f"{compact}{suffix}"[:120], "")


def _summarize_apply_patch(text: str) -> tuple[str, str]:
    files: list[str] = []
    for m in re.finditer(r"\*\*\*\s+(?:Update|Add|Delete)\s+File:\s*([^\r\n`]+)", text):
        fp = m.group(1).strip().replace("\\", "/")
        if fp:
            files.append(fp.rsplit("/", 1)[-1])
    if len(files) > 1:
        return (f"修改 {len(files)} 个文件", "")
    if len(files) == 1:
        added = sum(
            1
            for ln in text.splitlines()
            if ln.startswith("+") and not ln.startswith("+++")
        )
        summary = f"修改 {files[0]} +{added}" if added > 0 else f"修改 {files[0]}"
        return (summary[:120], "")
    return ("修改补丁", "")


def _summarize_codex_tool(item: dict[str, Any]) -> tuple[str, str]:
    item_type = str(item.get("type") or "")
    name = str(item.get("name") or item_type or "tool").strip()
    raw_args = item.get("arguments")
    if raw_args is None:
        raw_args = item.get("input")

    if item_type == "web_search_call":
        action = item.get("action")
        q = str(action.get("query") or "") if isinstance(action, dict) else ""
        return (f'联网 "{q}"'[:120], "") if q else ("联网检索", "")

    if item_type == "local_shell_call":
        action = item.get("action")
        cmd = action.get("command") if isinstance(action, dict) else None
        cmd_str = " ".join(str(x) for x in cmd) if isinstance(cmd, list) else str(cmd or "")
        return _summarize_shell_command(cmd_str)

    if isinstance(raw_args, str) and raw_args.strip():
        text = raw_args.strip()
        if text.startswith("{") and text.endswith("}"):
            try:
                parsed_args = json.loads(text)
            except (json.JSONDecodeError, ValueError):
                parsed_args = None
            if isinstance(parsed_args, dict):
                raw_args = parsed_args

    if isinstance(raw_args, str) and raw_args.strip():
        text = raw_args.strip()
        if "tools.apply_patch" in text or "*** Begin Patch" in text:
            return _summarize_apply_patch(text)
        if "tools.web__run" in text:
            m_q = re.search(r"""q\s*:\s*['"]([^'"]+)['"]""", text)
            if m_q:
                return (f'联网 "{m_q.group(1)}"'[:120], "")
            m_ref = re.search(r"""ref_id\s*:\s*['"]([^'"]+)['"]""", text)
            if m_ref:
                ref = re.sub(r"^https?://", "", m_ref.group(1)).rstrip("/")
                return (f"联网 {ref}"[:120], "")
        cmds = _extract_all_cmd_strings(text)
        if cmds:
            lbl, _ = _summarize_shell_command(cmds[0])
            if len(cmds) > 1 and not re.search(r"\+\d+$", lbl):
                lbl = f"{lbl} +{len(cmds) - 1}"
            return (lbl[:120], "")
        m_eval = re.search(r"eval\s*\(\s*load\([^)]*\)\s*\)\s*\(", text)
        if m_eval:
            lit = _extract_quoted_literal(text, m_eval.end())
            if lit and lit[0].strip():
                return _summarize_shell_command(lit[0])
        if name in ("exec", "bash", "shell", "exec_command"):
            if "write_stdin" in text and len(text) < 120:
                return ("write_stdin", "")
            return _summarize_shell_command(text)
        detail = summarize_tool_args(name, text)
        return (f"{name} {detail}"[:120], "") if detail else (name[:40], "")

    if isinstance(raw_args, dict):
        if name in ("exec", "bash", "shell", "exec_command"):
            cmd = raw_args.get("cmd") or raw_args.get("command") or ""
            if isinstance(cmd, list):
                cmd = " ".join(str(x) for x in cmd)
            return _summarize_shell_command(str(cmd))
        detail = summarize_tool_args(name, raw_args)
        return (f"{name} {detail}"[:120], "") if detail else (name[:40], "")

    return (name[:40], "")


def _extract_codex_output_failure(output: Any) -> tuple[bool, int | None]:
    """Detect non-zero exit codes or script failures from Codex `_call_output` payloads."""
    if isinstance(output, dict):
        raw_code = output.get("exit_code")
        if raw_code is None and isinstance(output.get("metadata"), dict):
            raw_code = output["metadata"].get("exit_code")
        if isinstance(raw_code, int) and not isinstance(raw_code, bool):
            return (True, raw_code) if raw_code != 0 else (False, None)

    blocks: list[str] = []
    if isinstance(output, str):
        blocks.append(output)
    elif isinstance(output, list):
        for entry in output:
            if isinstance(entry, str):
                blocks.append(entry)
            elif isinstance(entry, dict):
                txt = entry.get("text")
                if isinstance(txt, str):
                    blocks.append(txt)

    script_failed = False
    for blk in blocks:
        stripped = blk.strip()
        if not stripped:
            continue
        non_empty = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
        if non_empty and non_empty[0].lower().startswith("script failed"):
            script_failed = True
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
            except (json.JSONDecodeError, ValueError):
                parsed = None
            if isinstance(parsed, dict):
                raw_code = parsed.get("exit_code")
                if raw_code is None and isinstance(parsed.get("metadata"), dict):
                    raw_code = parsed["metadata"].get("exit_code")
                if isinstance(raw_code, int) and not isinstance(raw_code, bool):
                    return (True, raw_code) if raw_code != 0 else (False, None)
            continue
        for ln in non_empty[:5]:
            m_exit = re.match(r"^(?:Process exited with code|Exit code:?)\s*(-?\d+)\b", ln, flags=re.IGNORECASE)
            if m_exit:
                code = int(m_exit.group(1))
                if code != 0:
                    return (True, code)

    if script_failed:
        return (True, None)
    return (False, None)


@dataclass(slots=True)
class _PendingCodexTool:
    call_id: str
    label: str
    detail: str
    start_ms: int


@dataclass(slots=True)
class _CodexActivityEntry:
    call_id: str
    item: AiActivityItem


class CodexSessionFolder:
    """Incremental folder over one Codex `rollout-*.jsonl` event stream."""

    def __init__(self, *, fallback_id: str = "") -> None:
        self.session_id: str = fallback_id
        self.cwd: str = ""
        self.git_branch: str = ""
        self.repo_name: str = ""
        self.repo_label: str = "Codex"
        self.is_bot: bool = False
        self.bot_name: str = ""
        self.model: str = ""
        self.task_title: str = ""

        self.starts: int = 0
        self.user_messages: int = 0
        self.current_turn: int = 0
        self.turn_open: bool = False
        self.turn_start_ms: int | None = None
        self.turn_end_ms: int | None = None
        self.phase: str = ""
        self.phase_detail: str = ""
        self.phase_since_ms: int | None = None
        self.last_event_time_ms: int = 0

        self.pending_compact: str | None = None
        self.compaction_count: int = 0
        self.window_size: int = 0
        self.base_instructions_bytes: int = 0
        self.base_instructions_hash: str = ""
        self.weights: dict[str, int] = _input_weights()
        self.latest_input: dict[str, int] = _input_weights()
        self.request_input: dict[str, int] | None = None
        self.new_request: bool = True

        self.usage_available: bool = False
        self.used_tokens: int = 0
        self.prompt_tokens: int = 0
        self.output_tokens: int = 0
        self.cached_tokens: int | None = None
        self.total_input_tokens: int = 0
        self.total_cached_tokens: int = 0
        self.total_output_tokens: int = 0
        self.total_reasoning_tokens: int = 0
        self.request_count: int = 0
        self.tool_count: int = 0
        self.turn_context_map: dict[int, int] = {}

        self.pending_tools: dict[str, _PendingCodexTool] = {}
        self.activity_entries: list[_CodexActivityEntry] = []
        self.completed_turn_ms: float = 0.0
        self.completed_tool_ms: float = 0.0
        self._tool_busy_since_ms: int | None = None

    def _refresh_workspace(self) -> None:
        repo_name, repo_label, is_bot, bot_name = detect_codex_workspace(self.cwd, self.git_branch)
        self.repo_name = repo_name
        self.repo_label = repo_label
        self.is_bot = is_bot
        self.bot_name = bot_name

    def _count_input(self, item: dict[str, Any], *, history: bool = False, line_bytes: int | None = None) -> None:
        item_type = item.get("type")
        if item_type == "message":
            content = item.get("content")
            total_bytes = _text_bytes(content)
            first = _first_text(content)
            role = item.get("role")
            if role in ("system", "developer"):
                if first and self.base_instructions_hash:
                    first_len, first_hash = _hash_text(first)
                    if first_len == self.base_instructions_bytes and first_hash == self.base_instructions_hash:
                        self.weights["系统提示词"] += max(0, total_bytes - first_len)
                        return
                self.weights["系统提示词"] += total_bytes
            elif role == "user":
                if first.startswith("<environment_context>"):
                    self.weights["其他输入"] += total_bytes
                else:
                    self.weights["用户消息"] += total_bytes
                    if not history:
                        self.user_messages += 1
                        if not self.task_title and first.strip():
                            self.task_title = first.strip().splitlines()[0][:60]
            else:
                self.weights["其他输入"] += total_bytes
        elif item_type == "additional_tools":
            if line_bytes is not None:
                self.weights["其他输入"] += line_bytes
            else:
                self.weights["其他输入"] += _utf8_bytes(json.dumps(item, ensure_ascii=False))
        elif isinstance(item_type, str) and item_type in _TOOL_TYPES:
            raw_arg = item.get("arguments")
            if raw_arg is None:
                raw_arg = item.get("input")
            self.weights["其他输入"] += _text_bytes(raw_arg)
        elif isinstance(item_type, str) and item_type.endswith("_call_output"):
            self.weights["工具结果"] += _text_bytes(item.get("output"))

    def _record_tool_call(self, item: dict[str, Any], ev_ms: int) -> None:
        call_id = str(item.get("call_id") or item.get("id") or f"call-{self.tool_count}").strip()
        label, detail = _summarize_codex_tool(item)
        if not self.pending_tools and ev_ms > 0:
            self._tool_busy_since_ms = ev_ms
        self.pending_tools[call_id] = _PendingCodexTool(
            call_id=call_id, label=label, detail=detail, start_ms=ev_ms
        )
        self.activity_entries.append(
            _CodexActivityEntry(
                call_id=call_id,
                item=AiActivityItem(label=label, detail=detail, status="running", duration_ms=None),
            )
        )
        if len(self.activity_entries) > 8:
            self.activity_entries = self.activity_entries[-8:]
        self.phase = "tool"
        self.phase_detail = f"{label} · {detail}" if detail else label
        if ev_ms > 0:
            self.phase_since_ms = ev_ms

    def _record_tool_output(self, item: dict[str, Any], ev_ms: int) -> None:
        call_id = str(item.get("call_id") or item.get("id") or "").strip()
        pending = self.pending_tools.pop(call_id, None) if call_id else None
        if not self.pending_tools and self._tool_busy_since_ms is not None and ev_ms >= self._tool_busy_since_ms:
            self.completed_tool_ms += float(ev_ms - self._tool_busy_since_ms)
            self._tool_busy_since_ms = None
        dur_ms: float | None = None
        if pending is not None and ev_ms > 0 and pending.start_ms > 0 and ev_ms >= pending.start_ms:
            dur_ms = float(ev_ms - pending.start_ms)
        failed, exit_code = _extract_codex_output_failure(item.get("output"))
        if call_id:
            for entry in reversed(self.activity_entries):
                if entry.call_id == call_id:
                    item_status = "failed" if failed else "complete"
                    item_label = entry.item.label
                    if failed and exit_code is not None and not item_label.startswith("exit "):
                        item_label = f"exit {exit_code} · {item_label}"
                    entry.item = AiActivityItem(
                        label=item_label,
                        detail=entry.item.detail,
                        status=item_status,
                        duration_ms=dur_ms,
                    )
                    break
        if self.turn_open and not self.pending_tools:
            self.phase = "thinking"
            self.phase_detail = ""
            if ev_ms > 0:
                self.phase_since_ms = ev_ms

    def feed_record(self, record: dict[str, Any], *, line_bytes: int | None = None) -> None:
        if not isinstance(record, dict):
            return
        payload = record.get("payload")
        if not isinstance(payload, dict):
            return
        ev_ms = _parse_iso_ms(record.get("timestamp"))
        if ev_ms > self.last_event_time_ms:
            self.last_event_time_ms = ev_ms

        rec_type = record.get("type")
        if rec_type == "session_meta":
            sid = str(payload.get("session_id") or payload.get("id") or "").strip()
            if sid:
                self.session_id = sid
            cwd = str(payload.get("cwd") or "").strip()
            if cwd:
                self.cwd = cwd
            git_info = payload.get("git")
            if isinstance(git_info, dict):
                br = str(git_info.get("branch") or "").strip()
                if br:
                    self.git_branch = br
            self._refresh_workspace()
            raw_bi = payload.get("base_instructions")
            instructions = raw_bi.get("text") if isinstance(raw_bi, dict) else raw_bi
            if isinstance(instructions, str):
                new_len, new_hash = _hash_text(instructions)
                self.weights["系统提示词"] = max(
                    0, self.weights["系统提示词"] + new_len - self.base_instructions_bytes
                )
                self.base_instructions_bytes = new_len
                self.base_instructions_hash = new_hash
            return

        if rec_type == "compacted" or (rec_type == "event_msg" and payload.get("type") == "context_compacted"):
            marker = "record" if rec_type == "compacted" else "event"
            is_pair = self.pending_compact is not None and self.pending_compact != marker
            if not is_pair:
                self.compaction_count += 1
            self.pending_compact = None if is_pair else marker
            if not is_pair or marker == "record":
                self.weights = _input_weights()
                self.weights["系统提示词"] = self.base_instructions_bytes
                repl = payload.get("replacement_history")
                if isinstance(repl, list):
                    for item in repl:
                        if isinstance(item, dict):
                            self._count_input(item, history=True)
                else:
                    msg = payload.get("message")
                    self.weights["其他输入"] = _text_bytes(msg)
            self.request_input = None
            self.new_request = True
            self.usage_available = False
            return

        if rec_type == "response_item":
            self.pending_compact = None
            item_type = str(payload.get("type") or "")
            is_tool_call = item_type in _TOOL_TYPES
            if is_tool_call:
                self.tool_count += 1
                if self.request_input is None:
                    self.request_input = dict(self.weights)
                self._record_tool_call(payload, ev_ms)
            elif item_type.endswith("_call_output"):
                self._record_tool_output(payload, ev_ms)
            elif payload.get("role") == "assistant":
                if self.request_input is None:
                    self.request_input = dict(self.weights)
                if self.turn_open and not self.pending_tools:
                    self.phase = "streaming"
                    self.phase_detail = ""
                    if ev_ms > 0:
                        self.phase_since_ms = ev_ms
            elif payload.get("role") == "user":
                self.new_request = True
            elif item_type == "reasoning" and self.turn_open and not self.pending_tools:
                self.phase = "thinking"
                if ev_ms > 0 and self.phase_since_ms is None:
                    self.phase_since_ms = ev_ms
            extra_bytes = line_bytes if item_type == "additional_tools" else None
            self._count_input(payload, history=False, line_bytes=extra_bytes)
            return

        if rec_type in ("turn_context", "token_usage_record"):
            mod = payload.get("model")
            if isinstance(mod, str) and mod.strip():
                self.model = mod.strip()
            if rec_type == "turn_context":
                cwd = str(payload.get("cwd") or "").strip()
                if cwd and not self.cwd:
                    self.cwd = cwd
                    self._refresh_workspace()
                if not isinstance(payload.get("usage"), dict):
                    return

        if rec_type == "event_msg":
            ev_type = payload.get("type")
            if ev_type == "task_started":
                started_at_ms = _parse_iso_ms(payload.get("started_at")) or ev_ms
                if self.turn_open and self.turn_start_ms and started_at_ms and started_at_ms >= self.turn_start_ms:
                    self.completed_turn_ms += float(started_at_ms - self.turn_start_ms)
                if not self.pending_tools:
                    self._tool_busy_since_ms = None
                self.starts += 1
                self.current_turn = self.starts
                self.turn_open = True
                self.turn_start_ms = started_at_ms or self.turn_start_ms
                self.turn_end_ms = None
                self.phase = "thinking"
                self.phase_detail = ""
                self.phase_since_ms = started_at_ms or None
                self.new_request = True
                ws = _to_pos_int(payload.get("model_context_window"))
                if ws is not None:
                    self.window_size = ws
                return
            if ev_type in ("task_complete", "turn_aborted", "task_aborted"):
                if self._tool_busy_since_ms is not None and ev_ms > self._tool_busy_since_ms:
                    self.completed_tool_ms += float(ev_ms - self._tool_busy_since_ms)
                self._tool_busy_since_ms = None
                if self.turn_open and self.turn_start_ms and ev_ms >= self.turn_start_ms:
                    self.completed_turn_ms += float(ev_ms - self.turn_start_ms)
                self.turn_open = False
                self.turn_end_ms = ev_ms or self.turn_end_ms
                self.pending_tools.clear()
                self.phase = ""
                self.phase_detail = ""
                self.phase_since_ms = None
                return

        info = payload.get("info") if (rec_type == "event_msg" and payload.get("type") == "token_count") else None
        last = (
            info.get("last_token_usage")
            if isinstance(info, dict) and isinstance(info.get("last_token_usage"), dict)
            else (payload.get("usage") if rec_type == "token_usage_record" and isinstance(payload.get("usage"), dict) else None)
        )
        if not isinstance(last, dict):
            return

        if isinstance(info, dict):
            ws = _to_pos_int(info.get("model_context_window"))
            if ws is not None:
                self.window_size = ws

        prompt = _to_nonneg_int(last.get("input_tokens")) or 0
        completion = _to_nonneg_int(last.get("output_tokens")) or 0
        reasoning = _to_nonneg_int(last.get("reasoning_output_tokens")) or 0
        total = _to_pos_int(last.get("total_tokens")) or (prompt + completion)
        if total <= 0:
            return

        self.pending_compact = None
        duplicate = (
            isinstance(info, dict)
            and not self.new_request
            and self.request_input is None
            and prompt == self.prompt_tokens
            and completion == self.output_tokens
            and total == self.used_tokens
        )
        self.new_request = False
        raw_cache = _to_nonneg_int(last.get("cached_input_tokens"))
        valid_cache = raw_cache if (raw_cache is not None and raw_cache <= prompt) else None

        if not duplicate:
            self.latest_input = dict(self.request_input if self.request_input is not None else self.weights)
            self.request_input = None
            self.request_count += 1
            self.total_input_tokens += prompt
            if valid_cache is not None:
                self.total_cached_tokens += valid_cache
            self.total_output_tokens += completion
            self.total_reasoning_tokens += reasoning
            self.cached_tokens = valid_cache
        elif valid_cache is not None:
            self.cached_tokens = valid_cache

        self.prompt_tokens = prompt
        self.output_tokens = completion
        self.used_tokens = total
        self.usage_available = True
        turn_idx = max(1, self.current_turn or self.user_messages or 1)
        self.turn_context_map[turn_idx] = total

    def build_snapshot(
        self,
        *,
        now_wall_ms: float | None = None,
        now_mono: float | None = None,
        stale_running_sec: float = 180.0,
    ) -> AiContextState:
        wall_ms = time.time() * 1000.0 if now_wall_ms is None else float(now_wall_ms)
        mono_s = time.monotonic() if now_mono is None else float(now_mono)
        turn_count = self.starts or self.user_messages

        stale_ms = max(15.0, float(stale_running_sec)) * 1000.0
        is_running = (
            self.turn_open
            and self.last_event_time_ms > 0
            and (wall_ms - float(self.last_event_time_ms)) <= stale_ms
        )
        if is_running:
            status = "running"
        elif turn_count > 0 or self.usage_available:
            status = "complete"
        else:
            status = "idle"

        max_tokens = self.window_size if self.usage_available else 0
        used_tokens = self.used_tokens if self.usage_available else 0
        used_pct = round(used_tokens / max_tokens * 100.0, 1) if (max_tokens > 0 and used_tokens > 0) else (0.0 if max_tokens > 0 else None)

        categories = (
            estimate_input_buckets(
                self.latest_input,
                self.prompt_tokens,
                max_tokens=max_tokens,
                used_tokens=used_tokens,
            )
            if self.usage_available
            else []
        )

        cache_hit: float | None = None
        if self.total_input_tokens > 0 and self.cached_tokens is not None:
            cache_hit = round(self.total_cached_tokens / self.total_input_tokens * 100.0, 1)
        latest_cache: float | None = None
        if self.prompt_tokens > 0 and self.cached_tokens is not None:
            latest_cache = round(self.cached_tokens / self.prompt_tokens * 100.0, 1)

        thinking_ratio: float | None = None
        if self.total_output_tokens > 0 and self.total_reasoning_tokens > 0:
            thinking_ratio = round(
                min(100.0, self.total_reasoning_tokens / self.total_output_tokens * 100.0), 1
            )

        elapsed_ms: float | None = None
        if self.turn_start_ms:
            end_ref = wall_ms if status == "running" else float(self.turn_end_ms or self.last_event_time_ms or wall_ms)
            elapsed_ms = max(0.0, end_ref - float(self.turn_start_ms))

        phase_elapsed_ms: float | None = None
        silent_ms: float | None = None
        if status == "running":
            if self.phase_since_ms:
                phase_elapsed_ms = max(0.0, wall_ms - float(self.phase_since_ms))
            if self.last_event_time_ms > 0:
                silent_ms = max(0.0, wall_ms - float(self.last_event_time_ms))

        live_tool_ms = (
            max(0.0, wall_ms - float(self._tool_busy_since_ms))
            if (status == "running" and self._tool_busy_since_ms)
            else 0.0
        )
        tool_ms = self.completed_tool_ms + live_tool_ms
        live_turn_ms = (
            max(0.0, wall_ms - float(self.turn_start_ms))
            if (status == "running" and self.turn_start_ms)
            else 0.0
        )
        total_ms = self.completed_turn_ms + live_turn_ms
        llm_ms = max(0.0, total_ms - tool_ms)

        ctx_hist = [self.turn_context_map[k] for k in sorted(self.turn_context_map) if self.turn_context_map[k] > 0][-24:]
        recent_activity = [entry.item for entry in self.activity_entries[-4:]]

        return AiContextState(
            conversation_id=self.session_id,
            repo_label=self.repo_label or "Codex",
            model_badge=format_codex_model_badge(self.model),
            used_tokens=used_tokens,
            max_tokens=max_tokens,
            used_percent=used_pct,
            categories=categories,
            cache_hit_percent=cache_hit,
            latest_cache_hit_percent=latest_cache,
            latest_tps=None,
            avg_ttft_ms=None,
            thinking_ratio_percent=thinking_ratio,
            request_count=self.request_count,
            tool_count=self.tool_count,
            turn_count=turn_count,
            context_history=ctx_hist,
            status=status,
            phase=self.phase if status == "running" else "",
            phase_detail=self.phase_detail if status == "running" else "",
            elapsed_ms=elapsed_ms,
            phase_elapsed_ms=phase_elapsed_ms,
            recent_activity=recent_activity,
            silent_ms=silent_ms,
            task_title=self.task_title,
            updated_at=mono_s,
            source="codex",
            is_bot=self.is_bot,
            bot_name=self.bot_name,
            compaction_count=self.compaction_count,
            last_event_time_ms=self.last_event_time_ms,
            llm_ms=llm_ms,
            tool_ms=tool_ms,
            total_cache_read_tokens=self.total_cached_tokens,
        )


@dataclass
class _CodexFoldEntry:
    ino: int
    byte_offset: int
    file_size: int
    mtime_ns: int
    folder: CodexSessionFolder


class CodexContextCollector:
    """Zero-token incremental JSONL collector for local Codex rollout sessions."""

    _MAX_CANDIDATES = 8

    def __init__(self, config: CodexHudConfig) -> None:
        self.config = config
        self._cache: dict[Path, _CodexFoldEntry] = {}
        self._fail_streak: int = 0
        self._backoff_until: float = 0.0
        self._last_error: str = ""
        self._last_success_at: float = 0.0
        self._warned_reason: str = ""
        self._last_poll_sig: tuple[Any, ...] | None = None
        self._last_running_nonbot_id: str = ""
        self._last_dir_mtimes: dict[Path, int] = {}
        self._last_candidates_meta: list[Path] = []
        self._last_full_scan_mono: float = 0.0
        self._full_scan_interval_sec: float = 15.0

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
    def sessions_dir(self) -> Path:
        return Path(os.path.expanduser(self.config.sessions_dir))

    def _warn_once(self, reason_key: str, message: str) -> None:
        if self._warned_reason != reason_key:
            self._warned_reason = reason_key
            _LOGGER.warning(message)

    def _record_failure(self, now_mono: float, err: str) -> None:
        self._fail_streak = min(self._fail_streak + 1, 6)
        delay = min(60.0, 5.0 * (2 ** (self._fail_streak - 1)))
        self._backoff_until = now_mono + delay
        self._last_error = err
        self._warn_once("codex_error", err)

    def _discover_candidate_files(
        self,
        *,
        now_mono: float | None = None,
        force_full: bool = False,
    ) -> list[tuple[Path, os.stat_result]]:
        root = self.sessions_dir
        if not root.is_dir():
            self._last_dir_mtimes = {}
            self._last_candidates_meta = []
            return []

        now_m = time.monotonic() if now_mono is None else float(now_mono)
        if (
            not force_full
            and self._last_candidates_meta
            and self._last_dir_mtimes
            and (now_m - self._last_full_scan_mono) < self._full_scan_interval_sec
        ):
            dirs_ok = True
            for dpath, prev_mtime in self._last_dir_mtimes.items():
                try:
                    if dpath.stat().st_mtime_ns != prev_mtime:
                        dirs_ok = False
                        break
                except OSError:
                    dirs_ok = False
                    break
            if dirs_ok:
                fast: list[tuple[Path, os.stat_result]] = []
                for fpath in self._last_candidates_meta:
                    try:
                        fast.append((fpath, fpath.stat(follow_symlinks=False)))
                    except OSError:
                        dirs_ok = False
                        break
                if dirs_ok:
                    fast.sort(key=lambda item: item[1].st_mtime_ns, reverse=True)
                    return fast[: self._MAX_CANDIDATES]

        lookback = max(1, int(getattr(self.config, "lookback_days", 3) or 3))
        dir_mtimes: dict[Path, int] = {}
        try:
            dir_mtimes[root] = root.stat().st_mtime_ns
        except OSError:
            return []

        date_dirs: list[Path] = []
        try:
            years = sorted(
                (Path(e.path) for e in os.scandir(root) if e.is_dir(follow_symlinks=False) and re.fullmatch(r"\d{4}", e.name)),
                key=lambda p: p.name,
                reverse=True,
            )
            for ydir in years:
                if len(date_dirs) >= lookback:
                    break
                try:
                    dir_mtimes[ydir] = ydir.stat().st_mtime_ns
                    months = sorted(
                        (Path(e.path) for e in os.scandir(ydir) if e.is_dir(follow_symlinks=False) and re.fullmatch(r"\d{2}", e.name)),
                        key=lambda p: p.name,
                        reverse=True,
                    )
                except OSError:
                    continue
                for mdir in months:
                    if len(date_dirs) >= lookback:
                        break
                    try:
                        dir_mtimes[mdir] = mdir.stat().st_mtime_ns
                        days = sorted(
                            (Path(e.path) for e in os.scandir(mdir) if e.is_dir(follow_symlinks=False) and re.fullmatch(r"\d{2}", e.name)),
                            key=lambda p: p.name,
                            reverse=True,
                        )
                    except OSError:
                        continue
                    for ddir in days:
                        date_dirs.append(ddir)
                        if len(date_dirs) >= lookback:
                            break
        except OSError:
            return []

        found: list[tuple[Path, os.stat_result]] = []
        for ddir in date_dirs:
            try:
                dir_mtimes[ddir] = ddir.stat().st_mtime_ns
                with os.scandir(ddir) as it:
                    for entry in it:
                        name = entry.name
                        if not (name.startswith("rollout-") and name.endswith(".jsonl")):
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        try:
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        found.append((Path(entry.path), st))
            except OSError:
                continue

        found.sort(key=lambda item: item[1].st_mtime_ns, reverse=True)
        picked = found[: self._MAX_CANDIDATES]
        self._last_dir_mtimes = dir_mtimes
        self._last_candidates_meta = [p for p, _ in picked]
        self._last_full_scan_mono = now_m
        return picked

    def _update_entry(self, path: Path, st: os.stat_result) -> CodexSessionFolder:
        prev = self._cache.get(path)
        reset = (
            prev is None
            or prev.ino != st.st_ino
            or st.st_size < prev.byte_offset
        )
        if reset:
            m = _ROLLOUT_ID_RE.search(path.name)
            folder = CodexSessionFolder(fallback_id=(m.group(1).lower() if m else path.stem))
            byte_offset = 0
        else:
            folder = prev.folder
            byte_offset = prev.byte_offset

        if st.st_size > byte_offset:
            with path.open("rb") as fh:
                fh.seek(byte_offset)
                tail = fh.read()
            decoded, consumed = decode_jsonl_lines(tail)
            if consumed > 0:
                for raw_line in decoded.splitlines():
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    try:
                        obj = json.loads(stripped.decode("utf-8", errors="replace"))
                    except json.JSONDecodeError:
                        continue
                    folder.feed_record(obj, line_bytes=len(raw_line))
                byte_offset += consumed

        self._cache[path] = _CodexFoldEntry(
            ino=st.st_ino,
            byte_offset=byte_offset,
            file_size=st.st_size,
            mtime_ns=st.st_mtime_ns,
            folder=folder,
        )
        return folder

    def _arbitrate(
        self,
        candidates: list[AiContextState],
        *,
        now_wall_ms: float,
        nonbot_review_hold_sec: float = 0.0,
    ) -> AiContextState | None:
        if not candidates:
            return None
        bot_mode = str(getattr(self.config, "bot_mode", "deprioritize") or "deprioritize").strip().lower()
        if bot_mode == "ignore":
            visible = [c for c in candidates if not c.is_bot]
        else:
            visible = list(candidates)
        if not visible:
            return None

        running_nonbots = [c for c in visible if c.status == "running" and not c.is_bot]
        if running_nonbots:
            newest_nb = max(running_nonbots, key=lambda c: (int(c.last_event_time_ms), int(c.used_tokens)))
            self._last_running_nonbot_id = newest_nb.conversation_id

        hold_ms = max(0.0, float(nonbot_review_hold_sec)) * 1000.0

        def _pick_key(c: AiContextState) -> tuple[int, int, int]:
            if c.status == "idle" and c.turn_count == 0 and c.used_tokens == 0:
                tier = -2
            elif bot_mode == "include":
                tier = 3 if c.status == "running" else 0
            elif bot_mode == "ignore":
                tier = 4 if c.status == "running" else 0
            else:
                if not c.is_bot:
                    if c.status == "running":
                        tier = 4
                    elif (
                        hold_ms > 0.0
                        and self._last_running_nonbot_id
                        and c.conversation_id == self._last_running_nonbot_id
                        and now_wall_ms > 0.0
                        and 0.0 <= (now_wall_ms - float(c.last_event_time_ms)) <= hold_ms
                    ):
                        tier = 3
                    else:
                        tier = 0
                else:
                    tier = 1 if c.status == "running" else -1
            return (tier, int(c.last_event_time_ms), int(c.used_tokens))

        winner = max(visible, key=_pick_key)
        if winner.status == "running" and not winner.is_bot:
            self._last_running_nonbot_id = winner.conversation_id
        return winner

    def poll(
        self,
        *,
        force: bool = False,
        now_mono: float | None = None,
        now_wall_ms: float | None = None,
        nonbot_review_hold_sec: float = 0.0,
    ) -> AiContextState | None:
        """Scan recent Codex rollouts, incrementally fold new lines, and return active session."""
        if not self.config.enabled:
            return None
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        if not force and now_m < self._backoff_until:
            return None

        candidates_meta = self._discover_candidate_files(now_mono=now_m, force_full=force)
        active_paths = {p for p, _ in candidates_meta}
        for stale_p in [k for k in self._cache if k not in active_paths]:
            del self._cache[stale_p]

        if not candidates_meta:
            self._fail_streak = 0
            self._backoff_until = 0.0
            self._last_error = ""
            self._warned_reason = ""
            self._last_success_at = now_m
            sig = ("", "idle", 0, 0, 0, 0, 0)
            if not force and self._last_poll_sig == sig:
                return None
            self._last_poll_sig = sig
            return AiContextState(source="codex", updated_at=now_m)

        wall_ms = time.time() * 1000.0 if now_wall_ms is None else float(now_wall_ms)
        bot_mode = str(getattr(self.config, "bot_mode", "deprioritize") or "deprioritize").strip().lower()
        snapshots: list[AiContextState] = []
        try:
            for path, st in candidates_meta:
                folder = self._update_entry(path, st)
                if bot_mode == "ignore" and folder.is_bot:
                    continue
                snapshots.append(
                    folder.build_snapshot(
                        now_wall_ms=wall_ms,
                        now_mono=now_m,
                        stale_running_sec=self.config.stale_running_sec,
                    )
                )
        except Exception as exc:
            self._record_failure(now_m, f"Codex collector failed: {exc}")
            return None

        self._fail_streak = 0
        self._backoff_until = 0.0
        self._last_error = ""
        self._warned_reason = ""
        self._last_success_at = now_m

        winner = self._arbitrate(
            snapshots,
            now_wall_ms=wall_ms,
            nonbot_review_hold_sec=nonbot_review_hold_sec,
        )
        if winner is None:
            sig = ("", "idle", 0, 0, 0, 0, 0)
            if not force and self._last_poll_sig == sig:
                return None
            self._last_poll_sig = sig
            return AiContextState(source="codex", updated_at=now_m)

        poll_sig = (
            winner.conversation_id,
            winner.status,
            winner.turn_count,
            winner.request_count,
            winner.tool_count,
            winner.used_tokens,
            winner.last_event_time_ms,
        )
        if not force and winner.status != "running" and poll_sig == self._last_poll_sig:
            return None
        self._last_poll_sig = poll_sig
        return winner
