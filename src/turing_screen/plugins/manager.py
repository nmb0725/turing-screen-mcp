"""Registry and lifecycle isolator for in-process Turing Screen plugins."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter

from .base import (
    PluginHostContext,
    PluginStatus,
    PluginValidationError,
    RuntimePlugin,
)

_LOGGER = logging.getLogger(__name__)


class PluginManager:
    """Manages ordered registration, isolated lifecycle hooks, and settings I/O."""

    def __init__(self, host: PluginHostContext) -> None:
        self.host = host
        self._plugins: dict[str, RuntimePlugin] = {}
        self._start_errors: dict[str, str] = {}

    def register(self, plugin: RuntimePlugin) -> None:
        pid = str(plugin.plugin_id or "").strip()
        if not pid:
            raise ValueError("Plugin must define a non-empty plugin_id")
        if pid in self._plugins:
            raise ValueError(f"Duplicate plugin_id: {pid!r}")
        self._plugins[pid] = plugin
        try:
            plugin.attach(self.host)
        except Exception as exc:
            _LOGGER.exception("Failed to attach plugin %s", pid)
            self._start_errors[pid] = str(exc) or exc.__class__.__name__

    def get(self, plugin_id: str) -> RuntimePlugin | None:
        return self._plugins.get(plugin_id)

    def list_plugins(self) -> list[RuntimePlugin]:
        return list(self._plugins.values())

    def start_all(self) -> None:
        for pid, plugin in self._plugins.items():
            if pid in self._start_errors:
                continue
            try:
                plugin.on_start()
            except Exception as exc:
                _LOGGER.exception("Plugin %s failed to start", pid)
                self._start_errors[pid] = str(exc) or exc.__class__.__name__

    def tick_all(self, now_mono: float) -> None:
        for pid, plugin in self._plugins.items():
            if pid in self._start_errors:
                continue
            try:
                plugin.on_tick(now_mono)
            except Exception:
                _LOGGER.debug("Plugin %s tick failed", pid, exc_info=True)

    def on_host_sleep(self, now_mono: float) -> None:
        for pid, plugin in self._plugins.items():
            if pid in self._start_errors:
                continue
            try:
                plugin.on_host_sleep(now_mono)
            except Exception:
                _LOGGER.debug("Plugin %s sleep hook failed", pid, exc_info=True)

    def stop_all(self) -> None:
        for pid, plugin in reversed(list(self._plugins.items())):
            try:
                plugin.on_stop()
            except Exception:
                _LOGGER.debug("Plugin %s stop hook failed", pid, exc_info=True)

    def collect_routers(self) -> list[APIRouter]:
        routers: list[APIRouter] = []
        for pid, plugin in self._plugins.items():
            if pid in self._start_errors:
                continue
            try:
                router = plugin.create_router()
            except Exception as exc:
                _LOGGER.exception("Plugin %s failed to create router", pid)
                self._start_errors[pid] = str(exc) or exc.__class__.__name__
                continue
            if router is not None:
                routers.append(router)
        return routers

    def collect_nav_links(self) -> list[dict[str, Any]]:
        links: list[dict[str, Any]] = []
        for pid, plugin in self._plugins.items():
            if pid in self._start_errors:
                continue
            try:
                enabled = bool(plugin.is_enabled())
                for link in plugin.nav_links():
                    links.append(link.to_dict(plugin_id=pid, enabled=enabled))
            except Exception:
                _LOGGER.debug("Plugin %s nav_links failed", pid, exc_info=True)
        return links

    def _effective_status(self, pid: str, plugin: RuntimePlugin) -> PluginStatus:
        err = self._start_errors.get(pid)
        if err:
            return PluginStatus(
                state="start_failed",
                label="启动失败",
                tone="error",
                detail=err,
            )
        try:
            return plugin.get_status()
        except Exception as exc:
            _LOGGER.debug("Plugin %s get_status failed", pid, exc_info=True)
            return PluginStatus(
                state="unknown",
                label="状态未知",
                tone="neutral",
                detail=str(exc) or exc.__class__.__name__,
            )

    def describe_all(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for pid, plugin in self._plugins.items():
            try:
                desc = plugin.to_descriptor()
            except Exception as exc:
                _LOGGER.exception("Plugin %s to_descriptor failed", pid)
                status = (
                    self._effective_status(pid, plugin)
                    if pid in self._start_errors
                    else PluginStatus(
                        state="unknown",
                        label="状态未知",
                        tone="neutral",
                        detail=str(exc) or exc.__class__.__name__,
                    )
                )
                desc = {
                    "id": pid,
                    "name": getattr(plugin, "name", pid) or pid,
                    "description": getattr(plugin, "description", "") or "",
                    "source_badge": getattr(plugin, "source_badge", "") or "",
                    "advanced_title": getattr(plugin, "advanced_title", "") or "",
                    "schema": [],
                    "settings": {},
                    "status": status.to_dict(),
                    "warnings": [],
                    "nav_links": [],
                }
            else:
                desc["status"] = self._effective_status(pid, plugin).to_dict()
            out.append(desc)
        return out

    def statuses_all(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for pid, plugin in self._plugins.items():
            try:
                warnings = list(plugin.extra_warnings(plugin.get_settings()))
            except Exception:
                warnings = []
            out[pid] = {
                "status": self._effective_status(pid, plugin).to_dict(),
                "warnings": warnings,
            }
        return out

    def validate_updates(
        self, patches: dict[str, dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        validated: dict[str, dict[str, Any]] = {}
        for pid, patch in patches.items():
            plugin = self._plugins.get(pid)
            if plugin is None:
                raise PluginValidationError(pid, "", f"未知插件：{pid}")
            if not isinstance(patch, dict):
                raise PluginValidationError(pid, "", f"插件 {pid} 的设置必须为对象")
            if not patch:
                continue
            validated[pid] = plugin.validate_settings(patch)
        return validated

    def apply_updates(
        self, validated: dict[str, dict[str, Any]]
    ) -> dict[tuple[str, ...], Any]:
        yaml_updates: dict[tuple[str, ...], Any] = {}
        for pid, patch in validated.items():
            plugin = self._plugins.get(pid)
            if plugin is None or not patch:
                continue
            updates = plugin.apply_settings(patch)
            if updates:
                yaml_updates.update(updates)
        return yaml_updates
