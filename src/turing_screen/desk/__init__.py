"""LAN touch desk console subpackage (/desk) and optional Orca remote plugin."""

from .ha_rooms import (
    DEFAULT_QUICK_QUERIES,
    DeskRoomsStore,
    build_ha_rooms_snapshot,
    fetch_ha_ws_registry,
)
from .html import (
    render_desk_console_html,
    render_desk_ipad2_html,
    render_desk_mic_test_html,
    render_desk_touch_icon_png,
)
from .orca_hub import DeskOrcaHub, LocalSuggestClient
from .router import create_desk_router
from .voice_bridge import DeskVoiceBridge

__all__ = [
    "DEFAULT_QUICK_QUERIES",
    "DeskOrcaHub",
    "DeskRoomsStore",
    "DeskVoiceBridge",
    "LocalSuggestClient",
    "build_ha_rooms_snapshot",
    "create_desk_router",
    "fetch_ha_ws_registry",
    "render_desk_console_html",
    "render_desk_ipad2_html",
    "render_desk_mic_test_html",
    "render_desk_touch_icon_png",
]
