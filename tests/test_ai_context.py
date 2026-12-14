"""Tests for zero-token AI HUD collector, state machine, rendering, HTTP API, and MCP integration."""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
import os
import subprocess
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
import httpx
from PIL import Image, ImageDraw

from turing_screen.app import DisplayRuntime
from turing_screen.collectors.ai_context import (
    AiContextCollector,
    aggregate_context_categories,
    format_model_badge,
    parse_session_payload,
)
from turing_screen.mcp_server import HttpApiBackend, LocalRuntimeBackend, create_mcp_server
from turing_screen.preview import create_app
from turing_screen.renderer import PageRenderer, load_config
from turing_screen.renderer.config import DEFAULT_CONFIG_PATH, PageConfig
from turing_screen.renderer.widgets import draw_sparkline, parse_color
from turing_screen.state import (
    AiActivityItem,
    AiContextCategory,
    AiContextState,
    AiTaskItem,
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
    assert default_cfg.ai_hud.idle_return_sec == 90.0
    assert default_cfg.ai_hud.long_task_notify_sec == 30.0
    assert default_cfg.ai_hud.cache_warn_threshold == 40.0
    assert default_cfg.ai_hud.context_warn_threshold == 80.0
    assert default_cfg.ai_hud.alert_on_waiting is True
    assert default_cfg.ai_hud.alert_on_retrying is True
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
  long_task_notify_sec: 20.0
  cache_warn_threshold: 35.0
  context_warn_threshold: 75.0
  alert_on_waiting: false
  alert_on_retrying: false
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
    assert cfg.ai_hud.long_task_notify_sec == 20.0
    assert cfg.ai_hud.cache_warn_threshold == 35.0
    assert cfg.ai_hud.context_warn_threshold == 75.0
    assert cfg.ai_hud.alert_on_waiting is False
    assert cfg.ai_hud.alert_on_retrying is False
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

    # Verify 4 fixed Chinese buckets, free skipped, descending sort
    assert [c.label for c in ctx.categories] == ["对话消息", "工具与 MCP", "系统与规则", "技能与插件"]
    assert [c.tokens for c in ctx.categories] == [103_000, 11_600, 7_900, 7_100]
    assert [c.color for c in ctx.categories] == ["#34D399", "#A78BFA", "#38BDF8", "#FBBF24"]

    # Free entries by key/label without tone should also be skipped
    buckets = aggregate_context_categories(
        [
            {"label": "free", "tokens": 999_999},
            {"key": "free", "label": "Remaining", "tokens": 999_999},
            {"label": "Custom Tool", "tokens": 1_000, "tone": "active"},
        ],
        max_tokens=10_000,
        used_tokens=1_000,
    )
    assert sum(b.tokens for b in buckets) == 1_000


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

    # AI finishes (long task pops 5s task_done notice; clearing it reveals A1 with mini music bar)
    mock_ai.poll.return_value = parse_session_payload(_sample_payload(status="complete"), updated_at=110.0)
    assert rt.poll_ai_context_once(now_mono=110.0) is True
    assert isinstance(rt.state.get_active_overlay(), NoticeOverlay)
    rt.clear_overlay()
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

    # After idle_return_sec (90s) with no updates, AI auto-switch releases back to full-cover now_playing
    mock_ai.poll.return_value = None
    assert rt.poll_ai_context_once(now_mono=201.0) is True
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

    # 4. Short task (< 30s) does NOT trigger task_done, long task (>= 30s) on same conv DOES trigger 5s green notice
    p_short_done = _sample_payload(status="complete")
    p_short_done["progress"]["elapsedMs"] = 12_000
    mock_ai.poll.return_value = parse_session_payload(p_short_done)
    rt.poll_ai_context_once(now_mono=46.0)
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
    assert st2["ai_auto_suppressed"] is True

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
    assert rt.state.ai_auto_suppressed is True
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

    # Verify crisp vector checkmark pixels exist for completed step 0 at cx=37, cy=112 in Demo 3
    ok_rgb = parse_color(cfg.theme.ok)
    check_patch = [img3.getpixel((x, y)) for x in range(32, 43) for y in range(107, 118)]
    assert ok_rgb in check_patch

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

    # 2. Verify #EF4444 red mini music bar pixels appear in y=274..310 when music is playing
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
    assert (239, 68, 68) in music_band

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
