"""Tests for zero-token AI HUD collector, state machine, rendering, HTTP API, and MCP integration."""

from __future__ import annotations

import asyncio
from datetime import datetime
import hashlib
import json
import logging
import os
import subprocess
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
import httpx
from PIL import Image, ImageDraw

from turing_screen.app import DisplayRuntime
from turing_screen.collectors.ai_context import (
    _NODE_EXTRACT_SCRIPT,
    _NODE_WORKER_SCRIPT,
    AiContextCollector,
    aggregate_context_categories,
    format_model_badge,
    parse_session_payload,
)
from turing_screen.mcp_server import HttpApiBackend, LocalRuntimeBackend, create_mcp_server
from turing_screen.preview import create_app
from turing_screen.protocol import Orientation
from turing_screen.renderer import PageRenderer, load_config
from turing_screen.renderer.config import DEFAULT_CONFIG_PATH, PageConfig
from turing_screen.renderer.widgets import draw_sparkline, parse_color
from turing_screen.state import (
    AiActivityItem,
    AiContextCategory,
    AiContextState,
    AiTaskItem,
    AiTrendsOverlay,
    CardItem,
    CardOverlay,
    MediaPlaybackState,
    NoticeOverlay,
)


def _sample_payload(*, status: str = "complete", used_tokens: int = 130_000, max_tokens: int = 512_000) -> dict:
    return {
        "conversationId": "conv-1234",
        "modelName": "Gemini 4 Neon (High)",
        "latestResponseModel": "gemini-4-neon",
        "workspaceDetails": {
            "name": "turing-screen-mcp",
            "recordedBranch": "feat/ai-hud",
        },
        "contextWindow": {
            "usedTokens": used_tokens,
            "maxTokens": max_tokens,
            "usedPercent": round(used_tokens / max_tokens * 100.0, 1),
            "categories": [
                {"key": "c0", "label": "Chat Messages", "tokens": 103_000, "tone": "active"},
                {"key": "c1", "label": "Tools", "tokens": 9_600, "tone": "active"},
                {"key": "c2", "label": "Mcp Tools", "tokens": 2_000, "tone": "active"},
                {"key": "c3", "label": "System Prompt", "tokens": 4_900, "tone": "active"},
                {"key": "c4", "label": "Rules", "tokens": 3_000, "tone": "active"},
                {"key": "c5", "label": "Skills", "tokens": 3_100, "tone": "active"},
                {"key": "c6", "label": "Subagents", "tokens": 2_200, "tone": "active"},
                {"key": "c7", "label": "Plugins", "tokens": 1_200, "tone": "active"},
                {"key": "c8", "label": "Unspecified", "tokens": 600, "tone": "active"},
                {"key": "free", "label": "剩余空间", "tokens": max_tokens - used_tokens, "tone": "free"},
            ],
        },
        "telemetry": {
            "turnCount": 6,
            "requestCount": 39,
            "toolCount": 19,
            "latestTps": 202.4,
            "avgTtftMs": 4700,
            "cacheHitPercent": 86.7,
            "thinkingTokens": 2300,
            "outputTokens": 7700,
        },
        "latestRequestCacheHitPercent": 88.1,
        "contextHistory": [18_000, 24_000, 39_000, 62_000, 95_000, 130_000],
        "progress": {
            "status": status,
            "phase": "tool" if status == "running" else "",
            "phaseDetail": "pytest" if status == "running" else "",
            "elapsedMs": 106_000,
            "phaseElapsedMs": 2_400,
            "tasks": [
                {"title": "1. 扫描支付网关与订单模型", "status": "complete"},
                {"title": "2. 拆解适配器接口与重试逻辑", "status": "complete"},
                {"title": "3. 编写单元测试与 Mock 用例", "status": "running"},
                {"title": "4. 全量回归测试与静态检查", "status": "pending"},
                {"title": "5. 生成变更摘要并提交校验", "status": "pending"},
            ],
            "completed": 2,
            "total": 5,
            "percent": 40,
            "stale": False,
            "activeSubagentCount": 2 if status == "running" else 0,
            "recentActivity": [
                {"label": "read_file", "detail": "progress.mjs", "status": "complete", "durationMs": 20},
                {"label": "batch_search", "detail": "app.py", "status": "complete", "durationMs": 45},
                {"label": "run_command", "detail": "pytest -q", "status": "running", "durationMs": None},
            ],
            "retryCount": 0,
            "retrySummary": None,
            "silentMs": None,
            "title": "实现 AI HUD 功能",
        },
    }


def test_ai_hud_config_defaults_and_yaml(tmp_path):
    default_cfg = load_config(DEFAULT_CONFIG_PATH)
    assert default_cfg.ai_hud.enabled is False
    assert default_cfg.ai_hud.auto_switch is True
    assert default_cfg.ai_hud.poll_interval_sec == 3.0
    assert default_cfg.ai_hud.idle_return_sec == 20.0
    assert default_cfg.ai_hud.auto_show_trends is True
    assert default_cfg.ai_hud.auto_trends_duration_sec == 10.0
    assert default_cfg.ai_hud.long_task_notify_sec == 30.0
    assert default_cfg.ai_hud.cache_warn_threshold == 40.0
    assert default_cfg.ai_hud.context_warn_threshold == 80.0
    assert default_cfg.ai_hud.alert_on_waiting is True
    assert default_cfg.ai_hud.alert_on_retrying is True
    assert default_cfg.ai_hud.alert_on_silent is True
    assert default_cfg.ai_hud.silent_alert_sec == 90.0
    assert default_cfg.ai_hud.alert_on_task_done is True
    assert default_cfg.ai_hud.node_path == "node"

    custom_yaml = tmp_path / "custom.yaml"
    custom_yaml.write_text(
        """
ai_hud:
  enabled: true
  auto_switch: false
  poll_interval_sec: 5.0
  idle_return_sec: 45.0
  auto_show_trends: false
  auto_trends_duration_sec: 15.0
  long_task_notify_sec: 20.0
  cache_warn_threshold: 35.0
  context_warn_threshold: 75.0
  alert_on_waiting: false
  alert_on_retrying: false
  alert_on_silent: false
  silent_alert_sec: 45.0
  alert_on_task_done: false
  node_path: "/opt/homebrew/bin/node"
pages:
  - id: ai_hud
    title: "AI 会话"
    type: ai_hud
""",
        encoding="utf-8",
    )
    cfg = load_config(custom_yaml)
    assert cfg.ai_hud.enabled is True
    assert cfg.ai_hud.auto_switch is False
    assert cfg.ai_hud.poll_interval_sec == 5.0
    assert cfg.ai_hud.idle_return_sec == 45.0
    assert cfg.ai_hud.auto_show_trends is False
    assert cfg.ai_hud.auto_trends_duration_sec == 15.0
    assert cfg.ai_hud.long_task_notify_sec == 20.0
    assert cfg.ai_hud.cache_warn_threshold == 35.0
    assert cfg.ai_hud.context_warn_threshold == 75.0
    assert cfg.ai_hud.alert_on_waiting is False
    assert cfg.ai_hud.alert_on_retrying is False
    assert cfg.ai_hud.alert_on_silent is False
    assert cfg.ai_hud.silent_alert_sec == 45.0
    assert cfg.ai_hud.alert_on_task_done is False
    assert cfg.ai_hud.node_path == "/opt/homebrew/bin/node"
    assert [p.type for p in cfg.pages] == ["ai_hud"]


def test_parse_session_payload_4_buckets_and_metrics():
    assert format_model_badge("Gemini 4 Neon (High)") == "G4 Neon"
    assert format_model_badge("Gemini 4 Hydrogen") == "G4 Hydrogen"
    assert format_model_badge("gemini-2.5-pro") == "G2.5 Pro"

    payload = _sample_payload(status="complete")
    payload["contextHistory"] = list(range(1000, 31_000, 1000))  # 30 items -> capped at 24
    ctx = parse_session_payload(payload, updated_at=123.0)

    assert ctx.conversation_id == "conv-1234"
    assert ctx.repo_label == "turing-screen-mcp · feat/ai-hud"
    assert ctx.model_badge == "G4 Neon"
    assert ctx.used_tokens == 130_000
    assert ctx.max_tokens == 512_000
    assert ctx.used_percent == 25.4
    assert ctx.cache_hit_percent == 86.7
    assert ctx.latest_cache_hit_percent == 88.1
    assert ctx.latest_tps == 202.4
    assert ctx.avg_ttft_ms == 4700.0
    assert ctx.thinking_ratio_percent == 23.0
    assert ctx.request_count == 39
    assert len(ctx.context_history) == 24
    assert ctx.context_history[0] == 7000

    # Verify 4 fixed Chinese buckets (Sky Blue + Violet dual-family) + fallback '其他', free skipped, descending sort
    assert [c.label for c in ctx.categories] == ["对话消息", "工具与 MCP", "系统与规则", "技能与插件", "其他"]
    assert [c.tokens for c in ctx.categories] == [103_000, 11_600, 7_900, 6_500, 600]
    assert [c.color for c in ctx.categories] == ["#7DD3FC", "#A78BFA", "#7C93C9", "#C4B5FD", "#94A3B8"]

    # Free entries skipped; keyword matching maps Custom Tool -> 工具与 MCP and unrecognized -> 其他
    buckets = aggregate_context_categories(
        [
            {"label": "free", "tokens": 999_999},
            {"key": "free", "label": "Remaining", "tokens": 999_999},
            {"label": "Custom Tool", "tokens": 1_000, "tone": "active"},
            {"label": "Files", "tokens": 500, "tone": "active"},
        ],
        max_tokens=10_000,
        used_tokens=1_500,
    )
    by_label = {b.label: b.tokens for b in buckets}
    assert by_label["工具与 MCP"] == 1_000
    assert by_label["其他"] == 500
    assert sum(b.tokens for b in buckets) == 1_500


def test_ai_context_collector_mtime_gating_and_degradation(tmp_path, monkeypatch):
    app_dir = tmp_path / "antigravity"
    conv_dir = app_dir / "conversations"
    conv_dir.mkdir(parents=True)
    db_file = conv_dir / "conv-1234.db"
    db_file.write_bytes(b"v1")
    shm_file = conv_dir / "conv-1234.db-shm"
    shm_file.write_bytes(b"shm1")

    parser_file = tmp_path / "session-parser.mjs"
    parser_file.write_text("export function parseSessionData() { return {}; }", encoding="utf-8")

    cfg = load_config(DEFAULT_CONFIG_PATH).ai_hud
    cfg.enabled = True
    cfg.conversations_dir = str(conv_dir)
    cfg.powertools_parser_path = str(parser_file)
    cfg.persistent_worker = False
    cfg.running_reparse_interval_sec = 3.0

    collector = AiContextCollector(cfg)

    calls = 0
    current_payload = _sample_payload(status="complete")

    def _fake_run(cmd, **kwargs):
        nonlocal calls
        calls += 1
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(current_payload), stderr="")

    monkeypatch.setattr("turing_screen.collectors.ai_context.subprocess.run", _fake_run)

    # 1. First poll executes Node parser
    res1 = collector.poll(now_mono=10.0)
    assert res1 is not None
    assert res1.conversation_id == "conv-1234"
    assert calls == 1

    # 2. Touching .db-shm alone does NOT re-invoke parser; unchanged .db skips subprocess (0 Node spawns)
    shm_file.write_bytes(b"shm2-touched")
    res2 = collector.poll(now_mono=13.0)
    assert res2 is None
    assert calls == 1

    # 3. Updating .db file triggers re-parse; status becomes 'running'
    current_payload = _sample_payload(status="running")
    db_file.write_bytes(b"v2-updated")
    os.utime(db_file, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    res3 = collector.poll(now_mono=16.0)
    assert res3 is not None and res3.status == "running"
    assert calls == 2

    # 4. While status == 'running', poll re-parses even without mtime change
    res4 = collector.poll(now_mono=19.0)
    assert res4 is not None
    assert calls == 3

    # 5. Graceful degradation on missing node / bad json / missing parser
    def _raise_missing(*args, **kwargs):
        raise FileNotFoundError("node not found")

    monkeypatch.setattr("turing_screen.collectors.ai_context.subprocess.run", _raise_missing)
    assert collector.poll(force=True, now_mono=25.0) is None
    # Backoff skips immediate next poll
    assert collector.poll(now_mono=26.0) is None

    monkeypatch.setattr(
        "turing_screen.collectors.ai_context.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="{bad-json", stderr=""),
    )
    assert collector.poll(force=True, now_mono=40.0) is None

    parser_file.unlink()
    assert collector.poll(force=True, now_mono=50.0) is None


def test_runtime_ai_hud_strategy1_and_page_suppression():
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.ai_hud.enabled = True
    cfg.ai_hud.auto_switch = True
    cfg.ai_hud.idle_return_sec = 90.0
    cfg.media.auto_switch = True
    cfg.media.return_delay_sec = 15.0

    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_ai_hud=True,
    )
    mock_ai = MagicMock()
    rt._ai_collector = mock_ai

    # Disabled ai_hud leaves collector as None
    cfg_off = load_config(DEFAULT_CONFIG_PATH)
    rt_off = DisplayRuntime(config=cfg_off, enable_hardware=False, enable_mqtt=False, enable_media=False)
    assert rt_off._ai_collector is None

    fixed_dt = datetime(2026, 12, 14, 12, 30, 0)
    # Music is playing in background
    rt.state.set_media(
        MediaPlaybackState(
            is_playing=True,
            title="I Am Me Once More",
            artist="Zee Avi",
            duration_sec=208.0,
            elapsed_sec=102.0,
        )
    )
    rt.state.media_auto_active = True
    full_music_img = rt.render_once(push_hardware=False, sample_system=False, now=fixed_dt)

    # AI starts running -> A2 takes over desk_home with mini music bar at bottom
    mock_ai.poll.return_value = parse_session_payload(_sample_payload(status="running"), updated_at=100.0)
    assert rt.poll_ai_context_once(now_mono=100.0) is True
    assert rt.state.ai_auto_active is True
    a2_music_img = rt.render_once(push_hardware=False, sample_system=False, now=fixed_dt)
    assert a2_music_img.tobytes() != full_music_img.tobytes()

    # AI finishes -> auto-pops 10s Demo 8 trends overlay; clearing it reveals A1 with mini music bar
    mock_ai.poll.return_value = parse_session_payload(_sample_payload(status="complete"), updated_at=110.0)
    assert rt.poll_ai_context_once(now_mono=110.0) is True
    ov_tr = rt.state.get_active_overlay()
    assert isinstance(ov_tr, AiTrendsOverlay) and ov_tr.auto_triggered is True
    rt.clear_overlay(now_mono=112.0)
    a1_music_img = rt.render_once(push_hardware=False, sample_system=False, now=fixed_dt)
    assert a1_music_img.tobytes() != a2_music_img.tobytes()
    assert a1_music_img.tobytes() != full_music_img.tobytes()

    # Manual switch to event_feed sets ai_auto_suppressed=True
    rt.set_page("event_feed")
    assert rt.state.ai_auto_suppressed is True
    # Returning to desk_home clears suppression
    rt.set_page("desk_home")
    assert rt.state.ai_auto_suppressed is False
    assert rt.render_once(push_hardware=False, sample_system=False, now=fixed_dt).tobytes() == a1_music_img.tobytes()

    # After idle_return_sec (90s after trends clear at 112.0 -> 203.0), AI auto-switch releases to full-cover now_playing
    mock_ai.poll.return_value = None
    assert rt.poll_ai_context_once(now_mono=203.0) is True
    assert rt.state.ai_auto_active is False
    assert rt.render_once(push_hardware=False, sample_system=False, now=fixed_dt).tobytes() == full_music_img.tobytes()

    # Explicit type: ai_hud page renders AI HUD even when ai_auto_active is False
    cfg_page = load_config(DEFAULT_CONFIG_PATH)
    cfg_page.pages.append(PageConfig(id="ai_hud", title="AI 会话", type="ai_hud"))
    rt_page = DisplayRuntime(config=cfg_page, enable_hardware=False, enable_mqtt=False, enable_media=False)
    rt_page.state.set_ai_context(parse_session_payload(_sample_payload(status="complete")))
    rt_page.set_page("ai_hud")
    assert rt_page.state.ai_auto_suppressed is False
    assert rt_page.render_once(push_hardware=False, sample_system=False).size == (480, 320)


def test_runtime_ai_hud_ignores_stale_complete_on_cold_start():
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.ai_hud.enabled = True
    cfg.ai_hud.auto_switch = True
    cfg.ai_hud.idle_return_sec = 90.0
    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_ai_hud=True,
    )
    mock_ai = MagicMock()
    rt._ai_collector = mock_ai

    # Cold start with an old completed session: do not take over desk_home
    mock_ai.poll.return_value = parse_session_payload(_sample_payload(status="complete"), updated_at=100.0)
    rt.poll_ai_context_once(now_mono=100.0)
    assert rt.state.ai_auto_active is False

    # A running session activates the HUD
    mock_ai.poll.return_value = parse_session_payload(_sample_payload(status="running"), updated_at=110.0)
    rt.poll_ai_context_once(now_mono=110.0)
    assert rt.state.ai_auto_active is True

    # Completion pops 10s auto trends then keeps the HUD for the configured 90s idle tail (120 -> 130 -> 220)
    mock_ai.poll.return_value = parse_session_payload(_sample_payload(status="complete"), updated_at=120.0)
    rt.poll_ai_context_once(now_mono=120.0)
    assert rt.state.ai_auto_active is True
    assert isinstance(rt.state.get_active_overlay(), AiTrendsOverlay)
    mock_ai.poll.return_value = None
    assert rt.poll_ai_context_once(now_mono=219.0) is False
    assert rt.state.ai_auto_active is True
    assert rt.poll_ai_context_once(now_mono=221.0) is True
    assert rt.state.ai_auto_active is False

    # A later completed session change while inactive still must not re-activate
    mock_ai.poll.return_value = parse_session_payload(_sample_payload(status="complete"), updated_at=300.0)
    rt.poll_ai_context_once(now_mono=300.0)
    assert rt.state.ai_auto_active is False


def test_a3_alerts_dedup_and_lifecycle():
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.ai_hud.enabled = True
    cfg.ai_hud.long_task_notify_sec = 30.0
    rt = DisplayRuntime(config=cfg, enable_hardware=False, enable_mqtt=False, enable_media=False, enable_ai_hud=False)
    mock_ai = MagicMock()
    rt._ai_collector = mock_ai

    # 1. Waiting alert triggers once, deduplicates same phase_detail, updates on detail change, clears on exit
    p_wait = _sample_payload(status="running")
    p_wait["progress"]["phase"] = "waiting"
    p_wait["progress"]["phaseDetail"] = "run_command"
    p_wait["progress"]["phaseElapsedMs"] = 18_000
    mock_ai.poll.return_value = parse_session_payload(p_wait)
    rt.poll_ai_context_once(now_mono=10.0)
    ov1 = rt.state.get_active_overlay()
    assert isinstance(ov1, NoticeOverlay) and ov1.notice_key == "ai:waiting"
    assert "run_command" in ov1.title

    # Same waiting detail does not re-trigger if user dismissed overlay manually
    rt.state.clear_overlay()
    rt.poll_ai_context_once(now_mono=13.0)
    assert rt.state.get_active_overlay() is None

    # New waiting detail triggers again
    p_wait["progress"]["phaseDetail"] = "edit_file"
    mock_ai.poll.return_value = parse_session_payload(p_wait)
    rt.poll_ai_context_once(now_mono=16.0)
    ov2 = rt.state.get_active_overlay()
    assert isinstance(ov2, NoticeOverlay) and "edit_file" in ov2.title

    # Leaving waiting auto-clears ai:waiting overlay
    p_tool = _sample_payload(status="running")
    mock_ai.poll.return_value = parse_session_payload(p_tool)
    rt.poll_ai_context_once(now_mono=19.0)
    assert rt.state.get_active_overlay() is None

    # Leaving waiting does NOT clobber an unrelated user notice
    mock_ai.poll.return_value = parse_session_payload(p_wait)
    rt.poll_ai_context_once(now_mono=22.0)
    rt.state.show_notice("用户通知", "保留我", level="info", duration_sec=10.0)
    mock_ai.poll.return_value = parse_session_payload(p_tool)
    rt.poll_ai_context_once(now_mono=25.0)
    ov_user = rt.state.get_active_overlay()
    assert isinstance(ov_user, NoticeOverlay) and ov_user.title == "用户通知"
    rt.state.clear_overlay()

    # 2. Retrying triggers on entry and retryCount increment
    p_retry = _sample_payload(status="running")
    p_retry["progress"]["phase"] = "retrying"
    p_retry["progress"]["retryCount"] = 1
    p_retry["progress"]["retrySummary"] = {"code": "unavailable", "zh": "上游服务繁忙 (503)"}
    mock_ai.poll.return_value = parse_session_payload(p_retry)
    rt.poll_ai_context_once(now_mono=30.0)
    ov_r1 = rt.state.get_active_overlay()
    assert isinstance(ov_r1, NoticeOverlay) and ov_r1.source_badge == "重试 #1"

    rt.state.clear_overlay()
    rt.poll_ai_context_once(now_mono=33.0)  # same retryCount -> deduped
    assert rt.state.get_active_overlay() is None

    p_retry["progress"]["retryCount"] = 2
    mock_ai.poll.return_value = parse_session_payload(p_retry)
    rt.poll_ai_context_once(now_mono=36.0)
    ov_r2 = rt.state.get_active_overlay()
    assert isinstance(ov_r2, NoticeOverlay) and ov_r2.source_badge == "重试 #2"

    # 3. silentMs >= 90000 triggers once per turn
    p_silent = _sample_payload(status="running")
    p_silent["progress"]["phase"] = "streaming"
    p_silent["progress"]["silentMs"] = 95_000
    mock_ai.poll.return_value = parse_session_payload(p_silent)
    rt.poll_ai_context_once(now_mono=40.0)
    ov_sil = rt.state.get_active_overlay()
    assert isinstance(ov_sil, NoticeOverlay) and ov_sil.notice_key == "ai:silent"
    rt.state.clear_overlay()
    rt.poll_ai_context_once(now_mono=43.0)
    assert rt.state.get_active_overlay() is None

    # 4a. With auto_show_trends=True (default), running -> complete auto-pops 10s Demo 8 trends even on short tasks
    p_short_done = _sample_payload(status="complete")
    p_short_done["progress"]["elapsedMs"] = 12_000
    mock_ai.poll.return_value = parse_session_payload(p_short_done)
    rt.poll_ai_context_once(now_mono=46.0)
    ov_trend = rt.state.get_active_overlay()
    assert isinstance(ov_trend, AiTrendsOverlay) and ov_trend.auto_triggered is True
    rt.clear_overlay(now_mono=47.0)

    # 4b. With auto_show_trends=False, short task (< 30s) skips notice and long task (>= 30s) triggers 5s task_done notice
    cfg.ai_hud.auto_show_trends = False
    mock_ai.poll.return_value = parse_session_payload(_sample_payload(status="running"))
    rt.poll_ai_context_once(now_mono=48.0)
    mock_ai.poll.return_value = parse_session_payload(p_short_done)
    rt.poll_ai_context_once(now_mono=49.0)
    assert rt.state.get_active_overlay() is None

    mock_ai.poll.return_value = parse_session_payload(_sample_payload(status="running"))
    rt.poll_ai_context_once(now_mono=50.0)
    p_long_done = _sample_payload(status="complete")
    p_long_done["progress"]["elapsedMs"] = 138_000
    mock_ai.poll.return_value = parse_session_payload(p_long_done)
    rt.poll_ai_context_once(now_mono=55.0)
    ov_done = rt.state.get_active_overlay()
    assert isinstance(ov_done, NoticeOverlay) and ov_done.notice_key == "ai:task_done"
    assert ov_done.level == "ok" and ov_done.duration_sec == 5.0


def test_api_sd_ai_trends_and_status_fields():
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.ai_hud.enabled = True
    rt = DisplayRuntime(config=cfg, enable_hardware=False, enable_mqtt=False, enable_media=False, enable_ai_hud=False)
    rt.state.set_ai_context(parse_session_payload(_sample_payload(status="complete")))
    rt.state.ai_auto_active = True

    app = create_app(rt, manage_lifecycle=False)
    client = TestClient(app)

    st = client.get("/api/status").json()
    assert st["ai_auto_active"] is True
    assert st["ai_status"] == "complete"
    assert st["ai_used_percent"] == 25.4
    assert st["ai_model"] == "G4 Neon"

    r1 = client.get("/api/sd/ai/trends?duration_sec=30&toggle=true")
    assert r1.status_code == 200 and r1.json()["action"] == "shown"
    assert client.get("/api/status").json()["overlay_type"] == "ai_trends"

    r2 = client.get("/api/sd/ai/trends?duration_sec=30&toggle=true")
    assert r2.status_code == 200 and r2.json()["action"] == "cleared"
    assert client.get("/api/status").json()["overlay_active"] is False


def test_api_sd_ai_cycle_with_and_without_music():
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.ai_hud.enabled = True
    cfg.ai_hud.auto_switch = True
    cfg.media.auto_switch = True
    rt = DisplayRuntime(config=cfg, enable_hardware=False, enable_mqtt=False, enable_media=False, enable_ai_hud=False)
    rt.state.set_ai_context(parse_session_payload(_sample_payload(status="complete")))
    rt.state.ai_auto_active = True

    app = create_app(rt, manage_lifecycle=False)
    client = TestClient(app)

    # 1. Without music: ai_hud -> ai_trends -> desk_home -> ai_hud (even after idle timeout)
    c1 = client.get("/api/sd/ai/cycle").json()
    assert c1["view"] == "ai_trends"
    assert client.get("/api/status").json()["overlay_type"] == "ai_trends"

    c2 = client.get("/api/sd/ai/cycle").json()
    assert c2["view"] == "desk_home"
    st2 = client.get("/api/status").json()
    assert st2["overlay_active"] is False
    assert st2["active_page_id"] == "desk_home"
    assert st2["ai_auto_suppressed"] is False
    assert st2["codex_auto_suppressed"] is False
    assert st2["dsh_auto_suppressed"] is False
    assert "hud_home_dismissed" not in st2
    assert st2["ai_auto_active"] is False
    assert rt.renderer._resolve_active_hud_source(rt.state) is None

    # Simulate idle timeout before pressing again: should still jump into ai_hud
    rt.state.ai_auto_active = False
    c3 = client.get("/api/sd/ai/cycle").json()
    assert c3["view"] == "ai_hud"
    st3 = client.get("/api/status").json()
    assert st3["ai_auto_active"] is True
    assert st3["ai_auto_suppressed"] is False

    # 2. With music playing: ai_hud (mini bar) -> ai_trends -> now_playing -> ai_hud
    rt.state.set_media(
        MediaPlaybackState(
            is_playing=True,
            title="I Am Me Once More",
            artist="Zee Avi",
            duration_sec=208.0,
            elapsed_sec=102.0,
        )
    )
    rt.state.media_auto_active = True
    renderer = PageRenderer(cfg)
    fixed_dt = datetime(2026, 12, 14, 12, 30, 0)
    img_ai_music = renderer.render(rt.state, now=fixed_dt)

    assert client.get("/api/sd/ai/cycle").json()["view"] == "ai_trends"
    m2 = client.get("/api/sd/ai/cycle").json()
    assert m2["view"] == "now_playing"
    assert rt.state.ai_auto_active is False
    assert rt.state.ai_auto_suppressed is False
    assert rt.state.codex_auto_suppressed is False
    assert rt.state.dsh_auto_suppressed is False
    assert rt.state.media_auto_suppressed is False
    img_full_music = renderer.render(rt.state, now=fixed_dt)
    assert img_full_music.tobytes() != img_ai_music.tobytes()

    m3 = client.get("/api/sd/ai/cycle").json()
    assert m3["view"] == "ai_hud"
    assert renderer.render(rt.state, now=fixed_dt).tobytes() == img_ai_music.tobytes()


def test_mcp_screen_show_ai_trends_local_and_http(monkeypatch):
    cfg = load_config(DEFAULT_CONFIG_PATH)
    rt = DisplayRuntime(config=cfg, enable_hardware=False, enable_mqtt=False, enable_media=False, enable_ai_hud=False)
    rt.state.set_ai_context(parse_session_payload(_sample_payload(status="complete")))
    mcp = create_mcp_server(LocalRuntimeBackend(rt))

    async def _run() -> None:
        tools = await mcp.list_tools()
        assert "screen_show_ai_trends" in {t.name for t in tools}
        await mcp.call_tool("screen_show_ai_trends", {"duration_sec": 25.0, "toggle": True})
        assert rt.state.snapshot_status()["overlay_type"] == "ai_trends"
        await mcp.call_tool("screen_show_ai_trends", {"duration_sec": 25.0, "toggle": True})
        assert rt.state.snapshot_status()["overlay_active"] is False

    asyncio.run(_run())

    recorded: list[dict[str, object]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        recorded.append({"method": request.method, "path": request.url.path, "params": dict(request.url.params)})
        return httpx.Response(200, json={"ok": True, "action": "shown"})

    transport = httpx.MockTransport(_handler)
    real_client = httpx.Client

    def _patched_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr("turing_screen.mcp_server.httpx.Client", _patched_client)
    backend = HttpApiBackend("http://127.0.0.1:8765")
    res = backend.show_ai_trends(duration_sec=20.0, toggle=True)
    assert res["action"] == "shown"
    assert recorded[-1] == {
        "method": "GET",
        "path": "/api/sd/ai/trends",
        "params": {"duration_sec": "20.0", "toggle": "true"},
    }


def test_render_all_8_ai_hud_views_smoke():
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.ai_hud.enabled = True
    cfg.ai_hud.auto_switch = True
    renderer = PageRenderer(cfg)
    now = datetime(2026, 12, 14, 12, 30, 0)

    def _new_runtime() -> DisplayRuntime:
        return DisplayRuntime(config=cfg, enable_hardware=False, enable_mqtt=False, enable_media=False, enable_ai_hud=False)

    rt = _new_runtime()
    rt.state.ai_auto_active = True
    rt.state.set_media(
        MediaPlaybackState(
            is_playing=True,
            title="I Am Me Once More",
            artist="Zee Avi",
            duration_sec=208.0,
            elapsed_sec=102.0,
        )
    )

    # Demo 1: A1 normal + music
    rt.state.set_ai_context(parse_session_payload(_sample_payload(status="complete", used_tokens=130_000)))
    img1 = renderer.render(rt.state, now=now)

    # Demo 2: A1 high context + cache drop + music
    p2 = _sample_payload(status="complete", used_tokens=433_000)
    p2["latestRequestCacheHitPercent"] = 22.4
    rt.state.set_ai_context(parse_session_payload(p2))
    img2 = renderer.render(rt.state, now=now)

    # Demo 3: A2 steps running + subagent + music
    rt.state.set_ai_context(parse_session_payload(_sample_payload(status="running")))
    img3 = renderer.render(rt.state, now=now)

    # Verify muted #64748B vector checkmark pixels exist for completed step 0 at cx=37, cy=121.5 in Demo 3
    muted_check_rgb = parse_color("#64748B")
    check_patch = [img3.getpixel((x, y)) for x in range(32, 43) for y in range(115, 129)]
    assert muted_check_rgb in check_patch

    # Verify AGY A1/A2 top accent stripe clearance rows (y=16, 17) remain card bg #151B2B
    card_bg = parse_color(cfg.theme.card_bg)
    for frame_im in (img1, img2, img3):
        for cy in (16, 17):
            assert all(frame_im.getpixel((cx, cy)) == card_bg for cx in range(22, 459))

    # Demo 4: A2 activity fallback + music
    p4 = _sample_payload(status="running")
    p4["progress"]["stale"] = True
    rt.state.set_ai_context(parse_session_payload(p4))
    img4 = renderer.render(rt.state, now=now)

    # Demo 5: A3 waiting alert
    rt.state.show_notice(
        title="等待批准: run_command",
        body="pytest tests/ -q && git diff --stat\nAI 执行已暂停，等待你在桌面端点击允许或拒绝。",
        level="warn",
        duration_sec=60.0,
        source_badge="Antigravity",
        sub_tag="等待确认",
        right_value="18s",
        right_label="已等待",
        meta_text="项目: turing-screen-mcp · main · G4 Neon",
        bar_ratio=0.45,
        notice_key="ai:waiting",
    )
    img5 = renderer.render(rt.state, now=now)

    # Demo 6: A3 retrying alert
    rt.state.show_notice(
        title="上游服务繁忙 (503)",
        body="模型请求遇到临时容量拥堵，系统正在自动退避重试，无需手动干预。",
        level="alert",
        duration_sec=60.0,
        source_badge="重试 #2",
        sub_tag="异常监控",
        right_value="34s",
        right_label="静默",
        meta_text="项目: turing-screen-mcp · 已重试 2 次 · G4 Neon",
        bar_ratio=0.78,
        notice_key="ai:retrying",
    )
    img6 = renderer.render(rt.state, now=now)

    # Demo 7: A3 task done 5s feedback
    rt.state.show_notice(
        title="重构支付模块已完成",
        body="共完成 5/5 步 · 耗时 2m 18s · 调用工具 19 次\n当前上下文占用 38.4% (196K / 512K)",
        level="ok",
        duration_sec=5.0,
        source_badge="任务完成",
        sub_tag="turing-screen-mcp",
        right_value="5s",
        right_label="后恢复",
        meta_text="来源: parseSessionData · 全部回归测试通过",
        notice_key="ai:task_done",
    )
    img7 = renderer.render(rt.state, now=now)

    # Demo 8: AiTrendsOverlay
    rt.state.clear_overlay()
    rt.state.set_ai_context(parse_session_payload(_sample_payload(status="complete")))
    rt.show_ai_trends(duration_sec=30.0, toggle=True)
    img8 = renderer.render(rt.state, now=now)

    frames = [img1, img2, img3, img4, img5, img6, img7, img8]
    for im in frames:
        assert im.size == (480, 320)
        assert im.mode == "RGB"
    assert len({im.tobytes() for im in frames}) == 8

    # Also test no-music variants and empty AI state
    rt.state.clear_overlay()
    rt.state.set_media(MediaPlaybackState(is_playing=False))
    assert renderer.render(rt.state, now=now).size == (480, 320)
    rt.state.set_ai_context(AiContextState())
    assert renderer.render(rt.state, now=now).size == (480, 320)
    rt.show_ai_trends(duration_sec=30.0, toggle=False)
    assert renderer.render(rt.state, now=now).size == (480, 320)


def test_v2_visual_spec_red_mini_bar_and_a2_window():
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.ai_hud.enabled = True
    cfg.ai_hud.auto_switch = True
    renderer = PageRenderer(cfg)
    now = datetime(2026, 12, 14, 12, 30, 0)

    # 1. Verify A2 sliding window limits: 4 items with music, 5 without music
    tasks = [AiTaskItem(title=f"Step {i}", status="running" if i == 3 else ("complete" if i < 3 else "pending")) for i in range(7)]
    win_music = PageRenderer._select_visible_tasks(tasks, limit=4)
    win_plain = PageRenderer._select_visible_tasks(tasks, limit=5)
    assert len(win_music) == 4 and any(t.title == "Step 3" for t in win_music)
    assert len(win_plain) == 5 and any(t.title == "Step 3" for t in win_plain)

    # 2. Verify HUD mini music bar uses rose-pink #F472B6 accent (no #EF4444 or #E6CFA8 in y=274..310)
    rt = DisplayRuntime(config=cfg, enable_hardware=False, enable_mqtt=False, enable_media=False, enable_ai_hud=False)
    rt.state.ai_auto_active = True
    rt.state.set_ai_context(parse_session_payload(_sample_payload(status="complete")))
    rt.state.set_media(
        MediaPlaybackState(
            is_playing=True,
            title="I Am Me Once More",
            artist="Zee Avi",
            duration_sec=208.0,
            elapsed_sec=102.0,
        )
    )
    img_with_music = renderer.render(rt.state, now=now)
    music_band = [img_with_music.getpixel((x, y)) for x in range(10, 470, 2) for y in range(274, 311)]
    assert (244, 114, 182) in music_band
    assert (239, 68, 68) not in music_band
    assert (230, 207, 168) not in music_band
    badge_px = [img_with_music.getpixel((x, y)) for x in range(23, 42) for y in range(281, 298)]
    assert (244, 114, 182) in badge_px
    assert parse_color(cfg.theme.bg) in badge_px
    assert (255, 255, 255) not in badge_px

    # 3. Verify draw_sparkline accepts line_width=3
    canvas = Image.new("RGB", (480, 320), parse_color(cfg.theme.bg))
    draw = ImageDraw.Draw(canvas)
    draw_sparkline(
        draw,
        (22, 150, 458, 276),
        [40_000.0, 82_000.0, 130_000.0],
        parse_color(cfg.theme.accent),
        cfg.theme,
        max_val=512_000.0,
        line_width=3,
    )
    assert canvas.size == (480, 320)


def test_portrait_ai_hud_and_run_loop_exception_fallback(caplog):
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.display.orientation = Orientation.PORTRAIT
    cfg.ai_hud.enabled = True
    cfg.ai_hud.auto_switch = True
    renderer = PageRenderer(cfg)
    now = datetime(2026, 12, 14, 12, 30, 0)

    rt = DisplayRuntime(config=cfg, enable_hardware=False, enable_mqtt=False, enable_media=False, enable_ai_hud=False)
    rt.state.ai_auto_active = True
    rt.state.set_media(
        MediaPlaybackState(
            is_playing=True,
            title="I Am Me Once More",
            artist="Zee Avi",
            duration_sec=208.0,
            elapsed_sec=102.0,
        )
    )

    # A1 portrait (with categories + music and without music)
    rt.state.set_ai_context(parse_session_payload(_sample_payload(status="complete", used_tokens=130_000)))
    assert renderer.render(rt.state, now=now).size == (320, 480)
    rt.state.set_media(MediaPlaybackState(is_playing=False))
    assert renderer.render(rt.state, now=now).size == (320, 480)

    # A2 steps & activity & Trends portrait
    rt.state.set_ai_context(parse_session_payload(_sample_payload(status="running")))
    assert renderer.render(rt.state, now=now).size == (320, 480)
    p_stale = _sample_payload(status="running")
    p_stale["progress"]["stale"] = True
    rt.state.set_ai_context(parse_session_payload(p_stale))
    assert renderer.render(rt.state, now=now).size == (320, 480)
    rt.show_ai_trends(duration_sec=30.0, toggle=True)
    assert renderer.render(rt.state, now=now).size == (320, 480)

    # _run_loop logs exceptions instead of swallowing silently, and renders desk_home fallback
    rt.render_once = MagicMock(side_effect=RuntimeError("boom-render"))
    orig_fallback = rt._render_fallback_desk_home

    def _fallback_and_stop(**kwargs):
        img = orig_fallback(**kwargs)
        rt._stop_event.set()
        return img

    rt._render_fallback_desk_home = _fallback_and_stop
    with caplog.at_level(logging.ERROR):
        rt._run_loop()
    assert "Render failed in background loop" in caplog.text
    assert len(rt.get_latest_png()) > 0


def test_windows_utf8_subprocess_encoding_and_decode_error(tmp_path, monkeypatch):
    app_dir = tmp_path / "antigravity"
    conv_dir = app_dir / "conversations"
    conv_dir.mkdir(parents=True)
    (conv_dir / "conv-zh.db").write_bytes(b"v1")
    parser_file = tmp_path / "session-parser.mjs"
    parser_file.write_text("export function parseSessionData() { return {}; }", encoding="utf-8")

    cfg = load_config(DEFAULT_CONFIG_PATH).ai_hud
    cfg.enabled = True
    cfg.conversations_dir = str(conv_dir)
    cfg.powertools_parser_path = str(parser_file)
    cfg.persistent_worker = False
    collector = AiContextCollector(cfg)

    seen_kwargs: dict[str, object] = {}
    zh_payload = _sample_payload(status="complete")
    zh_payload["workspaceDetails"]["name"] = "中文项目测试"
    zh_payload["progress"]["title"] = "修复编码问题"

    def _fake_run(cmd, **kwargs):
        seen_kwargs.update(kwargs)
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps(zh_payload, ensure_ascii=False),
            stderr="",
        )

    monkeypatch.setattr("turing_screen.collectors.ai_context.subprocess.run", _fake_run)
    ctx = collector.poll(now_mono=10.0)
    assert seen_kwargs.get("encoding") == "utf-8"
    assert seen_kwargs.get("errors") == "replace"
    assert ctx is not None
    assert "中文项目测试" in ctx.repo_label
    assert ctx.task_title == "修复编码问题"

    # Defensive handling if UnicodeDecodeError ever surfaces
    def _raise_decode(*args, **kwargs):
        raise UnicodeDecodeError("utf-8", b"\xff\xfe", 0, 1, "invalid start byte")

    monkeypatch.setattr("turing_screen.collectors.ai_context.subprocess.run", _raise_decode)
    assert collector.poll(force=True, now_mono=20.0) is None
    assert collector.fail_streak == 1
    assert "decode" in collector.last_error.lower()


def test_unknown_capacity_used_percent_none_semantics():
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.ai_hud.enabled = True
    cfg.ai_hud.auto_switch = True
    cfg.ai_hud.auto_show_trends = False
    cfg.ai_hud.long_task_notify_sec = 30.0
    renderer = PageRenderer(cfg)
    now = datetime(2026, 12, 14, 12, 30, 0)

    payload = _sample_payload(status="complete", used_tokens=600_000, max_tokens=512_000)
    payload["contextWindow"]["maxTokens"] = None
    payload["contextWindow"]["usedPercent"] = None
    ctx = parse_session_payload(payload, updated_at=50.0)
    assert ctx.max_tokens == 0
    assert ctx.used_percent is None

    rt = DisplayRuntime(config=cfg, enable_hardware=False, enable_mqtt=False, enable_media=False, enable_ai_hud=False)
    mock_ai = MagicMock()
    rt._ai_collector = mock_ai

    p_run = _sample_payload(status="running", used_tokens=600_000, max_tokens=512_000)
    p_run["contextWindow"]["maxTokens"] = None
    p_run["contextWindow"]["usedPercent"] = None
    mock_ai.poll.return_value = parse_session_payload(p_run, updated_at=40.0)
    rt.poll_ai_context_once(now_mono=40.0)

    mock_ai.poll.return_value = ctx
    rt.poll_ai_context_once(now_mono=50.0)
    ov = rt.state.get_active_overlay()
    assert isinstance(ov, NoticeOverlay) and ov.notice_key == "ai:task_done"
    assert "容量未知" in ov.body

    st = rt.state.snapshot_status()
    assert st["ai_used_percent"] is None

    rt.state.clear_overlay()
    assert renderer.render(rt.state, now=now).size == (480, 320)
    cfg.display.orientation = Orientation.PORTRAIT
    assert PageRenderer(cfg).render(rt.state, now=now).size == (320, 480)


def test_overflow_falls_back_to_reported_max_tokens():
    assert "reportedMaxTokens" in _NODE_EXTRACT_SCRIPT
    assert "reportedMaxTokens" in _NODE_WORKER_SCRIPT

    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.ai_hud.enabled = True
    cfg.ai_hud.auto_switch = True
    cfg.ai_hud.auto_show_trends = False
    cfg.ai_hud.long_task_notify_sec = 30.0
    renderer = PageRenderer(cfg)
    now = datetime(2026, 12, 14, 12, 30, 0)

    payload = _sample_payload(status="complete", used_tokens=525_059, max_tokens=512_000)
    payload["contextWindow"]["maxTokens"] = None
    payload["contextWindow"]["reportedMaxTokens"] = 512_000
    payload["contextWindow"]["usedPercent"] = None
    ctx = parse_session_payload(payload, updated_at=50.0)
    assert ctx.max_tokens == 512_000
    assert ctx.used_percent == 102.6

    zero_max_payload = _sample_payload(status="complete", used_tokens=525_059, max_tokens=512_000)
    zero_max_payload["contextWindow"]["maxTokens"] = 0
    zero_max_payload["contextWindow"]["reportedMaxTokens"] = 512_000
    zero_max_payload["contextWindow"]["usedPercent"] = None
    zero_ctx = parse_session_payload(zero_max_payload, updated_at=50.0)
    assert zero_ctx.max_tokens == 512_000
    assert zero_ctx.used_percent == 102.6

    rt = DisplayRuntime(config=cfg, enable_hardware=False, enable_mqtt=False, enable_media=False, enable_ai_hud=False)
    mock_ai = MagicMock()
    rt._ai_collector = mock_ai

    p_run = _sample_payload(status="running", used_tokens=525_059, max_tokens=512_000)
    p_run["contextWindow"]["maxTokens"] = None
    p_run["contextWindow"]["reportedMaxTokens"] = 512_000
    p_run["contextWindow"]["usedPercent"] = None
    mock_ai.poll.return_value = parse_session_payload(p_run, updated_at=40.0)
    rt.poll_ai_context_once(now_mono=40.0)

    mock_ai.poll.return_value = ctx
    rt.poll_ai_context_once(now_mono=50.0)
    ov = rt.state.get_active_overlay()
    assert isinstance(ov, NoticeOverlay) and ov.notice_key == "ai:task_done"
    assert "102.6%" in ov.body
    assert "容量未知" not in ov.body

    st = rt.state.snapshot_status()
    assert st["ai_used_percent"] == 102.6

    rt.state.clear_overlay()
    assert renderer.render(rt.state, now=now).size == (480, 320)
    cfg.display.orientation = Orientation.PORTRAIT
    assert PageRenderer(cfg).render(rt.state, now=now).size == (320, 480)


def test_cache_drop_requires_multiturn_baseline():
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.ai_hud.enabled = True
    cfg.ai_hud.auto_switch = True
    cfg.ai_hud.cache_warn_threshold = 40.0
    renderer = PageRenderer(cfg)
    now = datetime(2026, 12, 14, 12, 30, 0)
    danger_rgb = parse_color(cfg.theme.danger)

    rt = DisplayRuntime(config=cfg, enable_hardware=False, enable_mqtt=False, enable_media=False, enable_ai_hud=False)
    rt.state.ai_auto_active = True

    # Turn 1 with 0% cache hit >20K tokens should NOT trigger red cache-drop warning
    p_turn1 = _sample_payload(status="complete", used_tokens=30_000)
    p_turn1["telemetry"]["requestCount"] = 1
    p_turn1["telemetry"]["cacheHitPercent"] = 0.0
    p_turn1["latestRequestCacheHitPercent"] = 0.0
    rt.state.set_ai_context(parse_session_payload(p_turn1))
    img_t1 = renderer.render(rt.state, now=now)
    hero_pixels_t1 = [img_t1.getpixel((x, y)) for x in range(16, 464, 2) for y in range(16, 116, 2)]
    assert danger_rgb not in hero_pixels_t1

    # Multi-turn session with healthy baseline (85%) dropping to 10% SHOULD trigger red warning
    p_drop = _sample_payload(status="complete", used_tokens=30_000)
    p_drop["telemetry"]["requestCount"] = 5
    p_drop["telemetry"]["cacheHitPercent"] = 85.0
    p_drop["latestRequestCacheHitPercent"] = 10.0
    rt.state.set_ai_context(parse_session_payload(p_drop))
    img_drop = renderer.render(rt.state, now=now)
    hero_pixels_drop = [img_drop.getpixel((x, y)) for x in range(16, 464, 2) for y in range(16, 116, 2)]
    assert danger_rgb in hero_pixels_drop


def test_collector_consecutive_failures_degrade_running_to_stale(tmp_path, monkeypatch):
    conv_dir = tmp_path / "conversations"
    conv_dir.mkdir()
    (conv_dir / "conv-fail.db").write_bytes(b"v1")
    parser_file = tmp_path / "session-parser.mjs"
    parser_file.write_text("export function parseSessionData() { return {}; }", encoding="utf-8")

    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.ai_hud.enabled = True
    cfg.ai_hud.auto_switch = True
    cfg.ai_hud.idle_return_sec = 90.0
    cfg.ai_hud.conversations_dir = str(conv_dir)
    cfg.ai_hud.powertools_parser_path = str(parser_file)
    cfg.ai_hud.persistent_worker = False

    rt = DisplayRuntime(config=cfg, enable_hardware=False, enable_mqtt=False, enable_media=False, enable_ai_hud=True)
    monkeypatch.setattr(
        "turing_screen.collectors.ai_context.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 0, stdout=json.dumps(_sample_payload(status="running")), stderr=""
        ),
    )
    assert rt.poll_ai_context_once(now_mono=10.0) is True
    assert rt.state.get_ai_context().status == "running"
    assert rt.state.snapshot_status()["ai_collector_ok"] is True

    def _fail_run(*args, **kwargs):
        return subprocess.CompletedProcess(["node"], 1, stdout="", stderr="broken parser")

    monkeypatch.setattr("turing_screen.collectors.ai_context.subprocess.run", _fail_run)
    assert rt.poll_ai_context_once(force=True, now_mono=15.0) is False
    assert rt.state.get_ai_context().status == "running"
    assert rt.poll_ai_context_once(force=True, now_mono=25.0) is False
    assert rt.state.get_ai_context().status == "running"

    # 3rd consecutive failure degrades running -> stale and exposes health fields
    assert rt.poll_ai_context_once(force=True, now_mono=45.0) is True
    assert rt.state.get_ai_context().status == "stale"
    st = rt.state.snapshot_status()
    assert st["ai_collector_ok"] is False
    assert "broken parser" in st["ai_last_error"]

    # After idle_return_sec since last success (now_mono=10 -> 105), auto-switch releases
    assert rt.poll_ai_context_once(now_mono=105.0) is True
    assert rt.state.ai_auto_active is False


def test_silent_alert_decoupled_from_retrying():
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.ai_hud.enabled = True
    cfg.ai_hud.alert_on_retrying = False
    cfg.ai_hud.alert_on_silent = True
    cfg.ai_hud.silent_alert_sec = 60.0

    rt = DisplayRuntime(config=cfg, enable_hardware=False, enable_mqtt=False, enable_media=False, enable_ai_hud=False)
    mock_ai = MagicMock()
    rt._ai_collector = mock_ai

    p_sil = _sample_payload(status="running")
    p_sil["progress"]["phase"] = "streaming"
    p_sil["progress"]["silentMs"] = 65_000
    mock_ai.poll.return_value = parse_session_payload(p_sil)
    rt.poll_ai_context_once(now_mono=10.0)
    ov = rt.state.get_active_overlay()
    assert isinstance(ov, NoticeOverlay) and ov.notice_key == "ai:silent"

    cfg.ai_hud.alert_on_silent = False
    rt2 = DisplayRuntime(config=cfg, enable_hardware=False, enable_mqtt=False, enable_media=False, enable_ai_hud=False)
    rt2._ai_collector = MagicMock()
    p_sil["telemetry"]["turnCount"] = 99
    rt2._ai_collector.poll.return_value = parse_session_payload(p_sil)
    rt2.poll_ai_context_once(now_mono=10.0)
    assert rt2.state.get_active_overlay() is None


def test_select_visible_tasks_all_complete_shows_latest_window():
    tasks = [AiTaskItem(title=f"Step {i}", status="complete") for i in range(7)]
    visible = PageRenderer._select_visible_tasks(tasks, limit=5)
    assert [t.title for t in visible] == ["Step 2", "Step 3", "Step 4", "Step 5", "Step 6"]


def test_ai_task_done_does_not_clobber_user_overlay_but_waiting_preempts():
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.ai_hud.enabled = True
    cfg.ai_hud.long_task_notify_sec = 30.0
    rt = DisplayRuntime(config=cfg, enable_hardware=False, enable_mqtt=False, enable_media=False, enable_ai_hud=False)
    mock_ai = MagicMock()
    rt._ai_collector = mock_ai

    mock_ai.poll.return_value = parse_session_payload(_sample_payload(status="running"))
    rt.poll_ai_context_once(now_mono=10.0)

    # User is viewing a CardOverlay; low-priority ai:task_done must NOT overwrite it
    rt.state.show_card(title="机房温度", items=[CardItem(label="弱电箱", value="22.1", unit="°C")], duration_sec=60.0)
    mock_ai.poll.return_value = parse_session_payload(_sample_payload(status="complete"))
    rt.poll_ai_context_once(now_mono=20.0)
    assert isinstance(rt.state.get_active_overlay(), CardOverlay)

    # High-priority ai:waiting still preempts user overlay
    p_wait = _sample_payload(status="running")
    p_wait["progress"]["phase"] = "waiting"
    p_wait["progress"]["phaseDetail"] = "run_command"
    mock_ai.poll.return_value = parse_session_payload(p_wait)
    rt.poll_ai_context_once(now_mono=30.0)
    ov = rt.state.get_active_overlay()
    assert isinstance(ov, NoticeOverlay) and ov.notice_key == "ai:waiting"


def _make_pt_cache_key(parts: list[str]) -> str:
    return hashlib.sha256(
        json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def test_powertools_translate_cache_ai_and_free_keys(tmp_path, monkeypatch):
    app_dir = tmp_path / "antigravity"
    conv_dir = app_dir / "conversations"
    plugin_dir = app_dir / "plugin_data" / "agy-powertools"
    conv_dir.mkdir(parents=True)
    plugin_dir.mkdir(parents=True)
    db_file = conv_dir / "conv-tr.db"
    db_file.write_bytes(b"v1")
    parser_file = tmp_path / "session-parser.mjs"
    parser_file.write_text("export function parseSessionData() { return {}; }", encoding="utf-8")

    # 1. Missing cache file degrades silently with original English text
    cfg = load_config(DEFAULT_CONFIG_PATH).ai_hud
    cfg.enabled = True
    cfg.conversations_dir = str(conv_dir)
    cfg.powertools_parser_path = str(parser_file)
    cfg.persistent_worker = False
    cfg.running_reparse_interval_sec = 3.0
    collector = AiContextCollector(cfg)

    payload = _sample_payload(status="running")
    payload["progress"]["title"] = "Add unit tests and verify"
    payload["progress"]["tasks"] = [
        {"title": "Update AI HUD configuration fields", "status": "complete"},
        {"title": "Add free fallback entry", "status": "running"},
        {"title": "已经是中文步骤", "status": "pending"},
    ]

    monkeypatch.setattr(
        "turing_screen.collectors.ai_context.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr=""),
    )

    res0 = collector.poll(now_mono=10.0)
    assert res0 is not None
    assert res0.task_title == "Add unit tests and verify"
    assert [t.title for t in res0.tasks] == [
        "Update AI HUD configuration fields",
        "Add free fallback entry",
        "已经是中文步骤",
    ]

    # 2. Populate settings.json + thinking-translate-cache.json with both AI summary & free fallback entries
    (plugin_dir / "settings.json").write_text(
        json.dumps(
            {
                "betaThinkingEngine": "ai",
                "betaAiModel": "prov_local::qw38",
                "betaAiTranslateEffort": "",
                "language": "zh-CN",
            }
        ),
        encoding="utf-8",
    )
    model_key = json.dumps(["qw38", ""], ensure_ascii=False, separators=(",", ":"))
    cache_entries = [
        [_make_pt_cache_key(["ai", model_key, "zh-CN", "summary", "Add unit tests and verify"]), {"value": "添加单元测试并验证"}],
        [_make_pt_cache_key(["ai", model_key, "zh-CN", "summary", "Update AI HUD configuration fields"]), {"value": "更新 AI HUD 配置字段"}],
        [_make_pt_cache_key(["free", "", "zh-CN", "Add free fallback entry"]), {"value": "补充免费翻译兜底条目"}],
    ]
    cache_file = plugin_dir / "thinking-translate-cache.json"
    cache_file.write_text(json.dumps({"version": 1, "entries": cache_entries}), encoding="utf-8")

    res1 = collector.poll(now_mono=13.0)
    assert res1 is not None
    assert res1.task_title == "添加单元测试并验证"
    assert [t.title for t in res1.tasks] == [
        "更新 AI HUD 配置字段",
        "补充免费翻译兜底条目",
        "已经是中文步骤",
    ]

    # 3. Cache file mtime/size update triggers reload cleanly
    cache_entries.append(
        [_make_pt_cache_key(["ai", model_key, "zh-CN", "summary", "Deploy updated binary"]), {"value": "部署更新后的程序"}]
    )
    cache_file.write_text(json.dumps({"version": 1, "entries": cache_entries}), encoding="utf-8")
    os.utime(cache_file, ns=(1_800_000_000_000_000_000, 1_800_000_000_000_000_000))
    payload["progress"]["tasks"].append({"title": "Deploy updated binary", "status": "pending"})

    res2 = collector.poll(now_mono=16.0)
    assert res2 is not None
    assert res2.tasks[-1].title == "部署更新后的程序"


def test_collector_fast_path_avoids_full_scandir(tmp_path, monkeypatch):
    app_dir = tmp_path / "antigravity"
    conv_dir = app_dir / "conversations"
    conv_dir.mkdir(parents=True)
    db_file = conv_dir / "conv-fast.db"
    db_file.write_bytes(b"v1")
    parser_file = tmp_path / "session-parser.mjs"
    parser_file.write_text("export function parseSessionData() { return {}; }", encoding="utf-8")

    cfg = load_config(DEFAULT_CONFIG_PATH).ai_hud
    cfg.enabled = True
    cfg.conversations_dir = str(conv_dir)
    cfg.powertools_parser_path = str(parser_file)
    cfg.persistent_worker = False
    collector = AiContextCollector(cfg)

    scandir_calls = 0
    real_scandir = os.scandir

    def _counting_scandir(path):
        nonlocal scandir_calls
        scandir_calls += 1
        return real_scandir(path)

    monkeypatch.setattr("turing_screen.collectors.ai_context.os.scandir", _counting_scandir)
    current_payload = _sample_payload(status="complete")
    monkeypatch.setattr(
        "turing_screen.collectors.ai_context.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(current_payload), stderr=""),
    )

    # First poll scans directory once
    assert collector.poll(now_mono=10.0) is not None
    assert scandir_calls == 1

    # Second poll within 15s with unchanged file skips os.scandir completely
    assert collector.poll(now_mono=15.0) is None
    assert scandir_calls == 1

    # In-place .db modification within 15s STILL triggers parse without calling os.scandir
    current_payload = _sample_payload(status="complete", used_tokens=150_000)
    db_file.write_bytes(b"v2-in-place-update")
    os.utime(db_file, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    res_changed = collector.poll(now_mono=20.0)
    assert res_changed is not None
    assert res_changed.used_tokens == 150_000
    assert scandir_calls == 1

    # After 15s full-scan interval passes, os.scandir runs again to discover other conversations
    assert collector.poll(now_mono=26.0) is None
    assert scandir_calls == 2


def test_multi_source_extra_conversations_globs_picks_latest(tmp_path, monkeypatch):
    desktop_app = tmp_path / "antigravity"
    desktop_conv = desktop_app / "conversations"
    desktop_conv.mkdir(parents=True)
    desktop_db = desktop_conv / "conv-desktop.db"
    desktop_db.write_bytes(b"v1")
    os.utime(desktop_db, ns=(1_600_000_000_000_000_000, 1_600_000_000_000_000_000))

    orca_pane = tmp_path / "orca" / "agy-sessions" / "dd48112711842f9109a2e15366729ea2"
    orca_conv = orca_pane / "conversations"
    orca_conv.mkdir(parents=True)
    orca_db = orca_conv / "bc5a5a81-03f6-451b-b4ab-5b5bfab5fc8e.pb"
    orca_db.write_bytes(b"v2")
    os.utime(orca_db, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))

    parser_file = tmp_path / "session-parser.mjs"
    parser_file.write_text("export function parseSessionData() { return {}; }", encoding="utf-8")

    cfg = load_config(DEFAULT_CONFIG_PATH).ai_hud
    cfg.enabled = True
    cfg.conversations_dir = str(desktop_conv)
    cfg.extra_conversations_globs = [str(tmp_path / "orca" / "agy-sessions" / "*" / "conversations")]
    cfg.powertools_parser_path = str(parser_file)
    cfg.persistent_worker = False
    collector = AiContextCollector(cfg)

    seen_cmds: list[list[str]] = []
    orca_payload = {
        "conversationId": "bc5a5a81-03f6-451b-b4ab-5b5bfab5fc8e",
        "modelName": "",
        "latestResponseModel": "",
        "workspace": None,
        "workspaceDetails": None,
        "contextWindow": {
            "usedTokens": 272284,
            "maxTokens": None,
            "usedPercent": None,
            "categories": [
                {"key": "messages", "label": "Chat Messages", "tokens": 272284, "percent": 0, "tone": "used"}
            ],
        },
        "telemetry": {"cacheHitPercent": 74.7, "toolCount": 6, "turnCount": 3},
        "contextHistory": [40000, 120000, 272284],
        "progress": {
            "status": "complete",
            "tasks": [{"title": "Step 1", "status": "complete"}],
            "completed": 1,
            "total": 1,
            "percent": 100,
            "stale": True,
            "recentActivity": [{"label": "read_file", "detail": "a.py", "status": "complete"}],
        },
    }

    def _fake_run(cmd, **kw):
        seen_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(orca_payload), stderr="")

    monkeypatch.setattr("turing_screen.collectors.ai_context.subprocess.run", _fake_run)
    res = collector.poll(now_mono=10.0)
    assert res is not None
    assert res.conversation_id == "bc5a5a81-03f6-451b-b4ab-5b5bfab5fc8e"
    assert res.max_tokens == 0
    assert res.used_percent is None
    assert res.repo_label == "Antigravity"
    assert res.cache_hit_percent == 74.7
    assert res.completed == 1 and res.total == 1
    assert seen_cmds[-1][-2] == "bc5a5a81-03f6-451b-b4ab-5b5bfab5fc8e"
    assert seen_cmds[-1][-1] == str(orca_pane.resolve())

    # If desktop conversation gets newer, collector switches back and passes desktop app_dir
    os.utime(desktop_db, ns=(1_800_000_000_000_000_000, 1_800_000_000_000_000_000))
    os.utime(desktop_conv, ns=(1_800_000_000_000_000_000, 1_800_000_000_000_000_000))
    orca_payload = _sample_payload(status="complete")
    res2 = collector.poll(now_mono=12.0)
    assert res2 is not None
    assert seen_cmds[-1][-2] == "conv-desktop"
    assert seen_cmds[-1][-1] == str(desktop_app.resolve())


def test_now_playing_and_desk_home_mode_badges():
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.ai_hud.enabled = True
    cfg.ai_hud.auto_switch = True
    cfg.media.auto_switch = True
    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_ai_hud=False,
    )
    fixed_dt = datetime(2026, 12, 16, 21, 30, 0)
    rt.state.set_media(
        MediaPlaybackState(
            is_playing=True,
            title="Right Here Waiting",
            artist="Richard Marx",
            duration_sec=260.0,
            elapsed_sec=40.0,
            sampled_at=fixed_dt.timestamp(),
        )
    )
    rt.state.media_auto_active = True

    # 1. desk_home auto-music with AI un-suppressed (clean, no inline suffix or cue)
    rt.state.ai_auto_active = False
    rt.state.ai_auto_suppressed = False
    img_auto_clean = rt.render_once(push_hardware=False, sample_system=False, now=fixed_dt)

    # 2. desk_home auto-music with AI suppressed & idle/complete stays clean (no AI muted chip)
    rt.state.set_ai_context(parse_session_payload(_sample_payload(status="complete")))
    rt.state.ai_auto_active = True
    rt.state.ai_auto_suppressed = True
    img_desk_muted = rt.render_once(push_hardware=False, sample_system=False, now=fixed_dt)

    # 3. desk_home auto-music with AI suppressed & running stays clean (no AI background chip)
    rt.state.set_ai_context(parse_session_payload(_sample_payload(status="running")))
    img_desk_bg = rt.render_once(push_hardware=False, sample_system=False, now=fixed_dt)

    # 4. Manually pinned now_playing with inline "· 固定" and right cue "● AI" only when running
    rt.set_page("now_playing")
    rt.state.set_ai_context(parse_session_payload(_sample_payload(status="complete")))
    img_pinned_idle = rt.render_once(push_hardware=False, sample_system=False, now=fixed_dt)

    rt.state.set_ai_context(parse_session_payload(_sample_payload(status="running")))
    img_pinned_run = rt.render_once(push_hardware=False, sample_system=False, now=fixed_dt)

    badge_box = (220, 126, 458, 150)
    assert img_desk_muted.crop(badge_box).tobytes() == img_auto_clean.crop(badge_box).tobytes()
    assert img_desk_bg.crop(badge_box).tobytes() == img_auto_clean.crop(badge_box).tobytes()
    badge_crops = [img.crop(badge_box).tobytes() for img in (img_auto_clean, img_pinned_idle, img_pinned_run)]
    assert len(set(badge_crops)) == 3

    # Pinned now_playing without music & with AI HUD disabled both render cleanly
    rt.state.set_media(MediaPlaybackState())
    img_pinned_empty = rt.render_once(push_hardware=False, sample_system=False, now=fixed_dt)
    assert img_pinned_empty.size == (480, 320)
    assert img_pinned_empty.crop(badge_box).tobytes() != img_auto_clean.crop(badge_box).tobytes()

    cfg.ai_hud.enabled = False
    img_pinned_no_ai = rt.render_once(push_hardware=False, sample_system=False, now=fixed_dt)
    assert img_pinned_no_ai.size == (480, 320)
    assert img_pinned_no_ai.crop(badge_box).tobytes() != img_pinned_empty.crop(badge_box).tobytes()

    # Raw desk_home (no music) integrates status into the clock-card bottom line (y=198)
    cfg.ai_hud.enabled = True
    rt.state.media_auto_active = False
    rt.set_page("desk_home")
    rt.state.ai_auto_active = False
    rt.state.ai_auto_suppressed = False
    img_home_clean = rt.render_once(push_hardware=False, sample_system=False, now=fixed_dt)

    rt.state.ai_auto_active = True
    rt.state.ai_auto_suppressed = True
    rt.state.set_ai_context(parse_session_payload(_sample_payload(status="complete")))
    img_home_muted = rt.render_once(push_hardware=False, sample_system=False, now=fixed_dt)

    rt.state.set_ai_context(parse_session_payload(_sample_payload(status="running")))
    img_home_bg = rt.render_once(push_hardware=False, sample_system=False, now=fixed_dt)

    rt.state.ai_auto_suppressed = False
    rt.toggle_page("desk_home", "desk_home")
    img_home_peek = rt.render_once(push_hardware=False, sample_system=False, now=fixed_dt)

    home_badge_box = (20, 186, 268, 210)
    assert img_home_muted.crop(home_badge_box).tobytes() == img_home_clean.crop(home_badge_box).tobytes()
    assert img_home_bg.crop(home_badge_box).tobytes() == img_home_clean.crop(home_badge_box).tobytes()
    assert img_home_peek.crop(home_badge_box).tobytes() != img_home_clean.crop(home_badge_box).tobytes()


def test_desk_home_ai_suppression_auto_resets_on_new_run():
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.ai_hud.enabled = True
    cfg.ai_hud.auto_switch = True
    cfg.media.auto_switch = True
    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_ai_hud=True,
    )
    mock_ai = MagicMock()
    mock_ai.fail_streak = 0
    mock_ai.last_error = ""
    rt._ai_collector = mock_ai

    def _make_ctx(conv_id: str, status: str, turn_count: int) -> AiContextState:
        p = _sample_payload(status=status)
        p["conversationId"] = conv_id
        p["telemetry"]["turnCount"] = turn_count
        return parse_session_payload(p, updated_at=100.0)

    # Start running on c1 turn 3
    mock_ai.poll.return_value = _make_ctx("c1", "running", 3)
    assert rt.poll_ai_context_once(now_mono=10.0) is True
    assert rt.state.ai_auto_active is True
    assert rt.state.ai_auto_suppressed is False

    # Exit via cycle_ai_view while AGY is running suppresses only AGY for this turn
    assert rt.cycle_ai_view()["view"] == "ai_trends"
    exit_res = rt.cycle_ai_view()
    assert exit_res["ai_auto_suppressed"] is True
    assert "hud_home_dismissed" not in exit_res
    assert rt.state.active_page_id == "desk_home"
    assert rt.state.ai_auto_active is True
    assert rt.state.ai_auto_suppressed is True
    assert rt.state.codex_auto_suppressed is False
    assert rt.state.dsh_auto_suppressed is False
    assert rt.renderer._resolve_active_hud_source(rt.state) is None

    # Same running turn stays suppressed
    mock_ai.poll.return_value = _make_ctx("c1", "running", 3)
    rt.poll_ai_context_once(now_mono=13.0)
    assert rt.state.ai_auto_suppressed is True

    # Collector transient stale -> running recovery on same (c1, turn 3) stays suppressed
    mock_ai.poll.return_value = None
    mock_ai.fail_streak = 3
    rt.poll_ai_context_once(now_mono=16.0)
    assert rt.state.get_ai_context().status == "stale"
    assert rt.state.ai_auto_suppressed is True

    mock_ai.fail_streak = 0
    mock_ai.poll.return_value = _make_ctx("c1", "running", 3)
    rt.poll_ai_context_once(now_mono=19.0)
    assert rt.state.ai_auto_suppressed is True

    # Completion stays suppressed and does NOT pop auto-trends for the dismissed turn
    mock_ai.poll.return_value = _make_ctx("c1", "complete", 3)
    rt.poll_ai_context_once(now_mono=22.0)
    assert rt.state.ai_auto_suppressed is True
    assert rt.state.get_active_overlay() is None

    # New run (complete -> running, turn 4) clears suppression and wakes loop
    mock_ai.poll.return_value = _make_ctx("c1", "running", 4)
    assert rt.poll_ai_context_once(now_mono=30.0) is True
    assert rt.state.ai_auto_suppressed is False

    # Direct turn increment while still running also clears suppression
    rt.state.ai_auto_suppressed = True
    mock_ai.poll.return_value = _make_ctx("c1", "running", 5)
    assert rt.poll_ai_context_once(now_mono=40.0) is True
    assert rt.state.ai_auto_suppressed is False

    # Switching to a different running conversation also clears suppression
    rt.state.ai_auto_suppressed = True
    mock_ai.poll.return_value = _make_ctx("c2", "running", 1)
    assert rt.poll_ai_context_once(now_mono=50.0) is True
    assert rt.state.ai_auto_suppressed is False

    # Abandoned peek on desk_home stays suppressed on same turn, then clears snapshot & restores media on new turn
    rt.toggle_page("desk_home", "desk_home")
    assert rt.state.ai_auto_suppressed is True
    assert rt.state.media_auto_suppressed is True
    assert rt.state.return_snapshot is not None

    mock_ai.poll.return_value = _make_ctx("c2", "running", 1)
    rt.poll_ai_context_once(now_mono=53.0)
    assert rt.state.ai_auto_suppressed is True
    assert rt.state.return_snapshot is not None

    mock_ai.poll.return_value = _make_ctx("c2", "running", 2)
    assert rt.poll_ai_context_once(now_mono=60.0) is True
    assert rt.state.ai_auto_suppressed is False
    assert rt.state.media_auto_suppressed is False
    assert rt.state.return_snapshot is None

    # Manually pinned pages (now_playing / event_feed) stay suppressed across new runs and new conversations
    rt.set_page("now_playing")
    assert rt.state.ai_auto_suppressed is True
    mock_ai.poll.return_value = _make_ctx("c2", "complete", 2)
    rt.poll_ai_context_once(now_mono=65.0)
    mock_ai.poll.return_value = _make_ctx("c2", "running", 3)
    rt.poll_ai_context_once(now_mono=70.0)
    assert rt.state.ai_auto_suppressed is True
    mock_ai.poll.return_value = _make_ctx("c3", "running", 1)
    rt.poll_ai_context_once(now_mono=75.0)
    assert rt.state.ai_auto_suppressed is True

    rt.set_page("event_feed")
    assert rt.state.ai_auto_suppressed is True
    mock_ai.poll.return_value = _make_ctx("c3", "running", 2)
    rt.poll_ai_context_once(now_mono=80.0)
    assert rt.state.ai_auto_suppressed is True


def test_per_source_suppression_isolation_and_stale_cleanup():
    from turing_screen.state import DshContextState

    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.ai_hud.enabled = True
    cfg.ai_hud.auto_switch = True
    cfg.ai_hud.auto_show_trends = True
    cfg.codex_hud.enabled = True
    cfg.codex_hud.auto_switch = False
    cfg.dsh_hud.enabled = True
    cfg.dsh_hud.auto_switch = True
    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_ai_hud=True,
        enable_codex_hud=True,
        enable_dsh_hud=True,
    )
    mock_ai = MagicMock(fail_streak=0, last_error="")
    mock_codex = MagicMock(fail_streak=0, last_error="")
    mock_dsh = MagicMock(fail_streak=0, last_error="")
    rt._ai_collector = mock_ai
    rt._codex_collector = mock_codex
    rt._dsh_collector = mock_dsh

    def _agy(conv_id: str, status: str, turn_count: int) -> AiContextState:
        p = _sample_payload(status=status)
        p["conversationId"] = conv_id
        p["telemetry"]["turnCount"] = turn_count
        return parse_session_payload(p, updated_at=100.0)

    # Dismiss running AGY via cycle_ai_view
    mock_ai.poll.return_value = _agy("a1", "running", 2)
    assert rt.poll_ai_context_once(now_mono=10.0) is True
    assert rt.cycle_ai_view()["view"] == "ai_trends"
    assert rt.cycle_ai_view()["ai_auto_suppressed"] is True
    assert rt.state.ai_auto_suppressed is True
    assert rt.renderer._resolve_active_hud_source(rt.state) is None

    # 1. Codex enabled with auto_switch=False polling must NOT clear AGY suppression
    mock_codex.poll.return_value = AiContextState(
        conversation_id="cdx-1", status="running", source="codex", turn_count=1
    )
    rt.poll_codex_context_once(now_mono=11.0)
    assert rt.state.ai_auto_suppressed is True
    assert rt.renderer._resolve_active_hud_source(rt.state) is None

    # 2. Background Codex/DSH bot starting a run must NOT clear AGY suppression
    cfg.codex_hud.auto_switch = True
    mock_codex.poll.return_value = AiContextState(
        conversation_id="cdx-bot", is_bot=True, status="running", source="codex", turn_count=1
    )
    rt.poll_codex_context_once(now_mono=12.0)
    mock_dsh.poll.return_value = DshContextState(
        session_id="dsh-bot", is_bot=True, status="running", turn_count=1
    )
    rt.poll_dsh_context_once(now_mono=13.0)
    assert rt.state.ai_auto_suppressed is True
    assert rt.renderer._resolve_active_hud_source(rt.state) != "agy"

    # 3. Peek event_feed and return preserves ai_auto_suppressed on desk_home
    rt.toggle_page("desk_home", "event_feed")
    assert rt.state.active_page_id == "event_feed"
    rt.toggle_page("desk_home", "event_feed")
    assert rt.state.active_page_id == "desk_home"
    assert rt.state.ai_auto_suppressed is True

    # 4. Fast turn (complete N -> complete N+1) clears suppression and triggers trends + summary HUD
    rt.state.ai_auto_active = True
    rt.state.set_ai_context(_agy("a1", "complete", 2), updated_at=14.0)
    rt._last_ai_conv_id = "a1"
    rt._last_ai_status = "complete"
    rt._last_ai_turn_count = 2
    mock_ai.poll.return_value = _agy("a1", "complete", 3)
    assert rt.poll_ai_context_once(now_mono=15.0) is True
    assert rt.state.ai_auto_suppressed is False
    assert rt.state.ai_auto_active is True
    assert isinstance(rt.state.get_active_overlay(), AiTrendsOverlay)
    rt.clear_overlay()

    # 5. Stale idle suppression on unpeeked desk_home is auto-cleaned by poll and set_ai_hud_enabled(True)
    rt.state.ai_auto_active = False
    rt.state.ai_auto_suppressed = True
    rt.state.set_ai_context(_agy("a1", "complete", 3), updated_at=16.0)
    mock_ai.poll.return_value = None
    assert rt.poll_ai_context_once(now_mono=18.0) is True
    assert rt.state.ai_auto_suppressed is False

    rt.state.ai_auto_active = False
    rt.state.ai_auto_suppressed = True
    mock_ai.poll.return_value = _agy("a1", "complete", 3)
    assert rt.poll_ai_context_once(now_mono=19.0) is True
    assert rt.state.ai_auto_suppressed is False

    rt.state.ai_auto_active = False
    rt.state.ai_auto_suppressed = True
    rt.set_ai_hud_enabled(True)
    assert rt.state.ai_auto_suppressed is False


def test_agy_10s_trends_then_20s_bar_summary_lifecycle():
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.ai_hud.enabled = True
    cfg.ai_hud.auto_switch = True
    cfg.ai_hud.auto_show_trends = True
    cfg.ai_hud.auto_trends_duration_sec = 10.0
    cfg.ai_hud.idle_return_sec = 20.0

    rt = DisplayRuntime(config=cfg, enable_hardware=False, enable_mqtt=False, enable_media=False, enable_ai_hud=False)
    mock_ai = MagicMock()
    rt._ai_collector = mock_ai

    mock_ai.poll.return_value = parse_session_payload(_sample_payload(status="running"), updated_at=100.0)
    assert rt.poll_ai_context_once(now_mono=100.0) is True
    assert rt.state.ai_auto_active is True

    # Running -> complete activates 10s auto trends (100 -> 110) followed by 20s A1 bar view (110 -> 130)
    mock_ai.poll.return_value = parse_session_payload(_sample_payload(status="complete"), updated_at=105.0)
    assert rt.poll_ai_context_once(now_mono=105.0) is True
    ov = rt.state.get_active_overlay()
    assert isinstance(ov, AiTrendsOverlay) and ov.auto_triggered is True
    assert ov.expires_at is not None

    mock_ai.poll.return_value = None
    assert rt.poll_ai_context_once(now_mono=114.0) is False
    assert rt.state.ai_auto_active is True
    assert rt.poll_ai_context_once(now_mono=134.0) is False
    assert rt.state.ai_auto_active is True
    assert rt.poll_ai_context_once(now_mono=135.5) is True
    assert rt.state.ai_auto_active is False

    # Starting a new running session immediately clears an active auto_triggered AiTrendsOverlay
    mock_ai.poll.return_value = parse_session_payload(_sample_payload(status="running"), updated_at=200.0)
    rt.poll_ai_context_once(now_mono=200.0)
    mock_ai.poll.return_value = parse_session_payload(_sample_payload(status="complete"), updated_at=205.0)
    rt.poll_ai_context_once(now_mono=205.0)
    assert isinstance(rt.state.get_active_overlay(), AiTrendsOverlay)
    mock_ai.poll.return_value = parse_session_payload(_sample_payload(status="running"), updated_at=207.0)
    rt.poll_ai_context_once(now_mono=207.0)
    assert rt.state.get_active_overlay() is None

    # Disabling auto_show_trends skips trends and returns after 20s directly
    cfg.ai_hud.auto_show_trends = False
    cfg.ai_hud.alert_on_task_done = False
    mock_ai.poll.return_value = parse_session_payload(_sample_payload(status="complete"), updated_at=210.0)
    rt.poll_ai_context_once(now_mono=210.0)
    assert rt.state.get_active_overlay() is None
    mock_ai.poll.return_value = None
    assert rt.poll_ai_context_once(now_mono=229.0) is False
    assert rt.state.ai_auto_active is True
    assert rt.poll_ai_context_once(now_mono=230.5) is True
    assert rt.state.ai_auto_active is False

    # Fast AGY turn jumping directly complete(turn 1) -> complete(turn 2) re-activates HUD & auto-trends
    cfg.ai_hud.auto_show_trends = True
    p_fast = _sample_payload(status="complete")
    p_fast["telemetry"]["turnCount"] = 20
    mock_ai.poll.return_value = parse_session_payload(p_fast, updated_at=250.0)
    assert rt.poll_ai_context_once(now_mono=250.0) is True
    assert rt.state.ai_auto_active is True
    ov_fast = rt.state.get_active_overlay()
    assert isinstance(ov_fast, AiTrendsOverlay) and ov_fast.auto_triggered is True
    mock_ai.poll.return_value = None
    assert rt.poll_ai_context_once(now_mono=265.0) is False
    assert rt.state.ai_auto_active is True
    assert rt.poll_ai_context_once(now_mono=280.5) is True
    assert rt.state.ai_auto_active is False


def test_v1_1_danger_badge_and_ai_trends_q7_scaling_and_insufficient_data():
    import pytest

    cfg = load_config(DEFAULT_CONFIG_PATH)
    renderer = PageRenderer(cfg)
    now = datetime(2026, 12, 18, 10, 30, 0)

    # 1. A3 retrying danger badge uses solid #DC2626 + pure white text, sub_tag uses danger_bg #3A1A20
    state = DisplayRuntime(config=cfg, enable_hardware=False, enable_mqtt=False, enable_media=False, enable_ai_hud=False).state
    state.show_notice(
        title="上游服务繁忙 (503)",
        body="系统正在自动退避重试。",
        level="alert",
        duration_sec=60.0,
        source_badge="重试 #3",
        sub_tag="异常监控",
        right_value="96s",
        right_label="静默",
        show_progress_bar=False,
        notice_key="ai:retrying",
    )
    img_retry = renderer.render(state, now=now)
    badge_px = [img_retry.getpixel((x, y)) for x in range(30, 130) for y in range(22, 59)]
    tag_px = [img_retry.getpixel((x, y)) for x in range(120, 260) for y in range(24, 57)]
    assert (220, 38, 38) in badge_px
    assert (255, 255, 255) in badge_px
    assert (58, 26, 32) in tag_px

    # 2. Merged Q7 sparkline bounds (no 10*min cliff) & insufficient (<3) vs flat split
    lo_wide, hi_wide, _ = PageRenderer._auto_scale_history([10_000.0, 50_000.0, 150_000.0])
    assert lo_wide == pytest.approx(8_000.0)
    assert hi_wide == pytest.approx(164_000.0)

    lo_edge, hi_edge, _ = PageRenderer._auto_scale_history([10_000.0, 50_000.0, 100_000.0])
    assert lo_edge == pytest.approx(8_000.0)
    assert hi_edge == pytest.approx(109_000.0)

    lo_norm, hi_norm, _ = PageRenderer._auto_scale_history([40_000.0, 60_000.0, 100_000.0])
    assert lo_norm == pytest.approx(34_000.0)
    assert hi_norm == pytest.approx(106_000.0)

    assert PageRenderer._is_sparkline_insufficient([10_000.0, 20_000.0]) is True
    assert PageRenderer._is_sparkline_insufficient([100_000.0, 100_400.0, 100_500.0]) is False
    assert PageRenderer._is_sparkline_flat([100_000.0, 100_400.0, 100_500.0], flat_threshold=1000.0) is True
    assert PageRenderer._is_sparkline_flat([10_000.0, 12_000.0, 15_000.0], flat_threshold=1000.0) is False

    # 3. AiTrendsOverlay: <3 points hides curve ("数据不足"); >=3 flat draws centered line ("无明显变化")
    accent_rgb = parse_color(cfg.theme.accent)
    state.show_ai_trends(
        model_badge="G4 Neon",
        request_count=3,
        elapsed_text="12s",
        latest_tps=120.0,
        avg_ttft_sec=1.5,
        cache_hit_percent=90.0,
        thinking_percent=20.0,
        context_history=[18_000, 24_000],
        max_tokens=512_000,
        duration_sec=30.0,
    )
    im_bad = renderer.render(state, now=now)
    assert im_bad.size == (480, 320)
    plot_px_bad = [im_bad.getpixel((x, y)) for x in range(80, 420, 4) for y in range(160, 276)]
    assert accent_rgb not in plot_px_bad

    state.show_ai_trends(
        model_badge="G4 Neon",
        request_count=3,
        elapsed_text="12s",
        latest_tps=120.0,
        avg_ttft_sec=1.5,
        cache_hit_percent=90.0,
        thinking_percent=20.0,
        context_history=[100_000, 100_200, 100_300],
        max_tokens=512_000,
        duration_sec=30.0,
    )
    im_flat = renderer.render(state, now=now)
    assert im_flat.size == (480, 320)
    plot_px_flat = [im_flat.getpixel((x, y)) for x in range(80, 420, 4) for y in range(160, 276)]
    assert accent_rgb in plot_px_flat

    # 4. Header <=3 pills drop order: subagent -> model -> warn -> non-solid status; solid status always kept
    assert PageRenderer._select_header_pills(
        400.0, status_w=60, warn_w=70, model_w=75, subagent_w=65, status_solid=True, max_pills=3
    ) == (True, True, True, False)
    assert PageRenderer._select_header_pills(
        150.0, status_w=60, warn_w=70, model_w=75, subagent_w=65, status_solid=True, max_pills=3
    ) == (True, True, False, False)
    assert PageRenderer._select_header_pills(
        90.0, status_w=60, warn_w=70, model_w=75, subagent_w=65, status_solid=True, max_pills=3
    ) == (True, False, False, False)
    assert PageRenderer._select_header_pills(
        30.0, status_w=60, warn_w=70, model_w=75, subagent_w=65, status_solid=True, max_pills=3
    ) == (True, False, False, False)
    assert PageRenderer._select_header_pills(
        30.0, status_w=60, warn_w=70, model_w=75, subagent_w=65, status_solid=False, max_pills=3
    ) == (False, False, False, False)


def test_ai_context_persistent_worker_reuse_hot_reload_and_idle_reap(tmp_path):
    conv_dir = tmp_path / "conversations"
    conv_dir.mkdir()
    db_file = conv_dir / "conv-w1.db"
    db_file.write_bytes(b"v1")
    parser_file = tmp_path / "session-parser.mjs"
    parser_file.write_text(
        """
let count = 0;
export function parseSessionData(convId, opts) {
  count += 1;
  return {
    conversationId: convId,
    modelName: `Test-${count}-${opts.includeToolDetails ? 'detail' : 'slim'}`,
    contextWindow: { usedTokens: 1000 * count, maxTokens: 10000, usedPercent: 10 * count, categories: [] },
    telemetry: { requestCount: count, toolCount: 0, turnCount: 1 },
    progress: { status: 'complete', tasks: [], recentActivity: [] },
  };
}
""".strip(),
        encoding="utf-8",
    )

    cfg = load_config(DEFAULT_CONFIG_PATH).ai_hud
    cfg.enabled = True
    cfg.conversations_dir = str(conv_dir)
    cfg.powertools_parser_path = str(parser_file)
    cfg.persistent_worker = True
    cfg.worker_idle_timeout_sec = 20.0
    collector = AiContextCollector(cfg)
    # Node cold start can exceed the default 5s wall-clock budget on loaded
    # CI runners; widen the per-request timeout for this test.
    collector._worker_timeout_sec = 30.0
    try:
        r1 = collector.poll(force=True, now_mono=10.0)
        assert r1 is not None and r1.used_tokens == 1000
        assert "slim" in r1.model_badge
        pid1 = collector._worker_proc.pid

        # Same worker process reused; internal JS counter increments to 2
        r2 = collector.poll(force=True, now_mono=15.0)
        assert r2 is not None and r2.used_tokens == 2000
        assert collector._worker_proc.pid == pid1

        # Updating parser file mtime triggers worker restart (counter resets to 1)
        new_ns = parser_file.stat().st_mtime_ns + 2_000_000_000
        os.utime(parser_file, ns=(new_ns, new_ns))
        r3 = collector.poll(force=True, now_mono=18.0)
        assert r3 is not None and r3.used_tokens == 1000
        assert collector._worker_proc is not None and collector._worker_proc.pid != pid1

        # Idle timeout reaps worker cleanly without error
        assert collector.poll(now_mono=50.0) is None
        assert collector._worker_proc is None
    finally:
        collector.close()


def test_ai_context_running_local_tick_and_telemetry_stamp(tmp_path, monkeypatch):
    app_dir = tmp_path / "antigravity"
    conv_dir = app_dir / "conversations"
    conv_dir.mkdir(parents=True)
    db_file = conv_dir / "conv-tick.db"
    db_file.write_bytes(b"v1")
    logs_dir = app_dir / "brain" / "conv-tick" / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    telem_file = logs_dir / "telemetry.jsonl"
    telem_file.write_text('{"ok":1}\n', encoding="utf-8")
    parser_file = tmp_path / "session-parser.mjs"
    parser_file.write_text("export function parseSessionData() { return {}; }", encoding="utf-8")

    cfg = load_config(DEFAULT_CONFIG_PATH).ai_hud
    cfg.enabled = True
    cfg.conversations_dir = str(conv_dir)
    cfg.powertools_parser_path = str(parser_file)
    cfg.running_reparse_interval_sec = 30.0
    collector = AiContextCollector(cfg)

    calls = 0

    def _fake_invoke(conv_id, app_data_dir=None, now_mono=None):
        nonlocal calls
        calls += 1
        p = _sample_payload(status="running")
        p["progress"]["elapsedMs"] = 10000
        p["progress"]["phaseElapsedMs"] = 2000
        p["progress"]["silentMs"] = 1000
        return p

    monkeypatch.setattr(collector, "_invoke_parser", _fake_invoke)

    r1 = collector.poll(now_mono=10.0)
    assert r1 is not None and calls == 1
    assert r1.elapsed_ms == 10000.0

    # Unchanged files inside running_reparse_interval_sec: tick locally without calling worker
    r2 = collector.poll(now_mono=13.0)
    assert r2 is not None and calls == 1
    assert r2.elapsed_ms == 13000.0
    assert r2.phase_elapsed_ms == 5000.0
    assert r2.silent_ms == 4000.0

    # Touching telemetry.jsonl invalidates brain stamp and triggers immediate reparse
    telem_file.write_text('{"ok":1}\n{"ok":2}\n', encoding="utf-8")
    os.utime(telem_file, ns=(telem_file.stat().st_mtime_ns + 1_000_000_000, telem_file.stat().st_mtime_ns + 1_000_000_000))
    r3 = collector.poll(now_mono=16.0)
    assert r3 is not None and calls == 2
    assert r3.elapsed_ms == 10000.0

    # Crossing running_reparse_interval_sec forces safety reparse
    r4 = collector.poll(now_mono=47.0)
    assert r4 is not None and calls == 3


def test_agy_activity_human_summaries_and_a2_cockpit_rendering():
    assert format_model_badge("Orchestrator (Neon)") == "Orch·Neon"
    assert format_model_badge("Orchestrator (Carbon)") == "Orch·Carbon"
    assert format_model_badge("Gemini 4 Neon (High)") == "G4 Neon"
    assert format_model_badge("Gemini 4 Hydrogen") == "G4 Hydrogen"
    assert format_model_badge("gemini-2.5-pro") == "G2.5 Pro"

    payload = _sample_payload(status="running")
    payload["modelName"] = "Orchestrator (Neon)"
    payload["telemetry"]["stepCount"] = 231
    payload["telemetry"]["modelTimeMs"] = 1_329_000.0
    payload["telemetry"]["toolTimeMs"] = 164_000.0
    payload["progress"]["stale"] = True
    payload["progress"]["phase"] = "tool"
    payload["progress"]["phaseDetail"] = "mcp_agy-fast_fast_batch_search"
    payload["progress"]["recentActivity"] = [
        {
            "label": "update_steps",
            "detail": '{"steps":"[]"}',
            "groupKey": "other",
            "status": "complete",
            "durationMs": 5,
        },
        {
            "label": "exit_plan_mode",
            "detail": '{"plan":"x"}',
            "groupKey": "other",
            "status": "complete",
            "durationMs": 5,
        },
        {
            "label": "engine.py",
            "detail": "/Users/jiang/Documents/git/turing-screen-mcp/src/turing_screen/renderer/engine.py",
            "groupKey": "reads",
            "status": "complete",
            "durationMs": 29,
        },
        {
            "label": "edit_file",
            "detail": "/Users/jiang/Documents/git/turing-screen-mcp/src/turing_screen/renderer/engine.py",
            "groupKey": "edits",
            "status": "complete",
            "durationMs": 55,
        },
        {
            "label": "mcp_agy-fast_fast_batch_search",
            "detail": json.dumps(
                {"cwd": "/repo", "toolSummary": "Search agy-powertools"},
                ensure_ascii=False,
            ),
            "groupKey": "searches",
            "status": "complete",
            "durationMs": 38,
        },
        {
            "label": "mcp_agy-fast_fast_batch_search",
            "detail": json.dumps(
                {
                    "cwd": "/repo",
                    "queries": json.dumps(
                        [{"pattern": "hud_home_dismissed"}, {"pattern": "other"}],
                        ensure_ascii=False,
                    ),
                },
                ensure_ascii=False,
            ),
            "groupKey": "searches",
            "status": "running",
            "durationMs": None,
        },
    ]
    ctx = parse_session_payload(payload, updated_at=100.0)
    assert ctx.model_badge == "Orch·Neon"
    assert ctx.step_count == 231
    assert ctx.llm_ms == 1_329_000.0
    assert ctx.tool_ms == 164_000.0
    assert [a.label for a in ctx.recent_activity] == [
        "研读 engine.py",
        "修改 engine.py",
        "Search agy-powertools",
        "检索 hud_home_dismissed (+1)",
    ]
    assert all(a.detail == "" for a in ctx.recent_activity)
    assert ctx.phase_detail == "检索 hud_home_dismissed (+1)"

    # Apply edits without toolSummary + run_command with human label vs raw label
    p2 = _sample_payload(status="running")
    p2["progress"]["recentActivity"] = [
        {
            "label": "mcp_agy-fast_fast_apply_edits",
            "detail": json.dumps(
                {
                    "edits": json.dumps(
                        [{"path": "/repo/src/app.py"}, {"path": "/repo/src/state.py"}]
                    )
                }
            ),
            "groupKey": "other",
            "status": "complete",
            "durationMs": 40,
        },
        {
            "label": "运行单元测试",
            "detail": ".venv/bin/pytest -v\necho done",
            "groupKey": "commands",
            "status": "complete",
            "durationMs": 3200,
        },
        {
            "label": "run_command",
            "detail": "pytest -q\necho tail",
            "groupKey": "commands",
            "status": "recorded",
            "durationMs": None,
        },
    ]
    ctx2 = parse_session_payload(p2, updated_at=101.0)
    assert [a.label for a in ctx2.recent_activity] == [
        "修改 app.py 等 2 文件",
        "运行单元测试",
        "pytest -q",
    ]

    # Waiting phase preserves verbatim phase_detail for alerts/tests
    p_wait = _sample_payload(status="running")
    p_wait["progress"]["phase"] = "waiting"
    p_wait["progress"]["phaseDetail"] = "run_command"
    assert parse_session_payload(p_wait).phase_detail == "run_command"
    p_wait["progress"]["phaseDetail"] = "edit_file"
    assert parse_session_payload(p_wait).phase_detail == "edit_file"

    # Render A2 cockpit across thinking/waiting-model/tool/recorded/failed, landscape & portrait, +/- music
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.ai_hud.enabled = True
    cfg.ai_hud.auto_switch = True
    card_bg = parse_color(cfg.theme.card_bg)
    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_ai_hud=False,
    )
    rt.state.ai_auto_active = True
    now = datetime(2026, 12, 22, 18, 20, 0)

    for orientation in (Orientation.LANDSCAPE, Orientation.PORTRAIT):
        cfg.display.orientation = orientation
        renderer = PageRenderer(cfg)
        width, height = orientation.dimensions
        for with_music in (False, True):
            if with_music:
                rt.state.set_media(
                    MediaPlaybackState(
                        is_playing=True,
                        title="I Am Me Once More",
                        artist="Zee Avi",
                        duration_sec=208.0,
                        elapsed_sec=80.0,
                    )
                )
            else:
                rt.state.set_media(MediaPlaybackState())

            # thinking (waiting-model) with empty recent_activity differs from idle fallback
            st_wm = AiContextState(
                conversation_id="c-wm",
                repo_label="turing-screen-mcp · main",
                model_badge="Orch·Neon",
                used_tokens=120_000,
                max_tokens=512_000,
                used_percent=23.4,
                turn_count=4,
                step_count=30,
                tool_count=12,
                llm_ms=40_000.0,
                tool_ms=8_000.0,
                status="running",
                phase="thinking",
                phase_detail="waiting-model",
                elapsed_ms=15_000.0,
                phase_elapsed_ms=4_000.0,
                tasks_stale=True,
                recent_activity=[],
            )
            rt.state.set_ai_context(st_wm)
            im_wm = renderer.render(rt.state, now=now)
            assert im_wm.size == (width, height)

            # thinking with completed history keeps live highlight row
            st_th = AiContextState(
                conversation_id="c-th",
                repo_label="turing-screen-mcp · main",
                model_badge="Orch·Neon",
                used_tokens=430_000,
                max_tokens=512_000,
                used_percent=84.0,
                latest_tps=190.0,
                turn_count=5,
                step_count=35,
                tool_count=15,
                llm_ms=60_000.0,
                tool_ms=10_000.0,
                status="running",
                phase="thinking",
                phase_detail="thinking",
                elapsed_ms=45_000.0,
                phase_elapsed_ms=28_000.0,
                tasks_stale=True,
                recent_activity=[
                    AiActivityItem("研读 engine.py", "", "complete", 30.0),
                    AiActivityItem("修改 app.py", "", "complete", 50.0),
                ],
            )
            rt.state.set_ai_context(st_th)
            im_th = renderer.render(rt.state, now=now)
            assert im_th.size == (width, height)
            assert im_th.tobytes() != im_wm.tobytes()

            # tool with 4 items where running is item 0 + recorded + failed
            st_tool = AiContextState(
                conversation_id="c-tool",
                repo_label="turing-screen-mcp · main",
                model_badge="Orch·Neon",
                used_tokens=200_000,
                max_tokens=512_000,
                used_percent=39.1,
                latest_tps=245.0,
                turn_count=6,
                step_count=42,
                tool_count=19,
                llm_ms=68_000.0,
                tool_ms=14_000.0,
                status="running",
                phase="tool",
                phase_detail="检索 hud_home_dismissed",
                elapsed_ms=30_000.0,
                phase_elapsed_ms=2_500.0,
                tasks_stale=True,
                recent_activity=[
                    AiActivityItem("检索 hud_home_dismissed", "", "running", None),
                    AiActivityItem("研读 state.py", "", "complete", 20.0),
                    AiActivityItem("pytest -q", "", "failed", 1500.0),
                    AiActivityItem("修改 engine.py", "", "recorded", None),
                ],
            )
            rt.state.set_ai_context(st_tool)
            im_tool = renderer.render(rt.state, now=now)
            assert im_tool.size == (width, height)
            assert im_tool.tobytes() != im_th.tobytes()

            # Top accent stripe clearance rows (y=16, 17) remain card_bg
            for frame_im in (im_wm, im_th, im_tool):
                for cy in (16, 17):
                    assert all(frame_im.getpixel((cx, cy)) == card_bg for cx in range(22, width - 21))

            # AGY A2 stays strictly within sky-blue palette (zero DSH violet/indigo; slow thinking never turns amber)
            lower_y_end = height - (54 if with_music else 10)
            for frame_im in (im_th, im_tool):
                full_px = {frame_im.getpixel((x, y)) for x in range(width) for y in range(height)}
                assert (56, 189, 248) in full_px
                assert (167, 139, 250) not in full_px
                assert (124, 140, 255) not in full_px
                lower_px = {frame_im.getpixel((x, y)) for x in range(10, width - 10) for y in range(114, lower_y_end)}
                assert (251, 191, 36) not in lower_px

    # Verify waiting-model / thinking / tool phase title helpers emit clean Chinese text
    renderer = PageRenderer(load_config(DEFAULT_CONFIG_PATH))
    assert renderer._format_ai_phase_title(
        AiContextState(phase="thinking", phase_detail="waiting-model")
    ) == "等待模型响应"
    assert renderer._format_ai_phase_title(
        AiContextState(phase="thinking", phase_detail="thinking")
    ) == "深度思考中"
    assert renderer._format_ai_phase_title(
        AiContextState(phase="tool", phase_detail="研读 engine.py")
    ) == "研读 engine.py"
    assert "当前阶段" not in renderer._format_ai_phase_title(
        AiContextState(phase="tool", phase_detail="pytest -q")
    )


def test_a1_d2_aligned_cockpit_for_agy_and_codex():
    from turing_screen.collectors.codex_context import CodexSessionFolder

    payload = _sample_payload(status="complete", used_tokens=130_000)
    payload["telemetry"]["cacheReadTokens"] = 1_840_000
    payload["telemetry"]["tps"] = 194.6
    payload["telemetry"]["stepCount"] = 42
    payload["telemetry"]["modelTimeMs"] = 68_400.0
    payload["telemetry"]["toolTimeMs"] = 14_200.0
    agy_ctx = parse_session_payload(payload, updated_at=100.0)
    assert agy_ctx.total_cache_read_tokens == 1_840_000
    assert agy_ctx.avg_tps == 194.6

    folder = CodexSessionFolder(fallback_id="cdx-cache")
    folder.feed_record(
        {
            "timestamp": "2026-12-22T10:00:00Z",
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "model_context_window": 400_000,
                    "last_token_usage": {
                        "input_tokens": 50_000,
                        "cached_input_tokens": 40_000,
                        "output_tokens": 2_000,
                        "total_tokens": 52_000,
                    },
                },
            },
        }
    )
    cdx_snap = folder.build_snapshot()
    assert cdx_snap.total_cache_read_tokens == 40_000

    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.ai_hud.enabled = True
    cfg.ai_hud.auto_switch = True
    cfg.codex_hud.enabled = True
    cfg.codex_hud.auto_switch = True
    card_bg = parse_color(cfg.theme.card_bg)
    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_ai_hud=False,
    )
    rt.state.ai_auto_active = True
    rt.state.codex_auto_active = True
    now = datetime(2026, 12, 22, 19, 10, 0)

    cdx_full = AiContextState(
        conversation_id="cdx-1",
        repo_label="turing-screen-mcp · main",
        model_badge="GPT-6.2 Sol",
        used_tokens=118_000,
        max_tokens=400_000,
        used_percent=29.5,
        categories=list(agy_ctx.categories),
        cache_hit_percent=92.4,
        latest_cache_hit_percent=94.0,
        total_cache_read_tokens=980_000,
        thinking_ratio_percent=18.0,
        request_count=24,
        tool_count=15,
        turn_count=4,
        compaction_count=1,
        llm_ms=42_000.0,
        tool_ms=12_000.0,
        status="complete",
        source="codex",
    )

    for orientation in (Orientation.LANDSCAPE, Orientation.PORTRAIT):
        cfg.display.orientation = orientation
        renderer = PageRenderer(cfg)
        width, height = orientation.dimensions
        for with_music in (False, True):
            if with_music:
                rt.state.set_media(
                    MediaPlaybackState(
                        is_playing=True,
                        title="I Am Me Once More",
                        artist="Zee Avi",
                        duration_sec=208.0,
                        elapsed_sec=80.0,
                    )
                )
            else:
                rt.state.set_media(MediaPlaybackState())

            # Normal, high-context warn, unknown-capacity, collector-disconnected
            rt.state.ai_collector_ok = True
            rt.state.set_ai_context(agy_ctx)
            im_agy = renderer._render_ai_a1_context(agy_ctx, rt.state, width, height, source="agy")
            assert im_agy.size == (width, height)

            rt.state.set_codex_context(cdx_full)
            im_cdx = renderer._render_ai_a1_context(cdx_full, rt.state, width, height, source="codex")
            assert im_cdx.size == (width, height)

            p_warn = _sample_payload(status="complete", used_tokens=440_000)
            p_warn["telemetry"]["cacheReadTokens"] = 2_200_000
            im_warn = renderer._render_ai_a1_context(parse_session_payload(p_warn), rt.state, width, height, source="agy")
            assert im_warn.size == (width, height)

            p_unk = _sample_payload(status="complete", used_tokens=80_000)
            p_unk["contextWindow"]["maxTokens"] = None
            p_unk["contextWindow"]["usedPercent"] = None
            im_unk = renderer._render_ai_a1_context(parse_session_payload(p_unk), rt.state, width, height, source="agy")
            assert im_unk.size == (width, height)

            rt.state.ai_collector_ok = False
            im_err = renderer._render_ai_a1_context(agy_ctx, rt.state, width, height, source="agy")
            assert im_err.size == (width, height)
            rt.state.ai_collector_ok = True

            for frame_im in (im_agy, im_cdx, im_warn, im_unk):
                for cy in (16, 17):
                    assert all(frame_im.getpixel((cx, cy)) == card_bg for cx in range(22, width - 21))
            # Solid danger pill ("采集中断") is 24px tall centered at cy=29 (y=17..41), so y=16 stays card_bg
            assert all(im_err.getpixel((cx, 16)) == card_bg for cx in range(22, width - 21))

            if orientation == Orientation.LANDSCAPE and not with_music:
                agy_top = {im_agy.getpixel((x, y)) for x in range(10, width - 10) for y in range(10, 166)}
                assert (56, 189, 248) in agy_top   # #38BDF8 AGY LLM/brand
                assert (186, 230, 253) in agy_top  # #BAE6FD AGY tool split
                assert (124, 140, 255) not in agy_top  # zero DSH indigo
                assert (45, 212, 191) not in agy_top   # zero DSH teal

                cdx_top = {im_cdx.getpixel((x, y)) for x in range(10, width - 10) for y in range(10, 166)}
                assert (226, 232, 240) in cdx_top  # #E2E8F0 CDX LLM/brand
                assert (100, 116, 139) in cdx_top  # #64748B CDX tool split
                assert (56, 189, 248) not in cdx_top   # zero AGY sky blue
                assert (124, 140, 255) not in cdx_top  # zero DSH indigo
                assert (45, 212, 191) not in cdx_top   # zero DSH teal

            # Cache drop frame renders cleanly with danger red
            p_drop = _sample_payload(status="complete", used_tokens=150_000)
            p_drop["latestRequestCacheHitPercent"] = 12.0
            im_drop = renderer._render_ai_a1_context(parse_session_payload(p_drop), rt.state, width, height, source="agy")
            assert im_drop.size == (width, height)
