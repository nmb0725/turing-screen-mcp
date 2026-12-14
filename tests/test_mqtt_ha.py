"""Tests for Home Assistant MQTT Discovery payloads and MqttHaBridge message handling."""

from __future__ import annotations

import io
import json
import threading
from unittest.mock import MagicMock, patch

from PIL import Image
import pytest

from turing_screen.app import DisplayRuntime
from turing_screen.collectors.ha_rest import fetch_camera_image_url
from turing_screen.integrations.mqtt_ha import (
    MqttHaBridge,
    build_discovery_messages,
    extract_json_path,
)
from turing_screen.renderer.config import (
    DEFAULT_CONFIG_PATH,
    HaApiConfig,
    MqttConfig,
    MqttSubscriptionConfig,
    load_config,
)
from turing_screen.state import ImageOverlay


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
    assert mock_cam.call_args.kwargs["toggle"] is True
    assert mock_cam.call_args.kwargs["automatic"] is True

    # 1. Retained transient messages (camera/notify/image/card/chart) must be ignored
    runtime.clear_overlay()
    with patch.object(runtime, "show_camera_url") as mock_cam_url:
        bridge.handle_message(
            "turing_screen/desk/camera",
            json.dumps({"image_url": "/api/camera_proxy/camera.front_door_n1"}).encode("utf-8"),
            retain=True,
        )
    mock_cam_url.assert_not_called()
    bridge.handle_message(
        "turing_screen/desk/notify",
        json.dumps({"title": "旧通知", "body": "ignore"}).encode("utf-8"),
        retain=True,
    )
    assert runtime.state.get_active_overlay() is None

    # 2. Live image_url camera message dispatches show_camera_url with toggle=False & automatic=True
    with patch.object(runtime, "show_camera_url", return_value={"ok": True, "action": "loading"}) as mock_cam_url:
        bridge.handle_message(
            "turing_screen/desk/camera",
            json.dumps(
                {
                    "image_url": "/api/camera_proxy/camera.front_door_n1?token=abc",
                    "caption": "门前有人",
                    "overlay_key": "camera:door",
                }
            ).encode("utf-8"),
        )
    mock_cam_url.assert_called_once()
    assert mock_cam_url.call_args.kwargs["image_url"] == "/api/camera_proxy/camera.front_door_n1?token=abc"
    assert mock_cam_url.call_args.kwargs["caption"] == "门前有人"
    assert mock_cam_url.call_args.kwargs["overlay_key"] == "camera:door"
    assert mock_cam_url.call_args.kwargs["toggle"] is False
    assert mock_cam_url.call_args.kwargs["automatic"] is True


def _png_bytes(rgb: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 36), rgb).save(buf, format="PNG")
    return buf.getvalue()


def test_fetch_camera_image_url_validation_and_runtime_dedup():
    ha_cfg = HaApiConfig(enabled=True, url="http://192.168.31.5:8123", token="ha-secret")

    # Rejects SSRF / loopback / metadata / non-http schemes
    for bad_url in (
        "",
        "file:///etc/passwd",
        "http://127.0.0.1:8080/cam.jpg",
        "http://169.254.169.254/latest/meta-data/",
        "https://example.com/cam.jpg",
    ):
        with pytest.raises(ValueError):
            fetch_camera_image_url(bad_url, ha_cfg=ha_cfg)

    # Attaches HA Bearer token for relative HA path; omits for third-party LAN IP
    seen_headers: list[dict[str, str]] = []

    class _FakeResp:
        def __init__(self, status_code: int, raw: bytes, ctype: str = "image/png"):
            self.status_code = status_code
            self._raw = raw
            self.headers = {"content-type": ctype}

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def iter_bytes(self):
            yield self._raw

    class _FakeClient:
        def __init__(self, **kwargs):
            assert kwargs.get("follow_redirects") is False

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def stream(self, method, url, headers=None):
            seen_headers.append(dict(headers or {}))
            if "redirect" in url:
                return _FakeResp(302, b"")
            if "oversize" in url:
                return _FakeResp(200, b"x" * 2048)
            return _FakeResp(200, _png_bytes((20, 120, 220)))

    with patch("turing_screen.collectors.ha_rest.httpx.Client", _FakeClient):
        raw_ha = fetch_camera_image_url("/api/camera_proxy/camera.front_door_n1", ha_cfg=ha_cfg)
        assert raw_ha.startswith(b"\x89PNG")
        assert seen_headers[-1].get("Authorization") == "Bearer ha-secret"

        raw_lan = fetch_camera_image_url("http://192.168.31.99/snap.png", ha_cfg=ha_cfg)
        assert raw_lan.startswith(b"\x89PNG")
        assert "Authorization" not in seen_headers[-1]

        with pytest.raises(ValueError, match="Redirects"):
            fetch_camera_image_url("http://192.168.31.99/redirect", ha_cfg=ha_cfg)
        with pytest.raises(ValueError, match="max size"):
            fetch_camera_image_url("http://192.168.31.99/oversize", ha_cfg=ha_cfg, max_bytes=1024)

    # Automatic show_camera_url fails silently without popping an error notice
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.ha_api = ha_cfg
    rt = DisplayRuntime(config=cfg, enable_hardware=False, enable_mqtt=False, enable_ha_api=False)
    with patch("turing_screen.app.fetch_camera_image_url", side_effect=RuntimeError("timeout")):
        res = rt.show_camera_url(
            "/api/camera_proxy/camera.front_door_n1",
            async_fetch=False,
            automatic=True,
        )
    assert res["action"] == "shown"
    assert rt.state.get_active_overlay() is None

    # Out-of-order concurrent fetches obey latest-wins (seq 1 does not overwrite seq 2)
    gate1 = threading.Event()
    entered1 = threading.Event()
    green = _png_bytes((10, 200, 40))
    red = _png_bytes((220, 20, 20))

    def _ordered_fetch(url, **kwargs):
        if "first" in url:
            entered1.set()
            gate1.wait(timeout=2.0)
            return red
        return green

    with patch("turing_screen.app.fetch_camera_image_url", side_effect=_ordered_fetch):
        rt.show_camera_url("/api/camera_proxy/first", overlay_key="camera:door", async_fetch=True)
        assert entered1.wait(timeout=1.0)
        rt.show_camera_url("/api/camera_proxy/second", overlay_key="camera:door", async_fetch=False)
        gate1.set()

    import time
    time.sleep(0.05)
    ov = rt.state.get_active_overlay()
    assert isinstance(ov, ImageOverlay)
    # Green (second) must remain on screen instead of red (first)
    assert ov.image.getpixel((32, 18))[1] > 150
