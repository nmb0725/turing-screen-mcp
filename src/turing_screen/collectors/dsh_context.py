"""Zero-token local DeepSeek Harness (DSH) incremental session collector."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
import fnmatch
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any

from ..renderer.config import DshHudConfig
from ..state import (
    AiActivityItem,
    AiContextCategory,
    AiTaskItem,
    DshContextState,
    DshJobItem,
    DshStepItem,
    DshWaitingInfo,
)

_LOGGER = logging.getLogger(__name__)

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"

_LOCAL_PROVIDERS = frozenset({"omlx", "ollama", "lmstudio", "local", "vllm", "llama.cpp", "llamacpp"})

HIDDEN_BOT_ORIGINS = frozenset({"automation", "teammate", "system_mail", "external_bot"})

_TEAMMATE_MARKER_RE = re.compile(
    r'\[Orca:\s*this chat is\s+"[^"]+"\'s,\s*a teammate your owner shared you with\.',
    re.IGNORECASE,
)
_ENVELOPE_FROM_RE = re.compile(r"────\s*From:\s*(.+?)\s*────")
_OWNER_AGENT_PAYLOAD_RE = re.compile(r'"from"\s*:\s*"your owner\'s agent"')

try:
    from compression import zstd as _STDLIB_ZSTD  # type: ignore[import-not-found]
except ImportError:
    _STDLIB_ZSTD = None

try:
    import zstandard as _ZSTANDARD_MOD  # type: ignore[import-not-found]
except ImportError:
    _ZSTANDARD_MOD = None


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


def _estimate_content_tokens(content: Any) -> int:
    """Rough ~4-char/token heuristic for categorizing DSH message/tool/system sections."""
    if content is None:
        return 0
    if isinstance(content, str):
        return max(0, len(content) // 4)
    if isinstance(content, list):
        chars = 0
        for item in content:
            if isinstance(item, dict):
                txt = item.get("text")
                if isinstance(txt, str):
                    chars += len(txt)
                elif item.get("arguments") is not None:
                    chars += len(str(item.get("arguments")))
            elif isinstance(item, str):
                chars += len(item)
        return max(0, chars // 4)
    if isinstance(content, dict):
        if isinstance(content.get("content"), (str, list)):
            return _estimate_content_tokens(content.get("content"))
        if isinstance(content.get("text"), str):
            return max(0, len(content["text"]) // 4)
    return max(0, len(str(content)) // 4)


def _decode_zstd_cli(buf: bytes, *, zstd_path: str) -> tuple[bytes, int]:
    """Fallback decoder via external `zstd -dc`, tolerating an incomplete trailing frame."""
    try:
        proc = subprocess.run(
            [zstd_path or "zstd", "-dc"],
            input=buf,
            capture_output=True,
            timeout=5.0,
            check=False,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"zstd binary not found: {zstd_path!r}") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("zstd -dc timed out after 5s") from exc
    except OSError as exc:
        raise RuntimeError(f"Failed to invoke zstd binary: {exc}") from exc

    if proc.returncode == 0:
        return proc.stdout, len(buf)

    # Try trimming back at previous zstd frame magic boundaries (at most 6 attempts).
    search_end = len(buf)
    for _ in range(6):
        idx = buf.rfind(ZSTD_MAGIC, 0, search_end)
        if idx <= 0:
            break
        try:
            retry = subprocess.run(
                [zstd_path or "zstd", "-dc"],
                input=buf[:idx],
                capture_output=True,
                timeout=5.0,
                check=False,
            )
        except OSError:
            break
        if retry.returncode == 0:
            return retry.stdout, idx
        search_end = idx

    return b"", 0


def decode_zstd_frames(buf: bytes, *, zstd_path: str = "zstd") -> tuple[bytes, int]:
    """Decode complete concatenated Zstandard frames from `buf`.

    Returns `(decoded_bytes, consumed_byte_count)`. Incomplete trailing frames
    are left unconsumed without raising so active append-only files resume cleanly.
    """
    if not buf:
        return b"", 0

    if _STDLIB_ZSTD is not None:
        mv = memoryview(buf)
        pos = 0
        chunks: list[bytes] = []
        while pos < len(mv):
            dec = _STDLIB_ZSTD.ZstdDecompressor()
            try:
                out = dec.decompress(mv[pos:])
            except _STDLIB_ZSTD.ZstdError:
                break
            if not getattr(dec, "eof", False):
                break
            unused = len(getattr(dec, "unused_data", b""))
            consumed = len(mv) - pos - unused
            if consumed <= 0:
                break
            chunks.append(out)
            pos += consumed
        return b"".join(chunks), pos

    if _ZSTANDARD_MOD is not None:
        pos = 0
        chunks = []
        dctx = _ZSTANDARD_MOD.ZstdDecompressor()
        while pos < len(buf):
            next_magic = buf.find(ZSTD_MAGIC, pos + 4)
            end = next_magic if next_magic > pos else len(buf)
            # Walk potential magic offsets if payload bytes happen to match ZSTD_MAGIC.
            decoded_one = False
            while True:
                try:
                    out = dctx.decompress(buf[pos:end])
                except _ZSTANDARD_MOD.ZstdError:
                    if end < len(buf):
                        nxt = buf.find(ZSTD_MAGIC, end + 4)
                        end = nxt if nxt > end else len(buf)
                        continue
                    break
                chunks.append(out)
                pos = end
                decoded_one = True
                break
            if not decoded_one:
                break
        return b"".join(chunks), pos

    return _decode_zstd_cli(buf, zstd_path=zstd_path)


def decode_jsonl_lines(buf: bytes) -> tuple[bytes, int]:
    """Decode complete newline-terminated UTF-8 JSONL bytes without consuming a partial tail."""
    if not buf:
        return b"", 0
    nl = buf.rfind(b"\n")
    if nl < 0:
        return b"", 0
    return buf[: nl + 1], nl + 1


def format_dsh_model_badge(provider: str, model: str) -> tuple[str, bool]:
    """Format DSH `(provider, model)` into `(compact_badge, is_local_model)`."""
    prov = str(provider or "").strip().lower()
    raw_model = str(model or "").strip()
    is_local = prov in _LOCAL_PROVIDERS

    if not raw_model:
        if is_local:
            return f"{prov} 本地"[:16].strip(), True
        return "", False

    clean = re.sub(r"\s*\([^)]*\)\s*", " ", raw_model).strip()
    clean = re.sub(r"-(?:high|xhigh|medium|low|trial)$", "", clean, flags=re.IGNORECASE).strip()
    low = clean.lower()

    if low.startswith("deepseek-v4-"):
        tail = clean[len("deepseek-v4-") :].replace("-", " ").strip()
        badge = f"DS4 {tail[:1].upper()}{tail[1:]}" if tail else "DS4"
    elif low == "deepseek-flash":
        badge = "DS Flash"
    elif low in ("deepseek-reasoner", "deepseek-r1"):
        badge = "DS R1"
    elif low in ("deepseek-chat", "deepseek-v3"):
        badge = "DS Chat" if low == "deepseek-chat" else "DS V3"
    elif low.startswith("deepseek-"):
        tail = clean[len("deepseek-") :].replace("-", " ").strip()
        badge = f"DS {tail}" if tail else "DeepSeek"
    else:
        badge = clean

    if is_local and "本地" not in badge:
        if len(badge) + 3 <= 16:
            badge = f"{badge} 本地"
        else:
            badge = f"{badge[:13].rstrip()} 本地"

    return badge[:16].strip(), is_local


def resolve_git_branch(cwd: str) -> str:
    """Read current git branch directly from `.git/HEAD` (supports worktree `.git` files)."""
    if not cwd:
        return ""
    try:
        dot_git = Path(cwd) / ".git"
        if dot_git.is_file():
            raw = dot_git.read_text(encoding="utf-8", errors="replace").strip()
            if not raw.lower().startswith("gitdir:"):
                return ""
            gitdir = Path(raw.split(":", 1)[1].strip())
            if not gitdir.is_absolute():
                gitdir = (Path(cwd) / gitdir).resolve()
            head_path = gitdir / "HEAD"
        elif dot_git.is_dir():
            head_path = dot_git / "HEAD"
        else:
            return ""

        if not head_path.is_file():
            return ""
        head = head_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""

    if not head:
        return ""
    if head.lower().startswith("ref:"):
        ref = head.split(":", 1)[1].strip()
        if ref.startswith("refs/heads/"):
            return ref[len("refs/heads/") :]
        return ref.rsplit("/", 1)[-1]
    if len(head) >= 7 and re.fullmatch(r"[0-9a-fA-F]{7,64}", head):
        return head[:7]
    return ""


def detect_dsh_workspace(cwd: str, encoded_dir: str = "") -> tuple[str, str, bool, str]:
    """Derive `(repo_name, repo_label, is_bot, bot_name)` from DSH `cwd` and encoded dir name."""
    norm_cwd = str(cwd or "").replace("\\", "/").strip()
    m_bot = re.search(r"/\.orca/bots/([^/]+)(?:/|$)", norm_cwd)
    if m_bot:
        bot_name = m_bot.group(1).strip()
        return bot_name, f"Bot · {bot_name}", True, bot_name

    if encoded_dir:
        m_enc = re.search(r"-\.orca-bots-(.+?)--$", encoded_dir)
        if m_enc:
            bot_name = m_enc.group(1).strip()
            return bot_name, f"Bot · {bot_name}", True, bot_name

    repo_name = Path(norm_cwd).name if norm_cwd else ""
    if not repo_name and encoded_dir:
        cleaned = encoded_dir.strip("-")
        repo_name = cleaned.rsplit("-", 1)[-1] if cleaned else ""

    branch = resolve_git_branch(cwd) if cwd else ""
    if repo_name and branch:
        repo_label = f"{repo_name} · {branch}"
    else:
        repo_label = repo_name or branch or "DSH"
    return repo_name, repo_label, False, ""


def sanitize_dsh_title(raw: str) -> str:
    """Strip Orca/system XML-like wrapper tags from a DSH session title."""
    text = str(raw or "")
    if not text.strip():
        return ""
    for _ in range(3):
        stripped = re.sub(r"<([a-zA-Z_][\w:-]*)[^>]*>.*?</\1>", " ", text, flags=re.DOTALL)
        if stripped == text:
            break
        text = stripped
    text = re.sub(r"</?[a-zA-Z_][\w:-]*[^>]*>", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip(" \t\r\n·:：-—_")


def _extract_text_from_content(content: Any) -> str:
    """Extract concatenated text blocks from a DSH `user/message` or inbox item content."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                txt = item.get("text")
                if isinstance(txt, str) and txt:
                    parts.append(txt)
            elif isinstance(item, str) and item:
                parts.append(item)
        return "\n".join(parts)
    if isinstance(content, dict):
        if isinstance(content.get("content"), (str, list)):
            return _extract_text_from_content(content.get("content"))
        if isinstance(content.get("text"), str):
            return content["text"]
    return ""


def _normalize_prompt_text(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _detect_teammate_marker(raw_text: str) -> bool:
    return bool(_TEAMMATE_MARKER_RE.search(str(raw_text or "")))


def _strip_orca_preambles(text: str) -> str:
    """Strip Orca context wrappers and leading `[Orca: ...]` notices to expose actual turn payload."""
    s = str(text or "").lstrip()
    if s.startswith("The saved chat history below provides context"):
        fence_idx = s.rfind("```")
        if fence_idx >= 0:
            after = s[fence_idx + 3 :].lstrip()
            if after:
                s = after
    for _ in range(10):
        s = s.lstrip()
        if not s.startswith("[Orca:"):
            break
        end_idx = s.find("]")
        if end_idx < 0:
            break
        rest = s[end_idx + 1 :].lstrip()
        if rest.startswith("<<<"):
            close_idx = rest.find(">>>")
            if close_idx >= 0:
                rest = rest[close_idx + 3 :].lstrip()
        s = rest
    return s.strip()


def _matches_automation_prompt(candidate: str, automation_prompts: Collection[str]) -> bool:
    norm_cand = _normalize_prompt_text(candidate)
    if not norm_cand:
        return False
    for prompt in automation_prompts:
        norm_auto = _normalize_prompt_text(prompt)
        if len(norm_auto) < 12:
            continue
        if norm_cand == norm_auto:
            return True
        if len(norm_auto) >= 24 and (norm_cand.startswith(norm_auto[:64]) or norm_auto in norm_cand):
            return True
    return False


def classify_bot_user_message(
    raw_text: str,
    *,
    automation_prompts: Collection[str] = (),
    is_teammate_chat: bool = False,
) -> str:
    """Classify the current DSH Bot turn origin.

    Returns one of:
      - `"teammate"`: shared teammate chat (hidden)
      - `"system_mail"`: Orca items / SOUL update / internal nudge without owner prompt (hidden)
      - `"owner_dispatch"`: handoff/question dispatched by owner's main session (L3 visible)
      - `"external_bot"`: agent mail from external/teammate bots (hidden)
      - `"automation"`: matches a configured Orca automation prompt (hidden)
      - `"owner_chat"`: direct message from owner or first-run chat (L3 visible)
      - `""`: no user prompt seen yet
    """
    if is_teammate_chat:
        return "teammate"

    raw = str(raw_text or "").strip()
    if not raw:
        return ""
    if _detect_teammate_marker(raw):
        return "teammate"

    is_carryover = raw.startswith("[Conversation context carried over")
    if is_carryover:
        tail = raw[-2048:]
        last_env_idx = tail.rfind("──── From:")
        effective_text = tail[last_env_idx:] if last_env_idx >= 0 else _strip_orca_preambles(tail)
    else:
        effective_text = _strip_orca_preambles(raw)

    m_env = _ENVELOPE_FROM_RE.search(effective_text)
    if m_env is not None:
        sender = m_env.group(1)
        if "ORCA:ITEMS" in sender.upper() or "(orca:items)" in sender.lower():
            return "system_mail"
        if "ORCA_SESSION_ID:" in sender.upper() or _OWNER_AGENT_PAYLOAD_RE.search(effective_text):
            return "owner_dispatch"
        return "external_bot"

    if effective_text.startswith("[Your SOUL.md was updated;"):
        return "system_mail"

    if automation_prompts:
        if _matches_automation_prompt(effective_text, automation_prompts):
            return "automation"
        if is_carryover:
            norm_tail = _normalize_prompt_text(raw[-2048:])
            for prompt in automation_prompts:
                norm_auto = _normalize_prompt_text(prompt)
                if len(norm_auto) >= 24 and (norm_auto[:64] in norm_tail or norm_auto[-64:] in norm_tail):
                    return "automation"

    clean_body = _normalize_prompt_text(effective_text)
    if not clean_body:
        return "owner_chat" if "first run" in raw.lower() else "system_mail"

    return "owner_chat"


def summarize_tool_args(tool_name: str, raw_args: Any) -> str:
    """Produce a concise single-line summary of DSH `tool/call` arguments."""
    args: dict[str, Any] = {}
    if isinstance(raw_args, dict):
        args = raw_args
    elif isinstance(raw_args, str) and raw_args.strip():
        try:
            loaded = json.loads(raw_args)
            if isinstance(loaded, dict):
                args = loaded
        except json.JSONDecodeError:
            return raw_args.strip().splitlines()[0][:60]

    tool_low = (tool_name or "").strip().lower()
    if tool_low == "apply_patch":
        return "apply_patch"
    if tool_low == "bash":
        desc = str(args.get("description") or "").strip()
        if desc:
            return desc[:60]
        cmd = str(args.get("command") or "").strip().splitlines()
        return (cmd[0] if cmd else "")[:60]
    if tool_low in ("read", "edit", "write", "read_image"):
        path_val = str(args.get("path") or args.get("file_path") or args.get("target_file") or "").strip()
        if path_val:
            return Path(path_val.replace("\\", "/")).name[:60]
    if tool_low in ("grep", "glob"):
        pat = str(args.get("pattern") or args.get("query") or "").strip()
        if pat:
            return pat[:60]
    if tool_low == "ask_user_question":
        questions = args.get("questions")
        if isinstance(questions, list) and questions and isinstance(questions[0], dict):
            q0 = questions[0]
            txt = str(q0.get("question") or q0.get("prompt") or q0.get("header") or q0.get("title") or "").strip()
            if txt:
                return txt[:60]
        txt = str(args.get("question") or args.get("prompt") or "").strip()
        if txt:
            return txt[:60]

    for key in ("description", "label", "title", "path", "pattern", "query", "command", "name"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().splitlines()[0][:60]
    for val in args.values():
        if isinstance(val, str) and val.strip():
            return val.strip().splitlines()[0][:60]
    return ""


@dataclass(slots=True)
class _PendingTool:
    call_id: str
    name: str
    detail: str
    start_ms: int


@dataclass(slots=True)
class _ActivityEntry:
    call_id: str
    item: AiActivityItem


@dataclass(slots=True)
class _StepEntry:
    step: int
    start_ms: int
    end_ms: int | None = None
    status: str = "running"  # running | complete | failed | killed
    tool_names: list[str] = field(default_factory=list)
    tool_details: list[str] = field(default_factory=list)
    failed_tag: str = ""
    failed_detail: str = ""


class DshSessionFolder:
    """Incremental state folder for one DSH `session.v4.jsonl(.zstd)` event stream."""

    def __init__(self, *, encoded_dir: str = "") -> None:
        self.encoded_dir = encoded_dir
        self.session_id: str = ""
        self.cwd: str = ""
        self.repo_name: str = ""
        self.git_branch: str = ""
        self.repo_label: str = ""
        self.title: str = ""
        self.is_bot: bool = False
        self.bot_name: str = ""
        self.bot_id: str = ""
        self.is_teammate_chat: bool = False
        self.last_user_prompt_raw: str = ""
        self.delegation_depth: int = 0

        self.provider: str = ""
        self.model: str = ""
        self.reasoning_effort: str = ""

        self.permission_preset: str = ""
        self.sandbox_mode: str = ""
        self.approval_policy: str = ""
        self.plan_mode_active: bool = False
        self.goal_active: bool = False
        self.goal_title: str = ""
        self.goal_round: int = 0

        self.used_tokens: int = 0
        self.max_tokens: int = 0
        self.tools_def_tokens: int = 0
        self.system_tokens: int = 0
        self.message_tokens: int = 0
        self.tool_output_tokens: int = 0

        self.total_cache_read_tokens: int = 0
        self.total_uncached_input_tokens: int = 0
        self.total_output_tokens: int = 0
        self.latest_cache_hit_percent: float | None = None
        self.turn_context_map: dict[int, int] = {}
        self.step_context_history: list[int] = []

        self.compaction_count: int = 0
        self.is_compacting: bool = False
        self.compaction_since_ms: int | None = None

        self.turn_count: int = 0
        self.current_turn: int = 0
        self.turn_open: bool = False
        self.turn_start_ms: int | None = None
        self.turn_end_ms: int | None = None
        self.last_turn_aborted: bool = False

        self.step_count: int = 0
        self.open_step_num: int = 0
        self.open_step_start_ms: int | None = None
        self.last_step_llm_ms: float | None = None

        self.tool_count: int = 0
        self.llm_ms: float = 0.0
        self.tool_ms: float = 0.0
        self.ttft_ms_total: float = 0.0
        self.ttft_steps: int = 0
        self.decode_ms: float = 0.0
        self.decode_tokens: int = 0
        self.latest_tps: float | None = None
        self.reasoning_ms: float = 0.0
        self.text_ms: float = 0.0
        self.reasoning_chars: int = 0
        self.text_chars: int = 0

        self.pending_tools: dict[str, _PendingTool] = {}
        self.pending_approvals: dict[str, DshWaitingInfo] = {}
        self.pending_waiting: dict[str, DshWaitingInfo] = {}
        self.last_turn_activity: AiActivityItem | None = None

        self.is_retrying: bool = False
        self.retry_count: int = 0
        self.retry_reason: str = ""
        self.retry_since_ms: int | None = None

        self.todos: list[AiTaskItem] = []
        self.team_tasks: dict[str, AiTaskItem] = {}

        self.active_jobs_by_id: dict[str, DshJobItem] = {}
        self.job_call_id_by_job: dict[str, str] = {}
        self.settled_job_status_by_call: dict[str, tuple[str, int | None]] = {}
        self.settled_jobs: list[DshJobItem] = []
        self.recent_activity_entries: list[_ActivityEntry] = []
        self._turn_steps: list[_StepEntry] = []
        self._active_step_entry: _StepEntry | None = None
        self._step_by_call_id: dict[str, _StepEntry] = {}
        self._detail_by_call_id: dict[str, str] = {}

        self.active_subagents: int = 0
        self.last_event_seq: int = -1
        self.last_event_time_ms: int = 0

    def _refresh_workspace(self) -> None:
        repo_name, repo_label, is_bot, bot_name = detect_dsh_workspace(self.cwd, self.encoded_dir)
        self.repo_name = repo_name
        self.repo_label = repo_label
        self.is_bot = is_bot
        self.bot_name = bot_name
        self.git_branch = "" if is_bot else resolve_git_branch(self.cwd)
        if is_bot and self.cwd and not self.bot_id:
            try:
                bot_json = Path(self.cwd) / "bot.json"
                if bot_json.is_file():
                    meta = json.loads(bot_json.read_text(encoding="utf-8", errors="replace"))
                    if isinstance(meta, dict):
                        self.bot_id = str(meta.get("id") or "").strip()
            except (OSError, ValueError):
                pass

    def _record_user_prompt_text(self, text: str) -> None:
        raw = str(text or "").strip()
        if not raw or raw.startswith("<system-reminder>"):
            return
        if _detect_teammate_marker(raw):
            self.is_teammate_chat = True
        if len(raw) > 4096:
            self.last_user_prompt_raw = raw[:2048] + "\n...\n" + raw[-2048:]
        else:
            self.last_user_prompt_raw = raw

    def feed_event(self, obj: dict[str, Any]) -> None:
        if not isinstance(obj, dict):
            return
        ev_type = str(obj.get("type") or "").strip()
        if not ev_type:
            return

        seq = obj.get("seq")
        if isinstance(seq, int):
            self.last_event_seq = max(self.last_event_seq, seq)
        ev_time = _safe_int(obj.get("time"), _safe_int(obj.get("createdAt"), 0))
        if ev_time > 0:
            self.last_event_time_ms = max(self.last_event_time_ms, ev_time)
        data = obj.get("data") if isinstance(obj.get("data"), dict) else {}

        if ev_type == "session":
            self.session_id = str(obj.get("id") or self.session_id).strip()
            self.cwd = str(obj.get("cwd") or self.cwd).strip()
            self.delegation_depth = max(0, _safe_int(obj.get("delegationDepth"), self.delegation_depth))
            self._refresh_workspace()
            return

        if ev_type == "session/title":
            title = sanitize_dsh_title(str(data.get("title") or ""))
            if title:
                self.title = title
            return

        if ev_type == "permission/preset":
            self.permission_preset = str(data.get("preset") or "").strip()
            return

        if ev_type == "sandbox/mode":
            self.sandbox_mode = str(data.get("mode") or "").strip()
            return

        if ev_type == "approval/policy":
            self.approval_policy = str(data.get("policy") or "").strip()
            return

        if ev_type == "model/selection":
            prov = str(data.get("provider") or "").strip()
            mod = str(data.get("model") or "").strip()
            eff = str(data.get("reasoningEffort") or "").strip()
            if prov:
                self.provider = prov
            if mod:
                self.model = mod
            if eff:
                self.reasoning_effort = eff
            return

        if ev_type == "request/header":
            hdr = data.get("header") if isinstance(data.get("header"), dict) else data
            cfg = hdr.get("config") if isinstance(hdr.get("config"), dict) else {}
            prov = str(cfg.get("provider") or "").strip()
            mod = str(cfg.get("model") or "").strip()
            eff = str(cfg.get("reasoningEffort") or "").strip()
            if prov:
                self.provider = prov
            if mod:
                self.model = mod
            if eff:
                self.reasoning_effort = eff
            tools = hdr.get("tools")
            if isinstance(tools, list):
                try:
                    self.tools_def_tokens = max(0, len(json.dumps(tools, ensure_ascii=False)) // 4)
                except (TypeError, ValueError):
                    pass
            return

        if ev_type == "request/context":
            prov = str(data.get("provider") or "").strip()
            mod = str(data.get("model") or "").strip()
            if prov:
                self.provider = prov
            if mod:
                self.model = mod
            cw = data.get("contextWindow")
            if isinstance(cw, dict):
                cw = cw.get("tokens") or cw.get("contextWindow")
            cw_int = _safe_int(cw, 0)
            if cw_int > 0:
                self.max_tokens = cw_int
            return

        if ev_type == "plan/mode":
            self.plan_mode_active = bool(data.get("active", False))
            return

        if ev_type == "goal/change":
            op = str(data.get("operation") or "").strip().lower()
            if op == "clear":
                self.goal_active = False
                self.goal_title = ""
                self.goal_round = 0
            else:
                g = data.get("goal") if isinstance(data.get("goal"), dict) else {}
                phase_g = str(g.get("phase") or "").strip().lower()
                self.goal_active = phase_g == "active"
                self.goal_title = str(g.get("objective") or g.get("title") or self.goal_title).strip()
                self.goal_round = max(0, _safe_int(data.get("roundsStarted"), self.goal_round))
            return

        if ev_type in ("goal/changed", "goal/activation-changed"):
            if "active" in data:
                self.goal_active = bool(data.get("active"))
            g = data.get("goal") if isinstance(data.get("goal"), dict) else {}
            if g:
                if "phase" in g:
                    self.goal_active = str(g.get("phase") or "").strip().lower() == "active"
                obj_txt = str(g.get("objective") or g.get("title") or "").strip()
                if obj_txt:
                    self.goal_title = obj_txt
            if "roundsStarted" in data:
                self.goal_round = max(0, _safe_int(data.get("roundsStarted"), self.goal_round))
            return

        if ev_type in ("system/message", "developer/message"):
            msg = data.get("message") if isinstance(data.get("message"), dict) else data
            self.system_tokens += _estimate_content_tokens(msg.get("content"))
            return

        if ev_type == "agent/inbox/spliced":
            inserted = data.get("inserted")
            if isinstance(inserted, list):
                for item in inserted:
                    if not isinstance(item, dict):
                        continue
                    src = item.get("source") if isinstance(item.get("source"), dict) else {}
                    if item.get("role") == "user" or src.get("kind") == "user":
                        self._record_user_prompt_text(_extract_text_from_content(item.get("content")))
            return

        if ev_type == "user/message":
            src = data.get("source") if isinstance(data.get("source"), dict) else {}
            if src.get("kind") == "goal" and src.get("round") is not None:
                self.goal_round = max(self.goal_round, _safe_int(src.get("round"), 0))
            if src.get("kind") != "model-selection" and src.get("form") != "notice":
                self._record_user_prompt_text(_extract_text_from_content(data.get("content")))
            self.message_tokens += _estimate_content_tokens(data.get("content"))
            return

        if ev_type == "turn/start":
            t_num = _safe_int(data.get("turn"), self.current_turn + 1)
            self.current_turn = t_num
            self.turn_open = True
            self.turn_start_ms = ev_time if ev_time > 0 else self.turn_start_ms
            self.turn_end_ms = None
            self.last_turn_aborted = False
            self.pending_tools.clear()
            self.pending_approvals.clear()
            self.pending_waiting.clear()
            self.settled_job_status_by_call.clear()
            self._turn_steps.clear()
            self._active_step_entry = None
            self._step_by_call_id.clear()
            self._detail_by_call_id.clear()
            self.todos = []
            self.open_step_num = 0
            self.open_step_start_ms = None
            self.last_turn_activity = None
            self.is_retrying = False
            self.retry_count = 0
            self.retry_reason = ""
            self.retry_since_ms = None
            return

        if ev_type == "turn/end":
            t_num = _safe_int(data.get("turn"), self.current_turn)
            self.turn_open = False
            self.turn_end_ms = ev_time if ev_time > 0 else self.turn_end_ms
            self.turn_count = max(self.turn_count, t_num)
            reason = data.get("reason")
            reason_kind = reason.get("kind") if isinstance(reason, dict) else reason
            self.last_turn_aborted = str(reason_kind or "").strip().lower() == "aborted"
            self.pending_tools.clear()
            self.pending_approvals.clear()
            self.pending_waiting.clear()
            self.is_retrying = False
            self.is_compacting = False
            self.compaction_since_ms = None
            self.open_step_num = 0
            self.open_step_start_ms = None
            if self._active_step_entry is not None:
                if self._active_step_entry.status == "running":
                    self._active_step_entry.status = "complete"
                if self._active_step_entry.end_ms is None and ev_time > 0:
                    self._active_step_entry.end_ms = ev_time
                self._active_step_entry = None
            return

        if ev_type == "step/start":
            step_num = _safe_int(data.get("step"), self.open_step_num + 1)
            if step_num <= 0:
                step_num = max(1, len(self._turn_steps) + 1)
            self.open_step_num = step_num
            self.open_step_start_ms = ev_time if ev_time > 0 else None
            self.is_retrying = False
            self.retry_since_ms = None
            if (
                self._active_step_entry is not None
                and self._active_step_entry.step == step_num
                and self._active_step_entry.end_ms is None
            ):
                if self._active_step_entry.start_ms <= 0 and ev_time > 0:
                    self._active_step_entry.start_ms = ev_time
            else:
                if self._active_step_entry is not None and self._active_step_entry.status == "running":
                    self._active_step_entry.status = "complete"
                    if self._active_step_entry.end_ms is None and ev_time > 0:
                        self._active_step_entry.end_ms = ev_time
                entry = _StepEntry(step=step_num, start_ms=ev_time)
                self._turn_steps.append(entry)
                if len(self._turn_steps) > 8:
                    self._turn_steps = self._turn_steps[-8:]
                self._active_step_entry = entry
            return

        if ev_type == "step/end":
            self.step_count += 1
            self.open_step_start_ms = None
            if self._active_step_entry is not None:
                if ev_time > 0:
                    self._active_step_entry.end_ms = ev_time
                if not self.pending_tools:
                    if self._active_step_entry.status == "running":
                        self._active_step_entry.status = "complete"
                    self._active_step_entry = None
            return

        if ev_type == "assistant/message":
            self._handle_assistant_message(data, ev_time)
            return

        if ev_type == "tool/call":
            call_id = str(data.get("callId") or "").strip()
            tool_name = str(data.get("name") or "").strip()
            detail = summarize_tool_args(tool_name, data.get("arguments"))
            self.tool_count += 1
            key = call_id or f"anon-{self.tool_count}"
            self.pending_tools[key] = _PendingTool(
                call_id=key,
                name=tool_name,
                detail=detail,
                start_ms=ev_time,
            )
            step_entry = self._active_step_entry
            if step_entry is None:
                if self._turn_steps:
                    step_entry = self._turn_steps[-1]
                else:
                    step_entry = _StepEntry(
                        step=max(1, _safe_int(data.get("step"), self.open_step_num or (self.step_count + 1))),
                        start_ms=ev_time,
                    )
                    self._turn_steps.append(step_entry)
                    if len(self._turn_steps) > 8:
                        self._turn_steps = self._turn_steps[-8:]
                self._active_step_entry = step_entry
            if step_entry.status == "complete":
                step_entry.status = "running"
                step_entry.end_ms = None
                self._active_step_entry = step_entry
            step_entry.tool_names.append(tool_name)
            step_entry.tool_details.append(detail)
            self._step_by_call_id[key] = step_entry
            self._detail_by_call_id[key] = detail
            if tool_name == "ask_user_question":
                self.pending_waiting[key] = DshWaitingInfo(
                    kind="question",
                    tool_name=tool_name,
                    reason=detail,
                    call_id=key,
                    since_ms=ev_time or None,
                )
            elif tool_name == "exit_plan_mode":
                self.pending_waiting[key] = DshWaitingInfo(
                    kind="plan_review",
                    tool_name=tool_name,
                    reason=detail or "等待确认退出计划模式",
                    call_id=key,
                    since_ms=ev_time or None,
                )
            return

        if ev_type == "tool/result":
            msg = data.get("message") if isinstance(data.get("message"), dict) else {}
            src = msg.get("source") if isinstance(msg.get("source"), dict) else {}
            call_id = str(
                data.get("callId")
                or msg.get("toolCallId")
                or src.get("callId")
                or ""
            ).strip()
            pending = self.pending_tools.pop(call_id, None)
            self.pending_waiting.pop(call_id, None)
            out_content = msg.get("content") if msg else data.get("content")
            self.tool_output_tokens += _estimate_content_tokens(out_content)
            dur_ms: float | None = None
            act_status = "complete"
            tag = ""
            if pending is not None:
                if ev_time > 0 and pending.start_ms > 0 and ev_time >= pending.start_ms:
                    dur_ms = float(ev_time - pending.start_ms)
                    self.tool_ms += dur_ms
                act_detail = pending.detail
                settled_info = self.settled_job_status_by_call.pop(call_id, None) if call_id else None
                if settled_info is not None:
                    s_status, s_exit = settled_info
                    if s_status in ("failed", "killed"):
                        act_status = s_status
                        tag = "[killed]" if s_status == "killed" else f"[exit {s_exit}]"
                        if tag not in act_detail:
                            act_detail = f"{act_detail} {tag}".strip()
                item = AiActivityItem(
                    label=pending.name or "tool",
                    detail=act_detail,
                    status=act_status,
                    duration_ms=dur_ms,
                )
                self.last_turn_activity = item
                self.recent_activity_entries.append(_ActivityEntry(call_id=call_id, item=item))
                if len(self.recent_activity_entries) > 6:
                    self.recent_activity_entries = self.recent_activity_entries[-6:]
            step_entry = self._step_by_call_id.get(call_id) or self._active_step_entry
            if step_entry is not None:
                if act_status in ("failed", "killed"):
                    step_entry.status = act_status
                    step_entry.failed_tag = tag
                    step_entry.failed_detail = (
                        pending.detail
                        if pending is not None and pending.detail
                        else self._detail_by_call_id.get(call_id, "")
                    ) or step_entry.failed_detail
                if not self.pending_tools and self.open_step_start_ms is None:
                    if step_entry.status == "running":
                        step_entry.status = "complete"
                    if ev_time > 0:
                        step_entry.end_ms = ev_time
                    if self._active_step_entry is step_entry:
                        self._active_step_entry = None
            return

        if ev_type == "approval/asked":
            aid = str(data.get("id") or data.get("callId") or f"apr-{ev_time}").strip()
            tool_name = str(data.get("toolName") or "").strip()
            reason = str(data.get("reason") or "").strip()
            call_id = str(data.get("callId") or "").strip()
            self.pending_approvals[aid] = DshWaitingInfo(
                kind="approval",
                tool_name=tool_name,
                reason=reason,
                call_id=call_id,
                since_ms=ev_time or None,
            )
            return

        if ev_type == "approval/decided":
            aid = str(data.get("id") or "").strip()
            if aid and aid in self.pending_approvals:
                self.pending_approvals.pop(aid, None)
            elif data.get("callId"):
                cid = str(data.get("callId") or "").strip()
                for k, info in list(self.pending_approvals.items()):
                    if info.call_id == cid:
                        self.pending_approvals.pop(k, None)
            else:
                self.pending_approvals.clear()
            return

        if ev_type == "job/registered":
            job_id = str(data.get("jobId") or f"job-{ev_time}").strip()
            kind = str(data.get("kind") or "bash").strip()
            label = str(data.get("label") or "").strip()
            started_at = _safe_int(data.get("startedAt"), ev_time)
            tool_call = data.get("toolCall") if isinstance(data.get("toolCall"), dict) else {}
            cid = str(tool_call.get("callId") or "").strip()
            if cid:
                self.job_call_id_by_job[job_id] = cid
            self.active_jobs_by_id[job_id] = DshJobItem(
                job_id=job_id,
                kind=kind,
                label=label,
                status="running",
                started_at_ms=started_at or None,
            )
            return

        if ev_type == "job/settled":
            job_id = str(data.get("jobId") or "").strip()
            prev = self.active_jobs_by_id.pop(job_id, None)
            tool_call = data.get("toolCall") if isinstance(data.get("toolCall"), dict) else {}
            cid = str(tool_call.get("callId") or self.job_call_id_by_job.pop(job_id, "") or "").strip()
            kind = str(data.get("kind") or (prev.kind if prev else "bash")).strip()
            label = str(data.get("label") or (prev.label if prev else "")).strip()
            started_at = _safe_int(data.get("startedAt"), prev.started_at_ms if prev and prev.started_at_ms else 0)
            finished_at = _safe_int(data.get("finishedAt"), ev_time)
            detail = str(data.get("detail") or "").strip()
            raw_status = str(data.get("status") or "completed").strip().lower()

            exit_code: int | None = None
            m_exit = re.search(r"exit\s*code:\s*(-?\d+)", detail, flags=re.IGNORECASE)
            if m_exit:
                exit_code = _safe_int(m_exit.group(1), 0)

            if raw_status == "killed":
                norm_status = "killed"
            elif exit_code is not None and exit_code != 0:
                norm_status = "failed"
            else:
                norm_status = raw_status or "completed"

            dur_ms: float | None = None
            if started_at > 0 and finished_at >= started_at:
                dur_ms = float(finished_at - started_at)

            job_item = DshJobItem(
                job_id=job_id or (prev.job_id if prev else ""),
                kind=kind,
                label=label,
                status=norm_status,
                exit_code=exit_code,
                detail=detail,
                started_at_ms=started_at or None,
                finished_at_ms=finished_at or None,
                duration_ms=dur_ms,
            )
            self.settled_jobs.append(job_item)
            if len(self.settled_jobs) > 6:
                self.settled_jobs = self.settled_jobs[-6:]

            if cid and norm_status in ("failed", "killed"):
                tag = "[killed]" if norm_status == "killed" else f"[exit {exit_code}]"
                matched = False
                for entry in reversed(self.recent_activity_entries):
                    if entry.call_id == cid:
                        entry.item.status = norm_status
                        if tag not in entry.item.detail:
                            entry.item.detail = f"{entry.item.detail} {tag}".strip()
                        matched = True
                        break
                if not matched:
                    self.settled_job_status_by_call[cid] = (norm_status, exit_code)
                step_entry = self._step_by_call_id.get(cid)
                if step_entry is not None:
                    step_entry.status = norm_status
                    step_entry.failed_tag = tag
                    step_entry.failed_detail = (
                        self._detail_by_call_id.get(cid) or label or step_entry.failed_detail
                    )
            return

        if ev_type == "todo/write":
            raw_todos = data.get("todos")
            if isinstance(raw_todos, list):
                items: list[AiTaskItem] = []
                for t in raw_todos:
                    if not isinstance(t, dict):
                        continue
                    content = str(t.get("content") or t.get("title") or "").strip()
                    if not content:
                        continue
                    st_raw = str(t.get("status") or "pending").strip().lower()
                    if st_raw in ("completed", "complete", "done"):
                        norm = "complete"
                    elif st_raw in ("in_progress", "running"):
                        norm = "running"
                    else:
                        norm = "pending"
                    items.append(AiTaskItem(title=content, status=norm))
                self.todos = items
            return

        if ev_type == "team/task":
            task = data.get("task") if isinstance(data.get("task"), dict) else data
            tid = str(task.get("id") or "").strip()
            subj = str(task.get("subject") or task.get("title") or task.get("description") or "").strip()
            if tid and subj:
                st_raw = str(task.get("status") or "pending").strip().lower()
                if st_raw in ("completed", "complete", "done"):
                    norm = "complete"
                elif st_raw in ("in_progress", "running"):
                    norm = "running"
                else:
                    norm = "pending"
                self.team_tasks[tid] = AiTaskItem(title=subj, status=norm)
            return

        if ev_type == "llm/retry":
            self.is_retrying = True
            self.retry_count = max(self.retry_count + 1, _safe_int(data.get("retry"), 1))
            failure = data.get("failure") if isinstance(data.get("failure"), dict) else {}
            msg = str(failure.get("message") or "").strip()
            code = str(failure.get("code") or "").strip()
            status_code = failure.get("status")
            if msg:
                self.retry_reason = msg
            elif code and status_code is not None:
                self.retry_reason = f"{code} ({status_code})"
            elif code:
                self.retry_reason = code
            elif status_code is not None:
                self.retry_reason = f"HTTP {status_code}"
            if self.retry_since_ms is None and ev_time > 0:
                self.retry_since_ms = ev_time
            return

        if ev_type == "llm/retry-started":
            self.is_retrying = False
            self.retry_since_ms = None
            return

        if ev_type == "compaction/start":
            self.is_compacting = True
            self.compaction_since_ms = ev_time or self.compaction_since_ms
            return

        if ev_type == "compaction/end":
            self.is_compacting = False
            self.compaction_since_ms = None
            return

        if ev_type == "compaction/summary":
            self.compaction_count += 1
            self.tool_output_tokens = 0
            self.message_tokens = max(0, _estimate_content_tokens(data.get("summary")))
            return

    def _handle_assistant_message(self, data: dict[str, Any], ev_time: int) -> None:
        msg = data.get("message") if isinstance(data.get("message"), dict) else {}
        content = msg.get("content")
        self.message_tokens += _estimate_content_tokens(content)

        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = str(block.get("type") or "").strip().lower()
                btxt = block.get("text")
                if isinstance(btxt, str):
                    if btype == "reasoning":
                        self.reasoning_chars += len(btxt)
                    elif btype == "text":
                        self.text_chars += len(btxt)

        msg_turn = max(1, _safe_int(data.get("turn"), self.current_turn or 1))
        usage = data.get("usage")
        out_tok = 0
        if isinstance(usage, dict):
            in_tok = max(0, _safe_int(usage.get("inputTokens"), 0))
            cache_read = max(0, _safe_int(usage.get("cacheReadTokens"), 0))
            cache_write = max(0, _safe_int(usage.get("cacheWriteTokens"), 0))
            out_tok = max(0, _safe_int(usage.get("outputTokens"), 0))
            total_tok = max(0, _safe_int(usage.get("totalTokens"), 0))

            pressure = in_tok + cache_read + cache_write
            if pressure <= 0 and total_tok > 0:
                pressure = max(0, total_tok - out_tok)

            if pressure > 0:
                self.used_tokens = pressure
                self.turn_context_map[msg_turn] = pressure
                self.step_context_history.append(pressure)
                if len(self.step_context_history) > 24:
                    self.step_context_history = self.step_context_history[-24:]

            self.total_cache_read_tokens += cache_read
            self.total_uncached_input_tokens += in_tok
            self.total_output_tokens += out_tok

            step_in = in_tok + cache_read + cache_write
            if step_in > 0:
                self.latest_cache_hit_percent = round(cache_read / step_in * 100.0, 1)

        first_chunk_t: float | None = None
        last_chunk_t: float | None = None
        step_reasoning_ms = 0.0
        step_text_ms = 0.0

        stream = data.get("stream")
        if isinstance(stream, list):
            for chunk in stream:
                if not isinstance(chunk, dict):
                    continue
                ctype = str(chunk.get("type") or "").strip().lower()
                t0_raw = chunk.get("time") if chunk.get("time") is not None else chunk.get("time0")
                t0 = _safe_float(t0_raw, None)
                if t0 is None:
                    continue
                if first_chunk_t is None or t0 < first_chunk_t:
                    first_chunk_t = t0
                dt_raw = chunk.get("dt")
                dt_sum = (
                    float(sum(x for x in dt_raw if isinstance(x, (int, float)) and x > 0))
                    if isinstance(dt_raw, list)
                    else 0.0
                )
                end_t = t0 + dt_sum
                if last_chunk_t is None or end_t > last_chunk_t:
                    last_chunk_t = end_t
                if ctype == "reasoning-chunks":
                    step_reasoning_ms += dt_sum
                elif ctype == "text-chunks":
                    step_text_ms += dt_sum

        step_start = self.open_step_start_ms
        if step_start is not None and ev_time >= step_start:
            step_dur = float(ev_time - step_start)
            self.llm_ms += step_dur
            self.last_step_llm_ms = step_dur
        if step_start is not None and first_chunk_t is not None and first_chunk_t >= step_start:
            self.ttft_ms_total += float(first_chunk_t - step_start)
            self.ttft_steps += 1
        if first_chunk_t is not None and last_chunk_t is not None and last_chunk_t > first_chunk_t:
            step_decode_ms = float(last_chunk_t - first_chunk_t)
            if out_tok > 0:
                self.decode_ms += step_decode_ms
                self.decode_tokens += out_tok
                self.latest_tps = round(out_tok / (step_decode_ms / 1000.0), 1)
        self.reasoning_ms += step_reasoning_ms
        self.text_ms += step_text_ms

    def _format_thinking_detail(self, cur_step: int) -> str:
        act = self.last_turn_activity
        if act is not None:
            st_low = (act.status or "").strip().lower()
            lbl = act.label or "tool"
            if st_low in ("failed", "killed"):
                return f"第 {cur_step} 步 · 排查 {lbl} 异常"
            lbl_low = lbl.strip().lower()
            if lbl_low in ("read", "read_image"):
                return f"第 {cur_step} 步 · 研读 {act.detail or '文件'} 后决策"
            if lbl_low in ("grep", "glob"):
                return f"第 {cur_step} 步 · 分析检索结果"
            if lbl_low in ("edit", "write", "apply_patch"):
                return f"第 {cur_step} 步 · 核对修改并规划"
            if lbl_low == "bash":
                if act.detail and len(act.detail) <= 18:
                    return f"第 {cur_step} 步 · 分析 {act.detail}"
                return f"第 {cur_step} 步 · 分析命令结果"
            return f"第 {cur_step} 步 · 分析 {lbl} 结果"
        if self.title:
            return f"第 {cur_step} 步 · {self.title}"
        return f"第 {cur_step} 步 · 理解任务需求"

    @staticmethod
    def _format_tool_action(tool_name: str, detail: str, *, active: bool = False) -> str:
        low = (tool_name or "").strip().lower()
        det = (detail or "").strip()
        if low == "bash":
            return det if det else ("执行命令中" if active else "执行命令")
        if low in ("edit", "write", "apply_patch"):
            if det and det != "apply_patch":
                return f"修改 {det}"
            return "修改文件中" if active else "修改文件"
        if low in ("read", "read_image"):
            return f"研读 {det}" if det else ("研读文件中" if active else "研读文件")
        if low in ("grep", "glob"):
            return f"检索 {det}" if det else ("检索代码中" if active else "检索代码")
        if low in ("web_search", "fetch"):
            return f"联网 {det}" if det else ("联网检索中" if active else "联网检索")
        if low == "skill":
            return f"技能 {det}" if det else ("加载技能中" if active else "加载技能")
        if low in ("todo_write", "todo/write"):
            return "更新计划中" if active else "更新计划"
        if low in ("ask_user_question", "exit_plan_mode"):
            return "等待人工确认" if active else "人工确认"
        return det if det else ("执行工具中" if active else "调用工具")

    @staticmethod
    def _format_active_tool_summary(tool_name: str, detail: str, pending_count: int) -> str:
        base = DshSessionFolder._format_tool_action(tool_name, detail, active=True)
        if pending_count > 1:
            return f"{pending_count}项 · {base}"
        return base

    @staticmethod
    def _format_completed_step_summary(entry: _StepEntry) -> str:
        if entry.status in ("failed", "killed"):
            code_lbl = entry.failed_tag.strip("[]").strip()
            det = (entry.failed_detail or "").strip()
            if not det:
                for d in reversed(entry.tool_details):
                    if d and d.strip():
                        det = d.strip()
                        break
            if det:
                if code_lbl:
                    return f"{code_lbl} · {det}"
                return f"已中止 · {det}" if entry.status == "killed" else f"异常 · {det}"
            if entry.status == "killed":
                return f"执行中止 {entry.failed_tag}".strip()
            return f"执行异常 {entry.failed_tag}".strip()
        if not entry.tool_names:
            return "完成推理"

        pairs = [
            (name, entry.tool_details[i] if i < len(entry.tool_details) else "")
            for i, name in enumerate(entry.tool_names)
        ]
        if len(pairs) == 1:
            chosen_name, chosen_det = pairs[0]
        else:
            edit_pairs = [
                p for p in pairs if (p[0] or "").strip().lower() in ("edit", "write", "apply_patch")
            ]
            if edit_pairs:
                chosen_name, chosen_det = edit_pairs[-1]
            else:
                non_empty = [p for p in pairs if (p[1] or "").strip()]
                chosen_name, chosen_det = non_empty[-1] if non_empty else pairs[-1]

        base = DshSessionFolder._format_tool_action(chosen_name, chosen_det, active=False)
        if len(pairs) > 1 and len(base) <= 16:
            return f"{base} (+{len(pairs) - 1})"
        return base

    def _build_recent_steps(
        self,
        *,
        phase: str,
        wall_ms: float,
        phase_elapsed_ms: float | None,
    ) -> list[DshStepItem]:
        items: list[DshStepItem] = []
        last_pt = list(self.pending_tools.values())[-1] if self.pending_tools else None
        for entry in self._turn_steps[-6:]:
            is_open = entry is self._active_step_entry and self.turn_open
            if is_open:
                st_status = "running"
                st_phase = phase or "thinking"
                dur = (
                    phase_elapsed_ms
                    if phase_elapsed_ms is not None
                    else (max(0.0, wall_ms - entry.start_ms) if entry.start_ms > 0 else None)
                )
                if st_phase == "compacting":
                    summary = "上下文压缩整理中"
                elif st_phase == "retrying":
                    summary = self.retry_reason or "上游请求自动重试中"
                elif st_phase == "waiting":
                    summary = "等待人工确认"
                elif st_phase == "tool":
                    summary = self._format_active_tool_summary(
                        last_pt.name if last_pt is not None else "",
                        last_pt.detail if last_pt is not None else "",
                        len(self.pending_tools),
                    )
                elif st_phase == "background":
                    last_job = list(self.active_jobs_by_id.values())[-1] if self.active_jobs_by_id else None
                    summary = (last_job.label or "").strip() if last_job is not None else ""
                    if not summary:
                        summary = "后台任务运行中"
                else:
                    summary = "模型推理决策中"
            else:
                st_status = entry.status if entry.status in ("failed", "killed") else "complete"
                st_phase = st_status
                dur = (
                    float(entry.end_ms - entry.start_ms)
                    if (entry.start_ms > 0 and entry.end_ms is not None and entry.end_ms >= entry.start_ms)
                    else None
                )
                summary = self._format_completed_step_summary(entry)
            items.append(
                DshStepItem(
                    step=entry.step,
                    summary=summary,
                    status=st_status,
                    phase=st_phase,
                    duration_ms=dur,
                    tool_count=len(entry.tool_names),
                    failed_tag=entry.failed_tag,
                )
            )
        if self.turn_open and (self._active_step_entry is None or not any(i.status == "running" for i in items)):
            if phase == "compacting":
                items.append(
                    DshStepItem(
                        step=0,
                        summary="上下文压缩整理中",
                        status="running",
                        phase="compacting",
                        duration_ms=phase_elapsed_ms,
                    )
                )
            elif phase == "retrying":
                items.append(
                    DshStepItem(
                        step=max(1, self.open_step_num or self.step_count + 1),
                        summary=self.retry_reason or "上游请求自动重试中",
                        status="running",
                        phase="retrying",
                        duration_ms=phase_elapsed_ms,
                    )
                )
        return items[-6:]

    def _build_categories(self) -> list[AiContextCategory]:
        bucket_specs = (
            ("对话消息", "#7DD3FC", self.message_tokens),
            ("工具定义", "#A78BFA", self.tools_def_tokens),
            ("系统指令", "#7C93C9", self.system_tokens),
            ("工具输出", "#C4B5FD", self.tool_output_tokens),
        )
        raw_sum = sum(max(0, tok) for _, _, tok in bucket_specs)
        target_total = self.used_tokens

        scaled: list[tuple[str, str, int]] = []
        if target_total <= 0 or raw_sum <= 0:
            scaled = [(lbl, col, 0) for lbl, col, _ in bucket_specs]
        else:
            raw_vals = [max(0, tok) for _, _, tok in bucket_specs]
            ints = [int(round(v / raw_sum * target_total)) for v in raw_vals]
            diff = target_total - sum(ints)
            if diff != 0 and ints:
                max_idx = max(range(len(ints)), key=lambda i: raw_vals[i])
                ints[max_idx] = max(0, ints[max_idx] + diff)
            scaled = [(lbl, col, val) for (lbl, col, _), val in zip(bucket_specs, ints)]

        denom = float(self.max_tokens if self.max_tokens > 0 else max(target_total, 1))
        return [
            AiContextCategory(
                label=lbl,
                tokens=tok,
                percent=round(tok / denom * 100.0, 1) if tok > 0 else 0.0,
                color=col,
            )
            for lbl, col, tok in scaled
        ]

    def build_snapshot(
        self,
        *,
        now_wall_ms: float | None = None,
        now_mono: float | None = None,
        stale_running_sec: float = 180.0,
        automation_prompts: Collection[str] = (),
    ) -> DshContextState:
        wall_ms = time.time() * 1000.0 if now_wall_ms is None else float(now_wall_ms)
        mono_s = time.monotonic() if now_mono is None else float(now_mono)

        if not self.repo_label and (self.cwd or self.encoded_dir):
            self._refresh_workspace()

        model_badge, is_local = format_dsh_model_badge(self.provider, self.model)

        used_pct: float | None = None
        if self.max_tokens > 0:
            used_pct = round(max(0.0, self.used_tokens / self.max_tokens * 100.0), 1)

        total_in = self.total_cache_read_tokens + self.total_uncached_input_tokens
        cache_hit_pct = (
            round(self.total_cache_read_tokens / total_in * 100.0, 1)
            if total_in > 0
            else None
        )

        avg_ttft_ms = round(self.ttft_ms_total / self.ttft_steps, 1) if self.ttft_steps > 0 else None
        avg_tps = (
            round(self.decode_tokens / (self.decode_ms / 1000.0), 1)
            if self.decode_ms > 0 and self.decode_tokens > 0
            else None
        )

        if self.reasoning_ms + self.text_ms > 0:
            thinking_ratio = round(
                self.reasoning_ms / (self.reasoning_ms + self.text_ms) * 100.0,
                1,
            )
        elif self.reasoning_chars + self.text_chars > 0:
            thinking_ratio = round(
                self.reasoning_chars / (self.reasoning_chars + self.text_chars) * 100.0,
                1,
            )
        else:
            thinking_ratio = None

        waiting: DshWaitingInfo | None = None
        if self.pending_approvals:
            waiting = list(self.pending_approvals.values())[-1]
        elif self.pending_waiting:
            waiting = list(self.pending_waiting.values())[-1]

        active_jobs = list(self.active_jobs_by_id.values())
        phase_since_ms: int | None = None
        cur_step = (
            (self.open_step_num if self.open_step_num > 0 else max(1, self.step_count + 1))
            if self.turn_open
            else self.step_count
        )

        if waiting is not None:
            status = "running"
            phase = "waiting"
            phase_detail = waiting.tool_name or waiting.reason or waiting.kind
            phase_since_ms = waiting.since_ms
        elif self.turn_open:
            status = "running"
            if self.is_compacting:
                phase = "compacting"
                phase_detail = "压缩上下文"
                phase_since_ms = self.compaction_since_ms
            elif self.is_retrying:
                phase = "retrying"
                phase_detail = self.retry_reason or (f"重试 #{self.retry_count}" if self.retry_count else "重试中")
                phase_since_ms = self.retry_since_ms
            elif self.pending_tools:
                last_pt = list(self.pending_tools.values())[-1]
                phase = "tool"
                phase_detail = f"{last_pt.name} · {last_pt.detail}" if last_pt.detail else last_pt.name
                phase_since_ms = last_pt.start_ms or None
            elif active_jobs:
                last_job = active_jobs[-1]
                phase = "background"
                phase_detail = last_job.label or last_job.kind
                phase_since_ms = last_job.started_at_ms
            elif self.open_step_start_ms is not None:
                phase = "thinking"
                phase_detail = self._format_thinking_detail(cur_step)
                phase_since_ms = self.open_step_start_ms
            else:
                phase = "thinking"
                phase_detail = self._format_thinking_detail(cur_step)
                phase_since_ms = self.last_event_time_ms or None
        else:
            if self.last_turn_aborted:
                status = "aborted"
            elif self.turn_count > 0 or self.step_count > 0:
                status = "complete"
            else:
                status = "idle"
            phase = ""
            phase_detail = ""

        silent_ms: float | None = None
        if status == "running" and self.last_event_time_ms > 0:
            silent_ms = max(0.0, float(wall_ms - self.last_event_time_ms))
            if (
                waiting is None
                and not active_jobs
                and silent_ms >= max(1.0, float(stale_running_sec)) * 1000.0
            ):
                status = "stale"

        elapsed_ms: float | None = None
        if self.turn_start_ms is not None:
            if self.turn_end_ms is not None and not self.turn_open:
                end_ref = float(self.turn_end_ms)
            elif status == "stale" and self.last_event_time_ms > 0:
                end_ref = float(self.last_event_time_ms)
            else:
                end_ref = wall_ms
            elapsed_ms = max(0.0, end_ref - float(self.turn_start_ms))

        phase_elapsed_ms: float | None = None
        if status == "running" and phase_since_ms is not None and phase_since_ms > 0:
            phase_elapsed_ms = max(0.0, wall_ms - float(phase_since_ms))

        tasks: list[AiTaskItem] = []
        if self.todos:
            tasks = list(self.todos)
        elif self.team_tasks:
            tasks = list(self.team_tasks.values())
        total_tasks = len(tasks)
        completed_tasks = sum(1 for t in tasks if t.status == "complete")
        task_percent = round(completed_tasks / total_tasks * 100.0, 1) if total_tasks > 0 else None

        activities = [e.item for e in self.recent_activity_entries]
        for pt in self.pending_tools.values():
            activities.append(
                AiActivityItem(
                    label=pt.name or "tool",
                    detail=pt.detail,
                    status="running",
                    duration_ms=(max(0.0, wall_ms - pt.start_ms) if pt.start_ms > 0 else None),
                )
            )
        activities = activities[-6:]

        ctx_hist = [
            self.turn_context_map[t]
            for t in sorted(self.turn_context_map)
            if self.turn_context_map[t] > 0
        ][-24:]
        if len(ctx_hist) < 2 and len(self.step_context_history) >= 2:
            ctx_hist = list(self.step_context_history[-24:])

        bot_origin = (
            classify_bot_user_message(
                self.last_user_prompt_raw,
                automation_prompts=automation_prompts,
                is_teammate_chat=self.is_teammate_chat,
            )
            if self.is_bot
            else ""
        )

        return DshContextState(
            session_id=self.session_id,
            cwd=self.cwd,
            repo_name=self.repo_name,
            git_branch=self.git_branch,
            repo_label=self.repo_label or "DSH",
            title=self.title,
            is_bot=self.is_bot,
            bot_name=self.bot_name,
            bot_turn_origin=bot_origin,
            delegation_depth=self.delegation_depth,
            provider=self.provider,
            model=self.model,
            model_badge=model_badge,
            reasoning_effort=self.reasoning_effort,
            is_local_model=is_local,
            permission_preset=self.permission_preset,
            sandbox_mode=self.sandbox_mode,
            approval_policy=self.approval_policy,
            plan_mode_active=self.plan_mode_active,
            goal_active=self.goal_active,
            goal_title=self.goal_title,
            goal_round=self.goal_round,
            used_tokens=self.used_tokens,
            max_tokens=self.max_tokens,
            used_percent=used_pct,
            categories=self._build_categories(),
            cache_hit_percent=cache_hit_pct,
            latest_cache_hit_percent=self.latest_cache_hit_percent,
            total_cache_read_tokens=self.total_cache_read_tokens,
            total_uncached_input_tokens=self.total_uncached_input_tokens,
            total_output_tokens=self.total_output_tokens,
            context_history=ctx_hist,
            compaction_count=self.compaction_count,
            is_compacting=self.is_compacting,
            turn_count=max(self.turn_count, self.current_turn),
            step_count=self.step_count,
            current_step=cur_step,
            tool_count=self.tool_count,
            llm_ms=self.llm_ms,
            last_step_llm_ms=self.last_step_llm_ms,
            tool_ms=self.tool_ms,
            ttft_ms_total=self.ttft_ms_total,
            ttft_steps=self.ttft_steps,
            avg_ttft_ms=avg_ttft_ms,
            decode_ms=self.decode_ms,
            decode_tokens=self.decode_tokens,
            latest_tps=self.latest_tps,
            avg_tps=avg_tps,
            reasoning_ms=self.reasoning_ms,
            text_ms=self.text_ms,
            thinking_ratio_percent=thinking_ratio,
            elapsed_ms=elapsed_ms,
            phase_elapsed_ms=phase_elapsed_ms,
            silent_ms=silent_ms,
            status=status,
            phase=phase,
            phase_detail=phase_detail,
            waiting=waiting,
            retry_count=self.retry_count,
            retry_reason=self.retry_reason,
            tasks=tasks,
            completed=completed_tasks,
            total=total_tasks,
            percent=task_percent,
            active_jobs=active_jobs,
            recent_jobs=list(self.settled_jobs[-6:]),
            recent_activity=activities,
            recent_steps=self._build_recent_steps(
                phase=phase,
                wall_ms=wall_ms,
                phase_elapsed_ms=phase_elapsed_ms,
            ),
            active_subagents=self.active_subagents,
            last_event_seq=self.last_event_seq,
            last_event_time_ms=self.last_event_time_ms,
            updated_at=mono_s,
        )


@dataclass
class _SessionFoldEntry:
    ino: int
    byte_offset: int
    file_size: int
    mtime_ns: int
    folder: DshSessionFolder


class DshContextCollector:
    """Zero-token incremental multi-frame zstd collector for DeepSeek Harness sessions."""

    _MAX_CANDIDATES = 12

    def __init__(self, config: DshHudConfig) -> None:
        self.config = config
        self._cache: dict[Path, _SessionFoldEntry] = {}
        self._fail_streak: int = 0
        self._backoff_until: float = 0.0
        self._last_error: str = ""
        self._last_success_at: float = 0.0
        self._warned_reason: str = ""
        self._last_winning_key: tuple[Any, ...] | None = None
        self._last_poll_sig: tuple[Any, ...] | None = None
        self._last_running_session_id: str = ""
        self._last_running_nonbot_session_id: str = ""
        self._automations_by_bot: dict[str, list[str]] = {}
        self._automations_all: list[str] = []
        self._automations_next_refresh_mono: float = 0.0
        self._automations_ttl_sec: float = 300.0
        self._last_root_mtime_ns: int = -1
        self._last_ws_mtimes: dict[Path, int] = {}
        self._last_candidates_meta: list[tuple[Path, str]] = []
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

    def _record_failure(self, now_mono: float, err: str, *, reason_key: str = "error") -> None:
        self._fail_streak = min(self._fail_streak + 1, 6)
        delay = min(60.0, 5.0 * (2 ** (self._fail_streak - 1)))
        self._backoff_until = now_mono + delay
        self._last_error = err
        self._warn_once(reason_key, err)

    def _is_excluded(self, encoded_dir: str, cwd: str = "") -> bool:
        patterns = getattr(self.config, "exclude_cwd_globs", None) or []
        for pat in patterns:
            clean_pat = str(pat or "").strip()
            if not clean_pat:
                continue
            if encoded_dir and fnmatch.fnmatch(encoded_dir, clean_pat):
                return True
            if cwd and fnmatch.fnmatch(cwd, clean_pat):
                return True
        return False

    def _discover_candidate_files(
        self,
        *,
        now_mono: float | None = None,
        force_full: bool = False,
    ) -> list[tuple[Path, str, os.stat_result]]:
        root = self.sessions_dir
        if not root.is_dir():
            self._last_root_mtime_ns = -1
            self._last_ws_mtimes = {}
            self._last_candidates_meta = []
            return []

        now_m = time.monotonic() if now_mono is None else float(now_mono)
        try:
            root_mtime_ns = root.stat().st_mtime_ns
        except OSError:
            return []

        if (
            not force_full
            and self._last_candidates_meta
            and root_mtime_ns == self._last_root_mtime_ns
            and (now_m - self._last_full_scan_mono) < self._full_scan_interval_sec
        ):
            dirs_ok = True
            for ws_path, prev_mtime in self._last_ws_mtimes.items():
                try:
                    if ws_path.stat().st_mtime_ns != prev_mtime:
                        dirs_ok = False
                        break
                except OSError:
                    dirs_ok = False
                    break
            if dirs_ok:
                fast: list[tuple[Path, str, os.stat_result]] = []
                for fpath, ws_name in self._last_candidates_meta:
                    try:
                        fast.append((fpath, ws_name, fpath.stat(follow_symlinks=False)))
                    except OSError:
                        dirs_ok = False
                        break
                if dirs_ok:
                    fast.sort(key=lambda item: item[2].st_mtime_ns, reverse=True)
                    return fast[: self._MAX_CANDIDATES]

        bot_mode = str(getattr(self.config, "bot_mode", "deprioritize") or "deprioritize").strip().lower()
        found: list[tuple[Path, str, os.stat_result]] = []
        ws_mtimes: dict[Path, int] = {}

        try:
            with os.scandir(root) as ws_it:
                for ws_entry in ws_it:
                    if not ws_entry.is_dir(follow_symlinks=False):
                        continue
                    ws_name = ws_entry.name
                    if ws_name.startswith(".") or ws_name == "trash":
                        continue
                    if self._is_excluded(ws_name):
                        continue
                    if bot_mode == "ignore":
                        _, _, is_bot, _ = detect_dsh_workspace("", ws_name)
                        if is_bot:
                            continue
                    ws_path = Path(ws_entry.path)
                    try:
                        ws_mtimes[ws_path] = ws_entry.stat(follow_symlinks=False).st_mtime_ns
                    except OSError:
                        continue
                    try:
                        with os.scandir(ws_entry.path) as sess_it:
                            for sess_entry in sess_it:
                                if not sess_entry.is_dir(follow_symlinks=False):
                                    continue
                                if sess_entry.name.startswith("."):
                                    continue
                                target = self._pick_session_log_file(Path(sess_entry.path))
                                if target is None:
                                    continue
                                try:
                                    st = target.stat(follow_symlinks=False)
                                except OSError:
                                    continue
                                found.append((target, ws_name, st))
                    except OSError:
                        continue
        except OSError:
            return []

        found.sort(key=lambda item: item[2].st_mtime_ns, reverse=True)
        picked = found[: self._MAX_CANDIDATES]
        self._last_root_mtime_ns = root_mtime_ns
        self._last_ws_mtimes = ws_mtimes
        self._last_candidates_meta = [(p, ws) for p, ws, _ in picked]
        self._last_full_scan_mono = now_m
        return picked

    @staticmethod
    def _pick_session_log_file(session_dir: Path) -> Path | None:
        v4_zstd = session_dir / "session.v4.jsonl.zstd"
        if v4_zstd.is_file():
            return v4_zstd
        try:
            with os.scandir(session_dir) as it:
                zstds: list[Path] = []
                raws: list[Path] = []
                for entry in it:
                    name = entry.name
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    if name.startswith("session") and name.endswith(".jsonl.zstd"):
                        zstds.append(Path(entry.path))
                    elif name.startswith("session") and name.endswith(".jsonl"):
                        raws.append(Path(entry.path))
                if zstds:
                    zstds.sort(reverse=True)
                    return zstds[0]
                if raws:
                    raws.sort(reverse=True)
                    return raws[0]
        except OSError:
            return None
        return None

    def _update_entry(self, path: Path, encoded_dir: str, st: os.stat_result) -> DshSessionFolder:
        prev = self._cache.get(path)
        reset = (
            prev is None
            or prev.ino != st.st_ino
            or st.st_size < prev.byte_offset
        )
        if reset:
            folder = DshSessionFolder(encoded_dir=encoded_dir)
            byte_offset = 0
        else:
            folder = prev.folder
            byte_offset = prev.byte_offset

        if st.st_size > byte_offset:
            with path.open("rb") as fh:
                fh.seek(byte_offset)
                tail = fh.read()

            if path.name.endswith(".zstd"):
                decoded, consumed = decode_zstd_frames(tail, zstd_path=self.config.zstd_path)
            else:
                decoded, consumed = decode_jsonl_lines(tail)

            if consumed > 0:
                text = decoded.decode("utf-8", errors="replace")
                for line in text.splitlines():
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        obj = json.loads(stripped)
                    except json.JSONDecodeError:
                        continue
                    folder.feed_event(obj)
                byte_offset += consumed

        self._cache[path] = _SessionFoldEntry(
            ino=st.st_ino,
            byte_offset=byte_offset,
            file_size=st.st_size,
            mtime_ns=st.st_mtime_ns,
            folder=folder,
        )
        return folder

    def _fetch_orca_automations(self) -> tuple[dict[str, list[str]], list[str]]:
        """Fetch configured Orca automation prompts grouped by `botId` (best-effort)."""
        try:
            proc = subprocess.run(
                ["orca", "automations", "list", "--json"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return {}, []

        if proc.returncode != 0 or not proc.stdout:
            return {}, []

        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return {}, []

        res = payload.get("result") if isinstance(payload, dict) else None
        autos = res.get("automations") if isinstance(res, dict) else None
        if not isinstance(autos, list):
            return {}, []

        by_bot: dict[str, list[str]] = {}
        all_prompts: list[str] = []
        for item in autos:
            if not isinstance(item, dict):
                continue
            prompt = str(item.get("prompt") or "").strip()
            if not prompt:
                continue
            all_prompts.append(prompt)
            bot_info = item.get("bot")
            bot_id = str(bot_info.get("botId") or "").strip() if isinstance(bot_info, dict) else ""
            if bot_id:
                by_bot.setdefault(bot_id, []).append(prompt)
        return by_bot, all_prompts

    def _ensure_orca_automations(self, now_mono: float) -> None:
        if now_mono < self._automations_next_refresh_mono:
            return
        by_bot, all_prompts = self._fetch_orca_automations()
        self._automations_by_bot = by_bot
        self._automations_all = all_prompts
        self._automations_next_refresh_mono = now_mono + self._automations_ttl_sec

    def _automation_prompts_for_folder(self, folder: DshSessionFolder) -> list[str]:
        if folder.bot_id and folder.bot_id in self._automations_by_bot:
            scoped = self._automations_by_bot[folder.bot_id]
            seen = set(scoped)
            return [*scoped, *(p for p in self._automations_all if p not in seen)]
        return list(self._automations_all)

    def _arbitrate(
        self,
        candidates: list[DshContextState],
        *,
        now_wall_ms: float | None = None,
        nonbot_review_hold_sec: float = 0.0,
    ) -> DshContextState | None:
        if not candidates:
            return None

        bot_mode = str(getattr(self.config, "bot_mode", "deprioritize") or "deprioritize").strip().lower()
        if bot_mode == "ignore":
            visible = [c for c in candidates if not c.is_bot]
        elif bot_mode == "deprioritize":
            visible = [
                c
                for c in candidates
                if not (c.is_bot and c.bot_turn_origin in HIDDEN_BOT_ORIGINS)
            ]
        else:
            visible = list(candidates)

        if not visible:
            return None

        running_all = [c for c in visible if c.status == "running"]
        running_nonbots = [c for c in running_all if not c.is_bot]
        running_bots = [c for c in running_all if c.is_bot]
        if running_nonbots:
            newest_nb = max(running_nonbots, key=lambda c: (int(c.last_event_time_ms), int(c.last_event_seq)))
            self._last_running_nonbot_session_id = newest_nb.session_id

        wall_ms = float(now_wall_ms or 0.0)
        hold_ms = max(0.0, float(nonbot_review_hold_sec)) * 1000.0

        def _pick_key(c: DshContextState) -> tuple[int, int, int]:
            is_wait = 1 if (c.status == "running" and c.phase == "waiting") else 0
            is_empty_idle = c.status == "idle" and c.turn_count == 0 and c.step_count == 0
            if is_empty_idle:
                tier = -2
            elif bot_mode == "include":
                if is_wait:
                    tier = 4
                elif c.status == "running":
                    tier = 3
                else:
                    tier = 0
            elif bot_mode == "ignore":
                if is_wait:
                    tier = 5
                elif c.status == "running":
                    tier = 4
                else:
                    tier = 0
            else:
                # deprioritize: non-bot running (5/4) > non-bot recent review (3) > L3 bot (2/1) > non-bot idle (0) > L3 bot idle (-1)
                if not c.is_bot:
                    if is_wait:
                        tier = 5
                    elif c.status == "running":
                        tier = 4
                    elif (
                        hold_ms > 0.0
                        and self._last_running_nonbot_session_id
                        and c.session_id == self._last_running_nonbot_session_id
                        and wall_ms > 0.0
                        and 0.0 <= (wall_ms - float(c.last_event_time_ms)) <= hold_ms
                    ):
                        tier = 3
                    else:
                        tier = 0
                else:
                    if is_wait:
                        tier = 2
                    elif c.status == "running":
                        tier = 1
                    else:
                        tier = -1
            return (tier, int(c.last_event_time_ms), int(c.last_event_seq))

        winner = max(visible, key=_pick_key)
        if winner.status == "running":
            self._last_running_session_id = winner.session_id
            if not winner.is_bot:
                self._last_running_nonbot_session_id = winner.session_id
        winner.concurrent_running_sessions = len(running_all)
        winner.concurrent_bot_sessions = len(running_bots)
        return winner

    def poll(
        self,
        *,
        force: bool = False,
        now_mono: float | None = None,
        now_wall_ms: float | None = None,
        nonbot_review_hold_sec: float = 0.0,
    ) -> DshContextState | None:
        """Scan DSH sessions, incrementally decode changed zstd tails, and arbitrate active session."""
        if not self.config.enabled:
            return None

        now_m = time.monotonic() if now_mono is None else float(now_mono)
        if not force and now_m < self._backoff_until:
            return None

        candidates_meta = self._discover_candidate_files(now_mono=now_m, force_full=force)
        active_paths = {p for p, _, _ in candidates_meta}
        for stale_p in [k for k in self._cache if k not in active_paths]:
            del self._cache[stale_p]

        if not candidates_meta:
            self._fail_streak = 0
            self._backoff_until = 0.0
            self._last_error = ""
            self._warned_reason = ""
            self._last_success_at = now_m
            sig = ("", "idle", "", -1, 0, 0, 0)
            if not force and self._last_poll_sig == sig:
                return None
            self._last_poll_sig = sig
            return DshContextState(updated_at=now_m)

        bot_mode = str(getattr(self.config, "bot_mode", "deprioritize") or "deprioritize").strip().lower()
        snapshots: list[DshContextState] = []
        wall_ms = time.time() * 1000.0 if now_wall_ms is None else float(now_wall_ms)

        try:
            folders: list[tuple[str, DshSessionFolder]] = []
            has_bot_folder = False
            for path, ws_name, st in candidates_meta:
                folder = self._update_entry(path, ws_name, st)
                if self._is_excluded(ws_name, folder.cwd):
                    continue
                if bot_mode == "ignore" and folder.is_bot:
                    continue
                if folder.is_bot:
                    has_bot_folder = True
                folders.append((ws_name, folder))

            if bot_mode == "deprioritize" and has_bot_folder:
                self._ensure_orca_automations(now_m)

            for _, folder in folders:
                auto_prompts = (
                    self._automation_prompts_for_folder(folder)
                    if (bot_mode == "deprioritize" and folder.is_bot)
                    else ()
                )
                snap = folder.build_snapshot(
                    now_wall_ms=wall_ms,
                    now_mono=now_m,
                    stale_running_sec=self.config.stale_running_sec,
                    automation_prompts=auto_prompts,
                )
                snapshots.append(snap)
        except Exception as exc:
            self._record_failure(now_m, f"DSH collector failed: {exc}", reason_key="dsh_decode_error")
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
            sig = ("", "idle", "", -1, 0, 0, 0)
            if not force and self._last_poll_sig == sig:
                return None
            self._last_poll_sig = sig
            return DshContextState(updated_at=now_m)
        poll_sig = (
            winner.session_id,
            winner.status,
            winner.bot_turn_origin,
            winner.last_event_seq,
            winner.last_event_time_ms,
            winner.concurrent_running_sessions,
            winner.concurrent_bot_sessions,
        )
        if not force and winner.status != "running" and poll_sig == self._last_poll_sig:
            return None
        self._last_poll_sig = poll_sig
        return winner
