"""Tests for the FastAPI browser virtual screen preview and public HTTP API endpoints."""

import base64
import io
import time
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
from PIL import Image

from turing_screen.app import DisplayRuntime
from turing_screen.preview import create_app
from turing_screen.renderer.config import DEFAULT_CONFIG_PATH, load_config


def test_virtual_preview_and_public_api_endpoints():
    runtime = DisplayRuntime(config=load_config(DEFAULT_CONFIG_PATH), enable_hardware=False)
    app = create_app(runtime, manage_lifecycle=False)
    client = TestClient(app)

    resp_home = client.get("/")
    assert resp_home.status_code == 200
    assert "虚拟屏预览" in resp_home.text

    resp_png = client.get("/preview/frame.png")
    assert resp_png.status_code == 200
    assert resp_png.headers["content-type"] == "image/png"
    im = Image.open(io.BytesIO(resp_png.content))
    assert im.size == (480, 320)

    resp_status = client.get("/api/status")
    assert resp_status.status_code == 200
    st = resp_status.json()
    assert st["active_page_id"] == "overview"
    assert st["hardware_connected"] is False

    assert client.post("/preview/page", json={"page_id": "homelab"}).json()["active_page_id"] == "homelab"
    assert client.post("/preview/brightness", json={"brightness": 55}).json()["brightness"] == 55
    assert client.post("/preview/power", json={"on": False}).json()["screen_on"] is False
    assert client.post("/preview/power", json={"on": True}).json()["screen_on"] is True

    # /api/sensor
    assert client.post("/api/sensor", json={"key": "living_temp", "value": "26.1"}).status_code == 200
    assert client.get("/api/status").json()["sensors"]["living_temp"] == "26.1"

    # /api/notify
    assert client.post(
        "/api/notify",
        json={"title": "门铃", "body": "快递到了", "level": "info", "duration_sec": 5},
    ).status_code == 200
    assert client.get("/api/status").json()["overlay_type"] == "notice"

    # /api/card
    assert client.post(
        "/api/card",
        json={
            "title": "AI 卡片",
            "items": [{"label": "CPU", "value": "12", "unit": "%"}],
            "chart_values": [10, 20, 15],
            "footer": "test",
            "duration_sec": 5,
        },
    ).status_code == 200
    assert client.get("/api/status").json()["overlay_type"] == "card"

    # /api/image (multipart upload)
    img_buf = io.BytesIO()
    Image.new("RGB", (64, 64), (10, 150, 220)).save(img_buf, format="PNG")
    raw_png = img_buf.getvalue()
    assert client.post(
        "/api/image",
        files={"file": ("snap.png", raw_png, "image/png")},
        data={"caption": "抓拍", "duration_sec": "5"},
    ).status_code == 200
    assert client.get("/api/status").json()["overlay_type"] == "image"

    # /api/image/base64 + /api/control
    b64 = base64.b64encode(raw_png).decode("ascii")
    assert client.post("/api/image/base64", json={"image_base64": b64, "caption": "b64"}).status_code == 200
    ctrl = client.post(
        "/api/control",
        json={"clear_overlay": True, "page_id": "night_clock", "brightness": 15, "power": True},
    )
    assert ctrl.status_code == 200
    ctrl_json = ctrl.json()
    assert ctrl_json["overlay_active"] is False
    assert ctrl_json["active_page_id"] == "night_clock"
    assert ctrl_json["brightness"] == 15
    assert client.get("/api/frame.png").status_code == 200


def test_embedded_streamable_http_mcp_endpoint():
    runtime = DisplayRuntime(config=load_config(DEFAULT_CONFIG_PATH), enable_hardware=False)
    app = create_app(runtime, manage_lifecycle=False)
    with TestClient(app) as client:
        headers = {"Accept": "application/json, text/event-stream"}
        init_resp = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "1.0"},
                },
            },
        )
        assert init_resp.status_code == 200
        assert "turing-screen" in init_resp.text

        list_resp = client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert list_resp.status_code == 200
        tools = {t["name"] for t in list_resp.json()["result"]["tools"]}
        assert "screen_render_card" in tools
        assert "screen_get_preview" in tools


def test_stream_deck_get_endpoints():
    runtime = DisplayRuntime(config=load_config(DEFAULT_CONFIG_PATH), enable_hardware=False)
    app = create_app(runtime, manage_lifecycle=False)
    client = TestClient(app)

    assert client.get("/api/sd/page/next").json()["active_page_id"] == "homelab"
    assert client.get("/api/sd/page/overview").json()["active_page_id"] == "overview"
    assert client.get("/api/sd/page/nonexistent").status_code == 404

    assert client.get("/api/sd/power/toggle").json()["screen_on"] is False
    assert client.get("/api/sd/power/on").json()["screen_on"] is True
    assert client.get("/api/sd/power/invalid").status_code == 400

    assert client.get("/api/sd/brightness/down").json()["brightness"] == 35
    assert client.get("/api/sd/brightness/20").json()["brightness"] == 20
    assert client.get("/api/sd/brightness/up").json()["brightness"] == 35
    assert client.get("/api/sd/brightness/999").status_code == 400

    assert client.get("/api/sd/notify?title=ON%20AIR&body=Focus&level=warn&duration_sec=10").status_code == 200
    assert client.get("/api/status").json()["overlay_type"] == "notice"

    assert client.get("/api/sd/card/status").status_code == 200
    assert client.get("/api/status").json()["overlay_type"] == "card"

    assert client.get("/api/sd/overlay/clear").status_code == 200
    assert client.get("/api/status").json()["overlay_active"] is False


def test_ha_history_chart_endpoints():
    runtime = DisplayRuntime(config=load_config(DEFAULT_CONFIG_PATH), enable_hardware=False)
    now = time.time()
    mock_collector = MagicMock()
    mock_collector.fetch_history.return_value = {
        "sensor.rack_t": [(now - 3600, 20.1), (now - 300, 20.4)],
        "sensor.rack_h": [(now - 3600, 53.0), (now - 300, 57.0)],
    }
    mock_collector.fetch_entity_state.return_value = "off"
    runtime._ha_collector = mock_collector

    app = create_app(runtime, manage_lifecycle=False)
    client = TestClient(app)

    payload = {
        "title": "弱电箱 · 近24h温湿度",
        "hours": 24,
        "duration_sec": 30,
        "status_entity_id": "switch.rack_fan",
        "status_label": "风扇",
        "chart_key": "rack_env:24",
        "series": [
            {"entity_id": "sensor.rack_t", "label": "温度", "unit": "°C", "color": "#FBBF24", "decimals": 1},
            {"entity_id": "sensor.rack_h", "label": "湿度", "unit": "%", "color": "#38BDF8", "decimals": 0},
        ],
    }
    res1 = client.post("/api/chart/ha", json=payload)
    assert res1.status_code == 200
    assert res1.json()["action"] == "shown"
    assert client.get("/api/status").json()["overlay_type"] == "chart"

    # Second call with same chart_key toggles off the overlay
    res2 = client.post("/api/chart/ha", json=payload)
    assert res2.status_code == 200
    assert res2.json()["action"] == "cleared"
    assert client.get("/api/status").json()["overlay_active"] is False

    # Stream Deck GET endpoint
    sd_res = client.get(
        "/api/sd/chart/ha",
        params={
            "entity_id": "sensor.rack_t",
            "entity_id2": "sensor.rack_h",
            "title": "弱电箱",
            "hours": 24,
            "chart_key": "rack_sd",
        },
    )
    assert sd_res.status_code == 200
    time.sleep(0.1)
    assert client.get("/api/status").json()["overlay_type"] == "chart"


def test_ha_camera_snapshot_endpoints():
    runtime = DisplayRuntime(config=load_config(DEFAULT_CONFIG_PATH), enable_hardware=False)
    buf = io.BytesIO()
    Image.new("RGB", (640, 360), (20, 80, 140)).save(buf, format="JPEG")
    jpeg_bytes = buf.getvalue()

    mock_collector = MagicMock()
    mock_collector.fetch_camera_snapshot.return_value = jpeg_bytes
    runtime._ha_collector = mock_collector

    app = create_app(runtime, manage_lifecycle=False)
    client = TestClient(app)

    payload = {
        "entity_id": "camera.front_door_n1",
        "caption": "门前画面",
        "duration_sec": 20,
        "toggle": True,
        "overlay_key": "camera:door",
    }
    res1 = client.post("/api/camera/ha", json=payload)
    assert res1.status_code == 200
    assert res1.json()["action"] == "shown"
    assert client.get("/api/status").json()["overlay_type"] == "image"

    # Repeat press with toggle=True clears overlay
    res2 = client.post("/api/camera/ha", json=payload)
    assert res2.status_code == 200
    assert res2.json()["action"] == "cleared"
    assert client.get("/api/status").json()["overlay_active"] is False

    # toggle=False refreshes without clearing active overlay
    assert client.post("/api/camera/ha", json=payload).json()["action"] == "shown"
    res3 = client.post(
        "/api/camera/ha",
        json={**payload, "duration_sec": 60, "toggle": False},
    )
    assert res3.status_code == 200
    assert res3.json()["action"] == "shown"
    assert client.get("/api/status").json()["overlay_type"] == "image"

    # Stream Deck GET endpoint (clears first, then loads async)
    client.post("/api/control", json={"clear_overlay": True})
    sd_res = client.get(
        "/api/sd/camera/ha",
        params={"entity_id": "camera.front_door_n1", "caption": "门前画面", "overlay_key": "camera:door"},
    )
    assert sd_res.status_code == 200
    time.sleep(0.1)
    assert client.get("/api/status").json()["overlay_type"] == "image"
