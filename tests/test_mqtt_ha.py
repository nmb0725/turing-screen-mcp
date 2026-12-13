"""Tests for Home Assistant MQTT Discovery payloads and MqttHaBridge message handling."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from turing_screen.app import DisplayRuntime
from turing_screen.integrations.mqtt_ha import (
    MqttHaBridge,
    build_discovery_messages,
    extract_json_path,
)
from turing_screen.renderer.config import DEFAULT_CONFIG_PATH, MqttConfig, MqttSubscriptionConfig, load_config


def test_extract_json_path():
    assert extract_json_path("24.8", None) == "24.8"
    assert extract_json_path('{"energy": {"power": 415}}', "energy.power") == "415"
    assert extract_json_path("not-json", "energy.power") == "not-json"


def test_build_discovery_messages():
    cfg = MqttConfig(
        enabled=True,
        topic_prefix="turing_screen/desk",
        discovery_prefix="homeassistant",
        device_name="Desk Screen",
        device_id="desk_35",
    )
    msgs = dict(build_discovery_messages(cfg, ["overview", "system", "night_clock"]))
    assert "homeassistant/light/desk_35/backlight/config" in msgs
    assert "homeassistant/select/desk_35/page/config" in msgs
    assert "homeassistant/button/desk_35/clear_overlay/config" in msgs

    light = msgs["homeassistant/light/desk_35/backlight/config"]
    assert light["name"] == "Backlight"
    assert light["default_entity_id"] == "light.desk_35_backlight"
    assert light["brightness_scale"] == 100
    assert light["command_topic"] == "turing_screen/desk/backlight/set"

    select = msgs["homeassistant/select/desk_35/page/config"]
    assert select["name"] == "Display Page"
    assert select["default_entity_id"] == "select.desk_35_page"
    assert select["options"] == ["overview", "system", "night_clock"]

    btn = msgs["homeassistant/button/desk_35/clear_overlay/config"]
    assert btn["name"] == "Clear Overlay"
    assert btn["default_entity_id"] == "button.desk_35_clear_overlay"


def test_mqtt_bridge_handle_messages():
    app_cfg = load_config(DEFAULT_CONFIG_PATH)
    mqtt_cfg = MqttConfig(
        enabled=True,
        topic_prefix="turing_screen/desk",
        subscriptions=[
            MqttSubscriptionConfig(key="home_power", topic="ha/energy/stat", json_path="power"),
        ],
    )
    runtime = DisplayRuntime(config=app_cfg, enable_hardware=False, enable_mqtt=False)

    fake_client = MagicMock()
    with patch("turing_screen.integrations.mqtt_ha.mqtt.Client", return_value=fake_client):
        bridge = MqttHaBridge(runtime, mqtt_cfg)

    bridge.handle_message("ha/energy/stat", b'{"power": 512}')
    assert runtime.state.get_sensor_str("home_power") == "512"

    bridge.handle_message("turing_screen/desk/sensor/living_temp", b"25.3")
    assert runtime.state.get_sensor_str("living_temp") == "25.3"

    bridge.handle_message("turing_screen/desk/brightness/set", b"35")
    assert runtime.state.brightness == 35

    bridge.handle_message("turing_screen/desk/backlight/set", b"OFF")
    assert runtime.state.screen_on is False
    bridge.handle_message("turing_screen/desk/backlight/set", b"ON")
    assert runtime.state.screen_on is True

    bridge.handle_message("turing_screen/desk/page/set", b"night_clock")
    assert runtime.state.active_page_id == "night_clock"

    bridge.handle_message(
        "turing_screen/desk/notify",
        json.dumps({"title": "HA", "body": "门未关", "level": "alert", "duration_sec": 8}).encode("utf-8"),
    )
    assert runtime.state.snapshot_status()["overlay_type"] == "notice"

    bridge.handle_message(
        "turing_screen/desk/card",
        json.dumps({"title": "卡片", "items": [{"label": "A", "value": "1"}]}).encode("utf-8"),
    )
    assert runtime.state.snapshot_status()["overlay_type"] == "card"

    bridge.handle_message("turing_screen/desk/overlay/clear", b"PRESS")
    assert runtime.state.snapshot_status()["overlay_active"] is False

    with patch.object(runtime, "show_ha_history_chart", return_value={"ok": True, "action": "loading"}) as mock_chart:
        bridge.handle_message(
            "turing_screen/desk/chart",
            json.dumps(
                {
                    "title": "弱电箱 · 近24h温湿度",
                    "hours": 24,
                    "duration_sec": 30,
                    "chart_key": "rack_env:24",
                    "series": [{"entity_id": "sensor.rack_t", "label": "温度", "unit": "°C"}],
                }
            ).encode("utf-8"),
        )
    mock_chart.assert_called_once()
    assert mock_chart.call_args.kwargs["hours"] == 24.0
    assert mock_chart.call_args.kwargs["chart_key"] == "rack_env:24"

    with patch.object(runtime, "show_ha_camera_snapshot", return_value={"ok": True, "action": "loading"}) as mock_cam:
        bridge.handle_message(
            "turing_screen/desk/camera",
            json.dumps(
                {
                    "entity_id": "camera.front_door_n1",
                    "caption": "门前画面",
                    "duration_sec": 20,
                    "toggle": True,
                    "overlay_key": "camera:door",
                }
            ).encode("utf-8"),
        )
    mock_cam.assert_called_once()
    assert mock_cam.call_args.kwargs["entity_id"] == "camera.front_door_n1"
    assert mock_cam.call_args.kwargs["duration_sec"] == 20.0
    assert mock_cam.call_args.kwargs["overlay_key"] == "camera:door"
