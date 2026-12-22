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
from turing_screen.state import AiContextState, AiTaskItem, DshContextState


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

    # AGY > Codex > DSH (both CDX and DSH waiting merge into one cue)
    assert renderer._resolve_active_hud_source(rt.state) == "agy"
    assert renderer._other_hud_waiting_label(rt.state, "agy") == "CDX·DSH 等待中"

    # When AGY is idle/not active, Codex beats DSH
    rt.state.ai_auto_active = False
    assert renderer._resolve_active_hud_source(rt.state) == "codex"
    assert renderer._other_hud_waiting_label(rt.state, "codex") == "DSH 等待中"

    # Render Codex A2 & A1 & Trends smoke + silver brand #E2E8F0 present
    im_a2 = renderer.render(rt.state)
    assert im_a2.size == (480, 320)
    assert (226, 232, 240) in [im_a2.getpixel((x, y)) for x in range(10, 470, 2) for y in range(10, 96, 2)]

    # Multi-source concurrent waiting label merges CDX + DSH on AGY
    rt.state.ai_auto_active = True
    assert renderer._other_hud_waiting_label(rt.state, "agy") == "CDX·DSH 等待中"
    rt.state.ai_auto_active = False

    cyc1 = rt.cycle_ai_view()
    assert cyc1["view"] == "codex_trends"
    im_tr = renderer.render(rt.state)
    assert im_tr.size == (480, 320)

    cyc2 = rt.cycle_ai_view()
    assert cyc2["view"] == "desk_home"
    assert "hud_home_dismissed" not in cyc2
    assert rt.state.codex_auto_suppressed is True
    assert rt.state.ai_auto_suppressed is True
    assert rt.state.dsh_auto_suppressed is True
    assert renderer._resolve_active_hud_source(rt.state) is None

    # Resuming via cycle_ai_view picks active Codex without spuriously activating AGY
    rt.state.ai_auto_active = False
    rt.state.codex_auto_active = True
    rt.state.codex_auto_suppressed = True
    resumed = rt.cycle_ai_view()
    assert resumed["view"] == "codex_hud"
    assert rt.state.ai_auto_active is False
    assert rt.state.codex_auto_active is True
    assert rt.state.codex_auto_suppressed is False

    # Demoted Codex bot yields to running non-bot DSH
    rt.state.codex_auto_active = True
    rt.state.dsh_auto_active = True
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


def test_codex_tool_summary_unwrapping_and_trends_d4_marker():
    from turing_screen.collectors.codex_context import _summarize_codex_tool

    # apply_patch single file (+2 added lines) & multi-file
    patch_single = (
        "text(await tools.apply_patch(`*** Begin Patch\n"
        "*** Update File: src/turing_screen/codex_context.py\n"
        "@@\n-old\n+new1\n+new2\n*** End Patch`))"
    )
    assert _summarize_codex_tool({"type": "custom_tool_call", "name": "exec", "input": patch_single}) == (
        "修改 codex_context.py +2",
        "",
    )
    patch_multi = "*** Begin Patch\n*** Update File: a.py\n*** Add File: b.py\n*** End Patch"
    assert _summarize_codex_tool({"type": "custom_tool_call", "name": "exec", "input": patch_multi}) == (
        "修改 2 个文件",
        "",
    )

    # eval(load('r')) unwrap + sed line range + extra commands + env/cd stripping
    sed_js = "await eval(load('r'))(`FOO=1 && cd /tmp && sed -n '397,425p' path/to/shared.ts; git diff --stat`)"
    assert _summarize_codex_tool({"type": "custom_tool_call", "name": "exec", "input": sed_js}) == (
        "研读 shared.ts 397–425 +1",
        "",
    )

    # rg search extraction
    rg_js = "await eval(load('r'))(`rg -n 'latestTps' src/ 2>&1 | head -20`)"
    assert _summarize_codex_tool({"type": "custom_tool_call", "name": "exec", "input": rg_js}) == (
        '检索 "latestTps"',
        "",
    )

    # Promise.allSettled exec_command
    multi_cmd = 'await Promise.allSettled([tools.exec_command({cmd:"git diff --check && tsc"}),tools.exec_command({cmd:"ls -la"})])'
    lbl, det = _summarize_codex_tool({"type": "custom_tool_call", "name": "exec", "input": multi_cmd})
    assert lbl.startswith("git diff --check") and lbl.endswith("+1") and det == ""

    # web__run search
    web_js = 'const r=await tools.web__run({search_query:[{q:"Codex GPT-6 models"}]});'
    assert _summarize_codex_tool({"type": "custom_tool_call", "name": "exec", "input": web_js}) == (
        '联网 "Codex GPT-6 models"',
        "",
    )

    # Trends D4 compaction marker (#7C93C9) + silver brand curve (#E2E8F0)
    cfg = load_config(DEFAULT_CONFIG_PATH)
    renderer = PageRenderer(cfg)
    from turing_screen.state import AppState

    st = AppState(page_ids=[p.id for p in cfg.pages], active_page_id="desk_home")
    st.show_ai_trends(
        model_badge="GPT-6.3 Astra",
        request_count=218,
        elapsed_text="02:30",
        cache_hit_percent=97.9,
        thinking_percent=15.0,
        context_history=[29_779, 106_629, 203_698, 19_196, 88_855, 73_345],
        max_tokens=258_400,
        source="codex",
        compaction_count=2,
    )
    im = renderer.render(st)
    plot_px = [im.getpixel((x, y)) for x in range(40, 455) for y in range(148, 280)]
    assert (124, 147, 201) in plot_px  # D4 #7C93C9 compaction dashed line + down arrow
    assert (226, 232, 240) in plot_px  # silver #E2E8F0 curve
    assert (45, 212, 191) not in plot_px  # old teal #2DD4BF completely removed

    # Narrow header shrinks multi-source waiting cue to "2 源等待"
    from PIL import Image, ImageDraw

    canvas = Image.new("RGB", (320, 48), (13, 17, 28))
    draw = ImageDraw.Draw(canvas)
    renderer._draw_hud_header_row(
        draw,
        cy=24,
        width=320,
        source_badge="AGY",
        brand_hex=cfg.theme.accent,
        repo_label="repo",
        pill_text="",
        pill_dot_hex=cfg.theme.accent,
        status_pill=None,
        extra_warn_pill="CDX·DSH 等待中",
        right_text="01:00",
    )
    # Amber warn border/text (#FBBF24) should still render after shrinking
    assert (251, 191, 36) in [canvas.getpixel((x, y)) for x in range(0, 320) for y in range(0, 48)]


def test_codex_timing_failures_and_brand_color_isolation():
    from turing_screen.collectors.codex_context import CodexSessionFolder
    from turing_screen.state import AiActivityItem, AppState

    folder = CodexSessionFolder(fallback_id="cdx-timing")
    base_ms = 1_700_000_000_000

    def _ts(offset_sec: float) -> str:
        from datetime import datetime, timezone

        return datetime.fromtimestamp((base_ms + offset_sec * 1000.0) / 1000.0, tz=timezone.utc).isoformat()

    # Turn starts at 0s; parallel tools run [2s, 6s] and [3s, 8s] -> merged busy time is 6000ms (no double counting)
    folder.feed_record({"timestamp": _ts(0), "type": "event_msg", "payload": {"type": "task_started", "started_at": _ts(0)}})
    folder.feed_record(
        {"timestamp": _ts(2), "type": "response_item", "payload": {"type": "function_call", "call_id": "c1", "name": "exec_command", "arguments": '{"cmd":"pytest -q"}'}}
    )
    folder.feed_record(
        {"timestamp": _ts(3), "type": "response_item", "payload": {"type": "function_call", "call_id": "c2", "name": "exec_command", "arguments": '{"cmd":"ruff check src"}'}}
    )
    # JSON exit_code: 1 -> failed with "exit 1 · pytest -q"
    folder.feed_record(
        {
            "timestamp": _ts(6),
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "c1",
                "output": [
                    {"type": "input_text", "text": "Script completed\nWall time 4.0 seconds\nOutput:\n"},
                    {"type": "input_text", "text": '{"chunk_id":"a1","exit_code":1,"output":"1 failed"}'},
                ],
            },
        }
    )
    # JSON exit_code: 0 whose stdout mentions "exit_code": 1 -> must NOT false-positive
    folder.feed_record(
        {
            "timestamp": _ts(8),
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "c2",
                "output": [
                    {"type": "input_text", "text": "Script completed\nWall time 5.0 seconds\nOutput:\n"},
                    {"type": "input_text", "text": '{"chunk_id":"a2","exit_code":0,"output":"sample exit_code: 1 ok"}'},
                ],
            },
        }
    )
    # Script failed -> failed
    folder.feed_record(
        {"timestamp": _ts(9), "type": "response_item", "payload": {"type": "custom_tool_call", "call_id": "c3", "name": "exec", "input": 'await tools.exec_command({cmd:"node bad.js"})'}}
    )
    folder.feed_record(
        {
            "timestamp": _ts(10),
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call_output",
                "call_id": "c3",
                "output": [
                    {"type": "input_text", "text": "Script failed\nWall time 0.1 seconds\nOutput:\n"},
                    {"type": "input_text", "text": "SyntaxError: missing )"},
                ],
            },
        }
    )
    # Plain text "Process exited with code 2" -> failed with "exit 2 · ..."
    folder.feed_record(
        {"timestamp": _ts(11), "type": "response_item", "payload": {"type": "function_call", "call_id": "c4", "name": "exec_command", "arguments": '{"cmd":"make test"}'}}
    )
    folder.feed_record(
        {
            "timestamp": _ts(12),
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "c4",
                "output": "Process exited with code 2\nOutput:\nboom",
            },
        }
    )
    folder.feed_record({"timestamp": _ts(20), "type": "event_msg", "payload": {"type": "task_complete"}})

    snap = folder.build_snapshot(now_wall_ms=base_ms + 20_000)
    assert snap.tool_ms == 8_000.0
    assert snap.llm_ms == 12_000.0
    by_lbl = {a.label: a.status for a in snap.recent_activity}
    assert by_lbl["exit 1 · pytest -q"] == "failed"
    assert by_lbl["ruff check src"] == "complete"
    assert by_lbl["node bad.js"] == "failed"
    assert by_lbl["exit 2 · make test"] == "failed"

    # 3-brand A2 pixel isolation (AGY pure sky blue, CDX pure silver white; no DSH purple or slow-thinking amber)
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.ai_hud.enabled = True
    cfg.ai_hud.auto_switch = True
    cfg.codex_hud.enabled = True
    cfg.codex_hud.auto_switch = True
    renderer = PageRenderer(cfg)
    st = AppState(page_ids=[p.id for p in cfg.pages], active_page_id="desk_home")

    sky_rgb = (56, 189, 248)     # #38BDF8 AGY brand
    silver_rgb = (226, 232, 240) # #E2E8F0 CDX brand
    violet_rgb = (167, 139, 250) # #A78BFA DSH/AGY bucket purple (forbidden on A2 chrome)
    indigo_rgb = (124, 140, 255) # #7C8CFF DSH brand
    amber_rgb = (251, 191, 36)   # #FBBF24 warn

    def _pixels(im):
        return {im.getpixel((x, y)) for x in range(im.width) for y in range(im.height)}

    for phase, p_det, p_ms in (("thinking", "thinking", 30_000.0), ("tool", "研读 app.py", 2_000.0)):
        agy_ctx = AiContextState(
            conversation_id="agy-col",
            repo_label="turing-screen-mcp · main",
            model_badge="G4 Neon",
            used_tokens=100_000,
            max_tokens=512_000,
            used_percent=19.5,
            turn_count=2,
            step_count=10,
            tool_count=4,
            llm_ms=40_000.0,
            tool_ms=8_000.0,
            status="running",
            phase=phase,
            phase_detail=p_det,
            elapsed_ms=48_000.0,
            phase_elapsed_ms=p_ms,
            active_subagents=1,
            tasks_stale=True,
            recent_activity=[AiActivityItem("研读 app.py", "", "running" if phase == "tool" else "complete", 120.0)],
        )
        st.set_ai_context(agy_ctx)
        agy_px = _pixels(renderer._render_ai_a2_activity(agy_ctx, st, 480, 320, source="agy"))
        assert sky_rgb in agy_px
        assert violet_rgb not in agy_px
        assert indigo_rgb not in agy_px
        assert amber_rgb not in agy_px

        cdx_ctx = AiContextState(
            conversation_id="cdx-col",
            repo_label="turing-screen-mcp · main",
            model_badge="GPT-6.2 Sol",
            used_tokens=100_000,
            max_tokens=400_000,
            used_percent=25.0,
            turn_count=2,
            tool_count=4,
            llm_ms=40_000.0,
            tool_ms=8_000.0,
            status="running",
            phase=phase,
            phase_detail=p_det,
            elapsed_ms=48_000.0,
            phase_elapsed_ms=p_ms,
            active_subagents=1,
            tasks_stale=True,
            source="codex",
            recent_activity=[AiActivityItem("研读 app.py", "", "running" if phase == "tool" else "complete", 120.0)],
        )
        st.set_codex_context(cdx_ctx)
        cdx_px = _pixels(renderer._render_ai_a2_activity(cdx_ctx, st, 480, 320, source="codex"))
        assert silver_rgb in cdx_px
        assert sky_rgb not in cdx_px
        assert violet_rgb not in cdx_px
        assert indigo_rgb not in cdx_px
        assert amber_rgb not in cdx_px

    cdx_steps_ctx = AiContextState(
        conversation_id="cdx-steps",
        repo_label="orca-suggest · main",
        model_badge="GPT-6.2 Sol",
        used_tokens=142_000,
        max_tokens=400_000,
        used_percent=35.5,
        turn_count=4,
        step_count=12,
        tool_count=9,
        llm_ms=52_400.0,
        tool_ms=11_800.0,
        status="running",
        phase="tool",
        phase_detail="修改 codex_context.py +8",
        tasks=[
            AiTaskItem("研读 codex_context.py", "complete"),
            AiTaskItem("修改 engine.py", "running"),
        ],
        completed=1,
        total=2,
        percent=50.0,
        source="codex",
    )
    cdx_steps_px = _pixels(renderer._render_ai_a2_steps(cdx_steps_ctx, st, 480, 320, source="codex"))
    assert silver_rgb in cdx_steps_px
    assert sky_rgb not in cdx_steps_px
    assert indigo_rgb not in cdx_steps_px
