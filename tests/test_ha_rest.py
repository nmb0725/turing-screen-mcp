"""Tests for Home Assistant REST API state extraction and polling collector."""

from __future__ import annotations

import logging
import time
from unittest.mock import MagicMock, patch
import pytest

from turing_screen.app import DisplayRuntime
from turing_screen.collectors.ha_rest import (
    HaRestCollector,
    clean_ha_friendly_name,
    extract_ha_friendly_name,
    extract_ha_value,
    format_ha_state_event,
)
from turing_screen.renderer.config import HaApiConfig, HaEntityBinding, load_config
from turing_screen.state import WeatherForecastDay


def test_extract_ha_value_variants():
    # Direct attribute + decimals
    pc1_state = {"state": "20.0", "attributes": {"cpu": 20.0, "gpu": 0.18, "memory": 33.85}}
    assert extract_ha_value(pc1_state, HaEntityBinding(key="pc1_gpu", entity_id="sensor.pc1_status", attribute="gpu", decimals=0)) == "0"
    assert extract_ha_value(pc1_state, HaEntityBinding(key="pc1_mem", entity_id="sensor.pc1_status", attribute="memory", decimals=0)) == "34"

    # List index in nested attribute
    rasp_state = {"state": "OK", "attributes": {"DISKinfo": ["57.1G", "18.5G", "36.0G", "34%"], "CPUtemp": 47.7}}
    assert extract_ha_value(rasp_state, HaEntityBinding(key="pi_disk", entity_id="sensor.raspinfo", attribute="DISKinfo.3")) == "34%"
    assert extract_ha_value(rasp_state, HaEntityBinding(key="pi_temp", entity_id="sensor.raspinfo", attribute="CPUtemp", decimals=1)) == "47.7"

    # Scale MiB -> GiB
    gcp_state = {"state": "24985.6", "attributes": {"remaining_quota_gb": 502.8}}
    assert extract_ha_value(gcp_state, HaEntityBinding(key="gcp_used", entity_id="sensor.gcp_traffic", scale=1 / 1024, decimals=1)) == "24.4"

    # Weather translation & unavailable fallback
    weather_state = {"state": "rainy", "attributes": {"temperature": 10.7}}
    assert extract_ha_value(weather_state, HaEntityBinding(key="w", entity_id="weather.home", translate_weather=True)) == "雨"
    unavail = {"state": "unavailable", "attributes": {}}
    assert extract_ha_value(unavail, HaEntityBinding(key="washer", entity_id="sensor.washer", fallback="待机")) == "待机"


def test_ha_rest_collector_fetch_all():
    cfg = HaApiConfig(
        enabled=True,
        url="http://192.168.1.10:8123",
        token="dummy-token",
        entities=[
            HaEntityBinding(key="weather_desc", entity_id="weather.home", translate_weather=True),
            HaEntityBinding(key="pi_temp", entity_id="sensor.raspinfo", attribute="CPUtemp", decimals=1),
        ],
    )
    mock_resp = MagicMock()
    mock_resp.json.return_value = [
        {"entity_id": "weather.home", "state": "cloudy", "attributes": {}},
        {"entity_id": "sensor.raspinfo", "state": "OK", "attributes": {"CPUtemp": 46.2}},
    ]
    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.get.return_value = mock_resp

    with patch("turing_screen.collectors.ha_rest.httpx.Client", return_value=mock_client):
        result = HaRestCollector(cfg).fetch_all()

    assert result == {"weather_desc": "阴", "pi_temp": "46.2"}


def test_ha_rest_collector_fetch_history_and_state():
    cfg = HaApiConfig(enabled=True, url="http://192.168.1.10:8123", token="dummy-token")
    hist_resp = MagicMock()
    hist_resp.json.return_value = [
        [
            {"entity_id": "sensor.rack_t", "state": "20.5", "last_changed": "2026-12-13T01:00:00Z"},
            {"entity_id": "sensor.rack_t", "state": "unavailable", "last_changed": "2026-12-13T02:00:00Z"},
            {"entity_id": "sensor.rack_t", "state": "20.1", "last_changed": "2026-12-13T00:30:00+00:00"},
        ],
        [
            {"entity_id": "sensor.rack_h", "state": "55", "last_updated": "2026-12-13T01:30:00Z"},
        ],
    ]
    state_resp = MagicMock()
    state_resp.json.return_value = {"entity_id": "switch.rack_fan", "state": "off"}

    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.get.side_effect = [hist_resp, state_resp]

    with patch("turing_screen.collectors.ha_rest.httpx.Client", return_value=mock_client):
        collector = HaRestCollector(cfg)
        hist = collector.fetch_history(["sensor.rack_t", "sensor.rack_h"], hours=24.0)
        fan = collector.fetch_entity_state("switch.rack_fan")

    assert len(hist["sensor.rack_t"]) == 2
    assert hist["sensor.rack_t"][0][1] == 20.1
    assert hist["sensor.rack_t"][1][1] == 20.5
    assert hist["sensor.rack_h"][0][1] == 55.0
    assert fan == "off"


def test_ha_rest_collector_fetch_camera_snapshot():
    cfg = HaApiConfig(enabled=True, url="http://192.168.1.10:8123", token="dummy-token")
    ok_resp = MagicMock()
    ok_resp.content = b"\xff\xd8\xff\xe0dummyjpeg\xff\xd9"
    ok_resp.headers = {"content-type": "image/jpeg"}

    bad_resp = MagicMock()
    bad_resp.content = b"not an image"
    bad_resp.headers = {"content-type": "text/plain"}

    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.get.side_effect = [ok_resp, bad_resp]

    with patch("turing_screen.collectors.ha_rest.httpx.Client", return_value=mock_client):
        collector = HaRestCollector(cfg)
        raw = collector.fetch_camera_snapshot("camera.front_door_n1")
        assert raw == ok_resp.content
        with pytest.raises(ValueError):
            collector.fetch_camera_snapshot("camera.front_door_n1")


def test_ha_rest_collector_forecast_and_events():
    from datetime import datetime

    cfg = HaApiConfig(enabled=True, url="http://192.168.1.10:8123", token="dummy-token")
    today_iso = datetime.now().astimezone().replace(hour=12, minute=0, second=0, microsecond=0).isoformat()
    forecast_resp = MagicMock()
    forecast_resp.json.return_value = {
        "service_response": {
            "weather.forecast_home": {
                "forecast": [
                    {
                        "datetime": today_iso,
                        "condition": "rainy",
                        "templow": 9.9,
                        "temperature": 12.1,
                        "humidity": 95,
                        "precipitation": 4.4,
                    },
                    {
                        "datetime": "2099-01-01T04:00:00+00:00",
                        "condition": "partlycloudy",
                        "templow": 6.0,
                        "temperature": 11.0,
                        "humidity": 70,
                    },
                ]
            }
        }
    }

    hist_resp = MagicMock()
    hist_resp.json.return_value = [
        [
            {
                "entity_id": "event.door_motion",
                "state": "2026-12-13T08:42:00+00:00",
                "last_changed": "2026-12-13T08:42:00+00:00",
            },
            {
                "entity_id": "event.door_motion",
                "state": "unavailable",
                "last_changed": "2026-12-13T09:00:00+00:00",
            },
            {
                "entity_id": "event.door_motion",
                "state": "2026-12-13T08:42:00+00:00",
                "last_changed": "2026-12-13T09:00:05+00:00",
            },
        ],
        [
            {"entity_id": "switch.rack_fan", "state": "off", "last_changed": "2026-12-13T06:00:00+00:00"},
            {"entity_id": "switch.rack_fan", "state": "unavailable", "last_changed": "2026-12-13T06:30:00+00:00"},
            {"entity_id": "switch.rack_fan", "state": "off", "last_changed": "2026-12-13T06:30:05+00:00"},
            {"entity_id": "switch.rack_fan", "state": "on", "last_changed": "2026-12-13T07:10:00+00:00"},
        ],
        [
            {"entity_id": "sensor.washer_left_time", "state": "12", "last_changed": "2026-12-13T05:00:00+00:00"},
            {"entity_id": "sensor.washer_left_time", "state": "0", "last_changed": "2026-12-13T06:05:00+00:00"},
        ],
    ]

    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.post.return_value = forecast_resp
    mock_client.get.return_value = hist_resp

    with patch("turing_screen.collectors.ha_rest.httpx.Client", return_value=mock_client):
        collector = HaRestCollector(cfg)
        days = collector.fetch_weather_forecast("weather.forecast_home", days=3)
        events = collector.fetch_recent_events(
            {
                "event.door_motion": "门前摄像头",
                "switch.rack_fan": "弱电箱风扇",
                "sensor.washer_left_time": "博世洗衣机",
            }
        )

    assert len(days) == 2
    assert days[0].label == "今天"
    assert days[0].condition == "小雨"
    assert days[0].temp_low == 9.9
    assert days[1].condition == "多云"

    assert len(events) == 4
    assert events[0].entity_id == "event.door_motion"
    assert "检测到移动" in events[0].title
    assert any("洗涤已完成" in ev.title for ev in events)
    assert format_ha_state_event("switch.rack_fan", "风扇", "on", prev_state="off") == ("风扇 · 已开启", "设备运行中", "info")
    assert format_ha_state_event("switch.rack_fan", "风扇", "off", prev_state=None) is None


def test_clean_and_extract_ha_friendly_name():
    assert clean_ha_friendly_name("洗衣机  洗衣机 剩余时间") == "洗衣机"
    assert clean_ha_friendly_name("电热毯  电热毯 开关") == "电热毯"
    assert clean_ha_friendly_name("电热毯  开关 开关") == "电热毯"
    assert clean_ha_friendly_name("弱电箱风扇  开关 开关") == "弱电箱风扇"
    assert clean_ha_friendly_name("干燥箱  温湿度传感器 湿度") == "干燥箱"
    assert clean_ha_friendly_name("酒柜上层  温湿度传感器 温度") == "酒柜上层"
    assert clean_ha_friendly_name("摄像机 N1  AI检测 识别到画面变动") == "摄像机 N1"
    assert clean_ha_friendly_name("门外插座 开关") == "门外插座"
    assert clean_ha_friendly_name("门外插座 电源") == "门外插座"
    assert clean_ha_friendly_name("我的自定义洗衣机") == "我的自定义洗衣机"
    assert clean_ha_friendly_name("XiaoQiang CPU Temp") == "XiaoQiang CPU Temp"
    assert clean_ha_friendly_name("Bedroom Switch") == "Bedroom"
    assert clean_ha_friendly_name("开关") == "开关"
    assert clean_ha_friendly_name(None) == ""
    assert clean_ha_friendly_name("   ") == ""

    assert extract_ha_friendly_name({"entity_id": "sensor.x", "attributes": {"friendly_name": "波轮洗衣机  洗衣机 剩余时间"}}) == "波轮洗衣机"
    assert extract_ha_friendly_name({"entity_id": "sensor.x", "attributes": {}}) == ""
    assert extract_ha_friendly_name(None) == ""


def test_load_config_event_entities_null_and_list(tmp_path):
    from turing_screen.renderer.config import load_config

    dict_cfg = tmp_path / "dict.yaml"
    dict_cfg.write_text(
        "ha_api:\n"
        "  event_entities:\n"
        "    ' switch.fan ': null\n"
        "    event.door: '  Door Cam  '\n"
        "    null: ignored\n",
        encoding="utf-8",
    )
    loaded_dict = load_config(dict_cfg)
    assert loaded_dict.ha_api.event_entities == {
        "switch.fan": "",
        "event.door": "Door Cam",
    }

    list_cfg = tmp_path / "list.yaml"
    list_cfg.write_text(
        "ha_api:\n"
        "  event_entities:\n"
        "    - ' switch.fan '\n"
        "    - null\n"
        "    - '   '\n"
        "    - event.door\n",
        encoding="utf-8",
    )
    loaded_list = load_config(list_cfg)
    assert loaded_list.ha_api.event_entities == {
        "switch.fan": "",
        "event.door": "",
    }


def test_recent_events_dedupes_repeated_washer_and_entity_titles():
    from turing_screen.state import AppState, HomeEvent

    cfg = HaApiConfig(enabled=True, url="http://192.168.1.10:8123", token="dummy-token")
    hist_resp = MagicMock()
    hist_resp.json.return_value = [
        [
            {"entity_id": "sensor.washer_left_time", "state": "50", "last_changed": "2026-12-13T10:00:00+00:00"},
            {"entity_id": "sensor.washer_left_time", "state": "49", "last_changed": "2026-12-13T10:01:00+00:00"},
            {"entity_id": "sensor.washer_left_time", "state": "48", "last_changed": "2026-12-13T10:02:00+00:00"},
            {"entity_id": "sensor.washer_left_time", "state": "47", "last_changed": "2026-12-13T10:03:00+00:00"},
            {"entity_id": "sensor.washer_left_time", "state": "0", "last_changed": "2026-12-13T10:50:00+00:00"},
        ],
        [
            {"entity_id": "switch.rack_fan", "state": "off", "last_changed": "2026-12-13T09:00:00+00:00"},
            {"entity_id": "switch.rack_fan", "state": "on", "last_changed": "2026-12-13T09:30:00+00:00"},
        ],
    ]
    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.get.return_value = hist_resp

    with patch("turing_screen.collectors.ha_rest.httpx.Client", return_value=mock_client):
        events = HaRestCollector(cfg).fetch_recent_events(
            {"sensor.washer_left_time": "洗衣机", "switch.rack_fan": "弱电箱风扇"},
            hours=24.0,
            limit=12,
        )

    assert len(events) == 3
    titles = [ev.title for ev in events]
    assert titles == ["洗衣机 · 洗涤已完成", "洗衣机 · 运行中", "弱电箱风扇 · 已开启"]
    assert events[1].detail == "剩余 47"

    state = AppState()
    state.set_recent_events(events)
    state.push_event(
        HomeEvent(
            timestamp=events[1].timestamp + 120.0,
            title="洗衣机 · 运行中",
            detail="剩余 45",
            level="info",
            entity_id="sensor.washer_left_time",
        )
    )
    latest = state.get_recent_events(limit=10)
    running = [ev for ev in latest if ev.title == "洗衣机 · 运行中"]
    assert len(running) == 1
    assert running[0].detail == "剩余 45"


def test_ha_rest_collector_reuses_persistent_client_and_closes():
    cfg = HaApiConfig(
        enabled=True,
        url="http://192.168.1.10:8123",
        token="dummy-token",
        entities=[HaEntityBinding(key="pi_temp", entity_id="sensor.raspinfo")],
    )
    ok_resp = MagicMock()
    ok_resp.json.return_value = [{"entity_id": "sensor.raspinfo", "state": "48.0", "attributes": {}}]
    single_resp = MagicMock()
    single_resp.json.return_value = {"entity_id": "switch.rack_fan", "state": "on"}

    mock_client = MagicMock()
    mock_client.get.side_effect = [ok_resp, single_resp]

    with patch("turing_screen.collectors.ha_rest.httpx.Client", return_value=mock_client) as client_ctor:
        collector = HaRestCollector(cfg)
        assert collector.fetch_all() == {"pi_temp": "48.0"}
        assert collector.fetch_entity_state("switch.rack_fan") == "on"
        assert client_ctor.call_count == 1
        collector.close()
        mock_client.close.assert_called_once()
        assert collector._client is None


def test_ha_rest_poll_error_dedup_recovery_and_throttle(caplog):
    cfg = load_config(prefer_local=False)
    cfg.ha_api = HaApiConfig(
        enabled=True,
        url="http://192.168.1.10:8123",
        token="dummy-token",
        poll_interval_sec=30.0,
        entities=[HaEntityBinding(key="pi_temp", entity_id="sensor.raspinfo")],
    )
    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=True,
        enable_media=False,
        enable_ai_hud=False,
        enable_dsh_hud=False,
        enable_sleep_sync=False,
    )
    ok_payload = (
        {"pi_temp": "48.0"},
        {"sensor.raspinfo": {"state": "48.0", "attributes": {}}},
    )
    assert rt._ha_collector is not None
    with (
        caplog.at_level(logging.INFO, logger="turing_screen.app"),
        patch.object(
            rt._ha_collector,
            "fetch_all_with_states",
            side_effect=[
                RuntimeError("connection refused"),
                RuntimeError("connection refused"),
                RuntimeError("timed out"),
                ok_payload,
                ok_payload,
                RuntimeError("boom"),
                ok_payload,
            ],
        ),
    ):
        assert rt.poll_ha_once(render=False) == 0
        first_poll_at = rt._last_ha_poll
        assert first_poll_at > 0
        assert rt._ha_poll_fail_count == 1
        assert [r.getMessage() for r in caplog.records] == [
            "HA REST poll failed: connection refused"
        ]

        assert rt.poll_ha_once(render=False) == 0
        assert rt._last_ha_poll >= first_poll_at
        assert rt._ha_poll_fail_count == 2
        assert len(caplog.records) == 1

        assert rt.poll_ha_once(render=False) == 0
        assert rt._ha_poll_fail_count == 3
        assert [r.getMessage() for r in caplog.records] == [
            "HA REST poll failed: connection refused",
            "HA REST poll failed: timed out",
        ]

        assert rt.poll_ha_once(render=False) == 1
        assert rt._ha_poll_fail_count == 0
        assert rt._last_ha_poll_error is None
        assert caplog.records[-1].levelno == logging.INFO
        assert caplog.records[-1].getMessage() == "HA REST poll recovered (after 3 failed attempts)"

        count_before = len(caplog.records)
        assert rt.poll_ha_once(render=False) == 1
        assert len(caplog.records) == count_before

        assert rt.poll_ha_once(render=False) == 0
        assert caplog.records[-1].levelno == logging.WARNING
        assert caplog.records[-1].getMessage() == "HA REST poll failed: boom"

        assert rt.poll_ha_once(render=False) == 1
        assert caplog.records[-1].levelno == logging.INFO
        assert caplog.records[-1].getMessage() == "HA REST poll recovered"


def test_ha_forecast_poll_failure_backoff():
    cfg = load_config(prefer_local=False)
    cfg.ha_api = HaApiConfig(
        enabled=True,
        url="http://192.168.1.10:8123",
        token="dummy-token",
        poll_interval_sec=15.0,
        weather_entity_id="weather.home",
    )
    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=True,
        enable_media=False,
        enable_ai_hud=False,
        enable_dsh_hud=False,
        enable_sleep_sync=False,
    )
    assert rt._ha_collector is not None
    before = time.monotonic()
    with patch.object(rt._ha_collector, "fetch_weather_forecast", side_effect=RuntimeError("down")):
        assert rt.poll_ha_forecast_once() == 0
    assert rt._forecast_backoff_until >= before + 29.0

    sample_day = WeatherForecastDay(label="今天", condition="sunny", temp_low=10.0, temp_high=18.0)
    with patch.object(rt._ha_collector, "fetch_weather_forecast", return_value=[sample_day]):
        assert rt.poll_ha_forecast_once() == 1
    assert rt._forecast_backoff_until == 0.0
