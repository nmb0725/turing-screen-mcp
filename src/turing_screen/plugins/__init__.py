"""In-process plugin framework and built-in/external plugin implementations."""

from .base import (
    PluginHostContext,
    PluginNavLink,
    PluginSettingField,
    PluginStatus,
    PluginValidationError,
    RuntimePlugin,
)
from .desk_console import DeskConsolePlugin
from .manager import PluginManager
from .pixel_cat import PixelCatBridge, PixelCatPlugin

__all__ = [
    "DeskConsolePlugin",
    "PixelCatBridge",
    "PixelCatPlugin",
    "PluginHostContext",
    "PluginManager",
    "PluginNavLink",
    "PluginSettingField",
    "PluginStatus",
    "PluginValidationError",
    "RuntimePlugin",
]
