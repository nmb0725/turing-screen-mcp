"""Tests for Codex incremental JSONL collector, rendering reuse, and 3-source HUD arbitration."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path

from fastapi.testclient import TestClient

from turing_screen.app import DisplayRuntime
from turing_screen.collectors.codex_context import (
    CodexContextCollector,
    CodexSessionFolder,
    estimate_input_buckets,
    format_codex_model_badge,
)
from turing_screen.preview import create_app
from turing_screen.renderer.config import CodexHudConfig, DEFAULT_CONFIG_PATH, load_config
from turing_screen.renderer.engine import PageRenderer
from turing_screen.state import AiContextState, DshContextState


def _iso_from_ms(ms: float) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _write_jsonl(path: Path, records: list[dict], *, trailing_newline: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(r, ensure_ascii=False) for r in records)
    if trailing_newline:
        text += "\n"
    path.write_text(text, encoding="utf-8")


def _append_jsonl(path: Path, records: list[dict], *, raw_tail: str = "") -> None:
    chunk = "\n".join(json.dumps(r, ensure_ascii=False) for r in records)
    with path.open("a", encoding="utf-8") as fh:
        if chunk:
            fh.write(chunk + "\n")
        if raw_tail:
            fh.write(raw_tail)


def test_codex_model_badge_and_non_mutating_buckets():
    assert format_codex_model_badge("gpt-6.2-sol") == "GPT-6.2 Sol"
    assert format_codex_model_badge("gpt-5.3-codex") == "GPT-5.3 Codex"
    assert format_codex_model_badge("") == "Codex"

    weights = {"系统提示词": 400, "用户消息": 200, "工具结果": 100, "其他输入": 100}
    orig = dict(weights)
    b1 = estimate_input_buckets(weights, prompt_tokens=1000, max_tokens=10000, used_tokens=1200)
    b2 = estimate_input_buckets(weights, prompt_tokens=1000, max_tokens=10000, used_tokens=1200)
    assert weights == orig  # must not mutate caller weights
    assert sum(c.tokens for c in b1) == 1000
    assert [(c.label, c.tokens) for c in b1] == [(c.label, c.tokens) for c in b2]


def test_codex_folder_dedup_base_instructions_pairing_and_compaction():
    base_inst = "SYSTEM BASE " * 200
    folder = CodexSessionFolder(fallback_id="01a297e0-3871-7f73-94cc-5b38c77a8134")
    t0 = 1_797_850_000_000.0

    records = [
        {
            "timestamp": _iso_from_ms(t0),
            "type": "session_meta",
            "payload": {
                "session_id": "01a297e0-3871-7f73-94cc-5b38c77a8134",
                "cwd": "/Users/test/demo-repo",
                "git": {"branch": "feat/hud"},
                "base_instructions": {"text": base_inst},
            },
        },
        {
            "timestamp": _iso_from_ms(t0 + 100),
            "type": "turn_context",
            "payload": {"model": "gpt-6.2-sol"},
        },
        {
            "timestamp": _iso_from_ms(t0 + 200),
            "type": "event_msg",
            "payload": {"type": "task_started", "model_context_window": 400_000, "started_at": int((t0 + 200) / 1000)},
        },
        # Repeated base_instructions as developer message should be deduplicated
        {
            "timestamp": _iso_from_ms(t0 + 300),
            "type": "response_item",
            "payload": {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": base_inst}]},
        },
        # environment_context wrapped as user message must NOT increment user_messages
        {
            "timestamp": _iso_from_ms(t0 + 350),
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "<environment_context>abc</environment_context>"}]},
        },
        {
            "timestamp": _iso_from_ms(t0 + 400),
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Fix the bug"}]},
        },
        {
            "timestamp": _iso_from_ms(t0 + 600),
            "type": "response_item",
            "payload": {"type": "custom_tool_call", "call_id": "c1", "name": "bash", "input": "pytest -v"},
        },
        {
            "timestamp": _iso_from_ms(t0 + 700),
            "type": "token_usage_record",
            "payload": {
                "model": "gpt-6.2-sol",
                "usage": {
                    "input_tokens": 10000,
                    "cached_input_tokens": 8000,
                    "output_tokens": 500,
                    "reasoning_output_tokens": 100,
                    "total_tokens": 10500,
                },
            },
        },
        # Tool result arrives between token_usage_record and matching token_count
        {
            "timestamp": _iso_from_ms(t0 + 800),
            "type": "response_item",
            "payload": {"type": "custom_tool_call_output", "call_id": "c1", "output": [{"type": "input_text", "text": "OK " * 5000}]},
        },
        {
            "timestamp": _iso_from_ms(t0 + 900),
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "model_context_window": 400_000,
                    "last_token_usage": {
                        "input_tokens": 10000,
                        "cached_input_tokens": 8000,
                        "output_tokens": 500,
                        "reasoning_output_tokens": 100,
                        "total_tokens": 10500,
                    },
                },
            },
        },
    ]
    for rec in records:
        folder.feed_record(rec)

    assert folder.weights["系统提示词"] == len(base_inst.encode("utf-8"))
    assert folder.user_messages == 1
    assert folder.request_count == 1  # paired duplicate NOT double-counted
    snap = folder.build_snapshot(now_wall_ms=t0 + 2000, now_mono=10.0)
    assert snap.repo_label == "demo-repo · feat/hud"
    assert snap.model_badge == "GPT-6.2 Sol"
    assert snap.status == "running"
    assert snap.used_tokens == 10500
    assert snap.max_tokens == 400_000
    assert snap.used_percent == 2.6
    assert snap.cache_hit_percent == 80.0
    assert snap.thinking_ratio_percent == 20.0
    assert snap.recent_activity and snap.recent_activity[-1].status == "complete"
    # Tool output added AFTER token_usage_record must NOT leak into latest_input yet
    tool_cat = next(c for c in snap.categories if c.label == "工具结果")
    assert tool_cat.tokens == 0

    # Paired compaction (record + event) counts as 1 compaction and invalidates old usage
    folder.feed_record({
        "timestamp": _iso_from_ms(t0 + 1000),
        "type": "compacted",
        "payload": {"replacement_history": [{"type": "message", "role": "user", "content": "summary"}]},
    })
    folder.feed_record({
        "timestamp": _iso_from_ms(t0 + 1050),
        "type": "event_msg",
        "payload": {"type": "context_compacted"},
    })
    snap_comp = folder.build_snapshot(now_wall_ms=t0 + 2000, now_mono=11.0)
    assert snap_comp.compaction_count == 1
    assert snap_comp.used_tokens == 0
    assert snap_comp.used_percent is None


def test_codex_collector_incremental_partial_line_truncation_and_bot_mode(tmp_path):
    sessions = tmp_path / "sessions"
    d_old = sessions / "2026" / "12" / "01"
    d_new = sessions / "2026" / "12" / "21"
    now_ms = 1_797_850_000_000.0

    # Old day outside lookback_days=2
    _write_jsonl(
        d_old / "rollout-old-11111111-1111-1111-1111-111111111111.jsonl",
        [{"timestamp": _iso_from_ms(now_ms - 10_000), "type": "session_meta", "payload": {"session_id": "old", "cwd": "/tmp/old"}}],
    )
    main_file = d_new / "rollout-main-22222222-2222-2222-2222-222222222222.jsonl"
    bot_file = d_new / "rollout-bot-33333333-3333-3333-3333-333333333333.jsonl"

    _write_jsonl(
        main_file,
        [
            {"timestamp": _iso_from_ms(now_ms - 5000), "type": "session_meta", "payload": {"session_id": "main-1", "cwd": "/tmp/app"}},
            {"timestamp": _iso_from_ms(now_ms - 4500), "type": "turn_context", "payload": {"model": "gpt-6.2-sol"}},
            {"timestamp": _iso_from_ms(now_ms - 4000), "type": "event_msg", "payload": {"type": "task_started", "model_context_window": 200_000}},
            {"timestamp": _iso_from_ms(now_ms - 3500), "type": "event_msg", "payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 20_000, "cached_input_tokens": 10_000, "output_tokens": 1_000, "total_tokens": 21_000}}}},
        ],
    )
    _write_jsonl(
        bot_file,
        [
            {"timestamp": _iso_from_ms(now_ms - 1000), "type": "session_meta", "payload": {"session_id": "bot-1", "cwd": "/Users/x/.orca/bots/chief"}},
            {"timestamp": _iso_from_ms(now_ms - 900), "type": "event_msg", "payload": {"type": "task_started", "model_context_window": 200_000}},
        ],
    )

    cfg = CodexHudConfig(enabled=True, sessions_dir=str(sessions), bot_mode="deprioritize", lookback_days=2, stale_running_sec=120.0)
    col = CodexContextCollector(cfg)

    # Non-bot running beats newer bot running
    s1 = col.poll(now_mono=10.0, now_wall_ms=now_ms)
    assert s1 is not None and s1.conversation_id == "main-1" and s1.status == "running" and s1.is_bot is False
    assert s1.used_tokens == 21_000

    # Append a complete token line + incomplete partial line; partial line is buffered cleanly
    _append_jsonl(
        main_file,
        [{"timestamp": _iso_from_ms(now_ms - 500), "type": "event_msg", "payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 40_000, "cached_input_tokens": 20_000, "output_tokens": 2_000, "total_tokens": 42_000}}}}],
        raw_tail=f'{{"timestamp":"{_iso_from_ms(now_ms - 100)}","type":"event_msg","payload":{{"type":"task_com',
    )
    s2 = col.poll(now_mono=12.0, now_wall_ms=now_ms)
    assert s2 is not None and s2.used_tokens == 42_000 and s2.status == "running"

    # Finish the partial line; with review hold active main-1 remains visible as complete
    with main_file.open("a", encoding="utf-8") as fh:
        fh.write('plete"}}\n')
    s3 = col.poll(now_mono=14.0, now_wall_ms=now_ms, nonbot_review_hold_sec=30.0)
    assert s3 is not None and s3.conversation_id == "main-1" and s3.status == "complete"
    # Without review hold, still-running bot-1 wins
    s3_bot = col.poll(force=True, now_mono=15.0, now_wall_ms=now_ms, nonbot_review_hold_sec=0.0)
    assert s3_bot is not None and s3_bot.conversation_id == "bot-1" and s3_bot.is_bot is True

    # Truncating file resets fold state cleanly
    _write_jsonl(
        main_file,
        [
            {"timestamp": _iso_from_ms(now_ms + 100), "type": "session_meta", "payload": {"session_id": "main-reset", "cwd": "/tmp/app"}},
            {"timestamp": _iso_from_ms(now_ms + 200), "type": "event_msg", "payload": {"type": "task_started", "model_context_window": 200_000}},
        ],
    )
    s4 = col.poll(now_mono=16.0, now_wall_ms=now_ms + 500)
    assert s4 is not None and s4.conversation_id == "main-reset" and s4.used_tokens == 0

    # Stale running degrades to complete
    s_stale = col.poll(force=True, now_mono=200.0, now_wall_ms=now_ms + 200_000)
    assert s_stale is not None and s_stale.conversation_id == "main-reset" and s_stale.status == "complete"


def test_three_source_priority_pyramid_rendering_and_cycle_view():
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.ai_hud.enabled = True
    cfg.ai_hud.auto_switch = True
    cfg.codex_hud.enabled = True
    cfg.codex_hud.auto_switch = True
    cfg.codex_hud.bot_mode = "deprioritize"
    cfg.dsh_hud.enabled = True
    cfg.dsh_hud.auto_switch = True
    cfg.dsh_hud.bot_mode = "deprioritize"

    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_ai_hud=False,
        enable_codex_hud=False,
        enable_dsh_hud=False,
        enable_sleep_sync=False,
    )
    renderer = PageRenderer(cfg)

    rt.state.set_ai_context(AiContextState(conversation_id="agy-1", status="running", phase="thinking", source="agy"))
    rt.state.set_codex_context(
        AiContextState(
            conversation_id="cdx-1",
            repo_label="orca-suggest · main",
            model_badge="GPT-6.2 Sol",
            used_tokens=120_000,
            max_tokens=400_000,
            used_percent=30.0,
            cache_hit_percent=88.0,
            context_history=[40_000, 80_000, 120_000],
            status="running",
            phase="waiting",
            source="codex",
        )
    )
    rt.state.set_dsh_context(DshContextState(session_id="dsh-1", status="running", phase="waiting"))
    rt.state.ai_auto_active = True
    rt.state.codex_auto_active = True
    rt.state.dsh_auto_active = True

    # AGY > Codex > DSH
    assert renderer._resolve_active_hud_source(rt.state) == "agy"
    assert renderer._other_hud_waiting_label(rt.state, "agy") == "CDX 等待中"

    # When AGY is idle/not active, Codex beats DSH
    rt.state.ai_auto_active = False
    assert renderer._resolve_active_hud_source(rt.state) == "codex"
    assert renderer._other_hud_waiting_label(rt.state, "codex") == "DSH 等待中"

    # Render Codex A2 & A1 & Trends smoke + brand teal pixel present
    im_a2 = renderer.render(rt.state)
    assert im_a2.size == (480, 320)
    assert (45, 212, 191) in [im_a2.getpixel((x, y)) for x in range(10, 470, 2) for y in range(10, 96, 2)]

    cyc1 = rt.cycle_ai_view()
    assert cyc1["view"] == "codex_trends"
    im_tr = renderer.render(rt.state)
    assert im_tr.size == (480, 320)

    cyc2 = rt.cycle_ai_view()
    assert cyc2["view"] == "desk_home"
    assert rt.state.codex_auto_suppressed is True
    assert rt.state.ai_auto_suppressed is True
    assert rt.state.dsh_auto_suppressed is True

    # Demoted Codex bot yields to running non-bot DSH
    rt.state.codex_auto_suppressed = False
    rt.state.dsh_auto_suppressed = False
    rt.state.set_codex_context(AiContextState(conversation_id="cdx-bot", is_bot=True, status="running", source="codex"))
    assert renderer._resolve_active_hud_source(rt.state) == "dsh"

    # /api/codex/state endpoint returns expected shape
    app = create_app(rt, manage_lifecycle=False)
    client = TestClient(app)
    resp = client.get("/api/codex/state")
    assert resp.status_code == 200
    body = resp.json()
    assert body["enabled"] is True
    assert body["codex"]["conversation_id"] == "cdx-bot"
