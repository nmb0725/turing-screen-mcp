"""Tests for declarative YAML config and multi-page PIL renderer."""

from datetime import datetime

import pytest
from PIL import Image

from turing_screen.framebuffer import DirtyRectTracker
from turing_screen.renderer import PageRenderer, load_config
from turing_screen.renderer.config import DEFAULT_CONFIG_PATH, PageConfig
from turing_screen.renderer.fonts import get_font
from turing_screen.renderer.widgets import _compute_axis_bounds
from turing_screen.state import (
    AppState,
    CardItem,
    ChartSeries,
    HomeEvent,
    MediaPlaybackState,
    SystemMetrics,
    WeatherForecastDay,
)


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
    assert [p.id for p in cfg.pages] == ["desk_home", "event_feed", "now_playing", "night_clock"]
    assert cfg.display.refresh_interval_sec == 30.0
    assert cfg.ha_api.poll_interval_sec == 30.0
    assert cfg.media.enabled is True
    assert cfg.media.auto_switch is True
    assert cfg.media.playing_refresh_interval_sec == 4.0
    assert cfg.demo_sensors["rack_temp"] == "20.3"
    assert cfg.demo_sensors["wine_top_temp"] == "10.6"
    assert cfg.display.port == "auto"
    assert cfg.display.transport == "auto"
    assert cfg.display.brightness == 50
    assert cfg.display.orientation.dimensions == (480, 320)
    assert cfg.theme.chart_theme == "phosphor"


def test_render_all_pages_and_overlays():
    cfg, state = _make_state()
    state.set_weather_forecast(
        [
            WeatherForecastDay("今天", "小雨", 9.9, 12.1),
            WeatherForecastDay("明天", "多云", 5.6, 9.8),
            WeatherForecastDay("后天", "小雨", 4.8, 7.7),
        ]
    )
    renderer = PageRenderer(cfg)
    now = datetime(2026, 12, 13, 14, 30, 5)

    img_desk_calm = renderer.render(state, now=now)
    assert img_desk_calm.size == (480, 320)
    assert img_desk_calm.mode == "RGB"

    state.ha_connected = True
    img_desk_online = renderer.render(state, now=now)
    assert img_desk_online.tobytes() != img_desk_calm.tobytes()
    state.ha_connected = False

    state.set_sensor("washer_left", "32m")
    state.set_sensor("rack_fan", "on")
    state.set_sensor("drybox_hum", "64")
    state.set_sensor("door_motion_time", "16:42")
    img_desk_alert = renderer.render(state, now=now)
    assert img_desk_alert.size == (480, 320)
    assert img_desk_alert.tobytes() != img_desk_calm.tobytes()

    state.set_page("event_feed")
    img_events_empty = renderer.render(state, now=now)
    assert img_events_empty.size == (480, 320)
    state.set_recent_events(
        [
            HomeEvent(now.timestamp() - 60, "门前摄像头 · 检测到移动", "已抓拍", "warn", "event.motion"),
            HomeEvent(now.timestamp() - 600, "弱电箱风扇 · 已开启", "设备运行中", "info", "switch.fan"),
        ]
    )
    img_events = renderer.render(state, now=now)
    assert img_events.size == (480, 320)
    assert img_events.tobytes() != img_events_empty.tobytes()

    state.set_page("now_playing")
    img_music_idle = renderer.render(state, now=now)
    assert img_music_idle.size == (480, 320)
    state.set_media(
        MediaPlaybackState(
            is_playing=True,
            title="Mana, the Girl from Kanagawa",
            artist="Funky DL",
            album="Le Emporium de Jazz",
            duration_sec=257.0,
            elapsed_sec=80.0,
            sampled_at=now.timestamp(),
            artwork=Image.new("RGB", (64, 64), (210, 70, 90)),
        )
    )
    img_music = renderer.render(state, now=now)
    assert img_music.size == (480, 320)
    assert img_music.tobytes() != img_music_idle.tobytes()

    # Auto-switch overrides desk_home when media_auto_active=True, without overriding event_feed or overlays
    state.set_page("desk_home")
    state.media_auto_active = True
    img_auto_music = renderer.render(state, now=now)
    assert img_auto_music.tobytes() != img_desk_alert.tobytes()
    state.set_page("event_feed")
    assert renderer.render(state, now=now).tobytes() == img_events.tobytes()
    state.set_page("desk_home")
    state.media_auto_active = False

    state.set_page("night_clock")
    img_night = renderer.render(state, now=now)
    assert img_night.size == (480, 320)
    assert img_night.tobytes() != img_events.tobytes()

    state.show_notice("快递提醒", "您的快递已放置在门口智能柜中，请及时取件。", level="warn", duration_sec=10)
    img_notice = renderer.render(state, now=now)
    assert img_notice.size == (480, 320)
    assert img_notice.tobytes() != img_desk_alert.tobytes()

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
    tracker = DirtyRectTracker(tile_size=16)

    # New default desk_home skips USB updates when seconds tick and nothing changes
    desk_renderer = PageRenderer(cfg)
    d1 = desk_renderer.render(state, now=datetime(2026, 12, 13, 14, 30, 5))
    tracker.diff(d1)
    d2 = desk_renderer.render(state, now=datetime(2026, 12, 13, 14, 30, 6))
    assert tracker.diff(d2) == []

    # Legacy overview/homelab/home_env pages still work and tick compactly
    cfg.pages = [
        PageConfig(id="overview", title="桌面双机主屏", type="overview"),
        PageConfig(id="homelab", title="设备与机房", type="homelab"),
        PageConfig(id="home_env", title="家居环境", type="home_env"),
    ]
    legacy_state = AppState(page_ids=[p.id for p in cfg.pages], active_page_id="overview", demo_sensors=cfg.demo_sensors)
    renderer = PageRenderer(cfg)
    legacy_tracker = DirtyRectTracker(tile_size=16)

    f1 = renderer.render(legacy_state, now=datetime(2026, 12, 13, 14, 30, 5))
    legacy_tracker.diff(f1)

    legacy_state.update_system(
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
    f2 = renderer.render(legacy_state, now=datetime(2026, 12, 13, 14, 30, 6))
    rects = legacy_tracker.diff(f2)
    dirty_area = sum(r.area for r in rects)
    assert 0 < dirty_area < 480 * 320 * 0.35

    for pid in ("homelab", "home_env"):
        legacy_state.set_page(pid)
        assert renderer.render(legacy_state, now=datetime(2026, 12, 13, 14, 30, 6)).size == (480, 320)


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


def test_chart_overlay_hybrid_variants_and_font_weights():
    cfg, state = _make_state()
    renderer = PageRenderer(cfg)
    now = datetime(2026, 12, 13, 16, 0, 0)
    end_ts = now.timestamp()
    start_ts = end_ts - 24 * 3600

    assert get_font(16, weight="regular") is not None
    assert get_font(16, weight="medium") is not None
    assert get_font(16, bold=True) is not None

    # Explicit status_badge ("风扇:关") + dual-axis
    state.show_chart(
        title="弱电箱 · 近24h温湿度",
        series=[
            ChartSeries(
                label="温度",
                unit="°C",
                color="#FBBF24",
                decimals=1,
                points=[(start_ts + 3600, 20.1), (end_ts - 600, 20.4)],
            ),
            ChartSeries(
                label="湿度",
                unit="%",
                color="#38BDF8",
                decimals=0,
                points=[(start_ts + 3600, 51.0), (end_ts - 600, 52.0)],
            ),
        ],
        start_ts=start_ts,
        end_ts=end_ts,
        hours=24.0,
        status_badge="风扇:关",
        duration_sec=28.0,
    )
    img_rack = renderer.render(state, now=now)
    assert img_rack.size == (480, 320)
    assert img_rack.mode == "RGB"

    # Single-series + 4-digit value + footer fallback pill
    state.show_chart(
        title="树莓派 · 近24h空闲内存",
        series=[
            ChartSeries(
                label="空闲内存",
                unit="MB",
                color="#34D399",
                decimals=0,
                points=[(start_ts + 3600, 1297.0), (end_ts - 600, 1420.0)],
            ),
        ],
        start_ts=start_ts,
        end_ts=end_ts,
        hours=24.0,
        footer="近 24h · 再按可关闭",
        duration_sec=28.0,
    )
    img_single = renderer.render(state, now=now)
    assert img_single.size == (480, 320)
    assert img_single.tobytes() != img_rack.tobytes()

    assert PageRenderer._extract_chart_pill(state.get_active_overlay()) == "24h"
    state.show_chart(
        title="弱电箱",
        series=[],
        start_ts=start_ts,
        end_ts=end_ts,
        footer="近 24h · 风扇: 开 · 再按可关闭",
        duration_sec=10.0,
    )
    assert PageRenderer._extract_chart_pill(state.get_active_overlay()) == "风扇:开"


def test_chart_overlay_three_series_shared_and_mixed_axes():
    cfg, state = _make_state()
    renderer = PageRenderer(cfg)
    now = datetime(2026, 12, 13, 16, 20, 0)
    end_ts = now.timestamp()
    start_ts = end_ts - 24 * 3600

    # Same-unit 3-series chart (wine cabinet 3 thermometers -> shared left Y axis)
    state.show_chart(
        title="酒柜 · 近24h温度",
        series=[
            ChartSeries(
                label="上层",
                unit="°C",
                color="#38BDF8",
                decimals=1,
                points=[(start_ts + 3600, 10.7), (end_ts - 600, 10.6)],
                sub_text="65%",
            ),
            ChartSeries(
                label="中层",
                unit="°C",
                color="#34D399",
                decimals=1,
                points=[(start_ts + 3600, 12.8), (end_ts - 600, 13.0)],
                sub_text="62%",
            ),
            ChartSeries(
                label="底层",
                unit="°C",
                color="#FBBF24",
                decimals=1,
                points=[(start_ts + 3600, 18.3), (end_ts - 600, 19.1)],
                sub_text="89%",
            ),
        ],
        start_ts=start_ts,
        end_ts=end_ts,
        hours=24.0,
        duration_sec=30.0,
    )
    img_wine = renderer.render(state, now=now)
    assert img_wine.size == (480, 320)
    assert img_wine.mode == "RGB"

    # Mixed-unit 3-series chart (2 °C left + 1 % right)
    state.show_chart(
        title="混合 3 曲线",
        series=[
            ChartSeries(
                label="温度1",
                unit="°C",
                color="#38BDF8",
                decimals=1,
                points=[(start_ts + 3600, 18.0), (end_ts - 600, 18.3)],
            ),
            ChartSeries(
                label="温度2",
                unit="°C",
                color="#FBBF24",
                decimals=1,
                points=[(start_ts + 3600, 20.1), (end_ts - 600, 20.4)],
            ),
            ChartSeries(
                label="湿度",
                unit="%",
                color="#34D399",
                decimals=1,
                points=[(start_ts + 3600, 52.0), (end_ts - 600, 52.5)],
            ),
        ],
        start_ts=start_ts,
        end_ts=end_ts,
        hours=24.0,
        duration_sec=30.0,
    )
    img_mixed = renderer.render(state, now=now)
    assert img_mixed.size == (480, 320)
    assert img_mixed.tobytes() != img_wine.tobytes()


def test_chart_overlay_phosphor_and_inverted_themes():
    cfg, state = _make_state()
    renderer = PageRenderer(cfg)
    now = datetime(2026, 12, 13, 16, 40, 0)
    end_ts = now.timestamp()
    start_ts = end_ts - 24 * 3600

    series = [
        ChartSeries(
            label="温度",
            unit="°C",
            color="#FBBF24",
            decimals=1,
            points=[(start_ts + 3600, 20.4), (end_ts - 600, 23.4)],
        ),
        ChartSeries(
            label="湿度",
            unit="%",
            color="#38BDF8",
            decimals=0,
            points=[(start_ts + 3600, 56.0), (end_ts - 600, 50.0)],
        ),
    ]

    state.show_chart(
        title="弱电箱 · 近24h温湿度",
        series=series,
        start_ts=start_ts,
        end_ts=end_ts,
        status_badge="风扇:关",
        theme="phosphor",
        duration_sec=30.0,
    )
    img_phosphor = renderer.render(state, now=now)
    # Phosphor dark green background (#040D0A)
    assert img_phosphor.getpixel((2, 40)) == (4, 13, 10)

    state.show_chart(
        title="弱电箱 · 近24h温湿度",
        series=series,
        start_ts=start_ts,
        end_ts=end_ts,
        status_badge="风扇:关",
        theme="inverted",
        duration_sec=30.0,
    )
    img_inverted = renderer.render(state, now=now)
    # Inverted light background (#EEF2F7)
    assert img_inverted.getpixel((2, 40)) == (238, 242, 247)
    assert img_inverted.tobytes() != img_phosphor.tobytes()

    state.show_chart(
        title="门前USB · 近24h功耗",
        series=series,
        start_ts=start_ts,
        end_ts=end_ts,
        status_badge="USB:开 | 插座:关",
        theme="phosphor",
        duration_sec=30.0,
    )
    img_dual_pill_s4 = renderer.render(state, now=now)
    assert img_dual_pill_s4.size == (480, 320)

    state.show_chart(
        title="门前USB · 近24h功耗",
        series=series,
        start_ts=start_ts,
        end_ts=end_ts,
        status_badge="USB:开 | 插座:关",
        theme="inverted",
        duration_sec=30.0,
    )
    img_dual_pill_s5 = renderer.render(state, now=now)
    assert img_dual_pill_s5.size == (480, 320)
    assert img_dual_pill_s5.tobytes() != img_dual_pill_s4.tobytes()
