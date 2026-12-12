"""Tests for the Turing 3.5" Smart Screen MCP Server tools."""

from __future__ import annotations

import asyncio
import base64
import io

from PIL import Image

from turing_screen.app import DisplayRuntime
from turing_screen.mcp_server import LocalRuntimeBackend, create_mcp_server
from turing_screen.renderer.config import DEFAULT_CONFIG_PATH, load_config


def test_mcp_server_all_tools():
    runtime = DisplayRuntime(config=load_config(DEFAULT_CONFIG_PATH), enable_hardware=False, enable_mqtt=False)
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
            "screen_get_status",
            "screen_get_preview",
        }.issubset(names)

        await mcp.call_tool("screen_set_sensor", {"key": "living_temp", "value": "27.0"})
        await mcp.call_tool("screen_switch_page", {"page_id": "homelab"})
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
