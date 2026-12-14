"""Tests for the Turing 3.5" Smart Screen MCP Server tools."""

from __future__ import annotations

import asyncio
import base64
import io
import json
from unittest.mock import MagicMock

import httpx
from PIL import Image

from turing_screen.app import DisplayRuntime
from turing_screen.mcp_server import HttpApiBackend, LocalRuntimeBackend, create_mcp_server
from turing_screen.renderer.config import DEFAULT_CONFIG_PATH, load_config


def test_mcp_server_all_tools():
    runtime = DisplayRuntime(
        config=load_config(DEFAULT_CONFIG_PATH),
        enable_hardware=False,
        enable_mqtt=False,
        enable_media=False,
    )
    mcp = create_mcp_server(LocalRuntimeBackend(runtime))

    async def _run() -> None:
        tools = await mcp.list_tools()
        names = {t.name for t in tools}
        assert {
            "screen_show_notice",
            "screen_render_card",
            "screen_show_image",
            "screen_clear_overlay",
            "screen_set_sensor",
            "screen_switch_page",
            "screen_set_brightness",
            "screen_set_power",
            "screen_show_ha_chart",
            "screen_show_ha_camera",
            "screen_set_chart_theme",
            "screen_show_ai_trends",
            "screen_get_status",
            "screen_get_preview",
        }.issubset(names)

        await mcp.call_tool("screen_set_sensor", {"key": "living_temp", "value": "27.0"})
        await mcp.call_tool("screen_switch_page", {"page_id": "event_feed"})
        await mcp.call_tool("screen_set_brightness", {"percent": 65})
        await mcp.call_tool("screen_set_power", {"on": True})
        await mcp.call_tool(
            "screen_render_card",
            {
                "title": "MCP 测试卡片",
                "items": [{"label": "状态", "value": "OK", "color": "#34D399"}],
                "chart_values": [10, 30, 20, 40],
                "footer": "via MCP",
                "duration_sec": 10,
            },
        )
        assert runtime.state.snapshot_status()["overlay_type"] == "card"

        buf = io.BytesIO()
        Image.new("RGB", (32, 32), (255, 100, 0)).save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        await mcp.call_tool("screen_show_image", {"image_base64": b64, "caption": "MCP图"})
        assert runtime.state.snapshot_status()["overlay_type"] == "image"

        await mcp.call_tool("screen_show_notice", {"title": "MCP通知", "body": "完成", "level": "info"})
        assert runtime.state.snapshot_status()["overlay_type"] == "notice"

        await mcp.call_tool("screen_clear_overlay", {})
        assert runtime.state.snapshot_status()["overlay_active"] is False

        preview_res = await mcp.call_tool("screen_get_preview", {})
        assert preview_res is not None
        status_res = await mcp.call_tool("screen_get_status", {})
        assert status_res is not None

    asyncio.run(_run())


def test_mcp_server_ha_chart_camera_and_chart_theme():
    runtime = DisplayRuntime(
        config=load_config(DEFAULT_CONFIG_PATH),
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
    )
    mock_collector = MagicMock()
    mock_collector.fetch_history.return_value = {
        "sensor.xiaoqiang_cpu_temp": [(1000.0, 47.0), (2000.0, 48.5)],
        "sensor.rack_temp": [(1000.0, 26.2), (2000.0, 26.8)],
    }

    def _fake_state(entity_id: str):
        if entity_id == "sensor.sub_humidity":
            return "42"
        return "on"

    mock_collector.fetch_entity_state.side_effect = _fake_state
    img_buf = io.BytesIO()
    Image.new("RGB", (64, 36), (40, 120, 200)).save(img_buf, format="JPEG")
    mock_collector.fetch_camera_snapshot.return_value = img_buf.getvalue()
    runtime._ha_collector = mock_collector

    mcp = create_mcp_server(LocalRuntimeBackend(runtime))

    async def _run() -> None:
        await mcp.call_tool("screen_set_chart_theme", {"theme": "inverted"})
        assert runtime.state.chart_theme == "inverted"
        await mcp.call_tool("screen_set_chart_theme", {"theme": "dark"})
        assert runtime.state.chart_theme == "dark"
        await mcp.call_tool("screen_set_chart_theme", {"theme": "phosphor"})
        assert runtime.state.chart_theme == "phosphor"
        await mcp.call_tool("screen_set_chart_theme", {"theme": "toggle"})
        assert runtime.state.chart_theme == "inverted"
        assert runtime.state.snapshot_status()["overlay_active"] is False

        chart_args = {
            "title": "Router & Rack Temp",
            "series": [
                {
                    "entity_id": "sensor.xiaoqiang_cpu_temp",
                    "label": "R3D",
                    "unit": "°C",
                    "min_span": 12.0,
                    "sub_entity_id": "sensor.sub_humidity",
                    "sub_unit": "%",
                },
                {
                    "entity_id": "sensor.rack_temp",
                    "label": "Rack",
                    "unit": "°C",
                },
            ],
            "hours": 24,
            "duration_sec": 30,
            "status_entity_id": "switch.fan_1",
            "status_label": "Fan 1",
            "status_entity_id2": "switch.fan_2",
            "status_label2": "Fan 2",
            "toggle": True,
            "chart_key": "r3d_rack:24",
            "theme": "inverted",
        }
        await mcp.call_tool("screen_show_ha_chart", chart_args)
        assert runtime.state.snapshot_status()["overlay_type"] == "chart"
        overlay = runtime.state.get_active_overlay()
        assert overlay is not None and overlay.theme == "inverted"
        await mcp.call_tool("screen_show_ha_chart", chart_args)
        assert runtime.state.snapshot_status()["overlay_active"] is False

        cam_args = {
            "entity_id": "camera.front_door_n1",
            "caption": "Front Door",
            "duration_sec": 20,
            "toggle": True,
            "overlay_key": "camera:door",
        }
        await mcp.call_tool("screen_show_ha_camera", cam_args)
        assert runtime.state.snapshot_status()["overlay_type"] == "image"
        await mcp.call_tool("screen_show_ha_camera", cam_args)
        assert runtime.state.snapshot_status()["overlay_active"] is False

    asyncio.run(_run())


def test_http_api_backend_ha_and_theme_tools(monkeypatch):
    recorded: list[dict[str, object]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        recorded.append(
            {
                "method": request.method,
                "path": request.url.path,
                "body": body,
                "timeout": request.extensions.get("timeout"),
            }
        )
        if request.url.path == "/api/sd/chart_theme/toggle":
            return httpx.Response(200, json={"ok": True, "chart_theme": "phosphor"})
        if request.url.path == "/api/control":
            return httpx.Response(200, json={"chart_theme": "inverted"})
        return httpx.Response(200, json={"ok": True, "action": "shown"})

    transport = httpx.MockTransport(_handler)
    real_client = httpx.Client

    def _patched_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr("turing_screen.mcp_server.httpx.Client", _patched_client)
    backend = HttpApiBackend(base_url="http://127.0.0.1:8765", timeout=10.0)

    chart_res = backend.show_ha_chart(
        title="R3D",
        series=[{"entity_id": "sensor.xiaoqiang_cpu_temp"}],
        hours=24.0,
        status_entity_id="switch.fan",
        status_label="Fan",
        theme="inverted",
    )
    assert chart_res["action"] == "shown"
    assert recorded[-1]["method"] == "POST"
    assert recorded[-1]["path"] == "/api/chart/ha"
    assert recorded[-1]["timeout"]["read"] >= 20.0
    assert recorded[-1]["body"]["theme"] == "inverted"
    assert recorded[-1]["body"]["series"] == [{"entity_id": "sensor.xiaoqiang_cpu_temp"}]

    cam_res = backend.show_ha_camera(
        entity_id="camera.front_door_n1",
        caption="Front Door",
        duration_sec=20.0,
        overlay_key="camera:door",
    )
    assert cam_res["action"] == "shown"
    assert recorded[-1]["method"] == "POST"
    assert recorded[-1]["path"] == "/api/camera/ha"
    assert recorded[-1]["timeout"]["read"] >= 20.0
    assert recorded[-1]["body"]["entity_id"] == "camera.front_door_n1"
    assert recorded[-1]["body"]["overlay_key"] == "camera:door"

    theme_res = backend.set_chart_theme("inverted")
    assert theme_res == {"chart_theme": "inverted"}
    assert recorded[-1]["method"] == "POST"
    assert recorded[-1]["path"] == "/api/control"
    assert recorded[-1]["body"] == {"chart_theme": "inverted"}

    toggle_res = backend.set_chart_theme("toggle")
    assert toggle_res == {"chart_theme": "phosphor"}
    assert recorded[-1]["method"] == "GET"
    assert recorded[-1]["path"] == "/api/sd/chart_theme/toggle"
