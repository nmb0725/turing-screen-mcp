"""In-process MQTT event bridge plugin for external ESP32 pixel cat hardware."""

from __future__ import annotations

from dataclasses import dataclass
import math
import time
from typing import Any, Callable

import psutil

from ..renderer.config import PixelCatBridgeConfig
from ..state import AiContextState, DshContextState, MediaPlaybackState, SystemMetrics
from .base import (
    PluginHostContext,
    PluginSettingField,
    PluginStatus,
    PluginValidationError,
    RuntimePlugin,
)

_CODE_PHASES = frozenset({"tool", "streaming", "background"})
_FINISHED_STATUSES = frozenset({"complete", "done", "idle"})
_FAILED_ITEM_STATUSES = frozenset({"failed", "killed"})

_INT_LIMITS: dict[str, tuple[int, int, str]] = {
    "cpu_threshold_percent": (10, 100, "CPU 触发阈值"),
    "cpu_sustain_sec": (1, 120, "CPU 持续时长"),
    "download_threshold_kbps": (100, 100000, "下载速率阈值"),
    "download_sustain_sec": (1, 120, "下载持续时长"),
    "refresh_interval_sec": (15, 3600, "状态保活刷新间隔"),
}
_FLOAT_LIMITS: dict[str, tuple[float, float, str]] = {
    "min_publish_gap_sec": (0.2, 30.0, "最小发布间隔"),
}
_BOOL_KEYS = frozenset({"enabled", "ai_enabled", "system_enabled", "media_enabled"})
_KNOWN_KEYS = _BOOL_KEYS | {"event_topic"} | set(_INT_LIMITS) | set(_FLOAT_LIMITS)


@dataclass(slots=True)
class _SourceTracker:
    session_key: str = ""
    status: str = ""
    retry_count: int = 0


class PixelCatBridge:
    """Maps AGY/DSH/Codex AI states, host load, and macOS playback to `pixel_cat/event`."""

    def __init__(
        self,
        cfg: PixelCatBridgeConfig,
        publish_fn: Callable[[str, str], bool],
    ) -> None:
        self.cfg = cfg
        self._publish_fn = publish_fn
        self._trackers: dict[str, _SourceTracker] = {
            "agy": _SourceTracker(),
            "dsh": _SourceTracker(),
            "codex": _SourceTracker(),
        }
        self._active_steady: str | None = None
        self._last_steady_pub: float = 0.0
        self._last_any_pub: float = 0.0
        self._cpu_high_since: float | None = None
        self._cpu_active: bool = False
        self._dl_high_since: float | None = None
        self._dl_active: bool = False
        self._prev_net: tuple[int, int] | None = None
        self._prev_net_mono: float = 0.0
        self.last_event: str = ""
        self.last_event_at: float | None = None

    def _emit(self, payload: str, now_mono: float, now_wall: float | None = None) -> bool:
        ok = bool(self._publish_fn(self.cfg.event_topic, payload))
        if ok:
            self._last_any_pub = now_mono
            self.last_event = str(payload)
            self.last_event_at = time.time() if now_wall is None else float(now_wall)
        return ok

    def sample_light_metrics(self, now_mono: float) -> tuple[float, float]:
        """Lightweight CPU% and download KB/s sampler without spawning `vm_stat`."""
        cpu_pct = float(psutil.cpu_percent(interval=None))
        net = psutil.net_io_counters()
        down_kbps = 0.0
        if net is not None:
            cur = (int(net.bytes_sent), int(net.bytes_recv))
            if self._prev_net is not None and now_mono > self._prev_net_mono:
                dt = max(0.05, now_mono - self._prev_net_mono)
                down_kbps = max(0.0, (cur[1] - self._prev_net[1]) / dt / 1024.0)
            self._prev_net = cur
            self._prev_net_mono = now_mono
        return cpu_pct, down_kbps

    @staticmethod
    def _latest_item_failed(source: str, ctx: Any) -> bool:
        if source == "dsh":
            steps = getattr(ctx, "recent_steps", None) or []
            if steps and str(getattr(steps[-1], "status", "")).lower() in _FAILED_ITEM_STATUSES:
                return True
        activity = getattr(ctx, "recent_activity", None) or []
        if activity and str(getattr(activity[-1], "status", "")).lower() in _FAILED_ITEM_STATUSES:
            return True
        return False

    def _update_ai_source(self, source: str, ctx: Any) -> tuple[str | None, str | None]:
        """Return (steady_state, oneshot_event) for a single AI collector snapshot."""
        if ctx is None:
            return None, None
        key = str(
            getattr(ctx, "session_id", "") if source == "dsh" else getattr(ctx, "conversation_id", "")
        ).strip()
        if not key or bool(getattr(ctx, "is_bot", False)):
            return None, None

        status = str(getattr(ctx, "status", "") or "idle").strip().lower()
        phase = str(getattr(ctx, "phase", "") or "").strip().lower()
        retry_count = max(0, int(getattr(ctx, "retry_count", 0) or 0))
        tr = self._trackers[source]
        oneshot: str | None = None

        if tr.session_key == key:
            if retry_count > tr.retry_count:
                oneshot = "error"
            elif tr.status == "running" and status in _FINISHED_STATUSES:
                oneshot = "error" if self._latest_item_failed(source, ctx) else "done"

        tr.session_key = key
        tr.status = status
        tr.retry_count = retry_count

        if status == "running":
            return ("code" if phase in _CODE_PHASES else "think"), oneshot
        return None, oneshot

    def _update_system_steady(self, cpu_pct: float, down_kbps: float, now_mono: float) -> str | None:
        cpu_thr = float(self.cfg.cpu_threshold_percent)
        cpu_rel = max(10.0, cpu_thr - 15.0)
        if cpu_pct >= cpu_thr:
            if self._cpu_high_since is None:
                self._cpu_high_since = now_mono
            if (now_mono - self._cpu_high_since) >= float(self.cfg.cpu_sustain_sec):
                self._cpu_active = True
        elif cpu_pct < cpu_rel:
            self._cpu_high_since = None
            self._cpu_active = False
        elif not self._cpu_active:
            self._cpu_high_since = None

        dl_thr = float(self.cfg.download_threshold_kbps)
        dl_rel = dl_thr * 0.4
        if down_kbps >= dl_thr:
            if self._dl_high_since is None:
                self._dl_high_since = now_mono
            if (now_mono - self._dl_high_since) >= float(self.cfg.download_sustain_sec):
                self._dl_active = True
        elif down_kbps < dl_rel:
            self._dl_high_since = None
            self._dl_active = False
        elif not self._dl_active:
            self._dl_high_since = None

        if self._cpu_active:
            return "cpu"
        if self._dl_active:
            return "download"
        return None

    def _reset_system_state(self) -> None:
        self._cpu_high_since = None
        self._cpu_active = False
        self._dl_high_since = None
        self._dl_active = False

    def evaluate(
        self,
        ai_ctx: AiContextState | None,
        codex_ctx: AiContextState | None,
        dsh_ctx: DshContextState | None,
        system_metrics: SystemMetrics | None,
        media_state: MediaPlaybackState | None,
        *,
        now_mono: float | None = None,
        now_wall: float | None = None,
    ) -> list[str]:
        """Evaluate current collectors and emit any needed `pixel_cat/event` payloads."""
        if not self.cfg.enabled:
            return []
        mono = time.monotonic() if now_mono is None else float(now_mono)
        wall = time.time() if now_wall is None else float(now_wall)
        emitted: list[str] = []

        ai_steady: str | None = None
        ai_oneshot: str | None = None
        if self.cfg.ai_enabled:
            for source, ctx in (("agy", ai_ctx), ("dsh", dsh_ctx), ("codex", codex_ctx)):
                steady, oneshot = self._update_ai_source(source, ctx)
                if ai_steady is None and steady is not None:
                    ai_steady = steady
                if oneshot == "error":
                    ai_oneshot = "error"
                elif oneshot == "done" and ai_oneshot is None:
                    ai_oneshot = "done"

        sys_steady: str | None = None
        if self.cfg.system_enabled:
            if system_metrics is not None and system_metrics.sampled_at > 0 and (wall - system_metrics.sampled_at) <= 3.0:
                cpu_pct = float(system_metrics.cpu_percent)
                down_kbps = float(system_metrics.net_down_kbps)
            else:
                cpu_pct, down_kbps = self.sample_light_metrics(mono)
            sys_steady = self._update_system_steady(cpu_pct, down_kbps, mono)
        else:
            self._reset_system_state()

        media_steady: str | None = None
        if self.cfg.media_enabled and media_state is not None and bool(media_state.is_playing):
            media_steady = "music"

        desired = ai_steady if ai_steady is not None else (sys_steady if sys_steady is not None else media_steady)

        if ai_oneshot is not None:
            if ai_oneshot == "error" and self._active_steady == "code":
                if self._emit("clear", mono, wall):
                    emitted.append("clear")
                self._active_steady = None
            elif ai_oneshot == "done" and self._active_steady in ("code", "think", "download"):
                self._active_steady = None
            elif ai_oneshot == "error" and self._active_steady == "think":
                self._active_steady = None
            if self._emit(ai_oneshot, mono, wall):
                emitted.append(ai_oneshot)
            if desired is not None and desired != self._active_steady and ai_steady is not None:
                if self._emit(desired, mono, wall):
                    emitted.append(desired)
                    self._active_steady = desired
                    self._last_steady_pub = mono
            return emitted

        if desired != self._active_steady:
            if desired is None:
                if self._active_steady is not None:
                    if self._emit("clear", mono, wall):
                        emitted.append("clear")
                    self._active_steady = None
                    self._last_steady_pub = mono
            else:
                if self._emit(desired, mono, wall):
                    emitted.append(desired)
                    self._active_steady = desired
                    self._last_steady_pub = mono
        elif (
            self._active_steady is not None
            and (mono - self._last_steady_pub) >= float(self.cfg.refresh_interval_sec)
            and (mono - self._last_any_pub) >= float(self.cfg.min_publish_gap_sec)
        ):
            if self._emit(self._active_steady, mono, wall):
                emitted.append(self._active_steady)
                self._last_steady_pub = mono

        return emitted

    def disable(self, now_mono: float | None = None, now_wall: float | None = None) -> bool:
        """Reset transient thresholds and clear any active steady state when disabled."""
        return self.on_host_sleep(now_mono=now_mono, now_wall=now_wall)

    def on_host_sleep(self, now_mono: float | None = None, now_wall: float | None = None) -> bool:
        """Clear any Mac-sourced steady state when the host goes to sleep."""
        mono = time.monotonic() if now_mono is None else float(now_mono)
        wall = time.time() if now_wall is None else float(now_wall)
        self._reset_system_state()
        if self._active_steady is None:
            return False
        prev = self._active_steady
        self._active_steady = None
        self._last_steady_pub = mono
        return self._emit("clear", mono, wall) or bool(prev)


class PixelCatPlugin(RuntimePlugin):
    """In-process plugin exposing ESP32 pixel cat MQTT bridge lifecycle and settings."""

    plugin_id = "pixel_cat"
    name = "像素猫 MQTT 桥接"
    description = "将 AI 会话、系统负载与音乐状态通过 MQTT 推送到 ESP32 像素猫。"
    source_badge = "外置项目插件"
    advanced_title = "高级阈值与节流"

    def __init__(self) -> None:
        super().__init__()
        self.cfg: PixelCatBridgeConfig | None = None
        self.bridge: PixelCatBridge | None = None
        self._last_tick: float = 0.0

    def attach(self, host: PluginHostContext) -> None:
        super().attach(host)
        self.cfg = host.config.pixel_cat_bridge
        self.bridge = PixelCatBridge(
            self.cfg,
            publish_fn=lambda topic, payload: host.publish_mqtt(topic, payload, 0, False),
        )

    def on_tick(self, now_mono: float) -> None:
        host = self.host
        cfg = self.cfg
        bridge = self.bridge
        if host is None or cfg is None or bridge is None:
            return
        if not cfg.enabled or not host.is_mqtt_enabled() or not host.is_mqtt_connected():
            return
        if (now_mono - self._last_tick) < 1.0:
            return
        self._last_tick = now_mono
        bridge.evaluate(
            host.get_ai_context(),
            host.get_codex_context(),
            host.get_dsh_context(),
            host.get_system_metrics(),
            host.get_media_state(),
            now_mono=now_mono,
        )

    def on_host_sleep(self, now_mono: float) -> None:
        if self.cfg is not None and self.cfg.enabled and self.bridge is not None:
            self.bridge.on_host_sleep(now_mono=now_mono)

    def on_stop(self) -> None:
        self._last_tick = 0.0

    def is_enabled(self) -> bool:
        return bool(self.cfg is not None and self.cfg.enabled)

    def settings_schema(self) -> list[PluginSettingField]:
        return [
            PluginSettingField(
                key="enabled",
                label="启用像素猫桥接插件",
                description="启用后通过主程序共享的 MQTT 连接向像素猫推送状态事件",
                type="bool",
                group="primary",
                default=False,
            ),
            PluginSettingField(
                key="event_topic",
                label="MQTT 事件主题",
                description="ESP32 像素猫订阅的事件 topic（默认 pixel_cat/event）",
                type="str",
                group="basic",
                placeholder="pixel_cat/event",
                enable_by="enabled",
                default="pixel_cat/event",
            ),
            PluginSettingField(
                key="ai_enabled",
                label="AI 会话状态（AGY / Codex / DSH）",
                description="思考、编码、完成或出错时推送对应动画事件",
                type="bool",
                group="sources",
                group_label="推送事件源",
                enable_by="enabled",
                default=True,
            ),
            PluginSettingField(
                key="system_enabled",
                label="系统高负载与下载",
                description="CPU 或下载速率持续超过阈值时触发提醒事件",
                type="bool",
                group="sources",
                enable_by="enabled",
                default=True,
            ),
            PluginSettingField(
                key="media_enabled",
                label="Mac 音乐播放",
                description="检测到本机正在播放音频时推送 music 状态",
                type="bool",
                group="sources",
                enable_by="enabled",
                default=True,
            ),
            PluginSettingField(
                key="cpu_threshold_percent",
                label="CPU 高负载阈值",
                type="int",
                group="advanced",
                pair_id="cpu",
                pair_label="CPU 高负载触发",
                short_label="阈值",
                unit="%",
                min=10,
                max=100,
                step=1,
                enable_by="system_enabled",
                default=80,
            ),
            PluginSettingField(
                key="cpu_sustain_sec",
                label="CPU 持续时长",
                type="int",
                group="advanced",
                pair_id="cpu",
                short_label="持续",
                unit="秒",
                min=1,
                max=120,
                step=1,
                enable_by="system_enabled",
                default=10,
            ),
            PluginSettingField(
                key="download_threshold_kbps",
                label="下载速率阈值",
                type="int",
                group="advanced",
                pair_id="download",
                pair_label="下载速率触发",
                short_label="阈值",
                unit="KB/s",
                min=100,
                max=100000,
                step=1,
                enable_by="system_enabled",
                default=5120,
            ),
            PluginSettingField(
                key="download_sustain_sec",
                label="下载持续时长",
                type="int",
                group="advanced",
                pair_id="download",
                short_label="持续",
                unit="秒",
                min=1,
                max=120,
                step=1,
                enable_by="system_enabled",
                default=8,
            ),
            PluginSettingField(
                key="refresh_interval_sec",
                label="状态保活刷新间隔",
                description="持续状态定期重发，防止猫端超时清屏",
                type="int",
                group="advanced",
                unit="秒",
                min=15,
                max=3600,
                step=1,
                enable_by="enabled",
                default=240,
            ),
            PluginSettingField(
                key="min_publish_gap_sec",
                label="最小发布间隔",
                description="限制保活重发的最短间隔（允许小数）",
                type="float",
                group="advanced",
                unit="秒",
                min=0.2,
                max=30.0,
                step=0.1,
                enable_by="enabled",
                default=1.5,
            ),
        ]

    def get_settings(self) -> dict[str, Any]:
        cfg = self.cfg
        if cfg is None:
            return {}
        return {
            "enabled": bool(cfg.enabled),
            "event_topic": str(cfg.event_topic or "pixel_cat/event"),
            "ai_enabled": bool(cfg.ai_enabled),
            "system_enabled": bool(cfg.system_enabled),
            "media_enabled": bool(cfg.media_enabled),
            "cpu_threshold_percent": int(round(float(cfg.cpu_threshold_percent))),
            "cpu_sustain_sec": int(round(float(cfg.cpu_sustain_sec))),
            "download_threshold_kbps": int(round(float(cfg.download_threshold_kbps))),
            "download_sustain_sec": int(round(float(cfg.download_sustain_sec))),
            "refresh_interval_sec": int(round(float(cfg.refresh_interval_sec))),
            "min_publish_gap_sec": round(float(cfg.min_publish_gap_sec), 2),
        }

    def validate_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        validated: dict[str, Any] = {}
        for key, value in patch.items():
            if key not in _KNOWN_KEYS:
                raise PluginValidationError(
                    self.plugin_id, key, f"像素猫插件不支持配置项：{key}"
                )
            if key in _BOOL_KEYS:
                if not isinstance(value, bool):
                    raise PluginValidationError(
                        self.plugin_id, key, f"{key} 必须是布尔值"
                    )
                validated[key] = value
                continue
            if key == "event_topic":
                if not isinstance(value, str):
                    raise PluginValidationError(
                        self.plugin_id, key, "MQTT 事件主题必须是字符串"
                    )
                cleaned = value.strip().strip("/")
                if not cleaned:
                    raise PluginValidationError(
                        self.plugin_id, key, "MQTT 事件主题不能为空"
                    )
                if len(cleaned) > 128 or any(ch.isspace() for ch in cleaned):
                    raise PluginValidationError(
                        self.plugin_id, key, "MQTT 事件主题不能包含空格且不超过 128 字符"
                    )
                validated[key] = cleaned
                continue
            if key in _INT_LIMITS or key in _FLOAT_LIMITS:
                is_int = key in _INT_LIMITS
                lo, hi, label = _INT_LIMITS[key] if is_int else _FLOAT_LIMITS[key]
                err_msg = f"{label}需在 {lo}–{hi} 之间"
                if isinstance(value, bool) or value is None or value == "":
                    raise PluginValidationError(self.plugin_id, key, err_msg)
                try:
                    num = float(value)
                except (TypeError, ValueError) as exc:
                    raise PluginValidationError(self.plugin_id, key, err_msg) from exc
                if not math.isfinite(num) or num < lo or num > hi:
                    raise PluginValidationError(self.plugin_id, key, err_msg)
                validated[key] = int(round(num)) if is_int else round(num, 2)
        return validated

    def apply_settings(self, validated: dict[str, Any]) -> dict[tuple[str, ...], Any]:
        cfg = self.cfg
        if cfg is None or not validated:
            return {}
        was_enabled = bool(cfg.enabled)
        yaml_updates: dict[tuple[str, ...], Any] = {}
        for key, value in validated.items():
            if key in _BOOL_KEYS:
                setattr(cfg, key, bool(value))
                yaml_updates[("plugins", self.plugin_id, key)] = bool(value)
            elif key == "event_topic":
                cfg.event_topic = str(value)
                yaml_updates[("plugins", self.plugin_id, key)] = str(value)
            elif key in _INT_LIMITS:
                setattr(cfg, key, float(value))
                yaml_updates[("plugins", self.plugin_id, key)] = int(value)
            elif key in _FLOAT_LIMITS:
                setattr(cfg, key, float(value))
                yaml_updates[("plugins", self.plugin_id, key)] = float(value)

        if was_enabled and not cfg.enabled and self.bridge is not None:
            self.bridge.disable()
        if "enabled" in validated and cfg.enabled and self.host is not None:
            self.host.wake_loop()
        return yaml_updates

    def get_status(self) -> PluginStatus:
        host = self.host
        cfg = self.cfg
        bridge = self.bridge
        last_ev = bridge.last_event if bridge is not None else ""
        last_at = bridge.last_event_at if (bridge is not None and last_ev) else None
        if cfg is None or not cfg.enabled:
            return PluginStatus(
                state="disabled",
                label="已停用",
                tone="neutral",
                detail="",
                last_activity=last_ev,
                last_activity_at=last_at,
            )
        if host is None or not host.is_mqtt_enabled():
            return PluginStatus(
                state="mqtt_disabled",
                label="MQTT 未启用",
                tone="warn",
                detail="请先在主程序启用 MQTT。可先保存插件配置，连接后才能推送。",
                last_activity=last_ev,
                last_activity_at=last_at,
            )
        if not host.is_mqtt_connected():
            return PluginStatus(
                state="mqtt_disconnected",
                label="MQTT 未连接",
                tone="warn",
                detail="MQTT 未连接，当前无法推送",
                last_activity=last_ev,
                last_activity_at=last_at,
            )
        return PluginStatus(
            state="running",
            label="运行中",
            tone="ok",
            detail="",
            last_activity=last_ev,
            last_activity_at=last_at,
        )

    def extra_warnings(self, settings: dict[str, Any]) -> list[str]:
        if settings.get("enabled") and not any(
            settings.get(k) for k in ("ai_enabled", "system_enabled", "media_enabled")
        ):
            return ["未选择事件源"]
        return []
