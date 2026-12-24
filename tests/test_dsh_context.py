"""Tests for standalone DeepSeek Harness (DSH) context collector, incremental zstd decoding, and runtime kill-switch."""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import shutil
import subprocess
import time

import pytest
from PIL import Image

from turing_screen.app import DisplayRuntime
from turing_screen.collectors import dsh_context as dsh_mod
from turing_screen.collectors.dsh_context import (
    DshContextCollector,
    DshSessionFolder,
    decode_jsonl_lines,
    decode_zstd_frames,
    detect_dsh_workspace,
    format_dsh_model_badge,
    resolve_git_branch,
    sanitize_dsh_title,
    summarize_tool_args,
)
from turing_screen.protocol import Orientation
from turing_screen.renderer import PageRenderer
from turing_screen.renderer.config import DEFAULT_CONFIG_PATH, DshHudConfig, PageConfig, load_config
from turing_screen.renderer.fonts import get_font
from turing_screen.renderer.widgets import parse_color, wrap_text
from turing_screen.state import (
    AiActivityItem,
    AiContextCategory,
    AiContextState,
    AiTaskItem,
    AiTrendsOverlay,
    CardItem,
    CardOverlay,
    DshContextState,
    DshJobItem,
    DshStepItem,
    DshTrendsOverlay,
    DshWaitingInfo,
    MediaPlaybackState,
    NoticeOverlay,
)


def _compress_zstd(data: bytes) -> bytes:
    if dsh_mod._STDLIB_ZSTD is not None:
        return dsh_mod._STDLIB_ZSTD.compress(data)
    if dsh_mod._ZSTANDARD_MOD is not None:
        return dsh_mod._ZSTANDARD_MOD.ZstdCompressor().compress(data)
    zstd_bin = shutil.which("zstd")
    if not zstd_bin:
        pytest.skip("No zstd encoder available in test environment")
    proc = subprocess.run([zstd_bin, "-c"], input=data, capture_output=True, check=True)
    return proc.stdout


def _encode_jsonl_events(events: list[dict]) -> bytes:
    return ("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n").encode("utf-8")


def _write_session_frames(
    root: Path,
    encoded_ws: str,
    session_id: str,
    frames: list[list[dict]],
    *,
    raw_jsonl: bool = False,
) -> Path:
    sdir = root / encoded_ws / session_id
    sdir.mkdir(parents=True, exist_ok=True)
    if raw_jsonl:
        target = sdir / "session.v4.jsonl"
        payload = b"".join(_encode_jsonl_events(fr) for fr in frames)
        target.write_bytes(payload)
    else:
        target = sdir / "session.v4.jsonl.zstd"
        payload = b"".join(_compress_zstd(_encode_jsonl_events(fr)) for fr in frames)
        target.write_bytes(payload)
    return target


def test_dsh_hud_config_defaults_clamping_and_yaml(tmp_path):
    default_cfg = load_config(DEFAULT_CONFIG_PATH)
    assert default_cfg.dsh_hud.enabled is False
    assert default_cfg.dsh_hud.auto_switch is True
    assert default_cfg.dsh_hud.poll_interval_sec == 2.0
    assert default_cfg.dsh_hud.idle_return_sec == 20.0
    assert default_cfg.dsh_hud.long_task_notify_sec == 30.0
    assert default_cfg.dsh_hud.stale_running_sec == 180.0
    assert default_cfg.dsh_hud.bot_mode == "deprioritize"
    assert default_cfg.dsh_hud.exclude_cwd_globs == ["*acp-tool-free-run*", "*acp-listing-sessions*"]
    assert default_cfg.dsh_hud.zstd_path == "zstd"

    custom = tmp_path / "dsh.yaml"
    custom.write_text(
        """
dsh_hud:
  enabled: true
  auto_switch: false
  poll_interval_sec: 0.1
  idle_return_sec: -5
  stale_running_sec: 2.0
  cache_warn_threshold: 150.0
  context_warn_threshold: -10.0
  bot_mode: "INVALID_MODE"
  exclude_cwd_globs: []
  sessions_dir: "/tmp/dsh-sess"
""",
        encoding="utf-8",
    )
    cfg = load_config(custom)
    assert cfg.dsh_hud.enabled is True
    assert cfg.dsh_hud.auto_switch is False
    assert cfg.dsh_hud.poll_interval_sec == 0.5
    assert cfg.dsh_hud.idle_return_sec == 0.0
    assert cfg.dsh_hud.stale_running_sec == 15.0
    assert cfg.dsh_hud.cache_warn_threshold == 100.0
    assert cfg.dsh_hud.context_warn_threshold == 0.0
    assert cfg.dsh_hud.bot_mode == "deprioritize"
    assert cfg.dsh_hud.exclude_cwd_globs == []
    assert cfg.dsh_hud.sessions_dir == "/tmp/dsh-sess"

    str_excl = tmp_path / "str.yaml"
    str_excl.write_text(
        """
dsh_hud:
  bot_mode: "ignore"
  exclude_cwd_globs: "*tmp-bot*"
""",
        encoding="utf-8",
    )
    cfg2 = load_config(str_excl)
    assert cfg2.dsh_hud.bot_mode == "ignore"
    assert cfg2.dsh_hud.exclude_cwd_globs == ["*tmp-bot*"]


def test_zstd_incremental_multiframe_truncated_tail_and_jsonl_fallback(monkeypatch):
    f1 = _compress_zstd(_encode_jsonl_events([{"type": "session", "id": "s1"}]))
    f2 = _compress_zstd(_encode_jsonl_events([{"type": "turn/start", "data": {"turn": 1}}]))
    f3 = _compress_zstd(_encode_jsonl_events([{"type": "turn/end", "data": {"turn": 1}}]))

    # Truncated trailing frame leaves byte offset cleanly at end of frame 2
    partial = f1 + f2 + f3[: max(1, len(f3) // 2)]
    out1, consumed1 = decode_zstd_frames(partial)
    assert consumed1 == len(f1) + len(f2)
    lines1 = [json.loads(l) for l in out1.decode("utf-8").splitlines() if l.strip()]
    assert [e["type"] for e in lines1] == ["session", "turn/start"]

    # Completing frame 3 on remaining tail resumes cleanly
    rem = partial[consumed1:] + f3[max(1, len(f3) // 2) :]
    out2, consumed2 = decode_zstd_frames(rem)
    assert consumed2 == len(rem)
    lines2 = [json.loads(l) for l in out2.decode("utf-8").splitlines() if l.strip()]
    assert [e["type"] for e in lines2] == ["turn/end"]

    # Uncompressed JSONL defers incomplete trailing line
    raw_partial = b'{"type":"session","id":"s1"}\n{"type":"turn/'
    j_out, j_consumed = decode_jsonl_lines(raw_partial)
    assert j_out == b'{"type":"session","id":"s1"}\n'
    assert j_consumed == len(j_out)

    # CLI fallback path (if zstd CLI is present)
    zstd_bin = shutil.which("zstd")
    if zstd_bin:
        monkeypatch.setattr(dsh_mod, "_STDLIB_ZSTD", None)
        monkeypatch.setattr(dsh_mod, "_ZSTANDARD_MOD", None)
        cli_out, cli_consumed = decode_zstd_frames(partial, zstd_path=zstd_bin)
        assert cli_consumed == len(f1) + len(f2)
        cli_lines = [json.loads(l) for l in cli_out.decode("utf-8").splitlines() if l.strip()]
        assert [e["type"] for e in cli_lines] == ["session", "turn/start"]


def test_dsh_helpers_git_branch_bot_model_and_tool_args(tmp_path):
    # Normal repo .git/HEAD
    repo = tmp_path / "turing-screen-mcp"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/feat/dsh-hud\n", encoding="utf-8")
    assert resolve_git_branch(str(repo)) == "feat/dsh-hud"
    rname, rlabel, is_bot, bname = detect_dsh_workspace(str(repo))
    assert (rname, rlabel, is_bot, bname) == ("turing-screen-mcp", "turing-screen-mcp · feat/dsh-hud", False, "")

    # Worktree .git file pointing to gitdir
    wt_repo = tmp_path / "wt-repo"
    wt_repo.mkdir()
    wt_gitdir = tmp_path / "main-repo" / ".git" / "worktrees" / "wt-repo"
    wt_gitdir.mkdir(parents=True)
    (wt_gitdir / "HEAD").write_text("ref: refs/heads/worktree-1\n", encoding="utf-8")
    (wt_repo / ".git").write_text(f"gitdir: {wt_gitdir}\n", encoding="utf-8")
    assert resolve_git_branch(str(wt_repo)) == "worktree-1"

    # Bot detection via cwd & encoded dir
    assert detect_dsh_workspace("/Users/demo/.orca/bots/chief") == ("chief", "Bot · chief", True, "chief")
    assert detect_dsh_workspace("", "--Users-demo-.orca-bots-obs-2--") == ("obs-2", "Bot · obs-2", True, "obs-2")

    # Model badge formatting
    assert format_dsh_model_badge("deepseek-official", "deepseek-flash") == ("DS Flash", False)
    assert format_dsh_model_badge("deepseek-official", "deepseek-v4-flash") == ("DS4 Flash", False)
    assert format_dsh_model_badge("deepseek-official", "deepseek-reasoner") == ("DS R1", False)
    assert format_dsh_model_badge("omlx", "qw38") == ("qw38 本地", True)

    # Tool argument summarizer
    assert summarize_tool_args("bash", json.dumps({"description": "Run tests", "command": "pytest -q"})) == "Run tests"
    assert summarize_tool_args("bash", json.dumps({"command": "git status\necho ok"})) == "git status"
    assert summarize_tool_args("read", json.dumps({"file_path": "/a/b/engine.py"})) == "engine.py"
    assert summarize_tool_args("grep", json.dumps({"pattern": "dsh_hud"})) == "dsh_hud"
    assert summarize_tool_args("apply_patch", json.dumps({"input": "*** Begin Patch"})) == "apply_patch"
    assert (
        summarize_tool_args(
            "ask_user_question",
            json.dumps({"questions": [{"question": "要保留原有 UI 吗？"}]}),
        )
        == "要保留原有 UI 吗？"
    )


def test_dsh_session_folder_full_event_lifecycle(tmp_path):
    repo = tmp_path / "demo-proj"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    folder = DshSessionFolder(encoded_dir="--tmp-demo-proj--")
    t0 = 1_797_300_000_000
    events = [
        {"type": "session", "id": "sess-1", "createdAt": t0, "cwd": str(repo), "delegationDepth": 0},
        {"type": "session/title", "seq": 1, "time": t0 + 10, "data": {"title": "修复 DSH 采集"}},
        {"type": "permission/preset", "seq": 2, "time": t0 + 11, "data": {"preset": "workspace-write"}},
        {"type": "sandbox/mode", "seq": 3, "time": t0 + 12, "data": {"mode": "workspace-write"}},
        {"type": "approval/policy", "seq": 4, "time": t0 + 13, "data": {"policy": "ask"}},
        {"type": "model/selection", "seq": 5, "time": t0 + 14, "data": {"provider": "omlx", "model": "qw38"}},
        {
            "type": "request/header",
            "seq": 6,
            "time": t0 + 15,
            "data": {
                "header": {
                    "config": {"provider": "deepseek-official", "model": "deepseek-flash", "reasoningEffort": "high"},
                    "tools": [{"name": "bash", "description": "x" * 400}],
                }
            },
        },
        {"type": "request/context", "seq": 7, "time": t0 + 16, "data": {"contextWindow": 1_000_000}},
        {"type": "plan/mode", "seq": 8, "time": t0 + 17, "data": {"active": True}},
        {
            "type": "goal/change",
            "seq": 9,
            "time": t0 + 18,
            "data": {"operation": "create", "goal": {"objective": "完成 DSH 接入", "phase": "active"}, "roundsStarted": 2},
        },
        {
            "type": "system/message",
            "seq": 10,
            "time": t0 + 19,
            "data": {"message": {"role": "system", "content": [{"type": "text", "text": "sys " * 100}]}},
        },
        {"type": "turn/start", "seq": 11, "time": t0 + 100, "data": {"turn": 1}},
        {"type": "user/message", "seq": 12, "time": t0 + 101, "data": {"content": [{"type": "text", "text": "hello " * 80}]}},
        {"type": "step/start", "seq": 13, "time": t0 + 200, "data": {"turn": 1, "step": 1}},
        {
            "type": "llm/retry",
            "seq": 14,
            "time": t0 + 300,
            "data": {"retry": 1, "failure": {"message": "Upstream busy", "code": "OVERLOADED", "status": 503}},
        },
    ]
    for ev in events:
        folder.feed_event(ev)

    snap_retry = folder.build_snapshot(now_wall_ms=t0 + 1500, now_mono=10.0)
    assert snap_retry.status == "running"
    assert snap_retry.phase == "retrying"
    assert snap_retry.retry_count == 1
    assert snap_retry.retry_reason == "Upstream busy"
    assert snap_retry.plan_mode_active is True
    assert snap_retry.goal_active is True
    assert snap_retry.goal_title == "完成 DSH 接入"
    assert snap_retry.goal_round == 2
    assert snap_retry.model_badge == "DS Flash"
    assert snap_retry.repo_label == "demo-proj · main"

    # Retry succeeds -> step/start + assistant/message with stream timing -> tool/call -> approval/asked
    events2 = [
        {"type": "llm/retry-started", "seq": 15, "time": t0 + 2000, "data": {"retry": 1}},
        {"type": "step/start", "seq": 16, "time": t0 + 2000, "data": {"turn": 1, "step": 1}},
        {
            "type": "assistant/message",
            "seq": 17,
            "time": t0 + 3500,
            "data": {
                "turn": 1,
                "step": 1,
                "usage": {"inputTokens": 20_000, "outputTokens": 200, "cacheReadTokens": 80_000, "totalTokens": 100_200},
                "message": {
                    "role": "assistant",
                    "content": [{"type": "reasoning", "text": "thinking"}, {"type": "text", "text": "ok"}],
                },
                "stream": [
                    {"type": "reasoning-chunks", "time0": t0 + 2300, "dt": [300, 300]},
                    {"type": "text-chunks", "time0": t0 + 2900, "dt": [200, 200]},
                ],
            },
        },
        {"type": "step/end", "seq": 18, "time": t0 + 3510, "data": {"turn": 1, "step": 1}},
        {
            "type": "todo/write",
            "seq": 19,
            "time": t0 + 3520,
            "data": {
                "todos": [
                    {"content": "解析格式", "status": "completed"},
                    {"content": "执行单测", "status": "in_progress"},
                    {"content": "输出总结", "status": "pending"},
                ]
            },
        },
        {
            "type": "tool/call",
            "seq": 20,
            "time": t0 + 3600,
            "data": {"callId": "c-bash", "name": "bash", "arguments": json.dumps({"command": "pytest -q"})},
        },
        {
            "type": "approval/asked",
            "seq": 21,
            "time": t0 + 3650,
            "data": {"id": "apr-1", "toolName": "bash", "callId": "c-bash", "reason": "需要外部目录写入权限"},
        },
    ]
    for ev in events2:
        folder.feed_event(ev)

    snap_wait = folder.build_snapshot(now_wall_ms=t0 + 6650, now_mono=15.0)
    assert snap_wait.status == "running"
    assert snap_wait.phase == "waiting"
    assert snap_wait.waiting is not None
    assert snap_wait.waiting.kind == "approval"
    assert snap_wait.waiting.reason == "需要外部目录写入权限"
    assert snap_wait.phase_elapsed_ms == 3000.0
    assert snap_wait.used_tokens == 100_000
    assert snap_wait.max_tokens == 1_000_000
    assert snap_wait.used_percent == 10.0
    assert sum(c.tokens for c in snap_wait.categories) == 100_000
    assert snap_wait.cache_hit_percent == 80.0
    assert snap_wait.avg_ttft_ms == 300.0
    assert snap_wait.thinking_ratio_percent == 60.0
    assert snap_wait.latest_tps == 200.0
    assert snap_wait.completed == 1
    assert snap_wait.total == 3
    assert snap_wait.percent == 33.3
    # Waiting session must NOT be marked stale even after huge silence
    snap_wait_long = folder.build_snapshot(now_wall_ms=t0 + 999_999, now_mono=999.0, stale_running_sec=15.0)
    assert snap_wait_long.status == "running"

    # Decide approval + job settled BEFORE tool/result (real DSH ordering!)
    events3 = [
        {"type": "approval/decided", "seq": 22, "time": t0 + 7000, "data": {"id": "apr-1", "outcome": "allowed-once"}},
        {
            "type": "job/registered",
            "seq": 23,
            "time": t0 + 7010,
            "data": {"jobId": "job-1", "kind": "bash", "label": "pytest -q", "startedAt": t0 + 7010, "toolCall": {"callId": "c-bash"}},
        },
        {
            "type": "job/settled",
            "seq": 24,
            "time": t0 + 8010,
            "data": {
                "jobId": "job-1",
                "kind": "bash",
                "label": "pytest -q",
                "startedAt": t0 + 7010,
                "finishedAt": t0 + 8010,
                "status": "completed",
                "detail": "exit code: 2",
                "toolCall": {"callId": "c-bash"},
            },
        },
        {
            "type": "tool/result",
            "seq": 25,
            "time": t0 + 8020,
            "data": {"message": {"role": "tool", "toolCallId": "c-bash", "content": [{"type": "text", "text": "2 failed"}]}},
        },
        # ask_user_question enters waiting(question), then tool/result clears it
        {
            "type": "tool/call",
            "seq": 26,
            "time": t0 + 8100,
            "data": {
                "callId": "c-q",
                "name": "ask_user_question",
                "arguments": json.dumps({"questions": [{"question": "是否继续？"}]}),
            },
        },
    ]
    for ev in events3:
        folder.feed_event(ev)

    snap_q = folder.build_snapshot(now_wall_ms=t0 + 9100, now_mono=20.0)
    assert snap_q.phase == "waiting"
    assert snap_q.waiting is not None and snap_q.waiting.kind == "question"
    assert snap_q.recent_jobs[-1].status == "failed"
    assert snap_q.recent_jobs[-1].exit_code == 2
    assert snap_q.recent_activity[0].status == "failed"
    assert "[exit 2]" in snap_q.recent_activity[0].detail

    # Close question, run compaction, then abort turn
    events4 = [
        {"type": "tool/result", "seq": 27, "time": t0 + 9500, "data": {"callId": "c-q", "content": "yes"}},
        {"type": "compaction/start", "seq": 28, "time": t0 + 9600, "data": {"turn": 1}},
    ]
    for ev in events4:
        folder.feed_event(ev)
    assert folder.build_snapshot(now_wall_ms=t0 + 9700, now_mono=21.0).phase == "compacting"

    folder.feed_event({"type": "compaction/summary", "seq": 29, "time": t0 + 9800, "data": {"summary": "short summary"}})
    folder.feed_event({"type": "compaction/end", "seq": 30, "time": t0 + 9810, "data": {}})
    folder.feed_event({"type": "turn/end", "seq": 31, "time": t0 + 10000, "data": {"turn": 1, "reason": {"kind": "aborted"}}})

    snap_abort = folder.build_snapshot(now_wall_ms=t0 + 10500, now_mono=22.0)
    assert snap_abort.status == "aborted"
    assert snap_abort.compaction_count == 1
    assert snap_abort.is_compacting is False
    assert snap_abort.context_history == [100_000]

    # Next turn resets todos & aborted flag, and checks orphan stale transition
    folder.feed_event({"type": "turn/start", "seq": 32, "time": t0 + 11000, "data": {"turn": 2}})
    snap_stale = folder.build_snapshot(now_wall_ms=t0 + 250_000, now_mono=50.0, stale_running_sec=60.0)
    assert snap_stale.tasks == []
    assert snap_stale.status == "stale"


def test_dsh_collector_arbitration_filtering_and_incremental_tail(tmp_path):
    sessions_dir = tmp_path / "sessions"
    t0 = 1_797_300_000_000

    # 1. Noise acp-tool-free-run (newest mtime, must be excluded by default)
    _write_session_frames(
        sessions_dir,
        "--tmp-acp-tool-free-run-XYZ--",
        "s-noise",
        [
            [
                {"type": "session", "id": "s-noise", "createdAt": t0, "cwd": "/tmp/acp-tool-free-run-XYZ"},
                {"type": "turn/start", "seq": 1, "time": t0 + 9000, "data": {"turn": 1}},
            ]
        ],
    )

    # 2. Running bot session
    _write_session_frames(
        sessions_dir,
        "--Users-demo-.orca-bots-chief--",
        "s-bot",
        [
            [
                {"type": "session", "id": "s-bot", "createdAt": t0, "cwd": "/Users/demo/.orca/bots/chief"},
                {"type": "turn/start", "seq": 1, "time": t0 + 5000, "data": {"turn": 1}},
            ]
        ],
    )

    # 3. Running interactive dev session (slightly older than bot, should beat bot under deprioritize)
    dev_file = _write_session_frames(
        sessions_dir,
        "--tmp-my-project--",
        "s-dev",
        [
            [
                {"type": "session", "id": "s-dev", "createdAt": t0, "cwd": "/tmp/my-project"},
                {"type": "turn/start", "seq": 1, "time": t0 + 3000, "data": {"turn": 1}},
            ]
        ],
    )

    cfg = DshHudConfig(enabled=True, sessions_dir=str(sessions_dir), bot_mode="deprioritize")
    collector = DshContextCollector(cfg)
    snap1 = collector.poll(force=True, now_mono=10.0, now_wall_ms=t0 + 10_000)
    assert snap1 is not None
    assert snap1.session_id == "s-dev"
    assert snap1.is_bot is False
    assert snap1.concurrent_running_sessions == 2
    assert snap1.concurrent_bot_sessions == 1

    # Incremental append to bot: bot enters waiting -> under deprioritize, non-bot running STILL beats waiting bot!
    bot_file = sessions_dir / "--Users-demo-.orca-bots-chief--" / "s-bot" / "session.v4.jsonl.zstd"
    with bot_file.open("ab") as fh:
        fh.write(
            _compress_zstd(
                _encode_jsonl_events(
                    [
                        {
                            "type": "approval/asked",
                            "seq": 2,
                            "time": t0 + 11_000,
                            "data": {"id": "a1", "toolName": "bash", "reason": "bot needs approval"},
                        }
                    ]
                )
            )
        )
    snap2 = collector.poll(force=True, now_mono=12.0, now_wall_ms=t0 + 12_000)
    assert snap2 is not None
    assert snap2.session_id == "s-dev"

    # Under bot_mode="include", waiting bot wins as expected
    cfg.bot_mode = "include"
    snap_inc = collector.poll(force=True, now_mono=13.0, now_wall_ms=t0 + 12_500)
    assert snap_inc is not None
    assert snap_inc.session_id == "s-bot"
    assert snap_inc.phase == "waiting"
    assert snap_inc.waiting is not None and snap_inc.waiting.reason == "bot needs approval"

    # bot_mode="ignore" hides bot completely even when waiting
    cfg.bot_mode = "ignore"
    snap3 = collector.poll(force=True, now_mono=14.0, now_wall_ms=t0 + 13_000)
    assert snap3 is not None
    assert snap3.session_id == "s-dev"
    assert snap3.concurrent_running_sessions == 1
    assert snap3.concurrent_bot_sessions == 0

    # Raw .jsonl fallback works when .zstd absent
    raw_dir = tmp_path / "raw_sessions"
    _write_session_frames(
        raw_dir,
        "--tmp-raw-proj--",
        "s-raw",
        [
            [
                {"type": "session", "id": "s-raw", "createdAt": t0, "cwd": "/tmp/raw-proj"},
                {"type": "turn/start", "seq": 1, "time": t0 + 100, "data": {"turn": 1}},
                {"type": "turn/end", "seq": 2, "time": t0 + 900, "data": {"turn": 1, "reason": {"kind": "completed"}}},
            ]
        ],
        raw_jsonl=True,
    )
    raw_collector = DshContextCollector(DshHudConfig(enabled=True, sessions_dir=str(raw_dir)))
    raw_snap = raw_collector.poll(force=True, now_mono=1.0, now_wall_ms=t0 + 1000)
    assert raw_snap is not None
    assert raw_snap.session_id == "s-raw"
    assert raw_snap.status == "complete"
    assert dev_file.exists()


def test_runtime_dsh_independent_kill_switch(tmp_path):
    sessions_dir = tmp_path / "sessions"
    t0 = int(time.time() * 1000) - 1000
    _write_session_frames(
        sessions_dir,
        "--tmp-kill-switch--",
        "s-kill",
        [
            [
                {"type": "session", "id": "s-kill", "createdAt": t0, "cwd": "/tmp/kill-switch"},
                {"type": "turn/start", "seq": 1, "time": t0 + 100, "data": {"turn": 1}},
            ]
        ],
        raw_jsonl=True,
    )

    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.dsh_hud.enabled = False
    cfg.dsh_hud.sessions_dir = str(sessions_dir)
    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_ai_hud=False,
        enable_sleep_sync=False,
    )

    # Disabled by default -> zero scanning, empty state
    assert rt._dsh_collector is None
    assert rt.poll_dsh_context_once(force=True) is False
    assert rt.state.get_dsh_context().session_id == ""

    # Hot-enable at runtime -> immediately parses sessions without affecting AGY state
    rt.set_dsh_hud_enabled(True)
    assert rt.config.dsh_hud.enabled is True
    assert rt.state.get_dsh_context().session_id == "s-kill"
    assert rt.state.get_dsh_context().status == "running"
    assert rt.state.dsh_auto_active is True
    assert rt.state.ai_auto_active is False

    # Hot-disable -> clears DSH state cleanly
    rt.set_dsh_hud_enabled(False)
    assert rt.config.dsh_hud.enabled is False
    assert rt.state.get_dsh_context().session_id == ""
    assert rt.state.dsh_auto_active is False
    assert rt.state.dsh_collector_ok is True


def test_dsh_v2_bucket_colors_and_pillow_render_smoke():
    folder = DshSessionFolder(encoded_dir="--tmp-demo--")
    t0 = 1_797_300_000_000
    for ev in (
        {"type": "session", "id": "s-col", "createdAt": t0, "cwd": "/tmp/demo"},
        {"type": "request/header", "seq": 1, "time": t0 + 10, "data": {"header": {"tools": [{"name": "bash"}]}}},
        {"type": "system/message", "seq": 2, "time": t0 + 11, "data": {"message": {"content": [{"type": "text", "text": "sys " * 40}]}}},
        {"type": "turn/start", "seq": 3, "time": t0 + 12, "data": {"turn": 1}},
        {"type": "user/message", "seq": 4, "time": t0 + 13, "data": {"content": [{"type": "text", "text": "msg " * 40}]}},
        {"type": "step/start", "seq": 5, "time": t0 + 14, "data": {"turn": 1, "step": 1}},
        {
            "type": "assistant/message",
            "seq": 6,
            "time": t0 + 500,
            "data": {
                "turn": 1,
                "step": 1,
                "usage": {"inputTokens": 2000, "outputTokens": 100, "cacheReadTokens": 8000, "totalTokens": 10100},
                "message": {"content": [{"type": "text", "text": "ok"}]},
            },
        },
        {"type": "tool/call", "seq": 7, "time": t0 + 510, "data": {"callId": "c1", "name": "bash", "arguments": "{}"}},
        {"type": "tool/result", "seq": 8, "time": t0 + 600, "data": {"callId": "c1", "content": "out " * 40}},
    ):
        folder.feed_event(ev)

    snap_col = folder.build_snapshot(now_wall_ms=t0 + 1000, now_mono=1.0)
    assert [c.label for c in snap_col.categories] == ["对话消息", "工具定义", "系统指令", "工具输出"]
    color_map = {c.label: c.color for c in snap_col.categories}
    assert color_map == {
        "对话消息": "#7DD3FC",
        "工具定义": "#A78BFA",
        "系统指令": "#7C93C9",
        "工具输出": "#C4B5FD",
    }

    # Smoke-render D1 (activity + red exit code + todo + music), D2 (telemetry + empty), D3, D4 in 480x320 and 320x480
    sample_cats = [
        AiContextCategory("对话消息", 7200, 0.7, "#7DD3FC"),
        AiContextCategory("工具定义", 25800, 2.5, "#A78BFA"),
        AiContextCategory("系统指令", 1500, 0.1, "#7C93C9"),
        AiContextCategory("工具输出", 14300, 1.4, "#C4B5FD"),
    ]
    dsh_running_act = DshContextState(
        session_id="s-d1",
        repo_label="turing-screen-mcp · main",
        model_badge="qw38 本地",
        is_local_model=True,
        sandbox_mode="danger-full-access",
        approval_policy="never",
        plan_mode_active=True,
        used_tokens=48808,
        max_tokens=1048576,
        used_percent=4.7,
        categories=sample_cats,
        latest_tps=116.1,
        turn_count=3,
        step_count=15,
        tool_count=16,
        elapsed_ms=72_000,
        phase_elapsed_ms=6_000,
        status="running",
        phase="tool",
        phase_detail="pytest -v",
        concurrent_running_sessions=2,
        recent_activity=[
            AiActivityItem("read", "widgets.py", "complete", 8.0),
            AiActivityItem("edit", "engine.py", "complete", 12.0),
            AiActivityItem("bash", "ruff check [exit 2]", "failed", 1200.0),
            AiActivityItem("bash", "pytest -v", "running", 6000.0),
        ],
    )
    dsh_running_todo = DshContextState(
        session_id="s-d1b",
        repo_label="pi · main",
        model_badge="DS Flash",
        used_tokens=386636,
        max_tokens=1048576,
        used_percent=36.9,
        categories=sample_cats,
        status="running",
        phase="thinking",
        elapsed_ms=120_000,
        tasks=[
            AiTaskItem("1. 解压增量日志", "complete"),
            AiTaskItem("2. 实现渲染视图", "running"),
            AiTaskItem("3. 全量回归测试", "pending"),
            AiTaskItem("4. 验证输出帧", "pending"),
        ],
        completed=1,
        total=4,
        percent=25.0,
    )
    dsh_complete = DshContextState(
        session_id="s-d2",
        repo_label="turing-screen-mcp · main",
        model_badge="qw38 本地",
        is_local_model=True,
        used_tokens=48808,
        max_tokens=1048576,
        used_percent=4.7,
        categories=sample_cats,
        cache_hit_percent=95.2,
        total_cache_read_tokens=563822,
        latest_tps=116.1,
        avg_ttft_ms=1380.3,
        thinking_ratio_percent=87.2,
        llm_ms=69024.0,
        tool_ms=3032.0,
        turn_count=3,
        step_count=15,
        status="complete",
        context_history=[43540, 46200, 48110, 48808],
        compaction_count=1,
    )

    for orientation, exp_size in ((Orientation.LANDSCAPE, (480, 320)), (Orientation.PORTRAIT, (320, 480))):
        cfg = load_config(DEFAULT_CONFIG_PATH)
        cfg.display.orientation = orientation
        cfg.dsh_hud.enabled = True
        cfg.pages.append(PageConfig(id="dsh_hud", title="DSH", type="dsh_hud"))
        renderer = PageRenderer(cfg)
        rt = DisplayRuntime(
            config=cfg,
            enable_hardware=False,
            enable_mqtt=False,
            enable_ha_api=False,
            enable_media=False,
            enable_ai_hud=False,
            enable_dsh_hud=False,
            enable_sleep_sync=False,
        )
        rt.state.set_page("dsh_hud")

        # Empty state D2
        im_empty = renderer.render(rt.state, now=datetime(2026, 12, 17, 19, 30))
        assert im_empty.size == exp_size

        # D1 activity without & with music
        rt.state.set_dsh_context(dsh_running_act)
        assert renderer.render(rt.state).size == exp_size
        rt.state.set_media(MediaPlaybackState(is_playing=True, title="夜曲", artist="周杰伦", duration_sec=226, elapsed_sec=96))
        assert renderer.render(rt.state).size == exp_size

        # D1 todo with music
        rt.state.set_dsh_context(dsh_running_todo)
        assert renderer.render(rt.state).size == exp_size

        # D2 telemetry with & without music
        rt.state.set_dsh_context(dsh_complete)
        assert renderer.render(rt.state).size == exp_size
        rt.state.set_media(MediaPlaybackState(is_playing=False))
        assert renderer.render(rt.state).size == exp_size

        # D4 Trends overlay
        rt.state.overlay = DshTrendsOverlay(
            repo_label="turing-screen-mcp · main",
            model_badge="qw38 本地",
            is_local_model=True,
            turns_steps_badge="15 步",
            compaction_count=1,
            elapsed_text="1m 12s",
            latest_tps=116.1,
            avg_ttft_sec=1.4,
            cache_hit_percent=95.2,
            thinking_percent=87.2,
            llm_ms=69024.0,
            tool_ms=3032.0,
            context_history=[43540, 46200, 48110, 48808],
            max_tokens=1048576,
        )
        im_d4 = renderer.render(rt.state)
        assert im_d4.size == exp_size

        # D3 Plan / Warn / Alert enhanced notices
        for lvl, tag in (("warn", "权限审批"), ("warn", "等你回答"), ("plan", "计划评审"), ("alert", "异常监控")):
            rt.state.show_notice(
                title=f"测试 {tag}",
                body="详细理由正文展示测试",
                level=lvl,
                source_badge="DSH",
                sub_tag=tag,
                right_value="10s",
                right_label="已等待",
                meta_text="turing-screen-mcp · main",
                bar_ratio=0.5,
            )
            assert renderer.render(rt.state).size == exp_size


def test_dsh_header_pills_clear_top_accent_stripe():
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.dsh_hud.enabled = True
    cfg.pages.append(PageConfig(id="dsh_hud", title="DSH", type="dsh_hud"))
    renderer = PageRenderer(cfg)
    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_ai_hud=False,
        enable_dsh_hud=False,
        enable_sleep_sync=False,
    )
    rt.state.set_page("dsh_hud")

    buckets = [
        AiContextCategory(label="对话消息", tokens=7200, percent=0.7, color="#7DD3FC"),
        AiContextCategory(label="工具定义", tokens=25800, percent=2.5, color="#A78BFA"),
        AiContextCategory(label="系统指令", tokens=1500, percent=0.1, color="#7C93C9"),
        AiContextCategory(label="工具输出", tokens=14300, percent=1.4, color="#C4B5FD"),
    ]
    d2_state = DshContextState(
        session_id="s-hdr-d2",
        repo_label="turing-screen-mcp · main",
        model_badge="qw38 本地",
        is_local_model=True,
        used_tokens=48808,
        max_tokens=1048576,
        used_percent=4.7,
        categories=buckets,
        cache_hit_percent=95.2,
        total_cache_read_tokens=563822,
        latest_tps=116.1,
        avg_ttft_ms=1380.0,
        thinking_ratio_percent=87.2,
        llm_ms=69024.0,
        tool_ms=3032.0,
        turn_count=3,
        step_count=15,
        status="complete",
    )
    d1_state = DshContextState(
        session_id="s-hdr-d1",
        repo_label="turing-screen-mcp · main",
        model_badge="qw38 本地",
        is_local_model=True,
        status="running",
        phase="tool",
        phase_detail="pytest -v",
        elapsed_ms=30000.0,
        turn_count=2,
        step_count=4,
        tool_count=5,
        used_tokens=48808,
        max_tokens=1048576,
        used_percent=4.7,
        recent_activity=[AiActivityItem(label="bash", detail="pytest -v", status="running")],
    )

    card_bg = (21, 27, 43)  # #151B2B
    for dsh_state in (d2_state, d1_state):
        rt.state.set_dsh_context(dsh_state)
        for show_music in (False, True):
            rt.state.set_media(
                MediaPlaybackState(is_playing=show_music, title="夜曲", artist="周杰伦", duration_sec=226, elapsed_sec=96)
            )
            frame = renderer.render(rt.state)
            assert frame.size == (480, 320)
            px = frame.load()
            for y in (16, 17):
                for x in range(22, 459):
                    assert px[x, y] == card_bg, f"Expected card bg gap at ({x},{y}), got {px[x, y]}"

            # Both portrait and landscape sizes still render cleanly
            cfg_p = load_config(DEFAULT_CONFIG_PATH)
            cfg_p.display.orientation = Orientation.PORTRAIT
            cfg_p.dsh_hud.enabled = True
            cfg_p.pages.append(PageConfig(id="dsh_hud", title="DSH", type="dsh_hud"))
            rt_p = DisplayRuntime(
                config=cfg_p,
                enable_hardware=False,
                enable_mqtt=False,
                enable_ha_api=False,
                enable_media=False,
                enable_ai_hud=False,
                enable_dsh_hud=False,
                enable_sleep_sync=False,
            )
            rt_p.state.set_page("dsh_hud")
            rt_p.state.set_dsh_context(dsh_state)
            assert PageRenderer(cfg_p).render(rt_p.state).size == (320, 480)


def test_dsh_and_agy_arbitration_master_switch_and_alerts():
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.ai_hud.enabled = True
    cfg.ai_hud.auto_switch = True
    cfg.dsh_hud.enabled = True
    cfg.dsh_hud.auto_switch = True
    cfg.dsh_hud.long_task_notify_sec = 30.0

    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_ai_hud=False,
        enable_dsh_hud=False,
        enable_sleep_sync=False,
    )

    # 1. AGY is always L1 above DSH non-bot (L2) and demoted L3 bot while running (A2)
    rt.state.set_ai_context(AiContextState(conversation_id="a1", status="running", phase="tool"), updated_at=100.0)
    rt.state.ai_auto_active = True
    rt.state.set_dsh_context(
        DshContextState(
            session_id="d1",
            status="running",
            phase="waiting",
            waiting=DshWaitingInfo(kind="approval", tool_name="bash", reason="需要写入外部目录"),
        ),
        updated_at=120.0,
    )
    rt.state.dsh_auto_active = True
    # A2: AGY running keeps screen; non-bot DSH waiting shows top-row cue only & no dsh:waiting overlay
    assert rt.renderer._resolve_active_hud_source(rt.state) == "agy"
    assert rt.renderer._other_hud_waiting_label(rt.state, "agy") == "DSH 等待中"
    rt._handle_dsh_alerts(rt.state.get_dsh_context(), now_mono=120.0)
    assert rt.state.get_active_overlay() is None
    assert rt._last_dsh_waiting_sig is None

    # A2: If DSH waiting popped before AGY started running, AGY running clears dsh:waiting and resets sig
    rt.state.set_ai_context(AiContextState(conversation_id="a1", status="complete", phase=""), updated_at=100.0)
    rt.state.ai_auto_active = False
    rt._handle_dsh_alerts(rt.state.get_dsh_context(), now_mono=125.0)
    assert rt.state.get_active_overlay() is not None and rt.state.get_active_overlay().notice_key == "dsh:waiting"
    rt.state.set_ai_context(AiContextState(conversation_id="a1", status="running", phase="thinking"), updated_at=130.0)
    rt.state.ai_auto_active = True
    rt._handle_ai_alerts(rt.state.get_ai_context(), now_mono=130.0)
    assert rt.state.get_active_overlay() is None
    assert rt._last_dsh_waiting_sig is None

    # A3: AGY finishes -> 10s AiTrendsOverlay plays first (blocks DSH alerts); once trends expire, DSH non-bot takes screen
    rt.state.set_ai_context(
        AiContextState(
            conversation_id="a1",
            status="complete",
            turn_count=1,
            elapsed_ms=25_000.0,
            context_history=[10_000, 15_000],
        ),
        updated_at=140.0,
    )
    rt._handle_ai_alerts(rt.state.get_ai_context(), now_mono=140.0)
    assert isinstance(rt.state.get_active_overlay(), AiTrendsOverlay)
    # While AiTrendsOverlay is active, DSH alerts remain suppressed
    rt._handle_dsh_alerts(rt.state.get_dsh_context(), now_mono=141.0)
    assert isinstance(rt.state.get_active_overlay(), AiTrendsOverlay)
    # Once AiTrendsOverlay is cleared/expired, running DSH non-bot outranks completed AGY immediately
    rt.state.clear_overlay()
    assert rt.renderer._resolve_active_hud_source(rt.state) == "dsh"
    assert rt.renderer._other_hud_waiting_label(rt.state, "dsh") is None

    # When AGY is also waiting and DSH is completed/idle (or vice versa), waiting label works for primary non-bot
    rt.state.set_ai_context(AiContextState(conversation_id="a1", status="running", phase="waiting"), updated_at=150.0)
    assert rt.renderer._resolve_active_hud_source(rt.state) == "agy"

    # Demoted L3 bot never beats AGY (even when AGY is complete) and never shows "DSH 等待中" on AGY
    rt.state.set_ai_context(AiContextState(conversation_id="a1", status="complete"), updated_at=155.0)
    rt.state.set_dsh_context(
        DshContextState(
            session_id="b1",
            is_bot=True,
            bot_name="chief",
            bot_turn_origin="owner_chat",
            status="running",
            phase="waiting",
            waiting=DshWaitingInfo(kind="approval", tool_name="bash", reason="bot wait"),
        ),
        updated_at=200.0,
    )
    assert rt.renderer._resolve_active_hud_source(rt.state) == "agy"
    assert rt.renderer._other_hud_waiting_label(rt.state, "agy") is None

    # Restore non-bot DSH before testing master/independent switches
    rt.state.set_dsh_context(
        DshContextState(session_id="d1", status="running", phase="thinking"),
        updated_at=205.0,
    )
    rt.state.set_ai_context(AiContextState(conversation_id="a1", status="running", phase="tool"), updated_at=205.0)

    # Master switch off suppresses both
    rt.config.ai_hud.auto_switch = False
    assert rt.renderer._resolve_active_hud_source(rt.state) is None
    rt.config.ai_hud.auto_switch = True

    # Independent AGY disable leaves DSH active
    rt.set_ai_hud_enabled(False)
    assert rt.state.get_ai_context().conversation_id == ""
    assert rt.renderer._resolve_active_hud_source(rt.state) == "dsh"

    # 2. DSH alerts lifecycle: approval -> question -> plan_review -> retrying -> complete (done) vs aborted
    dsh_wait = DshContextState(
        session_id="s-al",
        repo_label="proj · main",
        model_badge="DS Flash",
        status="running",
        phase="waiting",
        phase_elapsed_ms=5000.0,
        waiting=DshWaitingInfo(kind="approval", tool_name="bash", reason="需要提权"),
    )
    rt._handle_dsh_alerts(dsh_wait)
    ov = rt.state.get_active_overlay()
    assert ov is not None and ov.notice_key == "dsh:waiting" and ov.sub_tag == "权限审批"
    assert ov.show_progress_bar is False
    assert "需要提权" in ov.body

    dsh_q = DshContextState(
        session_id="s-al",
        repo_label="proj · main",
        status="running",
        phase="waiting",
        waiting=DshWaitingInfo(kind="question", tool_name="ask_user_question", reason="是否保留旧接口？"),
    )
    rt._handle_dsh_alerts(dsh_q)
    ov_q = rt.state.get_active_overlay()
    assert ov_q is not None and ov_q.sub_tag == "等你回答" and "是否保留旧接口？" in ov_q.body

    dsh_plan = DshContextState(
        session_id="s-al",
        repo_label="proj · main",
        status="running",
        phase="waiting",
        waiting=DshWaitingInfo(kind="plan_review", tool_name="exit_plan_mode", reason="请审阅计划"),
    )
    rt._handle_dsh_alerts(dsh_plan)
    ov_p = rt.state.get_active_overlay()
    assert ov_p is not None and ov_p.level == "plan" and ov_p.sub_tag == "计划评审"

    # Leaving waiting clears waiting alert
    dsh_retry = DshContextState(
        session_id="s-al",
        repo_label="proj · main",
        status="running",
        phase="retrying",
        retry_count=1,
        retry_reason="Upstream 503",
    )
    rt._handle_dsh_alerts(dsh_retry)
    ov_r = rt.state.get_active_overlay()
    assert ov_r is not None and ov_r.notice_key == "dsh:retrying" and "Upstream 503" in ov_r.title

    # Aborted turn must NOT trigger green task_done alert
    rt._handle_dsh_alerts(
        DshContextState(
            session_id="s-al",
            repo_label="proj · main",
            status="aborted",
            elapsed_ms=45_000.0,
        )
    )
    assert rt.state.get_active_overlay() is None

    # Normal running -> complete with default auto_show_trends=True pops 10s D4 trends overlay
    rt._handle_dsh_alerts(
        DshContextState(session_id="s-al", repo_label="proj · main", status="running", phase="thinking")
    )
    rt._handle_dsh_alerts(
        DshContextState(
            session_id="s-al",
            repo_label="proj · main",
            model_badge="DS Flash",
            status="complete",
            elapsed_ms=45_000.0,
            llm_ms=15_000.0,
            tool_ms=30_000.0,
            step_count=8,
            tool_count=5,
            used_tokens=50_000,
            max_tokens=1_000_000,
            used_percent=5.0,
        )
    )
    ov_trend = rt.state.get_active_overlay()
    assert isinstance(ov_trend, DshTrendsOverlay) and ov_trend.auto_triggered is True
    rt.state.clear_overlay()

    # With auto_show_trends=False, running -> complete >= 30s triggers green task_done alert
    rt.config.ai_hud.auto_show_trends = False
    rt._handle_dsh_alerts(
        DshContextState(session_id="s-al", repo_label="proj · main", status="running", phase="thinking")
    )
    rt._handle_dsh_alerts(
        DshContextState(
            session_id="s-al",
            repo_label="proj · main",
            model_badge="DS Flash",
            status="complete",
            elapsed_ms=45_000.0,
            llm_ms=15_000.0,
            tool_ms=30_000.0,
            step_count=8,
            tool_count=5,
            used_tokens=50_000,
            max_tokens=1_000_000,
            used_percent=5.0,
        )
    )
    ov_done = rt.state.get_active_overlay()
    assert isinstance(ov_done, NoticeOverlay) and ov_done.notice_key == "dsh:task_done" and ov_done.level == "ok"


def test_wrap_text_prevents_orphan_cjk_punctuation_and_d4_autoscales_1m():
    from PIL import ImageDraw

    # 1. CJK kinsoku: trailing '。' must not become the first character of line 2
    img = Image.new("RGB", (480, 320))
    draw = ImageDraw.Draw(img)
    f_body = get_font(20, bold=False)
    sample = "需要在指定工作区外执行目录权限验证与状态检查。"
    full_w = draw.textbbox((0, 0), sample, font=f_body)[2]
    # Narrow max_width just shy of the final '。' so without kinsoku '。' wraps alone
    lines = wrap_text(draw, sample, f_body, max(60, int(full_w) - 10), max_lines=4)
    assert len(lines) >= 2
    for ln in lines[1:]:
        assert not ln.startswith(("。", "，", "、", "；", "：", "？", "！"))

    # 2. D4 1M window auto Y-axis scaling: 43.5K -> 48.8K must span vertical plot range, not flatline
    cfg = load_config(DEFAULT_CONFIG_PATH)
    renderer = PageRenderer(cfg)
    d4_img = renderer._render_dsh_trends_overlay(
        DshTrendsOverlay(
            repo_label="turing-screen-mcp · main",
            model_badge="qw38 本地",
            is_local_model=True,
            turns_steps_badge="15 步",
            elapsed_text="1m 12s",
            latest_tps=116.1,
            avg_ttft_sec=1.4,
            cache_hit_percent=95.2,
            thinking_percent=87.2,
            llm_ms=69024.0,
            tool_ms=3032.0,
            context_history=[43540, 46200, 48110, 48808],
            max_tokens=1048576,
        ),
        480,
        320,
    )
    brand_rgb = parse_color("#7C8CFF")
    # Plot box for landscape D4 is roughly y=188..278
    ys = [y for y in range(188, 279) for x in range(30, 458) if d4_img.getpixel((x, y)) == brand_rgb]
    assert ys
    assert min(ys) < 225 and max(ys) > 245, f"Expected autoscaled sparkline span, got y={min(ys)}..{max(ys)}"


def test_dsh_title_sanitization_dynamic_thinking_and_step_history():
    raw_orca = "<orca_context>Obs is the user's Orca bot.\nDo not expose.</orca_context>  修复 DSH 思考态显示  "
    assert sanitize_dsh_title(raw_orca) == "修复 DSH 思考态显示"
    assert sanitize_dsh_title("<system-reminder>hidden</system-reminder><tag>  — 清理空白 —  ") == "清理空白"
    assert sanitize_dsh_title("<orca_context>only wrapper</orca_context>") == ""

    folder = DshSessionFolder(encoded_dir="--tmp-think--")
    t0 = 1_797_300_000_000
    folder.feed_event({"type": "session", "id": "s-th", "createdAt": t0, "cwd": "/tmp/think"})
    folder.feed_event({"type": "turn/start", "seq": 1, "time": t0 + 100, "data": {"turn": 1}})
    folder.feed_event({"type": "step/start", "seq": 2, "time": t0 + 120, "data": {"turn": 1, "step": 1}})

    # Step 1 untitled thinking fallback
    s1_untitled = folder.build_snapshot(now_wall_ms=t0 + 2120, now_mono=2.0)
    assert s1_untitled.phase == "thinking"
    assert s1_untitled.current_step == 1
    assert s1_untitled.phase_detail == "第 1 步 · 理解任务需求"

    # Sanitized session/title overrides raw Orca wrapper
    folder.feed_event({"type": "session/title", "seq": 3, "time": t0 + 2150, "data": {"title": raw_orca}})
    s1_titled = folder.build_snapshot(now_wall_ms=t0 + 3000, now_mono=3.0)
    assert s1_titled.title == "修复 DSH 思考态显示"
    assert s1_titled.phase_detail == "第 1 步 · 修复 DSH 思考态显示"

    # Assistant response 1 + read tool -> step 2 thinking reflects read file
    folder.feed_event(
        {
            "type": "assistant/message",
            "seq": 4,
            "time": t0 + 4120,
            "data": {"turn": 1, "step": 1, "usage": {"inputTokens": 20_000, "cacheReadTokens": 0}},
        }
    )
    folder.feed_event({"type": "step/end", "seq": 5, "time": t0 + 4130, "data": {"turn": 1, "step": 1}})
    folder.feed_event(
        {
            "type": "tool/call",
            "seq": 6,
            "time": t0 + 4140,
            "data": {"callId": "c1", "name": "read", "arguments": json.dumps({"path": "src/engine.py"})},
        }
    )
    folder.feed_event({"type": "tool/result", "seq": 7, "time": t0 + 4240, "data": {"callId": "c1", "content": "ok"}})
    folder.feed_event({"type": "step/start", "seq": 8, "time": t0 + 4250, "data": {"turn": 1, "step": 2}})
    s2 = folder.build_snapshot(now_wall_ms=t0 + 5250, now_mono=5.0)
    assert s2.current_step == 2
    assert s2.last_step_llm_ms == 4000.0
    assert s2.phase_detail == "第 2 步 · 研读 engine.py 后决策"

    # Step 2 -> short bash -> step 3 thinking shows bash detail
    folder.feed_event(
        {
            "type": "assistant/message",
            "seq": 9,
            "time": t0 + 6000,
            "data": {"turn": 1, "step": 2, "usage": {"inputTokens": 28_000, "cacheReadTokens": 0}},
        }
    )
    folder.feed_event({"type": "step/end", "seq": 10, "time": t0 + 6010, "data": {"turn": 1, "step": 2}})
    folder.feed_event(
        {
            "type": "tool/call",
            "seq": 11,
            "time": t0 + 6020,
            "data": {"callId": "c2", "name": "bash", "arguments": json.dumps({"command": "pytest -q"})},
        }
    )
    folder.feed_event({"type": "tool/result", "seq": 12, "time": t0 + 6500, "data": {"callId": "c2", "content": "ok"}})
    folder.feed_event({"type": "step/start", "seq": 13, "time": t0 + 6510, "data": {"turn": 1, "step": 3}})
    s3 = folder.build_snapshot(now_wall_ms=t0 + 7000, now_mono=7.0)
    assert s3.phase_detail == "第 3 步 · 分析 pytest -q"
    # Single-turn multi-step falls back to step-level context growth curve (>= 2 points)
    assert s3.context_history == [20_000, 28_000]

    # Step 3 -> failed tool -> step 4 thinking shows failure investigation
    folder.feed_event({"type": "step/end", "seq": 14, "time": t0 + 7100, "data": {"turn": 1, "step": 3}})
    folder.feed_event(
        {
            "type": "tool/call",
            "seq": 15,
            "time": t0 + 7110,
            "data": {"callId": "c3", "name": "bash", "arguments": json.dumps({"command": "ruff check"})},
        }
    )
    folder.feed_event(
        {
            "type": "job/settled",
            "seq": 16,
            "time": t0 + 7500,
            "data": {"jobId": "j3", "kind": "bash", "status": "completed", "detail": "exit code: 2", "toolCall": {"callId": "c3"}},
        }
    )
    folder.feed_event({"type": "tool/result", "seq": 17, "time": t0 + 7510, "data": {"callId": "c3", "content": "err"}})
    folder.feed_event({"type": "step/start", "seq": 18, "time": t0 + 7520, "data": {"turn": 1, "step": 4}})
    s4 = folder.build_snapshot(now_wall_ms=t0 + 8000, now_mono=8.0)
    assert s4.phase_detail == "第 4 步 · 排查 bash 异常"


def test_dsh_d1_thinking_row_slow_warn_and_split_bar_render():
    step1_think = DshContextState(
        session_id="s-d1-step1",
        repo_label="turing-screen-mcp · main",
        model_badge="DS Flash",
        turn_count=1,
        step_count=0,
        current_step=1,
        tool_count=0,
        used_tokens=18_200,
        max_tokens=1_048_576,
        used_percent=1.7,
        elapsed_ms=4200.0,
        phase_elapsed_ms=4200.0,
        status="running",
        phase="thinking",
        phase_detail="第 1 步 · 理解任务需求",
        recent_activity=[],
    )
    step6_slow_think = DshContextState(
        session_id="s-d1-step6",
        repo_label="turing-screen-mcp · main",
        model_badge="qw38 本地",
        is_local_model=True,
        turn_count=1,
        step_count=5,
        current_step=6,
        tool_count=4,
        llm_ms=19_000.0,
        last_step_llm_ms=4_100.0,
        tool_ms=2_500.0,
        used_tokens=56_400,
        max_tokens=1_048_576,
        used_percent=5.4,
        elapsed_ms=48_000.0,
        phase_elapsed_ms=25_000.0,
        concurrent_running_sessions=2,
        status="running",
        phase="thinking",
        phase_detail="第 6 步 · 分析 pytest -v",
        recent_activity=[
            AiActivityItem("read", "dsh_context.py", "complete", 15.0),
            AiActivityItem("edit", "engine.py", "complete", 20.0),
            AiActivityItem("bash", "pytest -v", "complete", 1800.0),
        ],
    )

    highlight_bg = parse_color("#1E293B")
    brand_rgb = parse_color("#7C8CFF")
    brand_soft_rgb = parse_color("#A5B4FC")
    old_teal_rgb = parse_color("#2DD4BF")
    warn_rgb = parse_color("#FBBF24")

    for orient, exp_size in ((Orientation.LANDSCAPE, (480, 320)), (Orientation.PORTRAIT, (320, 480))):
        cfg = load_config(DEFAULT_CONFIG_PATH)
        cfg.display.orientation = orient
        cfg.dsh_hud.enabled = True
        cfg.pages.append(PageConfig(id="dsh_hud", title="DSH", type="dsh_hud"))
        renderer = PageRenderer(cfg)
        rt = DisplayRuntime(
            config=cfg,
            enable_hardware=False,
            enable_mqtt=False,
            enable_ha_api=False,
            enable_media=False,
            enable_ai_hud=False,
            enable_dsh_hud=False,
            enable_sleep_sync=False,
        )
        rt.state.set_page("dsh_hud")

        rt.state.set_dsh_context(step1_think)
        im1 = renderer.render(rt.state)
        assert im1.size == exp_size
        # Step 1 shows active highlighted reasoning row in lower card using #A5B4FC (zero #2DD4BF)
        lower_px = [im1.getpixel((x, y)) for x in range(20, exp_size[0] - 20, 6) for y in range(130, exp_size[1] - 20, 4)]
        assert highlight_bg in lower_px
        assert brand_soft_rgb in lower_px
        assert old_teal_rgb not in lower_px

        rt.state.set_dsh_context(step6_slow_think)
        im6 = renderer.render(rt.state)
        assert im6.size == exp_size
        # 4px slim split ratio bar uses #7C8CFF (LLM) and #A5B4FC (tool), zero #2DD4BF
        upper_y1 = 120 if orient == Orientation.PORTRAIT else 106
        split_px = [im6.getpixel((x, upper_y1 - 7)) for x in range(24, exp_size[0] - 24, 4)]
        assert brand_rgb in split_px and brand_soft_rgb in split_px and old_teal_rgb not in split_px
        # Slow thinking timer uses bold brand indigo instead of amber warn color
        slow_px = [im6.getpixel((x, y)) for x in range(exp_size[0] - 130, exp_size[0] - 24, 2) for y in range(130, exp_size[1] - 18, 2)]
        assert warn_rgb not in slow_px
        assert brand_rgb in slow_px


def test_dsh_collector_idle_gating_and_10s_trends_then_20s_bar_lifecycle(tmp_path):
    sessions_dir = tmp_path / "sessions"
    t0 = int(time.time() * 1000) - 100_000
    sess_file = _write_session_frames(
        sessions_dir,
        "--tmp-lifecycle--",
        "s-life",
        [
            [
                {"type": "session", "id": "s-life", "createdAt": t0, "cwd": "/tmp/lifecycle"},
                {"type": "request/context", "seq": 1, "time": t0 + 10, "data": {"contextWindow": 1_048_576}},
                {"type": "turn/start", "seq": 2, "time": t0 + 100, "data": {"turn": 1}},
                {"type": "step/start", "seq": 3, "time": t0 + 120, "data": {"turn": 1, "step": 1}},
                {
                    "type": "assistant/message",
                    "seq": 4,
                    "time": t0 + 1500,
                    "data": {"turn": 1, "step": 1, "usage": {"inputTokens": 12_000, "cacheReadTokens": 8_000}},
                },
                {"type": "step/end", "seq": 5, "time": t0 + 1510, "data": {"turn": 1, "step": 1}},
            ]
        ],
    )

    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.dsh_hud.enabled = True
    cfg.dsh_hud.auto_switch = True
    cfg.dsh_hud.sessions_dir = str(sessions_dir)
    # Deliberately set mismatched dsh_hud.idle_return_sec to verify shared ai_hud.idle_return_sec wins
    cfg.dsh_hud.idle_return_sec = 999.0
    cfg.ai_hud.auto_switch = True
    cfg.ai_hud.idle_return_sec = 20.0
    cfg.ai_hud.auto_show_trends = True
    cfg.ai_hud.auto_trends_duration_sec = 10.0

    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_ai_hud=False,
        enable_dsh_hud=True,
        enable_sleep_sync=False,
    )
    assert rt._dsh_collector is not None

    # Running step updates live HUD
    assert rt.poll_dsh_context_once(now_mono=90.0) is True
    assert rt.state.dsh_auto_active is True

    # Turn ends -> 10s auto D4 trends overlay (100 -> 110) then 20s D2 bar chart (110 -> 130)
    with sess_file.open("ab") as fh:
        fh.write(
            _compress_zstd(
                _encode_jsonl_events(
                    [{"type": "turn/end", "seq": 6, "time": t0 + 40_000, "data": {"turn": 1, "reason": {"kind": "completed"}}}]
                )
            )
        )
    assert rt.poll_dsh_context_once(now_mono=100.0) is True
    ov = rt.state.get_active_overlay()
    assert isinstance(ov, DshTrendsOverlay) and ov.auto_triggered is True
    assert rt._dsh_idle_start_at == 110.0

    # Unchanged non-running polls return None from collector and do NOT reset dsh_last_updated_at
    assert rt._dsh_collector.poll(now_mono=105.0, now_wall_ms=t0 + 45_000) is None
    assert rt.poll_dsh_context_once(now_mono=112.0) is False
    assert rt.state.dsh_last_updated_at == 100.0
    assert rt.state.dsh_auto_active is True
    assert rt.poll_dsh_context_once(now_mono=129.0) is False
    assert rt.state.dsh_auto_active is True

    # Shared ai_hud.idle_return_sec (20s after trends = 130.0) expires cleanly
    assert rt.poll_dsh_context_once(now_mono=130.5) is True
    assert rt.state.dsh_auto_active is False

    # Turn 2: user overlay protection + new running turn clears auto_triggered trends + early dismiss clamping
    with sess_file.open("ab") as fh:
        fh.write(_compress_zstd(_encode_jsonl_events([{"type": "turn/start", "seq": 7, "time": t0 + 50_000, "data": {"turn": 2}}])))
    assert rt.poll_dsh_context_once(now_mono=200.0) is True
    rt.state.show_card(title="自定义卡片", items=[CardItem(label="状态", value="1", unit="")], duration_sec=60.0)
    with sess_file.open("ab") as fh:
        fh.write(
            _compress_zstd(
                _encode_jsonl_events(
                    [{"type": "turn/end", "seq": 8, "time": t0 + 55_000, "data": {"turn": 2, "reason": {"kind": "completed"}}}]
                )
            )
        )
    rt.poll_dsh_context_once(now_mono=205.0)
    assert isinstance(rt.state.get_active_overlay(), CardOverlay)
    rt.state.clear_overlay()

    # Turn 3: early clear_overlay clamps idle countdown; auto_show_trends=False skips trends
    with sess_file.open("ab") as fh:
        fh.write(_compress_zstd(_encode_jsonl_events([{"type": "turn/start", "seq": 9, "time": t0 + 60_000, "data": {"turn": 3}}])))
    rt.poll_dsh_context_once(now_mono=210.0)
    with sess_file.open("ab") as fh:
        fh.write(
            _compress_zstd(
                _encode_jsonl_events(
                    [{"type": "turn/end", "seq": 10, "time": t0 + 62_000, "data": {"turn": 3, "reason": {"kind": "completed"}}}]
                )
            )
        )
    rt.poll_dsh_context_once(now_mono=212.0)
    assert isinstance(rt.state.get_active_overlay(), DshTrendsOverlay)
    rt.clear_overlay(now_mono=214.0)
    assert rt.state.get_active_overlay() is None
    assert rt._dsh_idle_start_at == 214.0
    assert rt.poll_dsh_context_once(now_mono=233.0) is False
    assert rt.state.dsh_auto_active is True
    assert rt.poll_dsh_context_once(now_mono=234.5) is True
    assert rt.state.dsh_auto_active is False

    # Turn 4: turning auto_show_trends off skips trends overlay and starts 20s D2 countdown directly
    cfg.ai_hud.auto_show_trends = False
    cfg.dsh_hud.alert_on_task_done = False
    with sess_file.open("ab") as fh:
        fh.write(_compress_zstd(_encode_jsonl_events([{"type": "turn/start", "seq": 11, "time": t0 + 70_000, "data": {"turn": 4}}])))
    rt.poll_dsh_context_once(now_mono=300.0)
    with sess_file.open("ab") as fh:
        fh.write(
            _compress_zstd(
                _encode_jsonl_events(
                    [{"type": "turn/end", "seq": 12, "time": t0 + 72_000, "data": {"turn": 4, "reason": {"kind": "completed"}}}]
                )
            )
        )
    rt.poll_dsh_context_once(now_mono=302.0)
    assert rt.state.get_active_overlay() is None
    assert rt.poll_dsh_context_once(now_mono=321.0) is False
    assert rt.state.dsh_auto_active is True
    assert rt.poll_dsh_context_once(now_mono=322.5) is True
    assert rt.state.dsh_auto_active is False


def test_dsh_bot_completion_stickiness_and_fast_turn_auto_trends(tmp_path):
    now_ms = int(time.time() * 1000)

    # 1. Cold-start deprioritize picks older non-bot over completed bot
    cold_dir = tmp_path / "cold"
    old_t = now_ms - 3_600_000
    bot_t = now_ms - 60_000
    _write_session_frames(
        cold_dir,
        "--tmp-old-dev--",
        "s-old-dev",
        [
            [
                {"type": "session", "id": "s-old-dev", "createdAt": old_t, "cwd": "/tmp/old-dev"},
                {"type": "turn/start", "seq": 1, "time": old_t + 100, "data": {"turn": 1}},
                {"type": "turn/end", "seq": 2, "time": old_t + 2000, "data": {"turn": 1, "reason": {"kind": "completed"}}},
            ]
        ],
    )
    _write_session_frames(
        cold_dir,
        "--Users-demo-.orca-bots-chief--",
        "s-cold-bot",
        [
            [
                {"type": "session", "id": "s-cold-bot", "createdAt": bot_t, "cwd": "/Users/demo/.orca/bots/chief"},
                {"type": "user/message", "seq": 1, "time": bot_t + 50, "data": {"content": [{"type": "text", "text": "帮我同步一下"}], "source": {"kind": "user"}}},
                {"type": "turn/start", "seq": 2, "time": bot_t + 100, "data": {"turn": 1}},
                {"type": "turn/end", "seq": 3, "time": bot_t + 2000, "data": {"turn": 1, "reason": {"kind": "completed"}}},
            ]
        ],
    )
    cold_col = DshContextCollector(DshHudConfig(enabled=True, sessions_dir=str(cold_dir), bot_mode="deprioritize"))
    cold_snap = cold_col.poll(force=True, now_mono=1.0, now_wall_ms=now_ms)
    assert cold_snap is not None and cold_snap.session_id == "s-old-dev"

    # 2. Under deprioritize (1A): owner_chat bot runs on idle desk -> immediately exits DSH HUD on completion
    #    (NO 10s trends, NO 20s D2 linger, NO fallback linger onto s-old-dev)
    sess_dir = tmp_path / "deprio_1a"
    _write_session_frames(
        sess_dir,
        "--tmp-old-dev--",
        "s-old-dev",
        [
            [
                {"type": "session", "id": "s-old-dev", "createdAt": old_t, "cwd": "/tmp/old-dev"},
                {"type": "turn/start", "seq": 1, "time": old_t + 100, "data": {"turn": 1}},
                {"type": "turn/end", "seq": 2, "time": old_t + 2000, "data": {"turn": 1, "reason": {"kind": "completed"}}},
            ]
        ],
    )
    t_bot = now_ms - 15_000
    bot_file = _write_session_frames(
        sess_dir,
        "--Users-demo-.orca-bots-chief--",
        "s-chief",
        [
            [
                {"type": "session", "id": "s-chief", "createdAt": t_bot, "cwd": "/Users/demo/.orca/bots/chief"},
                {"type": "user/message", "seq": 1, "time": t_bot + 50, "data": {"content": [{"type": "text", "text": "查一下最近日程"}], "source": {"kind": "user"}}},
                {"type": "turn/start", "seq": 2, "time": t_bot + 100, "data": {"turn": 1}},
                {"type": "step/start", "seq": 3, "time": t_bot + 120, "data": {"turn": 1, "step": 1}},
                {
                    "type": "assistant/message",
                    "seq": 4,
                    "time": t_bot + 1200,
                    "data": {"turn": 1, "step": 1, "usage": {"inputTokens": 10_000, "cacheReadTokens": 8_000}},
                },
                {"type": "step/end", "seq": 5, "time": t_bot + 1210, "data": {"turn": 1, "step": 1}},
            ]
        ],
    )

    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.dsh_hud.enabled = True
    cfg.dsh_hud.auto_switch = True
    cfg.dsh_hud.bot_mode = "deprioritize"
    cfg.dsh_hud.sessions_dir = str(sess_dir)
    cfg.ai_hud.auto_switch = True
    cfg.ai_hud.idle_return_sec = 20.0
    cfg.ai_hud.auto_show_trends = True
    cfg.ai_hud.auto_trends_duration_sec = 10.0

    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_ai_hud=False,
        enable_dsh_hud=True,
        enable_sleep_sync=False,
    )
    assert rt.poll_dsh_context_once(now_mono=50.0) is True
    assert rt.state.get_dsh_context().session_id == "s-chief"
    assert rt.state.get_dsh_context().bot_turn_origin == "owner_chat"
    assert rt.state.dsh_auto_active is True

    # Bot finishes turn 1 under deprioritize -> immediate exit (no trends, dsh_auto_active=False immediately)
    with bot_file.open("ab") as fh:
        fh.write(
            _compress_zstd(
                _encode_jsonl_events(
                    [{"type": "turn/end", "seq": 6, "time": t_bot + 5000, "data": {"turn": 1, "reason": {"kind": "completed"}}}]
                )
            )
        )
    assert rt.poll_dsh_context_once(now_mono=55.0) is True
    assert rt.state.dsh_auto_active is False
    assert rt.state.get_active_overlay() is None

    # Fast-turn completion on demoted bot must NOT activate HUD or trends either
    with bot_file.open("ab") as fh:
        fh.write(
            _compress_zstd(
                _encode_jsonl_events(
                    [
                        {"type": "turn/start", "seq": 7, "time": t_bot + 8000, "data": {"turn": 2}},
                        {"type": "step/start", "seq": 8, "time": t_bot + 8020, "data": {"turn": 2, "step": 1}},
                        {
                            "type": "assistant/message",
                            "seq": 9,
                            "time": t_bot + 9000,
                            "data": {"turn": 2, "step": 1, "usage": {"inputTokens": 12_000, "cacheReadTokens": 9_000}},
                        },
                        {"type": "step/end", "seq": 10, "time": t_bot + 9010, "data": {"turn": 2, "step": 1}},
                        {"type": "turn/end", "seq": 11, "time": t_bot + 9200, "data": {"turn": 2, "reason": {"kind": "completed"}}},
                    ]
                )
            )
        )
    assert rt.poll_dsh_context_once(now_mono=60.0) is False
    assert rt.state.dsh_auto_active is False
    assert rt.state.get_active_overlay() is None

    # 3. Under bot_mode="include", bot stays winner on completion & pops 10s trends -> 20s D2 -> exit
    rt.set_dsh_bot_mode("include")
    with bot_file.open("ab") as fh:
        fh.write(
            _compress_zstd(
                _encode_jsonl_events(
                    [
                        {"type": "turn/start", "seq": 12, "time": t_bot + 10_000, "data": {"turn": 3}},
                        {"type": "step/start", "seq": 13, "time": t_bot + 10_020, "data": {"turn": 3, "step": 1}},
                    ]
                )
            )
        )
    assert rt.poll_dsh_context_once(now_mono=70.0) is True
    assert rt.state.get_dsh_context().session_id == "s-chief"
    assert rt.state.dsh_auto_active is True

    with bot_file.open("ab") as fh:
        fh.write(
            _compress_zstd(
                _encode_jsonl_events(
                    [{"type": "turn/end", "seq": 14, "time": t_bot + 14_000, "data": {"turn": 3, "reason": {"kind": "completed"}}}]
                )
            )
        )
    assert rt.poll_dsh_context_once(now_mono=75.0) is True
    assert rt.state.get_dsh_context().session_id == "s-chief"
    ov_inc = rt.state.get_active_overlay()
    assert isinstance(ov_inc, DshTrendsOverlay) and ov_inc.auto_triggered is True
    assert rt.poll_dsh_context_once(now_mono=90.0) is False
    assert rt.state.dsh_auto_active is True
    assert rt.poll_dsh_context_once(now_mono=105.5) is True
    assert rt.state.dsh_auto_active is False

    # 4. Non-bot fast-turn completion STILL triggers 10s trends -> 20s D2 -> exit under deprioritize
    rt.set_dsh_bot_mode("deprioritize")
    dev_dir = tmp_path / "nonbot_fast"
    dev_file = _write_session_frames(
        dev_dir,
        "--tmp-my-app--",
        "s-dev-fast",
        [
            [
                {"type": "session", "id": "s-dev-fast", "createdAt": t_bot, "cwd": "/tmp/my-app"},
                {"type": "turn/start", "seq": 1, "time": t_bot + 100, "data": {"turn": 1}},
                {
                    "type": "assistant/message",
                    "seq": 2,
                    "time": t_bot + 900,
                    "data": {"turn": 1, "step": 1, "usage": {"inputTokens": 8_000, "cacheReadTokens": 5_000}},
                },
                {"type": "turn/end", "seq": 3, "time": t_bot + 1000, "data": {"turn": 1, "reason": {"kind": "completed"}}},
            ]
        ],
    )
    cfg.dsh_hud.sessions_dir = str(dev_dir)
    rt._dsh_collector = DshContextCollector(cfg.dsh_hud)
    rt._last_dsh_session_id = ""
    rt._last_dsh_turn_count = 0
    rt.poll_dsh_context_once(now_mono=110.0)
    assert rt.state.dsh_auto_active is False

    with dev_file.open("ab") as fh:
        fh.write(
            _compress_zstd(
                _encode_jsonl_events(
                    [
                        {"type": "turn/start", "seq": 4, "time": t_bot + 2000, "data": {"turn": 2}},
                        {
                            "type": "assistant/message",
                            "seq": 5,
                            "time": t_bot + 2800,
                            "data": {"turn": 2, "step": 1, "usage": {"inputTokens": 12_000, "cacheReadTokens": 9_000}},
                        },
                        {"type": "turn/end", "seq": 6, "time": t_bot + 3000, "data": {"turn": 2, "reason": {"kind": "completed"}}},
                    ]
                )
            )
        )
    assert rt.poll_dsh_context_once(now_mono=115.0) is True
    assert rt.state.dsh_auto_active is True
    ov_dev = rt.state.get_active_overlay()
    assert isinstance(ov_dev, DshTrendsOverlay) and ov_dev.auto_triggered is True
    assert rt.poll_dsh_context_once(now_mono=130.0) is False
    assert rt.state.dsh_auto_active is True
    assert rt.poll_dsh_context_once(now_mono=145.5) is True
    assert rt.state.dsh_auto_active is False


def test_dsh_bot_turn_origin_classification_and_filtering(tmp_path):
    from turing_screen.collectors.dsh_context import classify_bot_user_message

    auto_prompt = (
        "收邮件：用 orca gmail search 查 user@example.com 收件箱的未读邮件"
        "（is:unread in:inbox，必要时放宽为最近新到的邮件），按重要程度汇总成一条简短消息发给主人。"
    )

    # 1. Pure classifier covers all 6 turn origins
    assert (
        classify_bot_user_message(
            "──── From: ORCA_SESSION_ID:ABC-123 (handoff) ────\nSubject: 写日记\n请写今日日记",
            automation_prompts=[auto_prompt],
        )
        == "owner_dispatch"
    )
    assert (
        classify_bot_user_message(
            '[Orca: your other chats active in the last 48 h.]\n<<<\nchat:1\n>>>\n\n把最新分支推一下',
            automation_prompts=[auto_prompt],
        )
        == "owner_chat"
    )
    assert (
        classify_bot_user_message(
            '[Orca: you are in your first run until your owner\'s first message here is handled.]\n\n## First run',
            automation_prompts=[auto_prompt],
        )
        == "owner_chat"
    )
    assert classify_bot_user_message(auto_prompt, automation_prompts=[auto_prompt]) == "automation"
    assert (
        classify_bot_user_message(
            "[Conversation context carried over from earlier]\n...\n" + auto_prompt,
            automation_prompts=[auto_prompt],
        )
        == "automation"
    )
    assert (
        classify_bot_user_message(
            '[Orca: this chat is "Teammate"\'s, a teammate your owner shared you with.]\n\n收个邮件',
            automation_prompts=[auto_prompt],
        )
        == "teammate"
    )
    assert (
        classify_bot_user_message(
            "──── From: ORCA:ITEMS (orca:items) (status) ────\nSubject: Item updated",
            automation_prompts=[auto_prompt],
        )
        == "system_mail"
    )
    assert (
        classify_bot_user_message(
            '[Your SOUL.md was updated; this replaces your earlier standing instructions.]\n\n# git',
            automation_prompts=[auto_prompt],
        )
        == "system_mail"
    )
    assert (
        classify_bot_user_message(
            "──── From: RemoteBot on Teammate's computer (question) ────\nSubject: 查看目录",
            automation_prompts=[auto_prompt],
        )
        == "external_bot"
    )

    # 2. Same bot session switches cleanly between automation -> owner_chat, while teammate sticks across SOUL turns
    now_ms = int(time.time() * 1000)
    bot_home_gmail = tmp_path / "bots" / "gmail"
    bot_home_gmail.mkdir(parents=True)
    (bot_home_gmail / "bot.json").write_text('{"id": "bot-gmail-1", "name": "Mail"}', encoding="utf-8")

    sess_dir = tmp_path / "sessions"
    gmail_file = _write_session_frames(
        sess_dir,
        "--Users-demo-.orca-bots-gmail--",
        "s-gmail-mix",
        [
            [
                {"type": "session", "id": "s-gmail-mix", "createdAt": now_ms - 10_000, "cwd": str(bot_home_gmail)},
                {"type": "user/message", "seq": 1, "time": now_ms - 9500, "data": {"content": [{"type": "text", "text": auto_prompt}], "source": {"kind": "user"}}},
                {"type": "turn/start", "seq": 2, "time": now_ms - 9000, "data": {"turn": 1}},
            ]
        ],
    )
    _write_session_frames(
        sess_dir,
        "--Users-demo-.orca-bots-helper--",
        "s-jap-team",
        [
            [
                {"type": "session", "id": "s-jap-team", "createdAt": now_ms - 12_000, "cwd": "/Users/demo/.orca/bots/helper"},
                {"type": "user/message", "seq": 1, "time": now_ms - 11_000, "data": {"content": [{"type": "text", "text": '[Orca: this chat is "Teammate"\'s, a teammate your owner shared you with.]\n\n你好'}], "source": {"kind": "user"}}},
                {"type": "user/message", "seq": 2, "time": now_ms - 8000, "data": {"content": [{"type": "text", "text": '[Your SOUL.md was updated;]\n\n# Helper'}], "source": {"kind": "user"}}},
                {"type": "turn/start", "seq": 3, "time": now_ms - 7500, "data": {"turn": 2}},
                {"type": "approval/asked", "seq": 4, "time": now_ms - 7000, "data": {"id": "a9", "toolName": "bash", "reason": "teammate wait"}},
            ]
        ],
    )

    cfg = DshHudConfig(enabled=True, sessions_dir=str(sess_dir), bot_mode="deprioritize")
    collector = DshContextCollector(cfg)
    collector._automations_by_bot = {"bot-gmail-1": [auto_prompt]}
    collector._automations_all = [auto_prompt]
    collector._automations_next_refresh_mono = 999999.0

    # Both automation (gmail) and teammate (helper waiting) are hidden -> collector returns idle (empty winner)
    snap_hidden = collector.poll(force=True, now_mono=10.0, now_wall_ms=now_ms)
    assert snap_hidden is not None and snap_hidden.session_id == "" and snap_hidden.status == "idle"

    # Owner sends manual message to same gmail session -> turn 2 is owner_chat and becomes L3 visible!
    with gmail_file.open("ab") as fh:
        fh.write(
            _compress_zstd(
                _encode_jsonl_events(
                    [
                        {"type": "turn/end", "seq": 3, "time": now_ms - 5000, "data": {"turn": 1, "reason": {"kind": "completed"}}},
                        {"type": "user/message", "seq": 4, "time": now_ms - 2000, "data": {"content": [{"type": "text", "text": "帮我收下信"}], "source": {"kind": "user"}}},
                        {"type": "turn/start", "seq": 5, "time": now_ms - 1800, "data": {"turn": 2}},
                    ]
                )
            )
        )
    snap_owner = collector.poll(force=True, now_mono=12.0, now_wall_ms=now_ms)
    assert snap_owner is not None
    assert snap_owner.session_id == "s-gmail-mix"
    assert snap_owner.bot_turn_origin == "owner_chat"
    assert snap_owner.status == "running"

    # 3. Just-finished non-bot DSH review window (nonbot_review_hold_sec=30) must NOT be stolen by running L3 bot
    dev_file = _write_session_frames(
        sess_dir,
        "--tmp-main-repo--",
        "s-main-dev",
        [
            [
                {"type": "session", "id": "s-main-dev", "createdAt": now_ms - 4000, "cwd": "/tmp/main-repo"},
                {"type": "turn/start", "seq": 1, "time": now_ms - 3500, "data": {"turn": 1}},
            ]
        ],
    )
    snap_dev_run = collector.poll(force=True, now_mono=14.0, now_wall_ms=now_ms, nonbot_review_hold_sec=30.0)
    assert snap_dev_run is not None and snap_dev_run.session_id == "s-main-dev"

    with dev_file.open("ab") as fh:
        fh.write(
            _compress_zstd(
                _encode_jsonl_events(
                    [{"type": "turn/end", "seq": 2, "time": now_ms - 500, "data": {"turn": 1, "reason": {"kind": "completed"}}}]
                )
            )
        )
    snap_dev_hold = collector.poll(force=True, now_mono=16.0, now_wall_ms=now_ms, nonbot_review_hold_sec=30.0)
    assert snap_dev_hold is not None and snap_dev_hold.session_id == "s-main-dev" and snap_dev_hold.status == "complete"
    # Once review hold expires (or is 0), running L3 bot may take over
    snap_after_hold = collector.poll(force=True, now_mono=50.0, now_wall_ms=now_ms + 40_000, nonbot_review_hold_sec=30.0)
    assert snap_after_hold is not None and snap_after_hold.session_id == "s-gmail-mix"


def test_v1_1_dsh_yolo_solid_pill_running_tool_blue_d2_checkerboard_and_q7():
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.dsh_hud.enabled = True
    cfg.pages.append(PageConfig(id="dsh_hud", title="DSH", type="dsh_hud"))
    renderer = PageRenderer(cfg)
    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_ai_hud=False,
        enable_dsh_hud=False,
        enable_sleep_sync=False,
    )
    rt.state.set_page("dsh_hud")

    # 1. D1: solid #DC2626 全权限 badge + brand indigo #7C8CFF running tool row (white right label)
    d1 = DshContextState(
        session_id="s-v11-d1",
        repo_label="turing-screen-mcp · main",
        model_badge="qw38 本地",
        is_local_model=True,
        sandbox_mode="danger-full-access",
        approval_policy="never",
        used_tokens=48_808,
        max_tokens=1_048_576,
        used_percent=4.7,
        elapsed_ms=25_000.0,
        status="running",
        phase="tool",
        phase_detail="pytest -v",
        recent_activity=[
            AiActivityItem("read", "engine.py", "complete", 18.0),
            AiActivityItem("bash", "pytest -v", "running", 3_000.0),
        ],
    )
    rt.state.set_dsh_context(d1)
    im_d1 = renderer.render(rt.state)
    header_px = [im_d1.getpixel((x, y)) for x in range(180, 440, 2) for y in range(16, 42)]
    lower_px = [im_d1.getpixel((x, y)) for x in range(20, 460, 4) for y in range(120, 300, 3)]
    assert (220, 38, 38) in header_px  # solid #DC2626 全权限 pill
    assert (124, 140, 255) in lower_px  # DSH brand #7C8CFF running tool row
    assert (248, 250, 252) in lower_px  # white text-1 running tool label/status
    assert (56, 189, 248) not in lower_px  # zero AGY sky-blue leak
    assert (45, 212, 191) not in lower_px  # zero teal #2DD4BF leak

    # 2. D2: shared semantic 4-bucket order bound by semantic key (no old checkerboard reorder)
    d2 = DshContextState(
        session_id="s-v11-d2",
        repo_label="turing-screen-mcp · main",
        model_badge="qw38 本地",
        is_local_model=True,
        used_tokens=48_900,
        max_tokens=1_048_576,
        used_percent=4.7,
        status="complete",
        categories=[
            AiContextCategory("工具定义", 21_400, 2.0, "#14B8A6"),
            AiContextCategory("工具输出", 18_900, 1.8, "#5EEAD4"),
            AiContextCategory("对话消息", 7_100, 0.7, "#A5B4FC"),
            AiContextCategory("系统指令", 1_500, 0.1, "#6366F1"),
        ],
        llm_ms=40_000.0,
        tool_ms=10_000.0,
    )
    rt.state.set_dsh_context(d2)
    im_d2 = renderer.render(rt.state)
    tl_px = [im_d2.getpixel((x, y)) for x in range(20, 235, 3) for y in range(188, 236, 2)]
    tr_px = [im_d2.getpixel((x, y)) for x in range(245, 460, 3) for y in range(188, 236, 2)]
    bl_px = [im_d2.getpixel((x, y)) for x in range(20, 235, 3) for y in range(240, 295, 2)]
    br_px = [im_d2.getpixel((x, y)) for x in range(245, 460, 3) for y in range(240, 295, 2)]
    assert (125, 211, 252) in tl_px  # #7DD3FC 对话消息
    assert (167, 139, 250) in tr_px  # #A78BFA 工具定义
    assert (124, 147, 201) in bl_px  # #7C93C9 系统指令
    assert (196, 181, 253) in br_px  # #C4B5FD 工具输出

    # 3. D4 merged lower bound formula: max(0, min-10% span, min*0.8) avoids cliff at 10*min
    lo, hi, _ = PageRenderer._auto_scale_history([10_000.0, 50_000.0, 150_000.0])
    assert lo == pytest.approx(8_000.0)
    assert hi == pytest.approx(164_000.0)
    lo_edge, hi_edge, _ = PageRenderer._auto_scale_history([10_000.0, 50_000.0, 100_000.0])
    assert lo_edge == pytest.approx(8_000.0)
    assert hi_edge == pytest.approx(109_000.0)


def test_dsh_collector_directory_fast_gate(tmp_path, monkeypatch):
    import os
    from turing_screen.collectors import dsh_context as dsh_mod

    sess_dir = tmp_path / "sessions"
    now_ms = 1_797_850_000_000
    _write_session_frames(
        sess_dir,
        "--tmp-repo-a--",
        "s-a1",
        [[{"type": "session", "id": "s-a1", "createdAt": now_ms - 1000, "cwd": "/tmp/repo-a"}]],
    )
    cfg = DshHudConfig(enabled=True, sessions_dir=str(sess_dir), bot_mode="deprioritize")
    collector = DshContextCollector(cfg)

    scandir_calls = 0
    real_scandir = os.scandir

    def _counting_scandir(path="."):
        nonlocal scandir_calls
        scandir_calls += 1
        return real_scandir(path)

    monkeypatch.setattr(dsh_mod.os, "scandir", _counting_scandir)

    # First poll scans root + workspace dirs
    collector.poll(now_mono=10.0, now_wall_ms=now_ms)
    first_calls = scandir_calls
    assert first_calls >= 2

    # Unchanged dir mtimes within 15s use fast stat path (0 os.scandir calls)
    collector.poll(now_mono=12.0, now_wall_ms=now_ms + 2000)
    assert scandir_calls == first_calls

    # New session dir created in workspace bumps dir mtime -> detected immediately
    _write_session_frames(
        sess_dir,
        "--tmp-repo-a--",
        "s-a2",
        [[{"type": "session", "id": "s-a2", "createdAt": now_ms + 3000, "cwd": "/tmp/repo-a"}]],
    )
    ws_dir = sess_dir / "--tmp-repo-a--"
    new_ns = ws_dir.stat().st_mtime_ns + 2_000_000_000
    os.utime(ws_dir, ns=(new_ns, new_ns))
    snap = collector.poll(now_mono=14.0, now_wall_ms=now_ms + 3000)
    assert scandir_calls > first_calls
    assert snap is not None and snap.session_id == "s-a2"


def test_dsh_recent_steps_real_ordering_collapses_bash_and_tracks_failures():
    folder = DshSessionFolder(encoded_dir="--tmp-steps--")
    t0 = 1_797_900_000_000

    # Real DSH order: step/start -> assistant/message -> tool/call × 2 -> tool/result -> step/end
    folder.feed_event({"type": "session", "id": "s-steps", "createdAt": t0, "cwd": "/tmp/steps"})
    folder.feed_event({"type": "turn/start", "seq": 1, "time": t0 + 10, "data": {"turn": 1}})
    folder.feed_event({"type": "step/start", "seq": 2, "time": t0 + 20, "data": {"turn": 1, "step": 1}})
    folder.feed_event(
        {
            "type": "assistant/message",
            "seq": 3,
            "time": t0 + 1000,
            "data": {"turn": 1, "step": 1, "usage": {"inputTokens": 10_000}},
        }
    )
    folder.feed_event(
        {
            "type": "tool/call",
            "seq": 4,
            "time": t0 + 1010,
            "data": {"callId": "b1", "name": "bash", "arguments": json.dumps({"command": "pytest -q"})},
        }
    )
    mid_tool = folder.build_snapshot(now_wall_ms=t0 + 2010, now_mono=2.0)
    assert len(mid_tool.recent_steps) == 1
    assert mid_tool.recent_steps[0].step == 1
    assert mid_tool.recent_steps[0].status == "running"
    assert mid_tool.recent_steps[0].phase == "tool"
    assert mid_tool.recent_steps[0].summary == "pytest -q"
    assert "bash" not in mid_tool.recent_steps[0].summary.lower()

    folder.feed_event({"type": "tool/result", "seq": 5, "time": t0 + 1500, "data": {"callId": "b1", "content": "ok"}})
    folder.feed_event(
        {
            "type": "tool/call",
            "seq": 6,
            "time": t0 + 1510,
            "data": {"callId": "b2", "name": "bash", "arguments": json.dumps({"command": "git status"})},
        }
    )
    folder.feed_event({"type": "tool/result", "seq": 7, "time": t0 + 1900, "data": {"callId": "b2", "content": "ok"}})
    folder.feed_event({"type": "step/end", "seq": 8, "time": t0 + 1920, "data": {"turn": 1, "step": 1}})

    # Step 2: retry re-emits step/start with same step number (must NOT duplicate)
    folder.feed_event({"type": "step/start", "seq": 9, "time": t0 + 2000, "data": {"turn": 1, "step": 2}})
    folder.feed_event(
        {
            "type": "llm/retry",
            "seq": 10,
            "time": t0 + 2100,
            "data": {"retry": 1, "failure": {"message": "Upstream busy"}},
        }
    )
    folder.feed_event({"type": "llm/retry-started", "seq": 11, "time": t0 + 2500, "data": {"retry": 1}})
    folder.feed_event({"type": "step/start", "seq": 12, "time": t0 + 2500, "data": {"turn": 1, "step": 2}})
    after_retry = folder.build_snapshot(now_wall_ms=t0 + 3000, now_mono=3.0)
    assert [s.step for s in after_retry.recent_steps] == [1, 2]
    assert after_retry.recent_steps[0].status == "complete"
    assert after_retry.recent_steps[0].summary == "git status (+1)"
    assert after_retry.recent_steps[0].tool_count == 2
    assert after_retry.recent_steps[0].duration_ms == 1900.0
    assert "bash" not in after_retry.recent_steps[0].summary.lower()
    assert after_retry.recent_steps[1].status == "running"
    assert after_retry.recent_steps[1].phase == "thinking"
    assert after_retry.recent_steps[1].summary == "模型推理决策中"

    # Step 2 failure: job/settled BEFORE tool/result (exit code 2)
    folder.feed_event(
        {
            "type": "tool/call",
            "seq": 13,
            "time": t0 + 3100,
            "data": {"callId": "b3", "name": "bash", "arguments": json.dumps({"command": "ruff check"})},
        }
    )
    folder.feed_event(
        {
            "type": "job/settled",
            "seq": 14,
            "time": t0 + 3500,
            "data": {"jobId": "j3", "kind": "bash", "status": "completed", "detail": "exit code: 2", "toolCall": {"callId": "b3"}},
        }
    )
    folder.feed_event({"type": "tool/result", "seq": 15, "time": t0 + 3510, "data": {"callId": "b3", "content": "err"}})
    folder.feed_event({"type": "step/end", "seq": 16, "time": t0 + 3520, "data": {"turn": 1, "step": 2}})

    # Step 3 failure: job/settled AFTER tool/result (killed)
    folder.feed_event({"type": "step/start", "seq": 17, "time": t0 + 3600, "data": {"turn": 1, "step": 3}})
    folder.feed_event(
        {
            "type": "tool/call",
            "seq": 18,
            "time": t0 + 3700,
            "data": {"callId": "b4", "name": "bash", "arguments": json.dumps({"command": "sleep 999"})},
        }
    )
    folder.feed_event({"type": "tool/result", "seq": 19, "time": t0 + 4000, "data": {"callId": "b4", "content": "killed"}})
    folder.feed_event(
        {
            "type": "job/settled",
            "seq": 20,
            "time": t0 + 4010,
            "data": {"jobId": "j4", "kind": "bash", "status": "killed", "detail": "terminated", "toolCall": {"callId": "b4"}},
        }
    )
    folder.feed_event({"type": "step/end", "seq": 21, "time": t0 + 4020, "data": {"turn": 1, "step": 3}})

    # Step 4 edit single file + Step 5 long bash description (2 calls) + Step 6 thinking
    folder.feed_event({"type": "step/start", "seq": 22, "time": t0 + 4100, "data": {"turn": 1, "step": 4}})
    folder.feed_event(
        {
            "type": "tool/call",
            "seq": 23,
            "time": t0 + 4200,
            "data": {"callId": "e1", "name": "edit", "arguments": json.dumps({"path": "src/engine.py"})},
        }
    )
    folder.feed_event({"type": "tool/result", "seq": 24, "time": t0 + 4250, "data": {"callId": "e1", "content": "ok"}})
    folder.feed_event({"type": "step/end", "seq": 25, "time": t0 + 4260, "data": {"turn": 1, "step": 4}})
    folder.feed_event({"type": "step/start", "seq": 26, "time": t0 + 4300, "data": {"turn": 1, "step": 5}})
    folder.feed_event(
        {
            "type": "tool/call",
            "seq": 27,
            "time": t0 + 4320,
            "data": {
                "callId": "d1",
                "name": "bash",
                "arguments": json.dumps({"description": "Run full test suite", "command": "pytest -q"}),
            },
        }
    )
    folder.feed_event({"type": "tool/result", "seq": 28, "time": t0 + 4350, "data": {"callId": "d1", "content": "ok"}})
    folder.feed_event(
        {
            "type": "tool/call",
            "seq": 29,
            "time": t0 + 4360,
            "data": {
                "callId": "d2",
                "name": "bash",
                "arguments": json.dumps(
                    {"description": "Check working tree status and recent commits", "command": "git status"}
                ),
            },
        }
    )
    folder.feed_event({"type": "tool/result", "seq": 30, "time": t0 + 4390, "data": {"callId": "d2", "content": "ok"}})
    folder.feed_event({"type": "step/end", "seq": 31, "time": t0 + 4400, "data": {"turn": 1, "step": 5}})
    folder.feed_event({"type": "step/start", "seq": 32, "time": t0 + 4450, "data": {"turn": 1, "step": 6}})

    snap = folder.build_snapshot(now_wall_ms=t0 + 4800, now_mono=5.0)
    assert [s.step for s in snap.recent_steps] == [1, 2, 3, 4, 5, 6]
    assert snap.recent_steps[1].status == "failed"
    assert snap.recent_steps[1].failed_tag == "[exit 2]"
    assert snap.recent_steps[1].summary == "exit 2 · ruff check"
    assert snap.recent_steps[2].status == "killed"
    assert snap.recent_steps[2].failed_tag == "[killed]"
    assert snap.recent_steps[2].summary == "killed · sleep 999"
    assert snap.recent_steps[3].summary == "修改 engine.py"
    assert snap.recent_steps[4].summary == "Check working tree status and recent commits"
    assert snap.recent_steps[4].tool_count == 2
    assert "bash" not in snap.recent_steps[4].summary.lower()
    assert "(+1)" not in snap.recent_steps[4].summary
    assert snap.recent_steps[5].status == "running"
    assert snap.recent_steps[5].summary == "模型推理决策中"
    assert len(snap.to_dict()["recent_steps"]) == 6

    # Next turn clears previous turn's steps
    folder.feed_event({"type": "turn/start", "seq": 33, "time": t0 + 5000, "data": {"turn": 2}})
    assert folder.build_snapshot(now_wall_ms=t0 + 5100, now_mono=6.0).recent_steps == []


def test_dsh_d1_renders_step_only_rows_across_orientations_and_music():
    steps_tool = [
        DshStepItem(12, "研读 engine.py", "complete", "complete", 900.0, 1),
        DshStepItem(13, "exit 2 · ruff check src", "failed", "failed", 1500.0, 1, "[exit 2]"),
        DshStepItem(14, "pytest -v", "running", "tool", 4200.0, 1),
    ]
    steps_think = [
        DshStepItem(13, "git status (+1)", "complete", "complete", 2100.0, 2),
        DshStepItem(14, "模型推理决策中", "running", "thinking", 5000.0, 0),
    ]
    danger_bg = parse_color("#3A1A20")
    danger_fg = parse_color("#F87171")
    old_teal = parse_color("#2DD4BF")
    agy_blue = parse_color("#38BDF8")
    brand_rgb = parse_color("#7C8CFF")
    brand_soft_rgb = parse_color("#A5B4FC")
    white_rgb = parse_color("#F8FAFC")

    for orient, exp_size in ((Orientation.LANDSCAPE, (480, 320)), (Orientation.PORTRAIT, (320, 480))):
        for with_music in (False, True):
            cfg = load_config(DEFAULT_CONFIG_PATH)
            cfg.display.orientation = orient
            cfg.dsh_hud.enabled = True
            cfg.pages.append(PageConfig(id="dsh_hud", title="DSH", type="dsh_hud"))
            renderer = PageRenderer(cfg)
            rt = DisplayRuntime(
                config=cfg,
                enable_hardware=False,
                enable_mqtt=False,
                enable_ha_api=False,
                enable_media=False,
                enable_ai_hud=False,
                enable_dsh_hud=False,
                enable_sleep_sync=False,
            )
            rt.state.set_page("dsh_hud")
            if with_music:
                rt.state.set_media(
                    MediaPlaybackState(
                        is_playing=True,
                        title="Test Track",
                        artist="Demo",
                        duration_sec=180.0,
                        elapsed_sec=30.0,
                    )
                )
            else:
                rt.state.set_media(MediaPlaybackState(is_playing=False))

            # Active tool step shows DSH brand #7C8CFF + white right label; failed step shows #3A1A20 bg & #F87171 fg
            rt.state.set_dsh_context(
                DshContextState(
                    session_id="s-step-tool",
                    repo_label="turing-screen-mcp · main",
                    model_badge="DS Flash",
                    turn_count=1,
                    step_count=13,
                    current_step=14,
                    tool_count=4,
                    used_tokens=40_000,
                    max_tokens=1_048_576,
                    used_percent=3.8,
                    elapsed_ms=25_000.0,
                    phase_elapsed_ms=4_200.0,
                    status="running",
                    phase="tool",
                    phase_detail="bash · pytest -v",
                    recent_steps=steps_tool,
                )
            )
            im_tool = renderer.render(rt.state)
            assert im_tool.size == exp_size
            lower_y1 = exp_size[1] - 54 if with_music else exp_size[1] - 10
            lower_px = [
                im_tool.getpixel((x, y))
                for x in range(20, exp_size[0] - 20, 4)
                for y in range(120, lower_y1 - 4, 3)
            ]
            assert brand_rgb in lower_px
            assert white_rgb in lower_px
            assert old_teal not in lower_px
            assert agy_blue not in lower_px
            assert danger_bg in lower_px
            assert danger_fg in lower_px

            # Active thinking step uses #A5B4FC without tool teal #2DD4BF or AGY #38BDF8
            rt.state.set_dsh_context(
                DshContextState(
                    session_id="s-step-think",
                    repo_label="turing-screen-mcp · main",
                    model_badge="DS Flash",
                    turn_count=1,
                    step_count=13,
                    current_step=14,
                    tool_count=2,
                    used_tokens=40_000,
                    max_tokens=1_048_576,
                    used_percent=3.8,
                    elapsed_ms=30_000.0,
                    phase_elapsed_ms=5_000.0,
                    status="running",
                    phase="thinking",
                    phase_detail="第 14 步 · 分析命令结果",
                    recent_steps=steps_think,
                )
            )
            im_think = renderer.render(rt.state)
            assert im_think.size == exp_size
            lower_px_th = [
                im_think.getpixel((x, y))
                for x in range(20, exp_size[0] - 20, 4)
                for y in range(120, lower_y1 - 4, 3)
            ]
            assert brand_soft_rgb in lower_px_th
            assert old_teal not in lower_px_th
            assert agy_blue not in lower_px_th

            # Todo tasks still override step list in lower card
            rt.state.set_dsh_context(
                DshContextState(
                    session_id="s-step-todo",
                    repo_label="turing-screen-mcp · main",
                    model_badge="DS Flash",
                    used_tokens=40_000,
                    max_tokens=1_048_576,
                    used_percent=3.8,
                    status="running",
                    phase="thinking",
                    tasks=[
                        AiTaskItem("1. 编写步骤聚合", "complete"),
                        AiTaskItem("2. 回归测试", "running"),
                    ],
                    completed=1,
                    total=2,
                    percent=50.0,
                    recent_steps=steps_tool,
                )
            )
            im_todo = renderer.render(rt.state)
            assert im_todo.size == exp_size
            lower_px_td = [
                im_todo.getpixel((x, y))
                for x in range(20, exp_size[0] - 20, 4)
                for y in range(120, lower_y1 - 4, 3)
            ]
            assert danger_bg not in lower_px_td
            assert old_teal not in lower_px_td
            assert agy_blue not in lower_px_td


def test_dsh_d2_categories_bound_by_semantic_key_across_permutations():
    cats_a = [
        AiContextCategory("对话消息", 7_100, 0.7, "#7DD3FC"),
        AiContextCategory("工具定义", 21_400, 2.0, "#A78BFA"),
        AiContextCategory("系统指令", 1_500, 0.1, "#7C93C9"),
        AiContextCategory("工具输出", 18_900, 1.8, "#C4B5FD"),
    ]
    # Reversed order + stale pre-v1.3 colors must render pixel-identically
    cats_b = [
        AiContextCategory("工具输出", 18_900, 1.8, "#5EEAD4"),
        AiContextCategory("系统指令", 1_500, 0.1, "#6366F1"),
        AiContextCategory("工具定义", 21_400, 2.0, "#14B8A6"),
        AiContextCategory("对话消息", 7_100, 0.7, "#A5B4FC"),
    ]
    for orient, exp_size in ((Orientation.LANDSCAPE, (480, 320)), (Orientation.PORTRAIT, (320, 480))):
        cfg = load_config(DEFAULT_CONFIG_PATH)
        cfg.display.orientation = orient
        cfg.dsh_hud.enabled = True
        cfg.pages.append(PageConfig(id="dsh_hud", title="DSH", type="dsh_hud"))
        renderer = PageRenderer(cfg)
        rt = DisplayRuntime(
            config=cfg,
            enable_hardware=False,
            enable_mqtt=False,
            enable_ha_api=False,
            enable_media=False,
            enable_ai_hud=False,
            enable_dsh_hud=False,
            enable_sleep_sync=False,
        )
        rt.state.set_page("dsh_hud")

        rt.state.set_dsh_context(
            DshContextState(
                session_id="s-perm",
                repo_label="turing-screen-mcp · main",
                model_badge="qw38 本地",
                is_local_model=True,
                used_tokens=48_900,
                max_tokens=1_048_576,
                used_percent=4.7,
                status="complete",
                categories=cats_a,
                llm_ms=42_000.0,
                tool_ms=30_000.0,
            )
        )
        im_a = renderer.render(rt.state)
        rt.state.set_dsh_context(
            DshContextState(
                session_id="s-perm",
                repo_label="turing-screen-mcp · main",
                model_badge="qw38 本地",
                is_local_model=True,
                used_tokens=48_900,
                max_tokens=1_048_576,
                used_percent=4.7,
                status="complete",
                categories=cats_b,
                llm_ms=42_000.0,
                tool_ms=30_000.0,
            )
        )
        im_b = renderer.render(rt.state)
        assert im_a.size == exp_size
        assert im_a.tobytes() == im_b.tobytes()


def test_v1_3_dsh_shape_cue_and_cross_source_brand_isolation():
    def _pixel_set(im: Image.Image) -> set[tuple[int, int, int]]:
        if hasattr(im, "get_flattened_data"):
            return set(im.get_flattened_data())
        return set(im.getdata())

    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.display.orientation = Orientation.LANDSCAPE
    cfg.ai_hud.enabled = True
    cfg.codex_hud.enabled = True
    cfg.dsh_hud.enabled = True
    for pid, ptype in (("ai_hud", "ai_hud"), ("codex_hud", "codex_hud"), ("dsh_hud", "dsh_hud")):
        if not any(p.type == ptype for p in cfg.pages):
            cfg.pages.append(PageConfig(id=pid, title=pid, type=ptype))
    renderer = PageRenderer(cfg)

    # P2-6 title verb alignment
    assert (
        renderer._format_dsh_phase_title(
            DshContextState(status="running", phase="tool", phase_detail="pytest -v")
        )
        == "执行中 · pytest -v"
    )

    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_ai_hud=False,
        enable_dsh_hud=False,
        enable_sleep_sync=False,
    )

    shared_cats = [
        AiContextCategory("对话消息", 7_100, 0.7, "#7DD3FC"),
        AiContextCategory("工具定义", 21_400, 2.0, "#A78BFA"),
        AiContextCategory("系统指令", 1_500, 0.1, "#7C93C9"),
        AiContextCategory("工具输出", 18_900, 1.8, "#C4B5FD"),
    ]
    agy_blue = parse_color("#38BDF8")
    dsh_indigo = parse_color("#7C8CFF")
    d3_teal = parse_color("#2DD4BF")
    card_hi = parse_color("#1E293B")

    # DSH views: D1 tool, D1 think, D2, D4
    rt.state.set_page("dsh_hud")
    rt.state.set_dsh_context(
        DshContextState(
            session_id="s-iso-tool",
            repo_label="turing-screen-mcp · main",
            model_badge="qw38 本地",
            is_local_model=True,
            used_tokens=48_900,
            max_tokens=1_048_576,
            used_percent=4.7,
            turn_count=3,
            step_count=15,
            current_step=15,
            tool_count=16,
            llm_ms=42_000.0,
            tool_ms=30_000.0,
            elapsed_ms=72_000.0,
            phase_elapsed_ms=6_000.0,
            status="running",
            phase="tool",
            phase_detail="pytest -v",
            concurrent_running_sessions=2,
            recent_steps=[
                DshStepItem(14, "修改 engine.py", "complete", "complete", 2_100.0, 1),
                DshStepItem(15, "pytest -v", "running", "tool", 6_000.0, 1),
            ],
        )
    )
    im_dsh_tool = renderer.render(rt.state)

    rt.state.set_dsh_context(
        DshContextState(
            session_id="s-iso-think",
            repo_label="turing-screen-mcp · main",
            model_badge="qw38 本地",
            is_local_model=True,
            used_tokens=48_900,
            max_tokens=1_048_576,
            used_percent=4.7,
            turn_count=3,
            step_count=15,
            current_step=15,
            tool_count=16,
            llm_ms=42_000.0,
            tool_ms=30_000.0,
            elapsed_ms=72_000.0,
            phase_elapsed_ms=8_400.0,
            status="running",
            phase="thinking",
            phase_detail="第 15 步 · 分析结果",
            concurrent_running_sessions=2,
            recent_steps=[
                DshStepItem(14, "修改 engine.py", "complete", "complete", 2_100.0, 1),
                DshStepItem(15, "模型推理决策中", "running", "thinking", 8_400.0, 0),
            ],
        )
    )
    im_dsh_think = renderer.render(rt.state)

    # Tool & thinking rows share the same double-ring ◉ icon shape, differentiated by #7C8CFF vs #A5B4FC
    tool_icon_px = [im_dsh_tool.getpixel((x, y)) for y in range(224, 245) for x in range(28, 47)]
    think_icon_px = [im_dsh_think.getpixel((x, y)) for y in range(224, 245) for x in range(28, 47)]
    tool_mask = [px != card_hi for px in tool_icon_px]
    think_mask = [px != card_hi for px in think_icon_px]
    assert any(tool_mask) and any(think_mask)
    assert tool_mask == think_mask
    assert dsh_indigo in tool_icon_px
    assert parse_color("#A5B4FC") in think_icon_px

    rt.state.set_dsh_context(
        DshContextState(
            session_id="s-iso-d2",
            repo_label="turing-screen-mcp · main",
            model_badge="qw38 本地",
            is_local_model=True,
            used_tokens=48_900,
            max_tokens=1_048_576,
            used_percent=4.7,
            status="complete",
            categories=shared_cats,
            llm_ms=42_000.0,
            tool_ms=30_000.0,
        )
    )
    im_dsh_d2 = renderer.render(rt.state)

    rt.state.show_dsh_trends(
        repo_label="turing-screen-mcp · main",
        model_badge="qw38 本地",
        is_local_model=True,
        turns_steps_badge="3 轮 15 步",
        compaction_count=1,
        elapsed_text="1m 12s",
        latest_tps=116.1,
        avg_ttft_sec=1.38,
        cache_hit_percent=95.2,
        thinking_percent=64.0,
        llm_ms=42_000.0,
        tool_ms=30_000.0,
        context_history=[48_000, 74_000, 108_000, 52_000, 68_000, 84_000, 96_000],
        max_tokens=1_048_576,
        duration_sec=30.0,
    )
    im_dsh_d4 = renderer.render(rt.state)
    rt.state.clear_overlay()

    for name, im in (("D1 tool", im_dsh_tool), ("D1 think", im_dsh_think), ("D2", im_dsh_d2), ("D4", im_dsh_d4)):
        px = _pixel_set(im)
        assert agy_blue not in px, f"DSH {name} leaked #38BDF8"
        assert d3_teal not in px, f"DSH {name} leaked #2DD4BF"

    # AGY views: A1, A2 tool, A2 think, Trends
    rt.state.set_page("ai_hud")
    rt.state.set_ai_context(
        AiContextState(
            source="agy",
            conversation_id="agy-iso-a1",
            repo_label="turing-screen-mcp · main",
            model_badge="G4 Neon",
            used_tokens=142_000,
            max_tokens=400_000,
            used_percent=35.5,
            categories=shared_cats,
            llm_ms=42_000.0,
            tool_ms=30_000.0,
            status="complete",
        )
    )
    im_agy_a1 = renderer.render(rt.state)
    for ph in ("tool", "thinking"):
        rt.state.set_ai_context(
            AiContextState(
                source="agy",
                conversation_id=f"agy-iso-{ph}",
                repo_label="turing-screen-mcp · main",
                model_badge="G4 Neon",
                used_tokens=142_000,
                max_tokens=400_000,
                used_percent=35.5,
                llm_ms=42_000.0,
                tool_ms=30_000.0,
                status="running",
                phase=ph,
                phase_detail="pytest -v" if ph == "tool" else "thinking",
                recent_activity=[AiActivityItem("修改 engine.py", "", "complete", 1_200.0)],
            )
        )
        px = _pixel_set(renderer.render(rt.state))
        assert dsh_indigo not in px and d3_teal not in px
    rt.state.show_ai_trends(
        model_badge="G4 Neon",
        request_count=12,
        elapsed_text="1m 12s",
        latest_tps=116.1,
        avg_ttft_sec=1.38,
        cache_hit_percent=91.2,
        thinking_percent=58.0,
        context_history=[60_000, 90_000, 140_000],
        max_tokens=400_000,
        duration_sec=30.0,
        source="agy",
    )
    im_agy_tr = renderer.render(rt.state)
    rt.state.clear_overlay()
    for name, im in (("A1", im_agy_a1), ("Trends", im_agy_tr)):
        px = _pixel_set(im)
        assert dsh_indigo not in px, f"AGY {name} leaked #7C8CFF"
        assert d3_teal not in px, f"AGY {name} leaked #2DD4BF"

    # CDX views: A1, A2 tool, A2 think, Trends
    rt.state.set_page("codex_hud")
    rt.state.set_codex_context(
        AiContextState(
            source="codex",
            conversation_id="cdx-iso-a1",
            repo_label="turing-screen-mcp · main",
            model_badge="GPT-6.2 Sol",
            used_tokens=142_000,
            max_tokens=400_000,
            used_percent=35.5,
            categories=shared_cats,
            llm_ms=42_000.0,
            tool_ms=30_000.0,
            status="complete",
        )
    )
    im_cdx_a1 = renderer.render(rt.state)
    for ph in ("tool", "thinking"):
        rt.state.set_codex_context(
            AiContextState(
                source="codex",
                conversation_id=f"cdx-iso-{ph}",
                repo_label="turing-screen-mcp · main",
                model_badge="GPT-6.2 Sol",
                used_tokens=142_000,
                max_tokens=400_000,
                used_percent=35.5,
                llm_ms=42_000.0,
                tool_ms=30_000.0,
                status="running",
                phase=ph,
                phase_detail="pytest -v" if ph == "tool" else "thinking",
                recent_activity=[AiActivityItem("修改 engine.py", "", "complete", 1_200.0)],
            )
        )
        px = _pixel_set(renderer.render(rt.state))
        assert agy_blue not in px and dsh_indigo not in px and d3_teal not in px
    rt.state.show_ai_trends(
        model_badge="GPT-6.2 Sol",
        request_count=18,
        elapsed_text="1m 12s",
        cache_hit_percent=88.4,
        thinking_percent=52.0,
        context_history=[62_000, 118_000, 186_000],
        max_tokens=400_000,
        duration_sec=30.0,
        source="codex",
        compaction_count=1,
    )
    im_cdx_tr = renderer.render(rt.state)
    rt.state.clear_overlay()
    for name, im in (("A1", im_cdx_a1), ("Trends", im_cdx_tr)):
        px = _pixel_set(im)
        assert agy_blue not in px, f"CDX {name} leaked #38BDF8"
        assert dsh_indigo not in px, f"CDX {name} leaked #7C8CFF"
        assert d3_teal not in px, f"CDX {name} leaked #2DD4BF"


