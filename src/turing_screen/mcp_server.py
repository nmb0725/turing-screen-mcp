"""MCP Server exposing Turing 3.5" Smart Screen controls and dynamic rendering to AI agents."""

from __future__ import annotations

import base64
import io
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import httpx
from PIL import Image

try:
    from mcp.server.mcpserver import Image as McpImage
    from mcp.server.mcpserver import MCPServer
except ImportError:  # pragma: no cover - mcp 1.x compatibility
    from mcp.server.fastmcp import FastMCP as MCPServer
    from mcp.server.fastmcp import Image as McpImage

from .state import CardItem

if TYPE_CHECKING:
    from .app import DisplayRuntime


class ScreenBackend(Protocol):
    """Abstraction shared by in-process runtime and HTTP API proxy backends."""

    def show_notice(self, title: str, body: str, level: str = "info", duration_sec: float = 10.0) -> dict[str, Any]: ...

    def render_card(
        self,
        title: str,
        items: list[dict[str, Any]],
        chart_values: list[float] | None = None,
        footer: str = "",
        duration_sec: float = 15.0,
    ) -> dict[str, Any]: ...

    def show_image_bytes(self, raw_bytes: bytes, caption: str = "", duration_sec: float = 15.0) -> dict[str, Any]: ...

    def clear_overlay(self) -> dict[str, Any]: ...

    def set_sensor(self, key: str, value: str, unit: str = "", label: str = "") -> dict[str, Any]: ...

    def switch_page(self, page_id: str) -> dict[str, Any]: ...

    def set_brightness(self, percent: int) -> dict[str, Any]: ...

    def set_power(self, on: bool) -> dict[str, Any]: ...

    def get_status(self) -> dict[str, Any]: ...

    def get_preview_png(self) -> bytes: ...


class LocalRuntimeBackend:
    """Direct in-process backend for standalone MCP mode and unit tests."""

    def __init__(self, runtime: DisplayRuntime) -> None:
        self.runtime = runtime

    def show_notice(self, title: str, body: str, level: str = "info", duration_sec: float = 10.0) -> dict[str, Any]:
        self.runtime.show_notice(title=title, body=body, level=level, duration_sec=duration_sec)
        return {"ok": True}

    def render_card(
        self,
        title: str,
        items: list[dict[str, Any]],
        chart_values: list[float] | None = None,
        footer: str = "",
        duration_sec: float = 15.0,
    ) -> dict[str, Any]:
        card_items = [
            CardItem(
                label=str(it.get("label", "")),
                value=str(it.get("value", "")),
                unit=str(it.get("unit", "")),
                color=str(it.get("color", "")),
            )
            for it in items
        ]
        self.runtime.show_card(
            title=title,
            items=card_items,
            chart_values=chart_values or [],
            footer=footer,
            duration_sec=duration_sec,
        )
        return {"ok": True}

    def show_image_bytes(self, raw_bytes: bytes, caption: str = "", duration_sec: float = 15.0) -> dict[str, Any]:
        img = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
        self.runtime.show_image(img, caption=caption, duration_sec=duration_sec)
        return {"ok": True}

    def clear_overlay(self) -> dict[str, Any]:
        self.runtime.clear_overlay()
        return {"ok": True}

    def set_sensor(self, key: str, value: str, unit: str = "", label: str = "") -> dict[str, Any]:
        self.runtime.set_sensor(key=key, value=value, unit=unit, label=label)
        return {"ok": True}

    def switch_page(self, page_id: str) -> dict[str, Any]:
        active = self.runtime.set_page(page_id)
        return {"active_page_id": active}

    def set_brightness(self, percent: int) -> dict[str, Any]:
        val = self.runtime.set_brightness(percent)
        return {"brightness": val}

    def set_power(self, on: bool) -> dict[str, Any]:
        state = self.runtime.set_power(on)
        return {"screen_on": state}

    def get_status(self) -> dict[str, Any]:
        return self.runtime.state.snapshot_status()

    def get_preview_png(self) -> bytes:
        return self.runtime.get_latest_png()


class HttpApiBackend:
    """Proxy backend forwarding MCP calls to a running `run_preview.py` daemon over HTTP."""

    def __init__(self, base_url: str = "http://127.0.0.1:8765", timeout: float = 10.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        with httpx.Client(base_url=self.base_url, timeout=self.timeout) as client:
            resp = client.post(path, json=payload)
            resp.raise_for_status()
            return resp.json()

    def show_notice(self, title: str, body: str, level: str = "info", duration_sec: float = 10.0) -> dict[str, Any]:
        return self._post(
            "/api/notify",
            {"title": title, "body": body, "level": level, "duration_sec": duration_sec},
        )

    def render_card(
        self,
        title: str,
        items: list[dict[str, Any]],
        chart_values: list[float] | None = None,
        footer: str = "",
        duration_sec: float = 15.0,
    ) -> dict[str, Any]:
        return self._post(
            "/api/card",
            {
                "title": title,
                "items": items,
                "chart_values": chart_values or [],
                "footer": footer,
                "duration_sec": duration_sec,
            },
        )

    def show_image_bytes(self, raw_bytes: bytes, caption: str = "", duration_sec: float = 15.0) -> dict[str, Any]:
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        return self._post(
            "/api/image/base64",
            {"image_base64": b64, "caption": caption, "duration_sec": duration_sec},
        )

    def clear_overlay(self) -> dict[str, Any]:
        return self._post("/api/control", {"clear_overlay": True})

    def set_sensor(self, key: str, value: str, unit: str = "", label: str = "") -> dict[str, Any]:
        return self._post("/api/sensor", {"key": key, "value": value, "unit": unit, "label": label})

    def switch_page(self, page_id: str) -> dict[str, Any]:
        return self._post("/api/control", {"page_id": page_id})

    def set_brightness(self, percent: int) -> dict[str, Any]:
        return self._post("/api/control", {"brightness": percent})

    def set_power(self, on: bool) -> dict[str, Any]:
        return self._post("/api/control", {"power": on})

    def get_status(self) -> dict[str, Any]:
        with httpx.Client(base_url=self.base_url, timeout=self.timeout) as client:
            resp = client.get("/api/status")
            resp.raise_for_status()
            return resp.json()

    def get_preview_png(self) -> bytes:
        with httpx.Client(base_url=self.base_url, timeout=self.timeout) as client:
            resp = client.get("/api/frame.png")
            resp.raise_for_status()
            return resp.content


def create_mcp_server(backend: ScreenBackend, name: str = "turing-screen") -> MCPServer:
    """Create an MCPServer with 10 desktop HUD tools backed by ScreenBackend."""
    mcp = MCPServer(name)

    @mcp.tool()
    def screen_show_notice(
        title: str,
        body: str,
        level: str = "info",
        duration_sec: float = 10.0,
    ) -> dict[str, Any]:
        """Display a temporary notification card on the 3.5-inch desk screen (levels: info, warn, alert)."""
        return backend.show_notice(title=title, body=body, level=level, duration_sec=duration_sec)

    @mcp.tool()
    def screen_render_card(
        title: str,
        items: list[dict[str, Any]],
        chart_values: list[float] | None = None,
        footer: str = "",
        duration_sec: float = 15.0,
    ) -> dict[str, Any]:
        """Render a dynamic 480x320 card with key-value items ([{label, value, unit?, color?}]) and optional chart_values."""
        return backend.render_card(
            title=title,
            items=items,
            chart_values=chart_values,
            footer=footer,
            duration_sec=duration_sec,
        )

    @mcp.tool()
    def screen_show_image(
        image_path: str = "",
        image_base64: str = "",
        caption: str = "",
        duration_sec: float = 15.0,
    ) -> dict[str, Any]:
        """Display an image (PNG/JPEG) on the 3.5-inch screen from a local file path or base64 string."""
        if image_path:
            raw = Path(image_path).read_bytes()
        elif image_base64:
            b64 = image_base64.strip()
            if "," in b64 and b64.startswith("data:"):
                b64 = b64.split(",", 1)[1]
            raw = base64.b64decode(b64)
        else:
            raise ValueError("Either image_path or image_base64 must be provided")
        return backend.show_image_bytes(raw_bytes=raw, caption=caption, duration_sec=duration_sec)

    @mcp.tool()
    def screen_clear_overlay() -> dict[str, Any]:
        """Dismiss any active notice/card/image overlay and return to the active dashboard page."""
        return backend.clear_overlay()

    @mcp.tool()
    def screen_set_sensor(key: str, value: str, unit: str = "", label: str = "") -> dict[str, Any]:
        """Update a named sensor slot value in the shared dashboard state."""
        return backend.set_sensor(key=key, value=value, unit=unit, label=label)

    @mcp.tool()
    def screen_switch_page(page_id: str) -> dict[str, Any]:
        """Switch the active dashboard page (e.g. overview, system, home_clock, night_clock)."""
        return backend.switch_page(page_id=page_id)

    @mcp.tool()
    def screen_set_brightness(percent: int) -> dict[str, Any]:
        """Set display backlight brightness from 0 to 100."""
        return backend.set_brightness(percent=percent)

    @mcp.tool()
    def screen_set_power(on: bool) -> dict[str, Any]:
        """Turn the display backlight on (True) or off (False)."""
        return backend.set_power(on=on)

    @mcp.tool()
    def screen_get_status() -> dict[str, Any]:
        """Get current display status, active page, hardware port, HA connection, and sensor snapshot."""
        return backend.get_status()

    @mcp.tool()
    def screen_get_preview() -> McpImage:
        """Capture the current 480x320 rendered screen frame as a PNG image."""
        png = backend.get_preview_png()
        return McpImage(data=png, format="png")

    return mcp
