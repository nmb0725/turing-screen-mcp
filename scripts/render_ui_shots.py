"""Render 480x320 mockup frames (效果图) of every feature page/view for local preview.

All frames come from the production ``PageRenderer`` with deterministic demo data, so the
images always match the shipped UI. Output lands in ``docs/images/mockups/`` (git-ignored:
these are local preview artifacts and must not be committed). Re-run after any UI change::

    python scripts/render_ui_shots.py                # all shots + contact sheets
    python scripts/render_ui_shots.py --list         # list available shot ids
    python scripts/render_ui_shots.py --only desk_home,night_clock
    python scripts/render_ui_shots.py --out /tmp/shots --no-gallery
"""

from __future__ import annotations

import argparse
import math
import random
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw

REPO_ROOT = Path(__file__).resolve().parents[1]
for _candidate in (REPO_ROOT / "src", REPO_ROOT):
    if str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

from turing_screen.collectors.ai_context import parse_session_payload  # noqa: E402
from turing_screen.renderer import PageRenderer, get_font, load_config  # noqa: E402
from turing_screen.renderer.config import DEFAULT_CONFIG_PATH  # noqa: E402
from turing_screen.state import (  # noqa: E402
    AiActivityItem,
    AiContextCategory,
    AiContextState,
    AiTaskItem,
    AppState,
    CardItem,
    ChartSeries,
    DshContextState,
    DshJobItem,
    DshStepItem,
    DshWaitingInfo,
    HomeEvent,
    MediaPlaybackState,
    SystemMetrics,
    WeatherForecastDay,
)

# Fixed wall-clock timestamps keep every re-render byte-stable.
NOW = datetime(2026, 12, 20, 18, 40, 5)
NIGHT_NOW = datetime(2026, 12, 20, 23, 42, 0)
NOW_TS = NOW.timestamp()

DARK_BG = "#0B0F1A"
LABEL_FG = "#E2E8F0"
SUB_FG = "#7C8CA8"


# --------------------------------------------------------------------------- helpers
def _demo_config():
    """Default shipped config with both session HUDs allowed to take over page 1."""
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.ai_hud.enabled = True
    cfg.ai_hud.auto_switch = True
    cfg.codex_hud.enabled = True
    cfg.codex_hud.auto_switch = True
    cfg.dsh_hud.enabled = True
    cfg.dsh_hud.auto_switch = True
    cfg.media.auto_switch = True
    return cfg


def _demo_state(cfg, *, page_id: str | None = None) -> AppState:
    state = AppState(
        page_ids=[p.id for p in cfg.pages],
        active_page_id=page_id or cfg.pages[0].id,
        brightness=cfg.display.brightness,
        demo_sensors=dict(cfg.demo_sensors),
        chart_theme=cfg.theme.chart_theme,
    )
    state.update_system(
        SystemMetrics(
            hostname="mac-mini",
            platform_name="macOS",
            cpu_percent=24.0,
            mem_percent=58.0,
            mem_used_gb=9.3,
            mem_total_gb=16.0,
            disk_percent=36.0,
            disk_used_gb=180.0,
            disk_total_gb=500.0,
            net_up_kbps=124.5,
            net_down_kbps=2560.0,
            uptime_text="3d 4h",
        )
    )
    state.ha_connected = True
    state.set_weather_forecast(
        [
            WeatherForecastDay("今天", "多云", 9.0, 15.0),
            WeatherForecastDay("明天", "晴", 7.0, 16.0),
            WeatherForecastDay("后天", "小雨", 8.0, 12.0),
        ]
    )
    return state


def _live_sensors(state: AppState) -> None:
    """Sensor snapshot with a running washer, an active fan and a fresh door event."""
    state.set_sensor("washer_left", "剩 18")
    state.set_sensor("rack_fan", "off")
    state.set_sensor("soup_cooker", "off")
    state.set_sensor("door_motion_time", "18:12")
    state.set_sensor("drybox_hum", "52.2")
    state.set_sensor("kids_temp", "21.5")
    state.set_sensor("pi_temp", "47.7")
    state.set_sensor("gcp_remain", "502.8")


def _home_events(state: AppState) -> None:
    state.set_recent_events(
        [
            HomeEvent(NOW_TS - 120, "门前摄像头 · 检测到移动", "已抓拍 3 张", "warn", "event.motion"),
            HomeEvent(NOW_TS - 780, "洗衣机 · 洗涤中", "剩余 18 分钟", "info", "sensor.washer"),
            HomeEvent(NOW_TS - 1_500, "弱电箱风扇 · 已开启", "机柜温度 20.3°C", "ok", "switch.rack_fan"),
            HomeEvent(NOW_TS - 3_300, "电热毯 · 已开启", "定时 22:00 关闭", "info", "switch.blanket"),
            HomeEvent(NOW_TS - 6_600, "酒柜 · 温度已回稳", "上层 12.0°C", "muted", "sensor.wine"),
        ]
    )


def _artwork() -> Image.Image:
    """Synthetic retro-sunset album cover so the gallery ships license-free artwork."""
    size = 164
    img = Image.new("RGB", (size, size))
    px = img.load()
    top, bottom = (38, 24, 74), (246, 124, 60)
    for y in range(size):
        ratio = y / (size - 1)
        row = tuple(int(top[c] + (bottom[c] - top[c]) * ratio) for c in range(3))
        for x in range(size):
            px[x, y] = row
    draw = ImageDraw.Draw(img)
    cx, cy, r = size // 2, int(size * 0.46), 40
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(255, 214, 132))
    for i, band in enumerate(range(cy - 6, cy + r + 2, 7)):
        draw.rectangle((cx - r - 4, band + i, cx + r + 4, band + i + 2), fill=(30, 18, 56))
    draw.rectangle((0, int(size * 0.72), size, size), fill=(26, 16, 48))
    for i, (px0, py0, px1, py1) in enumerate(
        ((-18, size, 62, int(size * 0.74)), (48, size, 128, int(size * 0.70)), (104, size, 186, int(size * 0.76)))
    ):
        draw.polygon([(px0, py0), ((px0 + px1) // 2, py1), (px1, py1 + 40)], fill=(16, 10, 34 + i * 4))
    return img


def _media(*, playing: bool = True, with_artwork: bool = False) -> MediaPlaybackState:
    return MediaPlaybackState(
        is_playing=playing,
        title="夜曲",
        artist="周杰伦",
        album="依然范特西",
        source="系统媒体",
        duration_sec=226.0,
        elapsed_sec=96.0,
        sampled_at=time.time(),
        artwork=_artwork() if with_artwork else None,
    )


def _series(label: str, unit: str, color: str, base: float, amp: float, *, seed: int, decimals: int = 1,
            span: float | None = None) -> ChartSeries:
    rng = random.Random(seed)
    points: list[tuple[float, float]] = []
    steps = 49
    for i in range(steps):
        ratio = i / (steps - 1)
        wave = math.sin(ratio * math.pi * 2.1 + seed) * amp * 0.6 + math.sin(ratio * math.pi * 5.3 + seed) * amp * 0.25
        points.append((NOW_TS - (steps - 1 - i) * 1800.0, round(base + wave + rng.uniform(-amp * 0.1, amp * 0.1), 2)))
    return ChartSeries(label=label, unit=unit, color=color, points=points, decimals=decimals, min_span=span)


def _agy_payload(*, status: str = "complete", used_tokens: int = 130_000, max_tokens: int = 512_000) -> dict:
    """Sample ``parseSessionData`` payload (same shape as the Antigravity powertools parser)."""
    return {
        "conversationId": "conv-1234",
        "modelName": "G4 Neon (High)",
        "latestResponseModel": "g4-neon",
        "workspaceDetails": {"name": "turing-screen-mcp", "recordedBranch": "main"},
        "contextWindow": {
            "usedTokens": used_tokens,
            "maxTokens": max_tokens,
            "usedPercent": round(used_tokens / max_tokens * 100.0, 1),
            "categories": [
                {"key": "c0", "label": "Chat Messages", "tokens": int(used_tokens * 0.55), "tone": "active"},
                {"key": "c1", "label": "Tools", "tokens": 9_600, "tone": "active"},
                {"key": "c2", "label": "Mcp Tools", "tokens": 2_000, "tone": "active"},
                {"key": "c3", "label": "System Prompt", "tokens": 4_900, "tone": "active"},
                {"key": "c4", "label": "Rules", "tokens": 3_000, "tone": "active"},
                {"key": "c5", "label": "Skills", "tokens": 3_100, "tone": "active"},
                {"key": "c6", "label": "Subagents", "tokens": 2_200, "tone": "active"},
                {"key": "c7", "label": "Plugins", "tokens": 1_200, "tone": "active"},
                {"key": "free", "label": "剩余空间", "tokens": max_tokens - used_tokens, "tone": "free"},
            ],
        },
        "telemetry": {
            "turnCount": 6,
            "stepCount": 42,
            "requestCount": 39,
            "toolCount": 19,
            "modelTimeMs": 68_400,
            "toolTimeMs": 14_200,
            "latestTps": 202.4,
            "tps": 194.6,
            "avgTtftMs": 4700,
            "cacheHitPercent": 86.7,
            "cacheReadTokens": 1_840_000,
            "thinkingTokens": 2300,
            "outputTokens": 7700,
        },
        "latestRequestCacheHitPercent": 88.1,
        "contextHistory": [18_000, 24_000, 39_000, 62_000, 95_000, 130_000],
        "progress": {
            "status": status,
            "phase": "tool" if status == "running" else "",
            "phaseDetail": "run_command" if status == "running" else "",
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
                {"label": "widgets.py", "detail": "/repo/src/turing_screen/renderer/widgets.py", "groupKey": "reads", "status": "complete", "durationMs": 20},
                {"label": "mcp_agy-fast_fast_batch_search", "detail": '{"toolSummary":"检索 app.py 引用"}', "groupKey": "searches", "status": "complete", "durationMs": 45},
                {"label": "engine.py", "detail": "/repo/src/turing_screen/renderer/engine.py", "groupKey": "edits", "status": "complete", "durationMs": 130},
                {"label": "运行单元测试", "detail": "pytest -q", "groupKey": "commands", "status": "running", "durationMs": None},
            ],
            "retryCount": 0,
            "retrySummary": None,
            "silentMs": None,
            "title": "实现 AI HUD 功能",
        },
    }


def _set_agy(state: AppState, payload: dict, *, active: bool = True) -> None:
    state.set_ai_context(parse_session_payload(payload), updated_at=time.time())
    state.ai_auto_active = active


def _cdx_a2_steps() -> AiContextState:
    """Running Codex session with an unexpired task checklist (A2 steps template)."""
    return AiContextState(
        conversation_id="cdx-a2-steps",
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
        elapsed_ms=64_200.0,
        phase_elapsed_ms=3_400.0,
        status="running",
        phase="tool",
        phase_detail="修改 codex_context.py +8",
        tasks=[
            AiTaskItem("1. 研读 context-readers.ts 并行读取逻辑", "complete"),
            AiTaskItem("2. 修改 codex_context.py 摘要与耗时统计", "complete"),
            AiTaskItem("3. 补充 pytest 用例并校验退出码标红", "running"),
            AiTaskItem("4. 运行 ruff 与全量回归测试", "pending"),
            AiTaskItem("5. 整理变更摘要并提交推送", "pending"),
        ],
        completed=2,
        total=5,
        percent=40.0,
        source="codex",
    )


def _cdx_a2_activity() -> AiContextState:
    """Running Codex session without tasks: recent tool cockpit with silver brand accents."""
    return AiContextState(
        conversation_id="cdx-a2-activity",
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
        elapsed_ms=64_200.0,
        phase_elapsed_ms=3_400.0,
        status="running",
        phase="tool",
        phase_detail="pytest tests/test_codex_context.py -q",
        recent_activity=[
            AiActivityItem("研读 src/context-readers.ts 1–120", "", "complete", 420.0),
            AiActivityItem("修改 codex_context.py +8", "", "complete", 1_240.0),
            AiActivityItem("exit 2 · ruff check src", "", "failed", 1_840.0),
            AiActivityItem("pytest tests/test_codex_context.py -q", "", "running", None),
        ],
        source="codex",
    )


def _set_cdx(state: AppState, ctx: AiContextState, *, active: bool = True) -> None:
    state.set_codex_context(ctx, updated_at=time.time())
    state.codex_auto_active = active


_DSH_CATS = [
    AiContextCategory("工具定义", 21_400, 2.0, "#14B8A6"),
    AiContextCategory("工具输出", 18_900, 1.8, "#5EEAD4"),
    AiContextCategory("对话消息", 7_100, 0.7, "#A5B4FC"),
    AiContextCategory("系统指令", 1_500, 0.1, "#6366F1"),
]


def _dsh_d1() -> DshContextState:
    return DshContextState(
        session_id="s-d1",
        repo_label="turing-screen-mcp · main",
        model_badge="qw38 本地",
        is_local_model=True,
        sandbox_mode="danger-full-access",
        approval_policy="never",
        used_tokens=48_808,
        max_tokens=1_048_576,
        used_percent=4.7,
        categories=list(_DSH_CATS),
        latest_tps=116.1,
        turn_count=3,
        step_count=15,
        current_step=15,
        tool_count=16,
        llm_ms=69_024.0,
        tool_ms=3_032.0,
        elapsed_ms=72_000,
        phase_elapsed_ms=6_000,
        status="running",
        phase="tool",
        phase_detail="pytest -v",
        concurrent_running_sessions=2,
        active_jobs=[
            DshJobItem("job-7", kind="bash", label="pytest -v", status="running", started_at_ms=0),
        ],
        recent_jobs=[
            DshJobItem("job-5", kind="bash", label="ruff check src", status="failed", exit_code=2,
                       duration_ms=1_240.0),
            DshJobItem("job-6", kind="bash", label="pytest tests/test_dsh_context.py", status="completed",
                       exit_code=0, duration_ms=8_420.0),
        ],
        recent_activity=[
            AiActivityItem("edit", "renderer/engine.py", "complete", 12.0),
            AiActivityItem("bash", "ruff check src [exit 2]", "failed", 1_240.0),
            AiActivityItem("bash", "pytest -v", "running", 6_000.0),
        ],
        recent_steps=[
            DshStepItem(13, "修改 engine.py", "complete", "complete", 2_100.0, 1),
            DshStepItem(14, "exit 2 · ruff check src", "failed", "failed", 1_840.0, 1, "[exit 2]"),
            DshStepItem(15, "pytest -v", "running", "tool", 6_000.0, 1),
        ],
    )


def _dsh_d2() -> DshContextState:
    return DshContextState(
        session_id="s-d2",
        repo_label="turing-screen-mcp · main",
        model_badge="qw38 本地",
        is_local_model=True,
        used_tokens=48_808,
        max_tokens=1_048_576,
        used_percent=4.7,
        categories=list(_DSH_CATS),
        cache_hit_percent=95.2,
        total_cache_read_tokens=563_822,
        latest_tps=116.1,
        avg_ttft_ms=1_380.3,
        thinking_ratio_percent=87.2,
        llm_ms=69_024.0,
        tool_ms=3_032.0,
        turn_count=3,
        step_count=15,
        tool_count=16,
        elapsed_ms=72_000,
        status="complete",
        context_history=[43_540, 46_200, 46_900, 47_450, 48_110, 48_808],
        compaction_count=1,
    )


def _dsh_d3() -> DshContextState:
    return DshContextState(
        session_id="s-d3",
        repo_label="turing-screen-mcp · main",
        model_badge="qw38 本地",
        is_local_model=True,
        status="running",
        phase="waiting",
        phase_detail="bash",
        phase_elapsed_ms=48_000,
        waiting=DshWaitingInfo(
            kind="approval",
            tool_name="bash",
            reason="将执行 `git push origin main`，推送 3 个提交到远端仓库。",
            since_ms=int(NOW_TS * 1000) - 48_000,
        ),
        used_tokens=52_100,
        max_tokens=1_048_576,
        used_percent=5.0,
        categories=list(_DSH_CATS),
        turn_count=3,
        step_count=16,
        current_step=16,
    )


def _set_dsh(state: AppState, ctx: DshContextState, *, active: bool = True) -> None:
    state.set_dsh_context(ctx, updated_at=time.time())
    state.dsh_auto_active = active


def _camera_frame() -> Image.Image:
    """Flat-illustration stand-in for an HA camera snapshot (no real footage in docs)."""
    w, h = 640, 360
    img = Image.new("RGB", (w, h), (26, 32, 46))
    draw = ImageDraw.Draw(img)
    for y in range(h):  # night sky gradient
        ratio = y / (h - 1)
        draw.line(
            (0, y, w, y),
            fill=(int(14 + 26 * ratio), int(20 + 36 * ratio), int(32 + 52 * ratio)),
        )
    draw.rectangle((0, 214, w, h), fill=(38, 44, 58))  # ground
    draw.polygon([(392, 96), (556, 96), (556, 236), (392, 236)], fill=(52, 60, 78))  # house wall
    draw.polygon([(376, 100), (474, 44), (572, 100)], fill=(66, 76, 96))  # roof
    draw.rectangle((430, 148, 486, 236), fill=(246, 197, 92))  # lit door
    draw.rectangle((500, 150, 540, 190), fill=(120, 160, 190))  # window
    draw.rectangle((120, 150, 150, 236), fill=(30, 36, 48))  # pole
    draw.ellipse((106, 132, 164, 156), fill=(250, 226, 150))  # street lamp
    draw.ellipse((196, 176, 268, 300), fill=(46, 54, 70))  # person silhouette
    draw.ellipse((210, 156, 254, 200), fill=(46, 54, 70))
    draw.rectangle((186, 146, 278, 306), outline=(251, 191, 36), width=3)  # motion box
    draw.text((190, 124), "行人 0.93", font=get_font(18, bold=True), fill=(251, 191, 36))
    draw.text((14, 14), "前门摄像机 2026-12-20 18:39:58", font=get_font(16, bold=True), fill=(226, 232, 240))
    draw.text((14, 328), "示例抓拍画面", font=get_font(14), fill=(148, 163, 184))
    return img


# --------------------------------------------------------------------------- shot definitions
@dataclass
class Shot:
    """One renderable mockup frame."""

    key: str
    filename: str
    title: str
    subtitle: str
    group: str
    builder: object
    now: datetime = field(default_factory=lambda: NOW)


def _shot_desk_home(cfg, renderer):
    state = _demo_state(cfg)
    _live_sensors(state)
    _home_events(state)
    return renderer.render(state, now=NOW)


def _shot_desk_home_alerts(cfg, renderer):
    """Bottom smart bar fully packed: washer pill + switch chips + backfilled env zones."""
    state = _demo_state(cfg)
    _live_sensors(state)
    state.set_sensor("rack_fan", "on")
    state.set_sensor("soup_cooker", "on")
    _home_events(state)
    return renderer.render(state, now=NOW)


def _shot_desk_home_music(cfg, renderer):
    state = _demo_state(cfg)
    _live_sensors(state)
    _home_events(state)
    state.set_media(_media(with_artwork=True))
    state.media_auto_active = True
    return renderer.render(state, now=NOW)


def _shot_event_feed(cfg, renderer):
    state = _demo_state(cfg)
    _live_sensors(state)
    _home_events(state)
    state.set_page("event_feed")
    return renderer.render(state, now=NOW)


def _shot_now_playing(cfg, renderer):
    state = _demo_state(cfg)
    state.set_media(_media(with_artwork=True))
    state.set_page("now_playing")
    return renderer.render(state, now=NOW)


def _shot_night_clock(cfg, renderer):
    state = _demo_state(cfg)
    state.set_page("night_clock")
    return renderer.render(state, now=NIGHT_NOW)


def _shot_chart_phosphor(cfg, renderer):
    state = _demo_state(cfg)
    state.show_chart(
        "机柜 · 近24h温湿度",
        [
            _series("温度", "°C", "#38BDF8", 21.6, 2.4, seed=3, span=5.0),
            _series("湿度", "%", "#2DD4BF", 51.0, 5.0, seed=7, decimals=0, span=14.0),
        ],
        start_ts=NOW_TS - 24 * 3600,
        end_ts=NOW_TS,
        hours=24.0,
        footer="来源: Home Assistant · sensor.rack_temp / drybox_hum · 30min 采样",
        status_badge="风扇:关",
        theme="phosphor",
        duration_sec=24.0,
    )
    return renderer.render(state, now=NOW)


def _shot_chart_inverted(cfg, renderer):
    state = _demo_state(cfg)
    state.show_chart(
        "恒温柜 · 近24h三区温度",
        [
            _series("上层", "°C", "#0369A1", 11.2, 0.9, seed=11, span=2.6),
            _series("中层", "°C", "#0F766E", 13.3, 0.8, seed=5, span=2.6),
            _series("底层", "°C", "#6D28D9", 16.6, 1.1, seed=2, span=2.6),
        ],
        start_ts=NOW_TS - 24 * 3600,
        end_ts=NOW_TS,
        hours=24.0,
        footer="来源: Home Assistant · /api/history/period · 3 曲线双 Y 轴",
        status_badge="恒温:开",
        theme="inverted",
        duration_sec=26.0,
    )
    return renderer.render(state, now=NOW)


def _shot_ai_context(cfg, renderer):
    state = _demo_state(cfg)
    _set_agy(state, _agy_payload(used_tokens=130_000))
    return renderer.render(state, now=NOW)


def _shot_ai_cache_warn(cfg, renderer):
    state = _demo_state(cfg)
    payload = _agy_payload(used_tokens=433_000)
    payload["latestRequestCacheHitPercent"] = 22.4
    payload["telemetry"]["cacheHitPercent"] = 71.2
    _set_agy(state, payload)
    return renderer.render(state, now=NOW)


def _shot_ai_steps(cfg, renderer):
    state = _demo_state(cfg)
    _set_agy(state, _agy_payload(status="running"))
    state.set_media(_media())
    state.media_auto_active = True
    return renderer.render(state, now=NOW)


def _shot_ai_activity(cfg, renderer):
    state = _demo_state(cfg)
    payload = _agy_payload(status="running")
    payload["progress"]["stale"] = True
    payload["progress"]["phase"] = "thinking"
    payload["progress"]["phaseDetail"] = ""
    payload["progress"]["phaseElapsedMs"] = 18_400
    _set_agy(state, payload)
    return renderer.render(state, now=NOW)


def _shot_cdx_steps(cfg, renderer):
    state = _demo_state(cfg)
    _set_cdx(state, _cdx_a2_steps())
    state.set_media(_media())
    state.media_auto_active = True
    return renderer.render(state, now=NOW)


def _shot_cdx_activity(cfg, renderer):
    state = _demo_state(cfg)
    _set_cdx(state, _cdx_a2_activity())
    return renderer.render(state, now=NOW)


def _shot_ai_waiting(cfg, renderer):
    state = _demo_state(cfg)
    _set_agy(state, _agy_payload(status="running"))
    state.show_notice(
        title="等待批准: run_command",
        body="pytest tests/ -q && git diff --stat\nAI 执行已暂停，等待你在桌面端点击允许或拒绝。",
        level="warn",
        duration_sec=120.0,
        source_badge="Antigravity",
        sub_tag="等待确认",
        right_value="18s",
        right_label="已等待",
        meta_text="项目: turing-screen-mcp · main · G4 Neon",
        show_progress_bar=False,
        notice_key="ai:waiting",
    )
    return renderer.render(state, now=NOW)


def _shot_ai_retry(cfg, renderer):
    state = _demo_state(cfg)
    _set_agy(state, _agy_payload(status="running"))
    state.show_notice(
        title="上游服务繁忙 (503)",
        body="模型请求遇到临时异常或限流，正在自动退避重试，无需手动干预。",
        level="alert",
        duration_sec=60.0,
        source_badge="重试 #3",
        sub_tag="异常监控",
        right_value="96s",
        right_label="静默",
        meta_text="项目: turing-screen-mcp · main · G4 Neon",
        show_progress_bar=False,
        notice_key="ai:retrying",
    )
    return renderer.render(state, now=NOW)


def _shot_ai_done(cfg, renderer):
    state = _demo_state(cfg)
    _set_agy(state, _agy_payload(used_tokens=130_000))
    state.show_notice(
        title="实现 AI HUD 功能",
        body="共完成 5/5 步 · 耗时 1m 46s · 调用工具 19 次\n当前上下文占用 25.4% (130.0K / 512K)",
        level="ok",
        duration_sec=5.0,
        source_badge="任务完成",
        sub_tag="turing-screen-mcp",
        right_value="5s",
        right_label="后恢复",
        meta_text="来源: parseSessionData · G4 Neon",
        notice_key="ai:task_done",
    )
    return renderer.render(state, now=NOW)


def _shot_ai_trends(cfg, renderer):
    state = _demo_state(cfg)
    state.show_ai_trends(
        model_badge="G4 Neon",
        request_count=39,
        elapsed_text="1m 46s",
        latest_tps=202.4,
        avg_ttft_sec=4.7,
        cache_hit_percent=86.7,
        thinking_percent=23.0,
        context_history=[18_000, 24_000, 39_000, 62_000, 95_000, 130_000],
        max_tokens=512_000,
        duration_sec=30.0,
    )
    return renderer.render(state, now=NOW)


def _shot_dsh_cockpit(cfg, renderer):
    state = _demo_state(cfg)
    _set_dsh(state, _dsh_d1())
    state.set_media(_media())
    state.media_auto_active = True
    return renderer.render(state, now=NOW)


def _shot_dsh_telemetry(cfg, renderer):
    state = _demo_state(cfg)
    _set_dsh(state, _dsh_d2())
    return renderer.render(state, now=NOW)


def _shot_dsh_alert(cfg, renderer):
    state = _demo_state(cfg)
    _set_dsh(state, _dsh_d3())
    state.show_notice(
        title="等待批准: bash",
        body="将执行 `git push origin main`，推送 3 个提交到远端仓库。",
        level="warn",
        duration_sec=120.0,
        source_badge="DSH",
        sub_tag="权限审批",
        right_value="48s",
        right_label="已等待",
        meta_text="项目: turing-screen-mcp · main · qw38 本地",
        show_progress_bar=False,
        notice_key="dsh:waiting",
    )
    return renderer.render(state, now=NOW)


def _shot_dsh_trends(cfg, renderer):
    state = _demo_state(cfg)
    state.show_dsh_trends(
        repo_label="turing-screen-mcp · main",
        model_badge="qw38 本地",
        is_local_model=True,
        turns_steps_badge="3 轮 15 步",
        compaction_count=1,
        elapsed_text="1m 12s",
        latest_tps=116.1,
        avg_ttft_sec=1.38,
        cache_hit_percent=95.2,
        thinking_percent=87.2,
        llm_ms=69_024.0,
        tool_ms=3_032.0,
        context_history=[43_540, 44_900, 46_200, 46_900, 47_450, 48_110, 48_808],
        max_tokens=1_048_576,
        duration_sec=10.0,
    )
    return renderer.render(state, now=NOW)


def _shot_dual_hud_wait(cfg, renderer):
    """AGY keeps the screen while a concurrent DSH session waits (6-layer arbitration)."""
    state = _demo_state(cfg)
    _set_agy(state, _agy_payload(status="running"))
    _set_dsh(state, _dsh_d3())
    return renderer.render(state, now=NOW)


def _shot_notice(cfg, renderer):
    state = _demo_state(cfg)
    state.show_notice(
        title="妈妈提醒你：记得收衣服",
        body="阳台晾了 2 小时，未来 30 分钟有阵雨。",
        level="info",
        duration_sec=10.0,
    )
    return renderer.render(state, now=NOW)


def _shot_card(cfg, renderer):
    state = _demo_state(cfg)
    _live_sensors(state)
    state.show_card(
        "今日家庭摘要",
        [
            CardItem("室外温度", "14.2", "°C", "#38BDF8"),
            CardItem("儿童房", "21.5 / 58%", "", "#34D399"),
            CardItem("洗衣机", "剩 18", "", "#38BDF8"),
            CardItem("弱电箱风扇", "运行中", "", "#34D399"),
            CardItem("GCP 余量", "502.8", "GB", "#38BDF8"),
            CardItem("机柜温度", "20.3", "°C", "#38BDF8"),
        ],
        chart_values=[19.4, 19.8, 20.1, 20.6, 21.2, 20.9, 20.3, 19.9, 20.3, 21.0, 20.7, 20.3],
        footer="由 MCP screen_show_card 推送 · 数据来自 Home Assistant",
        duration_sec=15.0,
    )
    return renderer.render(state, now=NOW)


def _shot_card_flat(cfg, renderer):
    state = _demo_state(cfg)
    _live_sensors(state)
    state.show_card(
        "酒柜恒温监测",
        [
            CardItem("酒柜温度", "20.0", "°C", "#38BDF8"),
            CardItem("室内湿度", "54.0", "%", "#34D399"),
        ],
        chart_values=[20.0, 20.04, 20.02, 20.05, 20.01, 20.03, 20.02, 20.04],
        footer="波动 < 0.2°C · 居中平线与「无明显变化」标注",
        duration_sec=15.0,
    )
    return renderer.render(state, now=NOW)


def _shot_camera(cfg, renderer):
    state = _demo_state(cfg)
    state.show_image(
        _camera_frame(),
        caption="门前摄像头 · 检测到移动",
        duration_sec=18.0,
        overlay_key="camera:xiaovv_front_door",
    )
    return renderer.render(state, now=NOW)


SHOTS: list[Shot] = [
    Shot("desk_home", "desk_home.png", "桌面主屏", "desk_home · 常驻第 1 屏", "core", _shot_desk_home),
    Shot("event_feed", "event_feed.png", "近期动态", "event_feed · 常驻第 2 屏", "core", _shot_event_feed),
    Shot("now_playing", "now_playing.png", "正在播放", "now_playing · 常驻第 3 屏", "core", _shot_now_playing),
    Shot("night_clock", "night_clock.png", "极简夜钟", "night_clock · 常驻第 4 屏", "core", _shot_night_clock),
    Shot("desk_home_alerts", "desk_home_alerts.png", "桌面主屏 · 设备胶囊", "desk_home 底部智能条满载（设备开关 + 环境回填）",
         "core", _shot_desk_home_alerts),
    Shot("desk_home_music", "desk_home_media.png", "桌面主屏 · 媒体接管", "desk_home + now_playing 自动插播", "core",
         _shot_desk_home_music),
    Shot("chart_phosphor", "chart_phosphor.png", "双 Y 轴曲线 · 磷绿", "插播层 chart_theme: phosphor", "core",
         _shot_chart_phosphor),
    Shot("chart_inverted", "chart_inverted.png", "三曲线 · 倒色亮底", "插播层 chart_theme: inverted", "core",
         _shot_chart_inverted),
    Shot("ai_context", "ai_hud_context.png", "AGY A1 · 上下文分布", "AI HUD · 本轮结束复盘", "hud", _shot_ai_context),
    Shot("ai_cache_warn", "ai_hud_cache_warn.png", "AGY A1 · 高占用预警", "AI HUD · 上下文 ≥80% / 缓存骤降", "hud",
         _shot_ai_cache_warn),
    Shot("ai_steps", "ai_hud_steps.png", "AGY A2 · 执行进度", "AI HUD · running + 步骤清单 + 迷你音乐条", "hud",
         _shot_ai_steps),
    Shot("ai_activity", "ai_hud_activity.png", "AGY A2 · 工具轨迹兜底", "AI HUD · running 且无步骤清单", "hud",
         _shot_ai_activity),
    Shot("cdx_steps", "cdx_steps.png", "CDX A2 · 执行进度", "Codex HUD · running + 步骤清单 + 迷你音乐条", "hud",
         _shot_cdx_steps),
    Shot("cdx_activity", "cdx_activity.png", "CDX A2 · 工具轨迹兜底", "Codex HUD · running 且无步骤清单 · 银白品牌", "hud",
         _shot_cdx_activity),
    Shot("ai_waiting", "ai_hud_waiting.png", "AGY A3 · 等待确认", "AI HUD Overlay · phase=waiting", "hud",
         _shot_ai_waiting),
    Shot("ai_retry", "ai_hud_retry.png", "AGY A3 · 异常重试", "AI HUD Overlay · retrying / 断流", "hud", _shot_ai_retry),
    Shot("ai_done", "ai_hud_done.png", "AGY A3 · 长任务完成", "AI HUD Overlay · 本轮完成反馈", "hud", _shot_ai_done),
    Shot("ai_trends", "ai_trends.png", "AGY 会话体检趋势", "按需插播 · Stream Deck / screen_show_ai_trends", "hud",
         _shot_ai_trends),
    Shot("dsh_cockpit", "dsh_cockpit.png", "DSH D1 · 执行态势", "DSH HUD · running 实时轨迹", "hud", _shot_dsh_cockpit),
    Shot("dsh_telemetry", "dsh_telemetry.png", "DSH D2 · 效率复盘", "DSH HUD · 非 running 上下文复盘", "hud",
         _shot_dsh_telemetry),
    Shot("dsh_alert", "dsh_alert.png", "DSH D3 · 人工卡点", "DSH Overlay · approval / 等你回答 / 计划评审", "hud",
         _shot_dsh_alert),
    Shot("dsh_trends", "dsh_trends.png", "DSH D4 · 会话体检", "DSH Overlay · 结束自动弹出或 /api/sd/dsh/trends", "hud",
         _shot_dsh_trends),
    Shot("dual_hud_wait", "dual_hud_wait.png", "双 HUD 协同仲裁", "AGY 优先占屏 + DSH 等待中胶囊提示", "hud",
         _shot_dual_hud_wait),
    Shot("notice", "notice.png", "远程通知卡片", "插播层 · /api/notify · MCP screen_notify", "overlay", _shot_notice),
    Shot("card", "card.png", "动态数据卡片", "插播层 · /api/card · MCP screen_show_card", "overlay", _shot_card),
    Shot("card_flat", "card_flat.png", "动态卡片 · 无明显变化", "插播层 · 波动 < 0.2 居中平线与无明显变化标注", "overlay",
         _shot_card_flat),
    Shot("camera", "camera_overlay.png", "摄像头抓拍插播", "插播层 · camera.auto_overlay / 门前镜头快捷键", "overlay",
         _shot_camera),
]

GALLERIES: dict[str, tuple[str, list[str], int]] = {
    "gallery.png": (
        "Turing 3.5 寸副屏 · 常驻页面与曲线插播",
        ["desk_home", "event_feed", "now_playing", "night_clock", "chart_phosphor", "chart_inverted"],
        3,
    ),
    "gallery_hud.png": (
        "AGY / CDX / DSH 三会话 HUD 全视图",
        [
            "ai_context", "ai_steps", "ai_activity", "ai_cache_warn", "cdx_steps", "cdx_activity",
            "ai_waiting", "ai_retry", "ai_done", "ai_trends",
            "dsh_cockpit", "dsh_telemetry", "dsh_alert", "dsh_trends",
        ],
        4,
    ),
    "gallery_overlay.png": (
        "通用插播层与双 HUD 协同",
        ["notice", "card", "camera", "dual_hud_wait", "desk_home_music", "desk_home_alerts"],
        3,
    ),
}


# --------------------------------------------------------------------------- contact sheet
def _contact_sheet(shots: list[tuple[Shot, Image.Image]], title: str, cols: int, out: Path) -> None:
    pad, label_h = 18, 62
    fw, fh = 480, 320
    scale = 1
    cell_w, cell_h = fw * scale + 2 * pad, label_h + fh * scale + 2 * pad
    rows = (len(shots) + cols - 1) // cols
    header_h = 64
    canvas = Image.new("RGB", (cols * cell_w, header_h + rows * cell_h), DARK_BG)
    draw = ImageDraw.Draw(canvas)

    draw.text((pad + 4, 20), title, font=get_font(24, bold=True), fill=LABEL_FG)
    draw.line((pad + 4, header_h - 12, canvas.width - pad - 4, header_h - 12), fill=(43, 55, 82), width=1)

    f_label = get_font(19, bold=True)
    f_caption = get_font(15)
    for idx, (shot, frame) in enumerate(shots):
        r, c = divmod(idx, cols)
        x0 = c * cell_w + pad
        y0 = header_h + r * cell_h + pad
        draw.text((x0, y0), shot.title, font=f_label, fill=LABEL_FG)
        draw.text((x0, y0 + 28), shot.subtitle, font=f_caption, fill=SUB_FG)
        img = frame if scale == 1 else frame.resize((fw * scale, fh * scale), Image.Resampling.LANCZOS)
        img_y = y0 + 52
        canvas.paste(img, (x0, img_y))
        draw.rounded_rectangle(
            (x0 - 1, img_y - 1, x0 + img.width, img_y + img.height),
            radius=8,
            outline=(43, 55, 82),
            width=1,
        )
    canvas.save(out, format="PNG", optimize=True)


def _write_manifest(shots: list[Shot], out_dir: Path) -> None:
    """Emit MANIFEST.md so the packaged folder explains every frame."""
    lines = [
        "# Turing 3.5 寸副屏 · 功能页面效果图清单",
        "",
        f"- 渲染方式：生产 `PageRenderer` + 固定演示数据（`scripts/render_ui_shots.py`），原生 `{480}×{320}` PNG",
        f"- 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "- 说明：本目录为本地预览产物，已在 `.gitignore` 中排除，请勿提交；界面改版后重跑脚本即可整体刷新。",
        "",
        "| 文件 | 页面 / 视图 | 触发方式 |",
        "| :--- | :--- | :--- |",
    ]
    for shot in shots:
        lines.append(f"| `{shot.filename}` | {shot.title} | {shot.subtitle} |")
    lines += ["", "## 拼图（便于对外发送）", "", "| 文件 | 内容 | 格数 |", "| :--- | :--- | :--- |"]
    for filename, (title, keys, _cols) in GALLERIES.items():
        lines.append(f"| `{filename}` | {title} | {len(keys)} |")
    known = {s.filename for s in shots} | set(GALLERIES)
    extras = sorted(p for p in out_dir.rglob("*.png") if p.name not in known)
    if extras:
        lines += [
            "",
            "## 附加实渲图（来自并行 AGY 会话的 1:1 真渲复核图）",
            "",
            "| 文件 | 说明 |",
            "| :--- | :--- |",
        ]
        for p in extras:
            rel = p.relative_to(out_dir)
            lines.append(f"| `{rel}` | 外部实渲复核图（DSH / AGY 真机会话数据） |")
    (out_dir / "MANIFEST.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- main
def main() -> int:
    parser = argparse.ArgumentParser(description="Render feature-page mockup frames (local preview only)")
    parser.add_argument(
        "--out",
        default=str(REPO_ROOT / "docs" / "images" / "mockups"),
        help="Output directory (git-ignored preview folder by default)",
    )
    parser.add_argument("--only", default=None, help="Comma-separated shot ids to render")
    parser.add_argument("--no-gallery", action="store_true", help="Skip contact sheets")
    parser.add_argument("--list", action="store_true", help="List shot ids and exit")
    args = parser.parse_args()

    if args.list:
        for shot in SHOTS:
            print(f"{shot.key:16s} {shot.filename:24s} {shot.title}  ({shot.subtitle})")
        return 0

    wanted = None if not args.only else {s.strip() for s in args.only.split(",") if s.strip()}
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    cfg = _demo_config()
    renderer = PageRenderer(cfg)

    produced: dict[str, Image.Image] = {}
    for shot in SHOTS:
        if wanted and shot.key not in wanted:
            continue
        frame = shot.builder(cfg, renderer)  # type: ignore[operator]
        if frame.size != (480, 320):
            raise SystemExit(f"{shot.key}: unexpected frame size {frame.size}")
        path = out_dir / shot.filename
        frame.save(path, format="PNG", optimize=True)
        produced[shot.key] = frame
        print(f"[ok] {shot.filename:24s} {shot.title}  ({shot.subtitle})")

    unknown = sorted(wanted - set(produced)) if wanted else []
    if unknown:
        raise SystemExit(f"unknown shot ids: {', '.join(unknown)}")

    if not args.no_gallery:
        for filename, (title, keys, cols) in GALLERIES.items():
            pairs = [(s, produced[s.key]) for s in SHOTS if s.key in keys and s.key in produced]
            if not pairs:
                continue
            if len(pairs) < len(keys):
                missing = sorted(set(keys) - {k for k, _ in pairs})
                print(f"[skip] {filename}: incomplete set, missing {', '.join(missing)}")
                continue
            _contact_sheet(pairs, title, cols, out_dir / filename)
            print(f"[ok] {filename:24s} {len(pairs)} 格拼图")

    if not wanted:
        _write_manifest(SHOTS, out_dir)
        print("[ok] MANIFEST.md              图片清单")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
