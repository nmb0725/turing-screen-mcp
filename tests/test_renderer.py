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


def test_dynamic_ha_labels_and_periodic_sync():
    from unittest.mock import MagicMock, patch
    from turing_screen.app import DisplayRuntime
    from turing_screen.renderer.config import HaApiConfig, HaEntityBinding

    cfg, state = _make_state()
    renderer = PageRenderer(cfg)
    now = datetime(2026, 12, 13, 18, 40, 0)

    # 1. AppState.set_sensor preserves existing label on value-only update and refreshes on new label
    state.set_sensor("washer_left", "15", label="波轮洗衣机")
    assert state.get_sensor_label("washer_left") == "波轮洗衣机"
    state.set_sensor("washer_left", "12")
    assert state.get_sensor_label("washer_left") == "波轮洗衣机"
    state.set_sensor("washer_left", "10", label="滚筒洗衣机")
    assert state.get_sensor_label("washer_left") == "滚筒洗衣机"

    # 2. _collect_active_alerts uses concise fixed pill labels
    state.set_sensor("blanket_main", "on", label="主卧电热毯")
    state.set_sensor("blanket_plug", "on", label="主卧电热毯")
    alerts_same = renderer._collect_active_alerts(state)
    assert [a[0] for a in alerts_same].count("主毯") == 1
    assert [a[0] for a in alerts_same].count("子毯") == 1
    assert any(a[0] == "洗衣10" for a in alerts_same)

    state.set_sensor("blanket_plug", "on", label="次卧电热毯插座")
    alerts_diff = renderer._collect_active_alerts(state)
    assert [a[0] for a in alerts_diff].count("主毯") == 1
    assert [a[0] for a in alerts_diff].count("子毯") == 1

    # 2b. Appliance pills use short names; door plug shows live power when available
    state_plug = _make_state()[1]
    state_plug.set_sensor("rack_fan", "on", label="弱电箱风扇")
    state_plug.set_sensor("soup_cooker", "on", label="煲汤")
    state_plug.set_sensor("door_plug", "on", label="门外插座")
    state_plug.set_sensor("door_power", "161.0")
    alerts_plug = renderer._collect_active_alerts(state_plug)
    assert [a[0] for a in alerts_plug] == ["弱扇", "煲", "门外161w"]

    state_plug.set_sensor("door_power", "--")
    alerts_no_power = renderer._collect_active_alerts(state_plug)
    assert alerts_no_power[-1][0] == "门外"

    state_plug.set_sensor("door_power", "1250.0")
    alerts_kw = renderer._collect_active_alerts(state_plug)
    assert alerts_kw[-1][0] == "门外1.2kw"

    # 2c. Both blankets show as 主毯/子毯; temp alerts use concise copy
    state_both = _make_state()[1]
    state_both.set_sensor("blanket_main", "on")
    state_both.set_sensor("blanket_plug", "on")
    blanket_alerts = [a[0] for a in renderer._collect_active_alerts(state_both)]
    assert blanket_alerts == ["主毯", "子毯"]

    state_temp = _make_state()[1]
    state_temp.set_sensor("r3d_temp", "80", label="R3D")
    state_temp.set_sensor("pi_temp", "80.0", label="树莓派")
    state_temp.set_sensor("rack_temp", "40.0")
    state_temp.set_sensor("drybox_hum", "65.0")
    temp_alerts = [a[0] for a in renderer._collect_active_alerts(state_temp)]
    assert "干燥箱湿" in temp_alerts
    assert "弱电高温" in temp_alerts
    assert "R3D高温" in temp_alerts
    assert "树莓高温" in temp_alerts

    # 3. Idle 4-col bar & active alert pills respond to label changes and handle long names
    state_idle_a = _make_state()[1]
    img_idle_a = renderer.render(state_idle_a, now=now)
    state_idle_b = _make_state()[1]
    state_idle_b.set_sensor("drybox_hum", "52.1", label="客厅防潮箱")
    img_idle_b = renderer.render(state_idle_b, now=now)
    assert img_idle_a.tobytes() != img_idle_b.tobytes()

    state_long = _make_state()[1]
    state_long.set_sensor("washer_left", "25", label="这是一个非常非常长的HomeAssistant设备名称测试超长截断")
    state_long.set_sensor("rack_fan", "on", label="弱电箱超静音风扇设备")
    img_long = renderer.render(state_long, now=now)
    assert img_long.size == (480, 320)

    # 4. DisplayRuntime.poll_ha_once syncs friendly_name and refreshes recent events on rename
    cfg.ha_api = HaApiConfig(
        enabled=True,
        url="http://192.168.1.10:8123",
        token="dummy-token",
        sync_friendly_names=True,
        entities=[
            HaEntityBinding(key="washer_left", entity_id="sensor.washer_left"),
            HaEntityBinding(key="blanket_main", entity_id="switch.blanket"),
        ],
        event_entities={"switch.blanket": "本地默认电热毯"},
    )
    rt = DisplayRuntime(config=cfg, enable_hardware=False, enable_mqtt=False, enable_ha_api=True, enable_media=False)

    states_poll_1 = (
        {"washer_left": "20", "blanket_main": "on"},
        {
            "sensor.washer_left": {"entity_id": "sensor.washer_left", "state": "20", "attributes": {"friendly_name": "阳台洗衣机  洗衣机 剩余时间"}},
            "switch.blanket": {"entity_id": "switch.blanket", "state": "on", "attributes": {"friendly_name": "主卧电热毯  开关 开关"}},
        },
    )
    states_poll_2 = (
        {"washer_left": "19", "blanket_main": "on"},
        {
            "sensor.washer_left": {"entity_id": "sensor.washer_left", "state": "19", "attributes": {"friendly_name": "洗烘一体机  洗衣机 剩余时间"}},
            "switch.blanket": {"entity_id": "switch.blanket", "state": "on", "attributes": {"friendly_name": "次卧热毯  开关 开关"}},
        },
    )

    with patch.object(rt._ha_collector, "fetch_all_with_states", side_effect=[states_poll_1, states_poll_2]), \
         patch.object(rt._ha_collector, "fetch_recent_events", return_value=[]) as mock_fetch_events:
        rt.poll_ha_once(render=False)
        assert rt.state.get_sensor_label("washer_left") == "阳台洗衣机"
        assert rt.state.get_entity_label("switch.blanket") == "主卧电热毯"
        assert mock_fetch_events.call_count == 0

        rt.poll_ha_once(render=False)
        assert rt.state.get_sensor_label("washer_left") == "洗烘一体机"
        assert rt.state.get_entity_label("switch.blanket") == "次卧热毯"
        assert mock_fetch_events.call_count == 1
        passed_labels = mock_fetch_events.call_args[0][0]
        assert passed_labels["switch.blanket"] == "次卧热毯"

    snap = rt.state.snapshot_status()
    assert snap["sensor_labels"]["washer_left"] == "洗烘一体机"
    assert snap["entity_labels"]["switch.blanket"] == "次卧热毯"


def test_clear_sensor_labels_units_and_truncation_backfill():
    from unittest.mock import patch
    from PIL import ImageDraw
    from turing_screen.app import DisplayRuntime
    from turing_screen.renderer.config import HaApiConfig, HaEntityBinding
    from turing_screen.renderer.engine import _truncate_text_to_width

    cfg, state = _make_state()
    renderer = PageRenderer(cfg)
    now = datetime(2026, 12, 13, 18, 40, 0)

    # 1. set_sensor preserves on None and clears on ""
    state.set_sensor("k1", "10", unit="%", label="干燥箱")
    state.set_sensor("k1", "12")
    assert state.get_sensor_label("k1") == "干燥箱"
    assert state.sensors["k1"].unit == "%"
    state.set_sensor("k1", "14", unit="", label="")
    assert state.get_sensor_label("k1", "fallback") == "fallback"
    assert state.sensors["k1"].unit == ""

    # 2. poll_ha_once clears stale sensor & entity labels on empty friendly_name or sync_friendly_names=False,
    #    while preserving explicit binding.label overrides
    cfg.ha_api = HaApiConfig(
        enabled=True,
        url="http://192.168.1.10:8123",
        token="dummy-token",
        sync_friendly_names=True,
        entities=[
            HaEntityBinding(key="washer_left", entity_id="sensor.washer_left"),
            HaEntityBinding(key="rack_temp", entity_id="sensor.rack_temp", label="固定弱电箱"),
        ],
        event_entities={"switch.blanket": "默认电热毯"},
    )
    rt = DisplayRuntime(config=cfg, enable_hardware=False, enable_mqtt=False, enable_ha_api=True, enable_media=False)
    poll_with_names = (
        {"washer_left": "20", "rack_temp": "24.0"},
        {
            "sensor.washer_left": {"entity_id": "sensor.washer_left", "state": "20", "attributes": {"friendly_name": "阳台洗衣机"}},
            "sensor.rack_temp": {"entity_id": "sensor.rack_temp", "state": "24.0", "attributes": {"friendly_name": "HA弱电箱"}},
            "switch.blanket": {"entity_id": "switch.blanket", "state": "on", "attributes": {"friendly_name": "HA电热毯"}},
        },
    )
    poll_cleared = (
        {"washer_left": "18", "rack_temp": "24.2"},
        {
            "sensor.washer_left": {"entity_id": "sensor.washer_left", "state": "18", "attributes": {}},
            "sensor.rack_temp": {"entity_id": "sensor.rack_temp", "state": "24.2", "attributes": {}},
            "switch.blanket": {"entity_id": "switch.blanket", "state": "on", "attributes": {}},
        },
    )
    with patch.object(rt._ha_collector, "fetch_all_with_states", side_effect=[poll_with_names, poll_cleared]), \
         patch.object(rt._ha_collector, "fetch_recent_events", return_value=[]):
        rt.poll_ha_once(render=False)
        assert rt.state.get_sensor_label("washer_left") == "阳台洗衣机"
        assert rt.state.get_sensor_label("rack_temp") == "固定弱电箱"
        assert rt.state.get_entity_label("switch.blanket") == "HA电热毯"

        rt.poll_ha_once(render=False)
        assert rt.state.get_sensor_label("washer_left", "洗衣机") == "洗衣机"
        assert rt.state.get_sensor_label("rack_temp") == "固定弱电箱"
        assert rt.state.get_entity_label("switch.blanket") == ""

    rt.config.ha_api.sync_friendly_names = False
    with patch.object(rt._ha_collector, "fetch_all_with_states", return_value=poll_with_names), \
         patch.object(rt._ha_collector, "fetch_recent_events", return_value=[]):
        rt.poll_ha_once(render=False)
        assert rt.state.get_sensor_label("washer_left", "洗衣机") == "洗衣机"
        assert rt.state.get_sensor_label("rack_temp") == "固定弱电箱"
        assert rt.state.get_entity_label("switch.blanket") == ""

    # 3. _truncate_text_to_width narrow fallback & max_width check
    probe_img = Image.new("RGB", (480, 320))
    probe_draw = ImageDraw.Draw(probe_img)
    f13 = get_font(13, bold=True)
    assert _truncate_text_to_width(probe_draw, "洗衣机 · 剩 25", f13, 3.0) == "…"
    clipped = _truncate_text_to_width(probe_draw, "这是一个非常长的设备名称用于宽度测试", f13, 80.0)
    assert clipped.endswith("…")
    assert probe_draw.textlength(clipped, font=f13) <= 80.0

    # 4. desk_home alert backfill and idle both show drybox + wine_mid temp + host CPU + host MEM (no wine humidity)
    _, s_a = _make_state()
    s_a.set_sensor("washer_left", "50")
    s_a.set_sensor("wine_mid_temp", "13.0")
    s_a.set_sensor("wine_mid_hum", "56")
    _, s_b = _make_state()
    s_b.set_sensor("washer_left", "50")
    s_b.set_sensor("wine_mid_temp", "18.8")
    s_b.set_sensor("wine_mid_hum", "56")
    _, s_c = _make_state()
    s_c.set_sensor("washer_left", "50")
    s_c.set_sensor("wine_mid_temp", "18.8")
    s_c.set_sensor("wine_mid_hum", "88")
    _, s_d = _make_state()
    s_d.set_sensor("washer_left", "50")
    s_d.set_sensor("wine_mid_temp", "18.8")
    s_d.update_system(SystemMetrics(hostname="mac", platform_name="macOS", cpu_percent=72.0, mem_percent=89.0))
    img_a = renderer.render(s_a, now=now)
    img_b = renderer.render(s_b, now=now)
    img_c = renderer.render(s_c, now=now)
    img_d = renderer.render(s_d, now=now)
    assert img_a.crop((10, 224, 470, 312)).tobytes() != img_b.crop((10, 224, 470, 312)).tobytes()
    assert img_b.crop((10, 224, 470, 312)).tobytes() == img_c.crop((10, 224, 470, 312)).tobytes()
    assert img_b.crop((10, 224, 470, 312)).tobytes() != img_d.crop((10, 224, 470, 312)).tobytes()

    _, s_idle_1 = _make_state()
    s_idle_1.set_sensor("wine_mid_temp", "13.0")
    s_idle_1.set_sensor("wine_mid_hum", "56")
    _, s_idle_2 = _make_state()
    s_idle_2.set_sensor("wine_mid_temp", "18.8")
    s_idle_2.set_sensor("wine_mid_hum", "56")
    _, s_idle_3 = _make_state()
    s_idle_3.set_sensor("wine_mid_temp", "18.8")
    s_idle_3.set_sensor("wine_mid_hum", "88")
    _, s_idle_4 = _make_state()
    s_idle_4.set_sensor("wine_mid_temp", "18.8")
    s_idle_4.update_system(SystemMetrics(hostname="mac", platform_name="macOS", cpu_percent=78.0, mem_percent=91.0))
    assert renderer.render(s_idle_1, now=now).crop((10, 224, 470, 312)).tobytes() != renderer.render(s_idle_2, now=now).crop((10, 224, 470, 312)).tobytes()
    assert renderer.render(s_idle_2, now=now).crop((10, 224, 470, 312)).tobytes() == renderer.render(s_idle_3, now=now).crop((10, 224, 470, 312)).tobytes()
    assert renderer.render(s_idle_2, now=now).crop((10, 224, 470, 312)).tobytes() != renderer.render(s_idle_4, now=now).crop((10, 224, 470, 312)).tobytes()

    # 5. Two alerts with long HA names both appear as pills (not prematurely dropped)
    _, s_two = _make_state()
    s_two.set_sensor("washer_left", "25", label="阳台洗烘一体超级大洗衣机")
    s_two.set_sensor("blanket_main", "on", label="主卧室双人智能恒温电热毯")
    with patch.object(renderer, "_draw_status_pill", wraps=renderer._draw_status_pill) as spy_pill:
        img_two = renderer.render(s_two, now=now)
    assert img_two.size == (480, 320)
    assert spy_pill.call_count == 2
    for call in spy_pill.call_args_list:
        px = call.args[1]
        assert px < 480 - 24

    # 6. overview page renders cleanly with long HA labels
    s_two.set_page("overview") if "overview" in s_two.page_ids else None
    ov_page = PageConfig(id="overview", title="总览", type="overview")
    ov_renderer = PageRenderer(
        cfg.__class__(
            display=cfg.display,
            theme=cfg.theme,
            mqtt=cfg.mqtt,
            ha_api=cfg.ha_api,
            media=cfg.media,
            pages=[ov_page],
            demo_sensors=cfg.demo_sensors,
        )
    )
    ov_state = AppState(page_ids=["overview"], active_page_id="overview", demo_sensors=cfg.demo_sensors)
    ov_state.set_sensor("rack_temp", "24.5", label="弱电箱超级无敌长名称温度传感器测试")
    assert ov_renderer.render(ov_state, now=now).size == (480, 320)


def test_night_clock_option1_minimal_outdoor_weather():
    cfg, state_a = _make_state()
    renderer = PageRenderer(cfg)
    now = datetime(2026, 12, 13, 23, 42, 0)

    state_a.set_page("night_clock")
    state_a.set_sensor("weather_desc", "多云")
    state_a.set_sensor("weather_temp", "18.5")
    state_a.set_sensor("weather_hum", "65")
    img_a = renderer.render(state_a, now=now)
    assert img_a.size == (480, 320)

    _, state_b = _make_state()
    state_b.set_page("night_clock")
    state_b.set_sensor("weather_desc", "雷阵雨转晴")
    state_b.set_sensor("weather_temp", "-3.2")
    state_b.set_sensor("weather_hum", "82")
    img_b = renderer.render(state_b, now=now)
    assert img_b.size == (480, 320)
    assert img_a.crop((14, 225, 466, 280)).tobytes() != img_b.crop((14, 225, 466, 280)).tobytes()


def test_chart_series_color_preserves_caller_color():
    from turing_screen.renderer.widgets import (
        DATA_COLORS_DARK,
        DATA_COLORS_LIGHT,
        get_chart_palette,
        parse_color,
        resolve_chart_series_color,
    )

    colors = ("#38BDF8", "#FBBF24", "#F87171", "#34D399", "#A78BFA")
    for theme_name in ("phosphor", "dark"):
        pal = get_chart_palette(theme_name)
        for idx, c in enumerate(colors):
            for count in (1, 2, 3):
                assert resolve_chart_series_color(c, pal, idx, count) == parse_color(c)

    inv_pal = get_chart_palette("inverted")
    for d_col, l_col in zip(DATA_COLORS_DARK, DATA_COLORS_LIGHT):
        assert resolve_chart_series_color(d_col, inv_pal, 0, 3) == parse_color(l_col)
    for custom in ("#FBBF24", "#F87171", "#34D399"):
        assert resolve_chart_series_color(custom, inv_pal, 0, 2) == parse_color(custom)
    assert resolve_chart_series_color("", inv_pal, 1, 3) == parse_color(DATA_COLORS_LIGHT[1])


def test_notice_option1_and_camera_option3_overlays():
    cfg, state = _make_state()
    renderer = PageRenderer(cfg)
    now = datetime(2026, 12, 13, 21, 15, 0)

    # Notice Option 1: stores duration_sec and renders across info/warn/alert and persistent mode
    for lv, dur in (("info", 15.0), ("warn", 20.0), ("alert", 10.0), ("warn", 0.0)):
        state.show_notice("博世洗衣机已完成", "阳台洗衣程序已结束，请及时取出晾晒。", level=lv, duration_sec=dur)
        ov = state.get_active_overlay()
        assert ov is not None
        assert ov.duration_sec == (dur if dur > 0 else None)
        n_img = renderer.render(state, now=now)
        assert n_img.size == (480, 320)

    # Camera Option 3: 50px top bar + 16:9 image below (no bottom bar)
    green_cam = Image.new("RGB", (640, 360), (20, 180, 90))
    state.show_image(green_cam, caption="门前有人 · 21:05", duration_sec=18.0, overlay_key="camera:camera.front_door_n1")
    cam_img = renderer.render(state, now=now)
    assert cam_img.size == (480, 320)
    # Top 50px bar uses dark theme.top_bar_bg (#101626), not camera green
    assert cam_img.getpixel((240, 4)) == (16, 22, 38)
    # Below y=50, 480x270 image fills cleanly down to bottom row without bottom bar
    assert cam_img.getpixel((240, 60)) == (20, 180, 90)
    assert cam_img.getpixel((240, 310)) == (20, 180, 90)

    # Raw 480x320 full-bleed mode when caption="" and duration_sec=0
    state.show_image(green_cam, caption="", duration_sec=0.0)
    raw_img = renderer.render(state, now=now)
    assert raw_img.size == (480, 320)
    assert raw_img.getpixel((240, 10)) == (0, 0, 0)
    assert raw_img.getpixel((240, 160)) == (20, 180, 90)

    # Timed image with caption="" defaults to NO top bar (full-screen contain)
    state.show_image(green_cam, caption="", duration_sec=15.0)
    raw_timed = renderer.render(state, now=now)
    assert raw_timed.size == (480, 320)
    assert raw_timed.getpixel((240, 10)) == (0, 0, 0)
    assert raw_timed.getpixel((240, 160)) == (20, 180, 90)

    # Timed image with fit="cover" fills entire 480x320 canvas without top bar
    state.show_image(green_cam, caption="", duration_sec=15.0, fit="cover")
    cover_img = renderer.render(state, now=now)
    assert cover_img.getpixel((240, 10)) == (20, 180, 90)
    assert cover_img.getpixel((240, 310)) == (20, 180, 90)

    # Explicit show_bar=True forces 50px top bar even when caption=""
    state.show_image(green_cam, caption="", duration_sec=15.0, show_bar=True)
    forced_bar_img = renderer.render(state, now=now)
    assert forced_bar_img.getpixel((240, 4)) == (16, 22, 38)

    # Camera snapshots keep 50px top bar even when caption=""
    state.show_image(green_cam, caption="", duration_sec=15.0, overlay_key="camera:front")
    cam_blank_img = renderer.render(state, now=now)
    assert cam_blank_img.getpixel((240, 4)) == (16, 22, 38)


def test_v1_1_media_ivory_night_clock_device_pills_and_card_sparkline():
    from PIL import ImageDraw
    from turing_screen.renderer.widgets import draw_sparkline, parse_color

    cfg, state = _make_state()
    renderer = PageRenderer(cfg)
    now = datetime(2026, 12, 18, 22, 30, 0)

    # 1. now_playing keeps classic red #EF4444 while playing (mini bar stays #F472B6)
    state.set_page("now_playing")
    state.set_media(
        MediaPlaybackState(
            is_playing=True,
            title="夜曲",
            artist="周杰伦",
            duration_sec=226.0,
            elapsed_sec=96.0,
            sampled_at=now.timestamp(),
        )
    )
    img_np = renderer.render(state, now=now)
    lower_px = [img_np.getpixel((x, y)) for x in range(10, 468, 2) for y in range(110, 305, 2)]
    assert (239, 68, 68) in lower_px
    assert (244, 114, 182) not in lower_px
    assert (230, 207, 168) not in lower_px

    # 2. night_clock uses low-glare #8C97AD by default and supports configurable warm #C9A98A
    state.set_page("night_clock")
    img_night = renderer.render(state, now=now)
    clock_px = [img_night.getpixel((x, y)) for x in range(100, 380, 3) for y in range(40, 145, 3)]
    assert (140, 151, 173) in clock_px
    assert (175, 192, 214) not in clock_px

    cfg.theme.night_primary = "#C9A98A"
    img_night_warm = PageRenderer(cfg).render(state, now=now)
    warm_px = [img_night_warm.getpixel((x, y)) for x in range(100, 380, 3) for y in range(40, 145, 3)]
    assert (201, 169, 138) in warm_px

    # 3. _collect_active_alerts: rack_fan -> ok green, soup_cooker/blanket -> warn amber, off -> unrendered
    _, s_dev = _make_state()
    assert renderer._collect_active_alerts(s_dev) == []
    s_dev.set_sensor("rack_fan", "on")
    s_dev.set_sensor("soup_cooker", "on")
    s_dev.set_sensor("blanket_main", "on")
    alerts = renderer._collect_active_alerts(s_dev)
    assert ("弱扇", "ok", cfg.theme.ok) in alerts
    assert ("煲", "warn", cfg.theme.warn) in alerts
    assert ("主毯", "warn", cfg.theme.warn) in alerts

    # 4. CardOverlay sparkline adapts min_val vertically and shows "数据不足" fallback for <3 or flat series
    accent_rgb = parse_color(cfg.theme.accent)
    state.show_card(
        title="温度摘要",
        items=[CardItem(label="酒柜", value="20.3", unit="°C")],
        chart_values=[19.4, 19.8, 20.1, 20.6, 21.2, 20.3],
        footer="Footer",
        duration_sec=15.0,
    )
    img_card_curve = renderer.render(state, now=now)
    ys_curve = [y for y in range(215, 285) for x in range(50, 445, 2) if img_card_curve.getpixel((x, y)) == accent_rgb]
    assert ys_curve and (max(ys_curve) - min(ys_curve)) >= 25

    # 4. CardOverlay sparkline splits <3 ("数据不足") vs >=3 flat (<0.2 span draws centered flat line)
    state.show_card(
        title="温度摘要",
        items=[CardItem(label="酒柜", value="20.0", unit="°C")],
        chart_values=[20.0, 21.0],
        footer="Footer",
        duration_sec=15.0,
    )
    im_insuff = renderer.render(state, now=now)
    assert im_insuff.size == (480, 320)
    ys_bad = [y for y in range(215, 285) for x in range(100, 445, 2) if im_insuff.getpixel((x, y)) == accent_rgb]
    assert ys_bad == []

    for flat_vals in ([20.0, 20.05, 20.02], [-2.0, -2.05, -2.02]):
        state.show_card(
            title="温度摘要",
            items=[CardItem(label="酒柜", value=str(flat_vals[-1]), unit="°C")],
            chart_values=flat_vals,
            footer="Footer",
            duration_sec=15.0,
        )
        im_flat = renderer.render(state, now=now)
        assert im_flat.size == (480, 320)
        ys_flat = [y for y in range(215, 285) for x in range(100, 440, 2) if im_flat.getpixel((x, y)) == accent_rgb]
        assert ys_flat and len(set(ys_flat)) <= 8

    # 5. draw_sparkline handles 3-tuple y_labels and last_dot_radius
    canvas = Image.new("RGB", (300, 100), parse_color(cfg.theme.card_bg))
    draw = ImageDraw.Draw(canvas)
    draw_sparkline(
        draw,
        (10, 10, 290, 90),
        [19.4, 20.2, 21.2, 20.5],
        accent_rgb,
        cfg.theme,
        max_val=21.4,
        min_val=19.2,
        y_labels=("21.4", "20.3", "19.2"),
        line_width=3,
        last_dot_radius=2,
    )
    assert canvas.size == (300, 100)


def test_window_scene_and_clock_updates_stay_local():
    cfg, state = _make_state()
    cfg.display.theme_mode = "dark"
    state.ha_connected = True
    renderer = PageRenderer(cfg)
    tracker = DirtyRectTracker(tile_size=16)
    now = datetime(2026, 12, 31, 12, 34)
    state.set_sensor("weather_desc", "晴")
    frame = renderer.render(state, now)
    tracker.diff(frame)
    assert not tracker.diff(renderer.render(state, now))
    minute = tracker.diff(renderer.render(state, now.replace(minute=35)))
    assert minute and all(r.x >= 192 and r.x + r.width <= 288 and r.y >= 96 and r.y + r.height <= 176 for r in minute)
    scenes = set()
    for hour, weather in [(12, "晴"), (12, "多云"), (12, "小雨"), (23, "晴")]:
        state.set_sensor("weather_desc", weather)
        scene = renderer.render(state, now.replace(hour=hour)).crop((12, 12, 276, 108))
        scenes.add(scene.tobytes())
    assert len(scenes) == 4
    assert cfg.theme.bg == "#0D111C"


def test_long_card_and_weather_text_remain_within_slots(monkeypatch):
    from turing_screen.renderer import engine

    cfg, state = _make_state()
    cfg.display.theme_mode = "dark"
    renderer = PageRenderer(cfg)
    original = engine.draw_text_exact
    observed = []

    def checked(draw, x, y, text, font, color, *, anchor):
        if text.startswith("极长"):
            observed.append(text)
            w = engine.text_size(draw, text, font)[0]
            if anchor.startswith("r"):
                assert x - w >= 290
            else:
                assert x + w <= 480
                if y < 200 and x in (26, 181, 336):
                    assert w <= 121
        return original(draw, x, y, text, font, color, anchor=anchor)

    monkeypatch.setattr(engine, "draw_text_exact", checked)
    long_text = "极长的中英混排文字 / Device 123 " * 12
    state.set_sensor("weather_desc", long_text)
    state.set_sensor("weather_temp", "-18.6")
    for page_id in ("desk_home", "now_playing"):
        state.set_page(page_id)
        renderer.render(state)
    state.show_card(long_text, [CardItem(long_text, long_text, "°C")] * 6, footer=long_text)
    renderer.render(state)
    assert len(observed) >= 13 and all(t.endswith("…") for t in observed)


def test_dual_theme_preserves_explicit_colors_and_night_clock():
    cfg, state = _make_state()
    cfg.theme.ok = "#123456"
    renderer = PageRenderer(cfg)
    now = datetime(2026, 1, 1, 12, 34)
    clocks, homes, explicit, implicit = [], [], [], []
    for mode in ("dark", "light"):
        cfg.display.theme_mode = mode
        state.clear_overlay()
        state.set_page("night_clock")
        clocks.append(renderer.render(state, now).tobytes())
        state.set_page("desk_home")
        homes.append(renderer.render(state, now).getpixel((0, 0)))
        assert renderer._theme.ok == "#123456"
        for name, output in (("phosphor", explicit), ("", implicit)):
            state.show_chart(
                "温度", [ChartSeries(label="客厅", unit="°C", color="#954732", decimals=1, points=[(10, 23), (20, 24)])],
                start_ts=10, end_ts=20, theme=name, duration_sec=None,
            )
            image = renderer.render(state, now)
            assert (149, 71, 50) in {color for _, color in image.getcolors(480 * 320)}
            output.append(image.getpixel((1, 40)))
    assert clocks[0] == clocks[1]
    assert homes == implicit == [(8, 24, 41), (255, 247, 232)]
    assert explicit[0] == explicit[1]
