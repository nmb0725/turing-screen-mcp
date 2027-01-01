"""In-process plugin wrapping the /desk LAN touch console and Orca remote hub."""

from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter

from ..desk.ha_rooms import DEFAULT_QUICK_QUERIES, DeskRoomsStore
from ..desk.orca_hub import DeskOrcaHub
from ..desk.router import create_desk_router
from ..desk.voice_bridge import DeskVoiceBridge
from ..renderer.config import DeskConsoleConfig
from .base import (
    PluginHostContext,
    PluginNavLink,
    PluginSettingField,
    PluginStatus,
    PluginValidationError,
    RuntimePlugin,
)


class DeskConsolePlugin(RuntimePlugin):
    """Mounts /desk routes and manages DeskRoomsStore, DeskOrcaHub, and DeskVoiceBridge."""

    plugin_id = "desk_console"
    name = "桌面中控台 (/desk)"
    description = "局域网触控中控页与 iPad 2 兼容视图（/desk、/desk/ipad2），复用 HA 与语音能力。"
    source_badge = "内置扩展插件"

    def __init__(self, *, init_services: bool = True) -> None:
        super().__init__()
        self._init_services = bool(init_services)
        self.cfg: DeskConsoleConfig | None = None
        self.rooms: DeskRoomsStore | None = None
        self.orca_hub: DeskOrcaHub | None = None
        self.voice: DeskVoiceBridge | None = None

    def attach(self, host: PluginHostContext) -> None:
        super().attach(host)
        self.cfg = host.config.desk_console
        if not self._init_services:
            self.rooms = None
            self.orca_hub = None
            self.voice = None
            return
        self.rooms = DeskRoomsStore(
            host.config.ha_api,
            self.cfg,
            fetch_states_fn=host.fetch_ha_states,
            fetch_camera_fn=host.fetch_ha_camera,
            camera_cache_dir=(
                os.path.expanduser("~/.cache/turing-screen/desk_cameras")
                if host.is_ha_api_enabled()
                else None
            ),
        )
        self.orca_hub = DeskOrcaHub(self.cfg)
        self.voice = DeskVoiceBridge(
            host.config.ha_api,
            host.config.ha_voice,
            self.cfg,
            external_mic_busy_fn=host.is_host_mic_busy,
            on_stop_external_playback=host.stop_host_playback,
        )

    def on_start(self) -> None:
        if self.orca_hub is not None and self.cfg is not None and self.cfg.enabled:
            self.orca_hub.start()

    def on_stop(self) -> None:
        if self.voice is not None:
            try:
                self.voice.shutdown()
            except Exception:
                pass
        if self.orca_hub is not None:
            try:
                self.orca_hub.stop()
            except Exception:
                pass
        if self.rooms is not None:
            try:
                self.rooms.close()
            except Exception:
                pass

    def create_router(self) -> APIRouter:
        return create_desk_router(self)

    def nav_links(self) -> list[PluginNavLink]:
        return [
            PluginNavLink(
                label="桌面中控",
                href="/desk",
                id="desk-link",
                active_when_enabled=True,
            )
        ]

    def is_enabled(self) -> bool:
        return bool(self.cfg is not None and self.cfg.enabled)

    def is_orca_enabled(self) -> bool:
        return bool(self.cfg is not None and self.cfg.orca_enabled)

    def is_ha_configured(self) -> bool:
        return bool(self.host is not None and self.host.is_ha_api_configured())

    def get_rooms(self) -> DeskRoomsStore | None:
        return self.rooms

    def get_orca_hub(self) -> DeskOrcaHub | None:
        return self.orca_hub

    def get_voice(self) -> DeskVoiceBridge | None:
        return self.voice

    def get_quick_queries(self) -> list[dict[str, str]]:
        if self.cfg is not None and self.cfg.quick_queries:
            return list(self.cfg.quick_queries)
        return list(DEFAULT_QUICK_QUERIES)

    def get_xiaoai_display(self) -> tuple[bool, str]:
        cfg = self.cfg
        host = self.host
        host_x = host.get_host_xiaoai_cfg() if host is not None else None
        if cfg is None:
            return False, "小爱Pro"
        play_notify = (cfg.xiaoai_play_notify_entity_id or "").strip() or (
            host_x.play_notify_entity_id if host_x is not None else ""
        )
        media_player = (cfg.xiaoai_media_player_entity_id or "").strip() or (
            host_x.media_player_entity_id if host_x is not None else ""
        )
        label = (
            (cfg.xiaoai_label or "").strip()
            or (host_x.label if host_x is not None else "")
            or "小爱Pro"
        )
        enabled = bool(
            (cfg.xiaoai_enabled or (host_x is not None and host_x.enabled))
            and (play_notify or media_player)
        )
        return enabled, label

    def set_enabled(self, enabled: bool) -> None:
        if self.cfg is None:
            return
        desired = bool(enabled)
        self.cfg.enabled = desired
        if not desired and self.voice is not None:
            self.voice.stop_all()
        if self.orca_hub is not None:
            self.orca_hub.set_enabled(
                self.cfg.orca_enabled,
                active=bool(desired and self.cfg.orca_enabled),
            )

    def set_orca_enabled(self, enabled: bool) -> None:
        if self.cfg is None:
            return
        desired = bool(enabled)
        self.cfg.orca_enabled = desired
        if self.orca_hub is not None:
            self.orca_hub.set_enabled(
                desired,
                active=bool(desired and self.cfg.enabled),
            )

    def settings_schema(self) -> list[PluginSettingField]:
        return [
            PluginSettingField(
                key="enabled",
                label="启用桌面中控页 (/desk)",
                description="开放局域网触控中控页与 /desk/ipad2（免 PIN 直连，复用 ha_api 与 ha_voice）",
                type="bool",
                group="primary",
                legacy_setting_key="desk_console_enabled",
                default=True,
            ),
            PluginSettingField(
                key="orca_enabled",
                label="启用 Orca 遥控插件",
                description="在 /desk 中启用 Orca 会话与 Local Suggest 面板",
                type="bool",
                group="basic",
                enable_by="enabled",
                legacy_setting_key="desk_console_orca_enabled",
                default=False,
            ),
        ]

    def get_settings(self) -> dict[str, Any]:
        if self.cfg is None:
            return {}
        return {
            "enabled": bool(self.cfg.enabled),
            "orca_enabled": bool(self.cfg.orca_enabled),
        }

    def validate_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        validated: dict[str, Any] = {}
        for key, value in patch.items():
            if key not in ("enabled", "orca_enabled"):
                raise PluginValidationError(
                    self.plugin_id, key, f"桌面中控台不支持配置项：{key}"
                )
            if not isinstance(value, bool):
                raise PluginValidationError(
                    self.plugin_id, key, f"{key} 必须是布尔值"
                )
            validated[key] = value
        return validated

    def apply_settings(self, validated: dict[str, Any]) -> dict[tuple[str, ...], Any]:
        if self.cfg is None or not validated:
            return {}
        yaml_updates: dict[tuple[str, ...], Any] = {}
        if "enabled" in validated:
            self.set_enabled(bool(validated["enabled"]))
            yaml_updates[("desk_console", "enabled")] = bool(validated["enabled"])
        if "orca_enabled" in validated:
            self.set_orca_enabled(bool(validated["orca_enabled"]))
            yaml_updates[("desk_console", "orca_enabled")] = bool(validated["orca_enabled"])
        return yaml_updates

    def get_status(self) -> PluginStatus:
        if self.cfg is None or not self.cfg.enabled:
            return PluginStatus(state="disabled", label="已停用", tone="neutral")
        if not self.is_ha_configured():
            return PluginStatus(
                state="ha_unconfigured",
                label="HA 未配置",
                tone="warn",
                detail="路径 /desk · 未配置 ha_api，仅静态界面与非 HA 功能可用",
            )
        detail = "路径 /desk、/desk/ipad2"
        if self.cfg.orca_enabled:
            detail += " · Orca 遥控已启用"
        return PluginStatus(state="running", label="运行中", tone="ok", detail=detail)
