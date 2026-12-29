"""LAN touch desk console subpackage (/desk) and optional Orca remote plugin."""

from .html import render_desk_console_html
from .monitor import DEFAULT_QUICK_QUERIES, DeskMonitorCache, build_ha_monitor_snapshot
from .orca_plugin import DeskOrcaPlugin, OrcaProxyClient, SuggestBridge

__all__ = [
    "DEFAULT_QUICK_QUERIES",
    "DeskMonitorCache",
    "DeskOrcaPlugin",
    "OrcaProxyClient",
    "SuggestBridge",
    "build_ha_monitor_snapshot",
    "render_desk_console_html",
]
