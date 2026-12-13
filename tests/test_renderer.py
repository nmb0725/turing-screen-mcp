"""Tests for declarative YAML config and multi-page PIL renderer."""

from datetime import datetime

import pytest
from PIL import Image

from turing_screen.framebuffer import DirtyRectTracker
from turing_screen.renderer import PageRenderer, load_config
from turing_screen.renderer.config import DEFAULT_CONFIG_PATH
from turing_screen.renderer.widgets import _compute_axis_bounds
from turing_screen.state import AppState, CardItem, ChartSeries, SystemMetrics


def _make_state() -> tuple:
    cfg = load_config(DEFAULT_CONFIG_PATH)
    state = AppState(
        page_ids=[p.id for p in cfg.pages],
        active_page_id=cfg.pages[0].id,
        brightness=cfg.display.brightness,
        demo_sensors=cfg.demo_sensors,
    )
    state.update_system(
        SystemMetrics(
            hostname="mac-mini",
            platform_name="macOS",
            cpu_percent=23.5,
            mem_percent=48.0,
            mem_used_gb=7.7,
            mem_total_gb=16.0,
            disk_percent=36.0,
            disk_used_gb=180.0,
            disk_total_gb=500.0,
            net_up_kbps=124.5,
            net_down_kbps=2560.0,
            uptime_text="3d 4h",
        )
    )
    return cfg, state


def test_load_default_config():
    cfg = load_config(DEFAULT_CONFIG_PATH)
    assert [p.id for p in cfg.pages] == ["overview", "homelab", "home_env", "night_clock"]
    assert cfg.demo_sensors["rack_temp"] == "20.3"
    assert cfg.display.port == "auto"
    assert cfg.display.transport == "auto"
    assert cfg.display.brightness == 50
    assert cfg.display.orientation.dimensions == (480, 320)


def test_render_all_pages_and_overlays():
    cfg, state = _make_state()
    renderer = PageRenderer(cfg)
    now = datetime(2026, 12, 13, 14, 30, 5)

    img_overview = renderer.render(state, now=now)
    assert img_overview.size == (480, 320)
    assert img_overview.mode == "RGB"

    state.set_page("homelab")
    img_homelab = renderer.render(state, now=now)
    assert img_homelab.size == (480, 320)
    assert img_homelab.tobytes() != img_overview.tobytes()

    state.set_page("home_env")
    img_home = renderer.render(state, now=now)
    assert img_home.size == (480, 320)
    assert img_home.tobytes() != img_homelab.tobytes()

    state.set_page("night_clock")
    img_night = renderer.render(state, now=now)
    assert img_night.size == (480, 320)
    assert img_night.tobytes() != img_home.tobytes()

    state.show_notice("快递提醒", "您的快递已放置在门口智能柜中，请及时取件。", level="warn", duration_sec=10)
    img_notice = renderer.render(state, now=now)
    assert img_notice.size == (480, 320)
    assert img_notice.tobytes() != img_home.tobytes()

    state.show_card(
        title="AI 巡检卡片",
        items=[CardItem(label="状态", value="正常", color="#34D399"), CardItem(label="延迟", value="12", unit="ms")],
        chart_values=[10, 20, 15, 25],
        footer="Footer text",
        duration_sec=10,
    )
    img_card = renderer.render(state, now=now)
    assert img_card.size == (480, 320)
    assert img_card.tobytes() != img_notice.tobytes()

    sample_photo = Image.new("RGB", (640, 360), (40, 120, 200))
    state.show_image(sample_photo, caption="前门抓拍", duration_sec=10, overlay_key="camera:door")
    img_photo = renderer.render(state, now=now)
    assert img_photo.size == (480, 320)
    assert img_photo.mode == "RGB"
    assert img_photo.tobytes() != img_card.tobytes()

    end_ts = now.timestamp()
    start_ts = end_ts - 24 * 3600
    state.show_chart(
        title="弱电箱 · 近24h温湿度",
        series=[
            ChartSeries(
                label="温度",
                unit="°C",
                color="#FBBF24",
                decimals=1,
                points=[(start_ts + 3600, 20.1), (start_ts + 43200, 20.8), (end_ts - 600, 20.4)],
            ),
            ChartSeries(
                label="湿度",
                unit="%",
                color="#38BDF8",
                decimals=0,
                points=[(start_ts + 7200, 51.0), (end_ts - 1200, 57.0)],
            ),
        ],
        start_ts=start_ts,
        end_ts=end_ts,
        hours=24.0,
        footer="近 24h · 风扇: 关 · 再按可关闭",
        chart_key="rack_env:24",
        duration_sec=30.0,
    )
    img_chart = renderer.render(state, now=now)
    assert img_chart.size == (480, 320)
    assert img_chart.tobytes() != img_photo.tobytes()

    state.show_chart(
        title="空数据曲线",
        series=[ChartSeries(label="温度", unit="°C", points=[])],
        start_ts=start_ts,
        end_ts=end_ts,
        duration_sec=10.0,
    )
    assert renderer.render(state, now=now).size == (480, 320)


def test_system_page_dirty_rect_is_compact_on_tick():
    cfg, state = _make_state()
    renderer = PageRenderer(cfg)
    tracker = DirtyRectTracker(tile_size=16)

    f1 = renderer.render(state, now=datetime(2026, 12, 13, 14, 30, 5))
    tracker.diff(f1)

    state.update_system(
        SystemMetrics(
            hostname="mac-mini",
            platform_name="macOS",
            cpu_percent=24.0,
            mem_percent=48.0,
            mem_used_gb=7.7,
            mem_total_gb=16.0,
            disk_percent=36.0,
            disk_used_gb=180.0,
            disk_total_gb=500.0,
            net_up_kbps=130.0,
            net_down_kbps=2580.0,
            uptime_text="3d 4h",
        )
    )
    f2 = renderer.render(state, now=datetime(2026, 12, 13, 14, 30, 6))
    rects = tracker.diff(f2)
    dirty_area = sum(r.area for r in rects)
    assert 0 < dirty_area < 480 * 320 * 0.35


def test_dual_axis_chart_axis_bounds_dampen_small_jitter():
    # High-temp device (e.g. R3D 48-49C) gets at least 12C span -> 42.5..54.5
    lo, hi = _compute_axis_bounds(48.0, 49.0, "°C")
    assert (hi - lo) == pytest.approx(12.0)
    assert lo == pytest.approx(42.5)
    assert hi == pytest.approx(54.5)

    # Ambient room temp (e.g. 20.1-20.8C) gets at least 8C span
    lo, hi = _compute_axis_bounds(20.1, 20.8, "°C")
    assert (hi - lo) == pytest.approx(8.0)

    # Humidity stays within [0, 100] with 15% minimum span
    lo, hi = _compute_axis_bounds(92.0, 96.0, "%")
    assert hi == pytest.approx(100.0)
    assert (hi - lo) == pytest.approx(15.0)
    assert lo == pytest.approx(85.0)

    # Non-negative MB memory clamps bottom at 0
    lo, hi = _compute_axis_bounds(20.0, 30.0, "MB")
    assert lo == pytest.approx(0.0)
    assert hi == pytest.approx(120.0)

    # Explicit min_span overrides default
    lo, hi = _compute_axis_bounds(48.0, 49.0, "°C", min_span=20.0)
    assert (hi - lo) == pytest.approx(20.0)
