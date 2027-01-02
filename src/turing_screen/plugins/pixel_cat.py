"""In-process MQTT event bridge plugin for external ESP32 pixel cat hardware."""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

import psutil
import yaml
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from ..renderer.config import PixelCatBridgeConfig
from ..state import AiContextState, DshContextState, MediaPlaybackState, SystemMetrics
from .base import (
    PluginHostContext,
    PluginNavLink,
    PluginSettingField,
    PluginStatus,
    PluginValidationError,
    RuntimePlugin,
)
from .pixel_cat_mac import Desktop, Workday, presence_state, sample_mac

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
_EXTRA_FLAGS = {
    "confirm_enabled": ("AI 等待确认", True),
    "lock_enabled": ("Mac 锁屏、解锁和休眠", True),
    "meeting_enabled": ("会议应用使用麦克风时静音", False),
    "manual_meeting": ("手动会议静音（持续到关闭）", False),
    "work_enabled": ("工作、离开与茶歇提醒", False),
    "scoped_events": ("分来源联动（需第十六批固件）", True),
    "global_clear": ("旧固件允许全局清屏（仅关闭分来源后有效）", False),
}
_EXTRA_TIMES = {
    "work_min": (5, 240, "连续工作提醒", 50),
    "away_min": (1, 120, "离开后休息", 10),
    "passive_min": (1, 180, "AI 或播放延长在场时间", 30),
    "end_hour": (1, 23, "下班时间", 18),
}
_DEFAULTS = {k: v[-1] for k, v in {**_EXTRA_FLAGS, **_EXTRA_TIMES}.items()}
_DEFAULTS["presence_entity"] = "disabled"
_INT_LIMITS.update({k: v[:3] for k, v in _EXTRA_TIMES.items()})
_BOOL_KEYS = set(_EXTRA_FLAGS) | frozenset({"enabled", "ai_enabled", "system_enabled", "media_enabled"})
_KNOWN_KEYS = _BOOL_KEYS | {"event_topic", "presence_entity"} | set(_INT_LIMITS) | set(_FLOAT_LIMITS)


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
        self.options = dict(_DEFAULTS)
        self.work = Workday()
        self._channels = {}
        self._online_until = 0.0
        self._meeting = False
        self._meeting_pub = 0.0
        self._hold_until = 0.0
        self._force = False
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
        return bool(activity and str(getattr(activity[-1], "status", "")).lower() in _FAILED_ITEM_STATUSES)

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
            if self.options["confirm_enabled"] and (
                phase in {"waiting", "waiting_for_approval", "needs_input"}
                or getattr(ctx, "waiting", None) is not None
            ):
                return "confirm", oneshot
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

    def _sync_channels(self, ai, mac, cue, mono, refresh, send):
        # Delivery is tracked per source. A failed publish must not mark a slot clean.
        if cue in {"done", "error"} and send(cue):
            self._channels.pop("ai", None)
            self._hold_until = mono + 3.6
        elif cue in {"unlock", "off_work", "tea"}:
            ends_mac = cue == "off_work" or (
                cue == "unlock" and self._channels.get("mac", (None,))[0] == "lock"
            )
            if send(cue) and ends_mac:
                self._channels.pop("mac", None)
        for key, value in (("ai", ai), ("mac", mac)):
            prior, sent_at = self._channels.get(key, (None, 0))
            if key == "ai" and mono < self._hold_until and value != "confirm":
                continue
            if not value:
                if prior and send(key + ":clear"):
                    self._channels.pop(key, None)
            elif (value != prior or self._force or mono - sent_at >= refresh) and send(value):
                self._channels[key] = (value, mono)
        self._active_steady = (
            ai or ("lock" if mac == "lock" else None) or ("meeting" if self._meeting else mac)
        )
        self._force = False

    def evaluate(
        self,
        ai_ctx: AiContextState | None,
        codex_ctx: AiContextState | None,
        dsh_ctx: DshContextState | None,
        system_metrics: SystemMetrics | None,
        media_state: MediaPlaybackState | None,
        *,
        desktop: Desktop | None = None,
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
                if steady == "confirm" or (ai_steady is None and steady is not None):
                    ai_steady = steady
                if oneshot == "error":
                    ai_oneshot = "error"
                elif oneshot == "done" and ai_oneshot is None:
                    ai_oneshot = "done"

        sys_steady: str | None = None
        if self.cfg.system_enabled:
            if (
                system_metrics is not None
                and system_metrics.sampled_at > 0
                and (wall - system_metrics.sampled_at) <= 3.0
            ):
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

        desktop = desktop or Desktop()
        event = self.work.update(
            desktop,
            self.options,
            mono,
            datetime.fromtimestamp(wall),
            ai=bool(ai_steady),
            media=bool(media_steady),
        )
        meeting = self.options["manual_meeting"] or self.work.conference
        locked = self.options["lock_enabled"] and self.work.locked
        refresh = min(480.0, float(self.cfg.refresh_interval_sec))

        def send(value):
            if not self._emit(value, mono, wall):
                return False
            emitted.append(value)
            return True

        # The speaker mute lease is independent of the current animation.
        if meeting and (not self._meeting or self._force or mono - self._meeting_pub >= refresh):
            if send("meeting"):
                self._meeting = True
                self._meeting_pub = mono
                self._active_steady = "meeting"
                if not self.options["scoped_events"]:
                    self._force = False
        elif self._meeting and not meeting and send("meeting_end"):
            self._meeting = False
            if self._active_steady == "meeting":
                self._active_steady = None

        if self.options["scoped_events"]:
            if event == "online" and not ai_steady and not media_steady:
                self._online_until = mono + 8
            if self.work.away or not self.options["work_enabled"] or event == "off_work":
                self._online_until = 0
            idle_lock = self.work.away and desktop.idle is not None and desktop.idle >= 1800
            mac = (
                "lock"
                if locked or idle_lock
                else sys_steady
                or ("mac:music" if media_steady else None)
                or ("online" if mono < self._online_until else None)
            )
            if self._channels.get("mac", (None,))[0] == "lock" and mac != "lock" and not locked:
                event = "unlock"
            if event == "unlock" and mac == "online":
                self._online_until = 0
                mac = None
            if event == "unlock" and not self._channels.get("mac") and self._active_steady != "lock":
                event = None
            cue = ai_oneshot or (event if not ai_steady and not meeting else None)
            if ai_steady == "confirm" and cue == "done":
                cue = None
            self._sync_channels(ai_steady, mac, cue, mono, refresh, send)
            return emitted

        desired = (
            ai_steady
            or ("lock" if locked else None)
            or ("meeting" if meeting else None)
            or sys_steady
            or media_steady
        )
        if not desired and self.work.away and desktop.idle is not None and desktop.idle >= 1800:
            desired = "lock"
        if self._active_steady == "lock" and not desired and event in {None, "online"}:
            event = "unlock"
        if event == "online":
            desired = desired or "online"
            event = None

        # Wait until a one-shot has played before restoring the next sustained pose.
        if ai_steady == "confirm" and ai_oneshot == "done":
            ai_oneshot = None
        if ai_oneshot or (event and not ai_steady and not meeting and event != "tea"):
            cue = ai_oneshot or event
            if send(cue):
                if self._active_steady in {"think", "code", "confirm", "download", "online"} or (
                    cue in {"unlock", "off_work"} and self._active_steady == "lock"
                ):
                    self._active_steady = None
                self._hold_until = mono + (3.6 if ai_oneshot else 1.6)
            return emitted
        if mono < self._hold_until and desired != "confirm":
            return emitted
        if event == "tea" and not ai_steady and not meeting and not locked:
            if send("tea"):
                self._hold_until = mono + 1.6
            return emitted

        if desired is None:
            if self._active_steady and self.options["global_clear"] and not send("clear"):
                return emitted
            self._active_steady = None
        elif desired == "meeting":
            # A different animation can finish while the mute lease remains active.
            if self._meeting and self._active_steady != desired and send("meeting"):
                self._active_steady = desired
                self._meeting_pub = mono
        elif (
            self._force
            or desired != self._active_steady
            or (
                mono - self._last_steady_pub >= refresh
                and mono - self._last_any_pub >= float(self.cfg.min_publish_gap_sec)
            )
        ) and send(desired):
            self._active_steady = desired
            self._last_steady_pub = mono
        self._force = False
        return emitted

    def disable(self, now_mono=None, now_wall=None) -> bool:
        mono = time.monotonic() if now_mono is None else now_mono
        wall = time.time() if now_wall is None else now_wall
        sent = self._meeting and self._emit("meeting_end", mono, wall)
        if self.options["scoped_events"]:
            for key in tuple(self._channels):
                sent = self._emit(key + ":clear", mono, wall) or sent
        elif self._active_steady == "lock":
            sent = self._emit("unlock", mono, wall) or sent
        elif self._active_steady and self.options["global_clear"]:
            sent = self._emit("clear", mono, wall) or sent
        self._trackers = {name: _SourceTracker() for name in self._trackers}
        self._meeting = False
        self._active_steady = None
        self._hold_until = 0
        self.work = Workday()
        self._channels = {}
        self._online_until = 0.0
        self._reset_system_state()
        return sent

    def on_host_sleep(self, now_mono=None, now_wall=None) -> bool:
        mono = time.monotonic() if now_mono is None else now_mono
        wall = time.time() if now_wall is None else now_wall
        self._reset_system_state()
        self._hold_until = 0
        self.work.started = self.work.paused = None
        self.work.elapsed = 0
        self._force = True
        if self.options["lock_enabled"] and not self.work.locked:
            self.work.locked = True
            if self._emit("lock", mono, wall):
                self._active_steady = "lock"
                if self.options["scoped_events"]:
                    self._channels["mac"] = ("lock", mono)
                return True
        return False


class PixelCatPlugin(RuntimePlugin):
    """In-process plugin exposing ESP32 pixel cat MQTT bridge lifecycle and settings."""

    plugin_id = "pixel_cat"
    name = "像素猫 MQTT 桥接"
    description = "通过 MQTT 联动 AI、锁屏、会议、茶歇、系统负载和音乐。"
    source_badge = "外置项目插件"
    advanced_title = "高级阈值与节流"

    def __init__(self) -> None:
        super().__init__()
        self.cfg: PixelCatBridgeConfig | None = None
        self.bridge: PixelCatBridge | None = None
        self._last_tick: float = 0.0
        self._worker = None
        self._pending = None
        self._desktop = Desktop()
        self._next_sample = 0.0
        self._presence_future = None
        self._presence_entity = None
        self._presence_value = None
        self._presence_time = 0.0

    def attach(self, host: PluginHostContext) -> None:
        super().attach(host)
        self.cfg = host.config.pixel_cat_bridge
        self.bridge = PixelCatBridge(
            self.cfg,
            publish_fn=lambda topic, payload: host.publish_mqtt(topic, payload, 0, False),
        )

        # AppConfig exposes the source but only parses the legacy bridge fields.
        path = host.config.source_path
        if path and path.is_file():
            try:
                raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            except (OSError, yaml.YAMLError):
                return
            plugins = raw.get("plugins") if isinstance(raw, dict) else None
            scoped = plugins.get(self.plugin_id) if isinstance(plugins, dict) else None
            if isinstance(scoped, dict):
                for key in _DEFAULTS.keys() & scoped.keys():
                    try:
                        self.bridge.options.update(self.validate_settings({key: scoped[key]}))
                    except PluginValidationError:
                        continue

    def _sample(self, now, options):
        # CoreAudio IPC must never block the display's refresh loop.
        if not any(options[k] for k in ("lock_enabled", "work_enabled", "meeting_enabled")):
            return Desktop()
        if self._pending and self._pending.done():
            future, self._pending = self._pending, None
            self._desktop = future.result()
        if self._pending is None and now >= self._next_sample:
            if self._worker is None:
                self._worker = ThreadPoolExecutor(2, thread_name_prefix="pixel-cat")
            self._pending = self._worker.submit(sample_mac, options["meeting_enabled"])
            self._next_sample = now + 2.0
        entity = options["presence_entity"]
        if entity != self._presence_entity:
            self._presence_entity = entity
            self._presence_future = self._presence_value = None
            self._presence_time = -60.0
        if (
            entity == "disabled"
            or not options["work_enabled"]
            or not self.host.fetch_ha_states
            or not self.host.is_ha_api_enabled()
            or not self.host.is_ha_api_configured()
        ):
            return self._desktop
        if self._presence_future and self._presence_future.done():
            self._presence_value = self._presence_future.result()
            self._presence_future = None
        if self._presence_future is None and now - self._presence_time >= 15 and self._worker:
            if now - self._presence_time > 45:
                self._presence_value = None
            self._presence_time = now
            self._presence_future = self._worker.submit(presence_state, self.host.fetch_ha_states, entity)
        return replace(
            self._desktop, present=self._presence_value if now - self._presence_time <= 45 else None
        )

    def on_tick(self, now_mono: float) -> None:
        host = self.host
        cfg = self.cfg
        bridge = self.bridge
        if host is None or cfg is None or bridge is None:
            return
        if not cfg.enabled or not host.is_mqtt_enabled() or not host.is_mqtt_connected():
            self._pending = None
            self._desktop = Desktop()
            self._presence_entity = None
            bridge.work.started = bridge.work.paused = None
            bridge.work.elapsed = 0
            bridge._force = True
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
            desktop=self._sample(now_mono, bridge.options),
            now_mono=now_mono,
        )

    def on_host_sleep(self, now_mono: float) -> None:
        if self.cfg is not None and self.cfg.enabled and self.bridge is not None:
            self._desktop = Desktop()
            self._pending = None
            self._next_sample = 0
            self._presence_entity = None
            self.bridge.on_host_sleep(now_mono=now_mono)

    def on_stop(self) -> None:
        if self._worker:
            self._worker.shutdown(wait=False, cancel_futures=True)
        self._presence_entity = self._presence_future = None
        self._pending = self._worker = None
        self._last_tick = self._next_sample = 0.0
        self._desktop = Desktop()
        if self.bridge and self.is_enabled():
            self.bridge.disable()

    def nav_links(self):
        return [PluginNavLink(label="像素猫", href="/pixel-cat", id="pixel-cat")]

    def create_router(self):
        router = APIRouter()
        events = {
            "think": "思考",
            "confirm": "等确认",
            "done": "完成",
            "tea": "茶歇",
            "meow_test": "试听猫叫（夜间也响）",
            "off_work": "下班收包",
        }

        @router.get("/pixel-cat", response_class=HTMLResponse)
        def panel():
            buttons = "".join(f'<button data-event="{key}">{label}</button>' for key, label in events.items())
            return (
                """<!doctype html><html lang="zh"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>像素猫</title>
<style>body{max-width:560px;margin:10vh auto;padding:20px;background:#191c28;color:#fff;font:17px system-ui}
button,a{display:inline-block;padding:12px;margin:5px;border-radius:10px;border:none;color:#181928;background:#9ce3cc;font:inherit}
a{background:#ffca88}p{line-height:1.7}</style><h1>mimi · 桌面联动</h1><p id="state"></p>"""
                + buttons
                + """
<p id="result">测试会发送到真实设备。思考和等确认会持续至完成或超时。</p>
<a href="/settings">插件设置</a><script>
const state=document.querySelector('#state'),result=document.querySelector('#result');
async function read(){try{let s=await (await fetch('/api/pixel-cat')).json();
state.textContent=s.label+' · '+s.detail+' · 最近发送 '+(s.last_activity||'无')}
catch{state.textContent='连接中断'}}
document.querySelectorAll('button').forEach(b=>b.onclick=async()=>{
try{let r=await fetch('/api/pixel-cat/'+b.dataset.event,{method:'POST',headers:{'X-Pixel-Cat':'test'}});
result.textContent=r.ok?'已发送 '+b.textContent:(await r.json()).detail;read()}
catch{result.textContent='连接失败'}});read();setInterval(read,4000)</script></html>"""
            )

        @router.get("/api/pixel-cat")
        def status():
            return self.get_status().to_dict()

        @router.post("/api/pixel-cat/{event}")
        def test_event(event: str, request: Request):
            if event not in events or request.headers.get("X-Pixel-Cat") != "test":
                raise HTTPException(400, "无效测试事件")
            if self.get_status().state != "running" or not self.bridge:
                raise HTTPException(409, "请启用插件并连接 MQTT")
            if (self.bridge._meeting or self.bridge.options["manual_meeting"]) and event in {
                "off_work",
                "meow_test",
            }:
                raise HTTPException(409, "请先结束会议静音")
            if not self.bridge._emit(event, time.monotonic()):
                raise HTTPException(503, "MQTT 发送失败")
            self.bridge._force = True
            self.bridge._hold_until = time.monotonic() + 3.6
            return {"sent": event}

        return router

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
            *[
                PluginSettingField(
                    key=k,
                    label=label,
                    type="bool",
                    group="sources",
                    enable_by="ai_enabled" if k == "confirm_enabled" else "enabled",
                    default=default,
                )
                for k, (label, default) in _EXTRA_FLAGS.items()
            ],
            *[
                PluginSettingField(
                    key=k,
                    label=label,
                    type="int",
                    group="advanced",
                    min=lo,
                    max=hi,
                    step=1,
                    enable_by="work_enabled",
                    unit="点" if k == "end_hour" else "分钟",
                    default=default,
                )
                for k, (lo, hi, label, default) in _EXTRA_TIMES.items()
            ],
            PluginSettingField(
                key="presence_entity",
                label="HA 在场传感器",
                type="str",
                group="advanced",
                description="填写 binary_sensor.xxx，disabled 表示关闭，不需要配置 HA",
                default="disabled",
                enable_by="work_enabled",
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
                description="持续状态定期重发，超过 480 秒时按 480 秒保活",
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
            **(self.bridge.options if self.bridge else _DEFAULTS),
            "enabled": bool(cfg.enabled),
            "event_topic": str(cfg.event_topic or "pixel_cat/event"),
            "ai_enabled": bool(cfg.ai_enabled),
            "system_enabled": bool(cfg.system_enabled),
            "media_enabled": bool(cfg.media_enabled),
            "cpu_threshold_percent": round(float(cfg.cpu_threshold_percent)),
            "cpu_sustain_sec": round(float(cfg.cpu_sustain_sec)),
            "download_threshold_kbps": round(float(cfg.download_threshold_kbps)),
            "download_sustain_sec": round(float(cfg.download_sustain_sec)),
            "refresh_interval_sec": round(float(cfg.refresh_interval_sec)),
            "min_publish_gap_sec": round(float(cfg.min_publish_gap_sec), 2),
        }

    def validate_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        validated: dict[str, Any] = {}
        for key, value in patch.items():
            if key not in _KNOWN_KEYS:
                raise PluginValidationError(self.plugin_id, key, f"像素猫插件不支持配置项：{key}")
            if key in _BOOL_KEYS:
                if not isinstance(value, bool):
                    raise PluginValidationError(self.plugin_id, key, f"{key} 必须是布尔值")
                validated[key] = value
                continue
            if key == "presence_entity":
                if not isinstance(value, str) or not re.fullmatch(
                    r"disabled|binary_sensor\.[a-z0-9_]+", value.strip()
                ):
                    raise PluginValidationError(self.plugin_id, key, "请填写 binary_sensor.xxx 或 disabled")
                validated[key] = value.strip()
                continue
            if key == "event_topic":
                if not isinstance(value, str):
                    raise PluginValidationError(self.plugin_id, key, "MQTT 事件主题必须是字符串")
                cleaned = value.strip().strip("/")
                if not cleaned:
                    raise PluginValidationError(self.plugin_id, key, "MQTT 事件主题不能为空")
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
                validated[key] = round(num) if is_int else round(num, 2)
        return validated

    def apply_settings(self, validated: dict[str, Any]) -> dict[tuple[str, ...], Any]:
        cfg = self.cfg
        if cfg is None or not validated:
            return {}
        was_enabled = bool(cfg.enabled)
        yaml_updates: dict[tuple[str, ...], Any] = {}
        if (
            was_enabled
            and self.bridge
            and (
                validated.get("event_topic", cfg.event_topic) != cfg.event_topic
                or validated.get("scoped_events", self.bridge.options["scoped_events"])
                != self.bridge.options["scoped_events"]
            )
        ):
            self.bridge.disable()
        for key, value in validated.items():
            if key in _DEFAULTS and self.bridge:
                self.bridge.options[key] = value
                yaml_updates[("plugins", self.plugin_id, key)] = value
            elif key in _BOOL_KEYS:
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
            self.on_stop()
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
            detail=(f"{bridge.work.reason} · 计时 {int(bridge.work.elapsed // 60)} 分钟 · " if bridge else "")
            + (
                "会议静音"
                if bridge and bridge._meeting
                else "当前 " + (bridge._active_steady or "空闲")
                if bridge
                else "空闲"
            ),
            last_activity=last_ev,
            last_activity_at=last_at,
        )

    def extra_warnings(self, settings: dict[str, Any]) -> list[str]:
        if settings.get("enabled") and not any(
            settings.get(k)
            for k in (
                "ai_enabled",
                "system_enabled",
                "media_enabled",
                "lock_enabled",
                "meeting_enabled",
                "manual_meeting",
                "work_enabled",
            )
        ):
            return ["未选择事件源"]
        return []
