"""Core contracts for Turing Screen in-process runtime plugins."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

from fastapi import APIRouter

from ..renderer.config import AppConfig
from ..state import AiContextState, DshContextState, MediaPlaybackState, SystemMetrics
from ..voice.xiaoai import XiaoaiSpeakerConfig

FieldType = Literal["bool", "str", "int", "float", "select"]
FieldGroup = Literal["primary", "basic", "sources", "advanced"]
StatusTone = Literal["ok", "warn", "error", "neutral"]


@dataclass(slots=True)
class PluginNavLink:
    label: str
    href: str
    id: str = ""
    active_when_enabled: bool = True

    def to_dict(self, *, plugin_id: str, enabled: bool) -> dict[str, Any]:
        return {
            "plugin_id": plugin_id,
            "id": self.id,
            "label": self.label,
            "href": self.href,
            "enabled": bool(enabled),
            "active_when_enabled": bool(self.active_when_enabled),
        }


@dataclass(slots=True)
class PluginSettingField:
    key: str
    label: str
    type: FieldType
    description: str = ""
    group: FieldGroup = "basic"
    group_label: str = ""
    pair_id: str = ""
    pair_label: str = ""
    short_label: str = ""
    unit: str = ""
    min: float | None = None
    max: float | None = None
    step: float | None = None
    placeholder: str = ""
    options: list[dict[str, str]] = field(default_factory=list)
    enable_by: str = ""
    legacy_setting_key: str = ""
    default: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "type": self.type,
            "description": self.description,
            "group": self.group,
            "group_label": self.group_label,
            "pair_id": self.pair_id,
            "pair_label": self.pair_label,
            "short_label": self.short_label,
            "unit": self.unit,
            "min": self.min,
            "max": self.max,
            "step": self.step,
            "placeholder": self.placeholder,
            "options": list(self.options),
            "enable_by": self.enable_by,
            "legacy_setting_key": self.legacy_setting_key,
            "default": self.default,
        }


@dataclass(slots=True)
class PluginStatus:
    state: str
    label: str
    tone: StatusTone
    detail: str = ""
    last_activity: str = ""
    last_activity_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "label": self.label,
            "tone": self.tone,
            "detail": self.detail,
            "last_activity": self.last_activity,
            "last_activity_at": self.last_activity_at,
        }


class PluginValidationError(ValueError):
    """Structured validation error targeting a specific plugin field."""

    def __init__(self, plugin_id: str, field_name: str, message: str) -> None:
        self.plugin_id = plugin_id
        self.field = field_name
        self.message = message
        super().__init__(message)

    def to_detail(self) -> dict[str, str]:
        return {
            "plugin_id": self.plugin_id,
            "field": self.field,
            "message": self.message,
        }


@dataclass(slots=True)
class PluginHostContext:
    """Host capabilities exposed to in-process runtime plugins."""

    config: AppConfig
    get_ai_context: Callable[[], AiContextState | None]
    get_codex_context: Callable[[], AiContextState | None]
    get_dsh_context: Callable[[], DshContextState | None]
    get_system_metrics: Callable[[], SystemMetrics | None]
    get_media_state: Callable[[], MediaPlaybackState | None]
    is_mqtt_enabled: Callable[[], bool]
    is_mqtt_connected: Callable[[], bool]
    publish_mqtt: Callable[[str, str, int, bool], bool]
    is_ha_api_enabled: Callable[[], bool]
    is_ha_api_configured: Callable[[], bool]
    fetch_ha_states: Callable[[], list[dict[str, Any]]] | None
    fetch_ha_camera: Callable[[str], bytes | None] | None
    is_host_mic_busy: Callable[[], bool]
    stop_host_playback: Callable[[], bool]
    get_host_xiaoai_cfg: Callable[[], XiaoaiSpeakerConfig]
    wake_loop: Callable[[], None]


class RuntimePlugin(ABC):
    """Base contract for optional in-process plugins managed by PluginManager."""

    plugin_id: str = ""
    name: str = ""
    description: str = ""
    source_badge: str = ""
    advanced_title: str = ""

    def __init__(self) -> None:
        self.host: PluginHostContext | None = None

    def attach(self, host: PluginHostContext) -> None:
        self.host = host

    def on_start(self) -> None:
        """Called once when DisplayRuntime starts background loops."""

    def on_tick(self, now_mono: float) -> None:
        """Called periodically from the main runtime loop."""

    def on_host_sleep(self, now_mono: float) -> None:
        """Called when the host computer enters sleep."""

    def on_stop(self) -> None:
        """Called when DisplayRuntime shuts down."""

    def create_router(self) -> APIRouter | None:
        """Return an optional FastAPI router to mount on the preview server."""
        return None

    def nav_links(self) -> list[PluginNavLink]:
        """Declare optional top-bar navigation links exposed by this plugin."""
        return []

    def is_enabled(self) -> bool:
        return bool(self.get_settings().get("enabled", False))

    def settings_schema(self) -> list[PluginSettingField]:
        return []

    def get_settings(self) -> dict[str, Any]:
        return {}

    def validate_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        if patch:
            unknown = sorted(patch.keys())[0]
            raise PluginValidationError(
                self.plugin_id, unknown, f"插件 {self.name} 不支持配置项：{unknown}"
            )
        return {}

    def apply_settings(self, validated: dict[str, Any]) -> dict[tuple[str, ...], Any]:
        return {}

    @abstractmethod
    def get_status(self) -> PluginStatus:
        """Return the plugin's actual read-only runtime status."""

    def extra_warnings(self, settings: dict[str, Any]) -> list[str]:
        return []

    def to_descriptor(self) -> dict[str, Any]:
        settings = self.get_settings()
        return {
            "id": self.plugin_id,
            "name": self.name,
            "description": self.description,
            "source_badge": self.source_badge,
            "advanced_title": self.advanced_title,
            "schema": [field.to_dict() for field in self.settings_schema()],
            "settings": settings,
            "status": self.get_status().to_dict(),
            "warnings": list(self.extra_warnings(settings)),
            "nav_links": [
                link.to_dict(plugin_id=self.plugin_id, enabled=self.is_enabled())
                for link in self.nav_links()
            ],
        }
