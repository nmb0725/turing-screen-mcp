"""Application runtime coordinating collectors, renderer, preview buffer, and hardware driver."""

from __future__ import annotations

from dataclasses import replace
import io
import logging
import sys
import threading
import time
import uuid
from datetime import datetime
from typing import Callable

from PIL import Image

from .collectors.ai_context import AiContextCollector
from .collectors.ha_rest import (
    HaRestCollector,
    _parse_iso_timestamp,
    extract_ha_friendly_name,
    fetch_camera_image_url,
    format_ha_state_event,
)
from .collectors.media_macos import MacOsMediaCollector
from .collectors.sleep_macos import MacOsSleepWatcher
from .collectors.streamdeck_recovery import (
    get_log_size,
    maybe_reset_streamdeck_usb,
    streamdeck_log_needs_reset,
)
from .collectors.system import SystemCollector
from .driver import TuringScreen
from .renderer.config import AppConfig, load_config
from .renderer.engine import PageRenderer
from .renderer.widgets import normalize_chart_theme_name
from .state import (
    AiContextState,
    AiTrendsOverlay,
    AppState,
    CardItem,
    ChartOverlay,
    ChartSeries,
    HomeEvent,
    ImageOverlay,
    MediaPlaybackState,
    NoticeOverlay,
)

_LOGGER = logging.getLogger(__name__)


class DisplayRuntime:
    """Manages the render loop, virtual frame buffer, and optional physical TuringScreen."""

    def __init__(
        self,
        config: AppConfig | None = None,
        enable_hardware: bool = True,
        port: str | None = None,
        transport: str | None = None,
        enable_mqtt: bool = True,
        enable_ha_api: bool = True,
        enable_media: bool = True,
        enable_ai_hud: bool = True,
        enable_sleep_sync: bool | None = None,
        reconnect_interval_sec: float = 5.0,
    ) -> None:
        self.config = config or load_config()
        self.enable_hardware = enable_hardware
        self.port_override = port
        self.transport_override = transport
        self.enable_mqtt = enable_mqtt
        self.enable_ha_api = enable_ha_api
        self.enable_media = enable_media
        self.enable_ai_hud = enable_ai_hud
        self.enable_sleep_sync = bool(enable_hardware) if enable_sleep_sync is None else bool(enable_sleep_sync)
        self.reconnect_interval_sec = max(1.0, float(reconnect_interval_sec))

        page_ids = [p.id for p in self.config.pages]
        self.state = AppState(
            page_ids=page_ids,
            active_page_id=page_ids[0],
            brightness=self.config.display.brightness,
            screen_on=True,
            auto_rotate=self.config.display.auto_rotate,
            rotate_interval_sec=self.config.display.rotate_interval_sec,
            demo_sensors=self.config.demo_sensors,
            chart_theme=self.config.theme.chart_theme,
        )
        self.collector = SystemCollector()
        self.renderer = PageRenderer(self.config)

        self._screen: TuringScreen | None = None
        self._render_lock = threading.RLock()
        self._hw_op_lock = threading.RLock()
        self._hw_connect_lock = threading.RLock()
        self._present_lock = threading.Lock()
        self._present_event = threading.Event()
        self._present_idle_event = threading.Event()
        self._present_idle_event.set()
        self._pending_frame: Image.Image | None = None
        self._pending_force_full: bool = False
        self._presenting: bool = False
        self._present_thread: threading.Thread | None = None
        self._png_lock = threading.Lock()
        self._latest_png: bytes = b""
        self._frame_epoch: str = uuid.uuid4().hex[:12]
        self._frame_seq: int = 0
        self._last_frame_bytes: bytes = b""
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._power_on_event = threading.Event()
        if self.state.screen_on:
            self._power_on_event.set()
        self._thread: threading.Thread | None = None
        self._media_thread: threading.Thread | None = None
        self._ai_thread: threading.Thread | None = None
        self._last_reconnect_attempt: float = 0.0
        self._last_ha_poll: float = 0.0
        self._last_forecast_poll: float = 0.0
        self._last_watched_states: dict[str, str] = {}
        self._entity_labels_seeded: bool = False
        self._last_ai_conv_id: str = ""
        self._last_ai_status: str = ""
        self._last_ai_phase: str = ""
        self._last_ai_phase_detail: str = ""
        self._last_ai_retry_count: int = 0
        self._last_ai_silent_alert_key: tuple[str, int] | None = None
        self._ha_collector: HaRestCollector | None = (
            HaRestCollector(self.config.ha_api)
            if (self.enable_ha_api and self.config.ha_api.enabled and self.config.ha_api.token)
            else None
        )
        self._media_collector: MacOsMediaCollector | None = (
            MacOsMediaCollector(source_label=self.config.media.source_label)
            if (self.enable_media and self.config.media.enabled and sys.platform == "darwin")
            else None
        )
        self._ai_collector: AiContextCollector | None = (
            AiContextCollector(self.config.ai_hud)
            if (self.enable_ai_hud and self.config.ai_hud.enabled)
            else None
        )
        self._host_sleeping: bool = False
        self._power_before_host_sleep: bool | None = None
        self._sd_recovery_lock = threading.Lock()
        self._sd_recovery_thread: threading.Thread | None = None
        self._sd_log_offset_before_sleep: int | None = None
        self._camera_fetch_lock = threading.Lock()
        self._camera_fetch_seq: int = 0
        self._chart_fetch_lock = threading.Lock()
        self._chart_fetch_seq: int = 0
        self._chart_fetch_running: int = 0
        self._last_hw_connect_error: str | None = None
        self._hw_connect_fail_count: int = 0
        self._sleep_watcher: MacOsSleepWatcher | None = (
            MacOsSleepWatcher(on_sleep=self.handle_host_sleep, on_wake=self.handle_host_wake)
            if (self.enable_sleep_sync and self.config.display.sleep_with_host and sys.platform == "darwin")
            else None
        )
        self._mqtt_bridge = None
        self._state_listeners: list[Callable[[], None]] = []

        # Seed initial metrics and initial virtual frame so preview works immediately.
        self.state.update_system(self.collector.collect())
        self.render_once(push_hardware=False, sample_system=False)

    def connect_hardware(self) -> bool:
        """Connect and cold-boot initialize the physical display if enabled."""
        if not self.enable_hardware:
            return False

        with self._hw_connect_lock:
            target_port = self.port_override or self.config.display.port
            if target_port.lower() in ("none", "off", "virtual"):
                return False

            with self._hw_op_lock:
                if self._screen is not None:
                    return True

            target_transport = self.transport_override or self.config.display.transport
            screen: TuringScreen | None = None
            try:
                screen = TuringScreen(
                    port=target_port,
                    orientation=self.config.display.orientation,
                    transport=target_transport,
                    to_black_patch=bool(self.config.display.to_black_patch),
                )
                dev = screen.initialize(
                    orientation=self.config.display.orientation,
                    brightness=(self.state.brightness if self.state.screen_on else 0),
                    mirror=self.config.display.mirror,
                    invert=self.config.display.invert,
                )
                if not self.state.screen_on:
                    screen.to_black()
                    screen.screen_off()
                with self._hw_op_lock:
                    self._screen = screen
                    self.state.hardware_connected = True
                    self.state.hardware_port = dev.port
                if self._hw_connect_fail_count > 1:
                    _LOGGER.info(
                        "Hardware connected on %s (after %d failed attempts)",
                        dev.port,
                        self._hw_connect_fail_count,
                    )
                else:
                    _LOGGER.info("Hardware connected on %s", dev.port)
                self._last_hw_connect_error = None
                self._hw_connect_fail_count = 0
                return True
            except Exception as exc:
                err_msg = str(exc)
                self._hw_connect_fail_count += 1
                if err_msg != self._last_hw_connect_error:
                    _LOGGER.warning("Hardware connect failed: %s", err_msg)
                    self._last_hw_connect_error = err_msg
                if screen is not None:
                    try:
                        screen.close()
                    except Exception:
                        pass
                with self._hw_op_lock:
                    self._screen = None
                    self.state.hardware_connected = False
                    self.state.hardware_port = None
                return False

    def disconnect_hardware(self) -> None:
        with self._hw_connect_lock:
            self._clear_pending_frame()
            with self._hw_op_lock:
                if self._screen is not None:
                    try:
                        self._screen.close()
                    finally:
                        self._screen = None
                        self.state.hardware_connected = False
                        self.state.hardware_port = None

    def _clear_pending_frame(self) -> None:
        with self._present_lock:
            self._pending_frame = None
            self._pending_force_full = False
            self._present_event.clear()
            if not self._presenting:
                self._present_idle_event.set()

    def _enqueue_latest_frame(self, img: Image.Image, *, force_full: bool = False) -> bool:
        presenter = self._present_thread
        if presenter is None or not presenter.is_alive():
            return False
        with self._present_lock:
            self._pending_frame = img
            self._pending_force_full = self._pending_force_full or force_full
            self._present_idle_event.clear()
            self._present_event.set()
        return True

    def _present_frame_to_hardware(self, img: Image.Image, *, force_full: bool = False) -> None:
        with self._hw_op_lock:
            if self._screen is None or not self.state.screen_on:
                return
            try:
                stats = self._screen.present(img, force_full=force_full)
                self.state.last_present_stats = stats
            except Exception as exc:
                _LOGGER.warning("Hardware present failed, reconnecting: %s", exc)
                self.disconnect_hardware()

    def _present_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                self._present_event.wait(timeout=0.5)
                if self._stop_event.is_set():
                    break
                while not self._stop_event.is_set():
                    with self._present_lock:
                        img = self._pending_frame
                        force_full = self._pending_force_full
                        self._pending_frame = None
                        self._pending_force_full = False
                        self._present_event.clear()
                        if img is None:
                            self._presenting = False
                            self._present_idle_event.set()
                            break
                        self._presenting = True
                    try:
                        self._present_frame_to_hardware(img, force_full=force_full)
                    finally:
                        with self._present_lock:
                            self._presenting = False
                            if self._pending_frame is None:
                                self._present_idle_event.set()
        finally:
            with self._present_lock:
                self._presenting = False
                self._pending_frame = None
                self._pending_force_full = False
                self._present_idle_event.set()

    def wait_for_present(self, timeout: float = 5.0) -> bool:
        """Wait until the asynchronous hardware presenter finishes pending frames."""
        return self._present_idle_event.wait(timeout=timeout)

    def add_state_listener(self, callback: Callable[[], None]) -> None:
        self._state_listeners.append(callback)

    def _notify_state_listeners(self) -> None:
        for cb in list(self._state_listeners):
            try:
                cb()
            except Exception:
                pass

    def start_mqtt(self, wait_connect_sec: float = 0.0) -> bool:
        """Start Home Assistant MQTT Discovery bridge if configured and enabled."""
        if not self.enable_mqtt or not self.config.mqtt.enabled:
            return False
        if self._mqtt_bridge is not None:
            return self.state.ha_connected
        from .integrations.mqtt_ha import MqttHaBridge

        bridge = MqttHaBridge(self, self.config.mqtt)
        self._mqtt_bridge = bridge
        self.add_state_listener(bridge.publish_state)
        return bridge.start(wait_connect_sec=wait_connect_sec)

    def stop_mqtt(self) -> None:
        bridge = self._mqtt_bridge
        if bridge is not None:
            try:
                if bridge.publish_state in self._state_listeners:
                    self._state_listeners.remove(bridge.publish_state)
            except Exception:
                pass
            try:
                bridge.stop()
            finally:
                self._mqtt_bridge = None
                if self._mqtt_bridge is None:
                    self.state.ha_connected = False

    def wake_loop(self) -> None:
        """Wake the background render loop early (e.g., overlay or page change)."""
        self._wake_event.set()

    def poll_ha_once(self, render: bool = False) -> int:
        """Poll configured Home Assistant REST entities once and update AppState."""
        if self._ha_collector is None:
            return 0
        try:
            raw_states: dict[str, dict[str, object]] = {}
            values: dict[str, str] = {}
            if isinstance(self._ha_collector, HaRestCollector):
                values, raw_states = self._ha_collector.fetch_all_with_states()
            else:
                values = self._ha_collector.fetch_all()
            bindings_by_key = {b.key: b for b in self.config.ha_api.entities}
            sync_names = bool(self.config.ha_api.sync_friendly_names)
            for key, val in values.items():
                binding = bindings_by_key.get(key)
                resolved_label: str | None = None
                if binding is not None:
                    if binding.label:
                        resolved_label = binding.label
                    elif sync_names:
                        if raw_states:
                            resolved_label = extract_ha_friendly_name(raw_states.get(binding.entity_id))
                    else:
                        resolved_label = ""
                self.state.set_sensor(key, val, label=resolved_label)
            if raw_states and self.config.ha_api.event_entities:
                labels_changed = False
                if sync_names:
                    ha_event_labels = {
                        eid: extract_ha_friendly_name(raw_states.get(eid))
                        for eid in self.config.ha_api.event_entities
                    }
                    labels_changed = self.state.set_entity_labels(ha_event_labels, replace=True)
                elif self.state.entity_labels:
                    labels_changed = self.state.set_entity_labels({}, replace=True)
                now_ts = time.time()
                for eid, fallback_label in self.config.ha_api.event_entities.items():
                    raw_obj = raw_states.get(eid)
                    if not isinstance(raw_obj, dict):
                        continue
                    cur_state = str(raw_obj.get("state", "")).strip()
                    cur_low = cur_state.lower()
                    is_washer = "left_time" in eid.lower() or "washer" in eid.lower()
                    if cur_low in ("", "unknown", "unavailable", "none") and not is_washer:
                        continue
                    if eid.startswith("event.") and "motion" in eid.lower():
                        motion_ts = _parse_iso_timestamp(cur_state)
                        if motion_ts is not None:
                            self.state.set_sensor(
                                "door_motion_time",
                                datetime.fromtimestamp(motion_ts).astimezone().strftime("%H:%M"),
                            )
                    prev_seen = eid in self._last_watched_states
                    prev_state = self._last_watched_states.get(eid)
                    self._last_watched_states[eid] = cur_state
                    if prev_seen and cur_state != prev_state:
                        effective_label = (
                            (self.state.get_entity_label(eid) if sync_names else "")
                            or fallback_label
                            or eid
                        )
                        formatted = format_ha_state_event(eid, effective_label, cur_state, prev_state=prev_state)
                        if formatted is not None:
                            title, detail, level = formatted
                            ev_ts = _parse_iso_timestamp(cur_state) if eid.startswith("event.") else None
                            self.state.push_event(
                                HomeEvent(
                                    timestamp=ev_ts or now_ts,
                                    title=title,
                                    detail=detail,
                                    level=level,
                                    entity_id=eid,
                                )
                            )
                if self._entity_labels_seeded and labels_changed:
                    self.poll_ha_events_once()
                self._entity_labels_seeded = True
            if values or raw_states:
                self.state.ha_connected = True
            self._last_ha_poll = time.monotonic()
            if render:
                self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
            return len(values)
        except Exception:
            _LOGGER.warning("Home Assistant poll failed", exc_info=True)
            if not (self._mqtt_bridge is not None and self.state.ha_connected):
                self.state.ha_connected = False
            return 0

    def poll_ha_forecast_once(self) -> int:
        """Fetch daily weather forecast from Home Assistant once."""
        if self._ha_collector is None or not self.config.ha_api.weather_entity_id:
            return 0
        try:
            days = self._ha_collector.fetch_weather_forecast(self.config.ha_api.weather_entity_id, days=3)
            if days:
                self.state.set_weather_forecast(days)
                self._last_forecast_poll = time.monotonic()
            return len(days)
        except Exception:
            return 0

    def poll_ha_events_once(self) -> int:
        """Backfill recent significant home events from HA logbook/history once."""
        if self._ha_collector is None or not self.config.ha_api.event_entities:
            return 0
        try:
            sync_names = bool(self.config.ha_api.sync_friendly_names)
            effective_labels = {
                eid: ((self.state.get_entity_label(eid) if sync_names else "") or fallback or eid)
                for eid, fallback in self.config.ha_api.event_entities.items()
            }
            events = self._ha_collector.fetch_recent_events(
                effective_labels,
                hours=24.0,
                limit=12,
            )
            if events:
                self.state.set_recent_events(events)
                for ev in events:
                    if ev.entity_id.startswith("event.") and "motion" in ev.entity_id.lower():
                        self.state.set_sensor(
                            "door_motion_time",
                            datetime.fromtimestamp(ev.timestamp).astimezone().strftime("%H:%M"),
                        )
                        break
            return len(events)
        except Exception:
            return 0

    def poll_media_once(self, now_mono: float | None = None) -> bool:
        """Poll desktop media playback and manage auto-switch grace delay."""
        if self._media_collector is None:
            return False
        try:
            media = self._media_collector.poll()
        except Exception:
            return False

        now_m = time.monotonic() if now_mono is None else float(now_mono)
        prev = self.state.get_media()
        prev_auto = self.state.media_auto_active
        delay_sec = max(0.0, float(self.config.media.return_delay_sec))

        if media.is_playing:
            media.stopped_at = None
            next_auto = bool(self.config.media.auto_switch)
        else:
            stopped_at = prev.stopped_at
            if stopped_at is None and (prev.is_playing or prev_auto):
                stopped_at = now_m
            media.stopped_at = stopped_at
            if (
                self.config.media.auto_switch
                and prev_auto
                and stopped_at is not None
                and (now_m - stopped_at) < delay_sec
            ):
                next_auto = True
                if not media.title and prev.title:
                    media = MediaPlaybackState(
                        is_playing=False,
                        title=prev.title,
                        artist=prev.artist,
                        album=prev.album,
                        source=prev.source,
                        duration_sec=prev.duration_sec,
                        elapsed_sec=prev.elapsed_sec,
                        sampled_at=prev.sampled_at,
                        artwork_id=prev.artwork_id,
                        artwork=prev.artwork,
                        stopped_at=stopped_at,
                    )
            else:
                next_auto = False

        self.state.set_media(media)
        self.state.media_auto_active = next_auto
        if not next_auto:
            self.state.media_auto_suppressed = False
        return (
            media.is_playing,
            media.title,
            media.artist,
            media.source,
            media.artwork_id,
            next_auto,
        ) != (
            prev.is_playing,
            prev.title,
            prev.artist,
            prev.source,
            prev.artwork_id,
            prev_auto,
        )

    def _clear_ai_notice_if_matching(self, notice_key: str) -> None:
        active = self.state.get_active_overlay()
        if isinstance(active, NoticeOverlay) and active.notice_key == notice_key:
            self.state.clear_overlay()

    def _handle_ai_alerts(self, ctx: AiContextState) -> None:
        ai_cfg = self.config.ai_hud
        repo_short = (ctx.repo_label or "Antigravity").split(" · ")[0].strip() or "Antigravity"
        meta_parts = [f"项目: {ctx.repo_label}" if ctx.repo_label else "", ctx.model_badge]
        meta_txt = " · ".join(p for p in meta_parts if p)

        # 1. Waiting approval alert
        is_waiting = ctx.status == "running" and ctx.phase == "waiting"
        if is_waiting and ai_cfg.alert_on_waiting:
            if (
                self._last_ai_phase != "waiting"
                or ctx.phase_detail != self._last_ai_phase_detail
                or ctx.conversation_id != self._last_ai_conv_id
            ):
                wait_sec = int(max(0.0, (ctx.phase_elapsed_ms or 0.0) / 1000.0))
                tool_lbl = ctx.phase_detail or "工具调用"
                body_lines = []
                if ctx.task_title:
                    body_lines.append(ctx.task_title)
                body_lines.append("AI 执行已暂停，等待你在桌面端点击允许或拒绝。")
                self.state.show_notice(
                    title=f"等待批准: {tool_lbl}",
                    body="\n".join(body_lines),
                    level="warn",
                    duration_sec=120.0,
                    source_badge="Antigravity",
                    sub_tag="等待确认",
                    right_value=f"{wait_sec}s",
                    right_label="已等待",
                    meta_text=meta_txt,
                    bar_ratio=0.45,
                    notice_key="ai:waiting",
                )
        elif self._last_ai_phase == "waiting" and not is_waiting:
            self._clear_ai_notice_if_matching("ai:waiting")

        # 2. Retrying / stream stall alert
        is_retrying = ctx.status == "running" and ctx.phase == "retrying"
        if is_retrying and ai_cfg.alert_on_retrying:
            retry_n = max(1, ctx.retry_count)
            if (
                self._last_ai_phase != "retrying"
                or retry_n > self._last_ai_retry_count
                or ctx.conversation_id != self._last_ai_conv_id
            ):
                self._last_ai_retry_count = retry_n
                silent_sec = int(max(0.0, (ctx.silent_ms or ctx.phase_elapsed_ms or 0.0) / 1000.0))
                retry_meta_parts = [
                    f"项目: {repo_short}",
                    f"已重试 {retry_n} 次",
                    ctx.model_badge,
                ]
                self.state.show_notice(
                    title=ctx.retry_reason_zh or "上游请求异常重试中",
                    body="模型请求遇到临时异常或拥堵，系统正在自动退避重试，无需手动干预。",
                    level="alert",
                    duration_sec=60.0,
                    source_badge=f"重试 #{retry_n}",
                    sub_tag="异常监控",
                    right_value=f"{silent_sec}s",
                    right_label="静默",
                    meta_text=" · ".join(p for p in retry_meta_parts if p),
                    bar_ratio=0.78,
                    notice_key="ai:retrying",
                )
        else:
            if self._last_ai_phase == "retrying" and not is_retrying:
                self._clear_ai_notice_if_matching("ai:retrying")
            self._last_ai_retry_count = 0

        if (
            ai_cfg.alert_on_silent
            and ctx.status == "running"
            and not is_retrying
            and not is_waiting
            and ctx.silent_ms is not None
            and ctx.silent_ms >= ai_cfg.silent_alert_sec * 1000.0
        ):
            silent_key = (ctx.conversation_id, int(ctx.turn_count))
            if self._last_ai_silent_alert_key != silent_key:
                self._last_ai_silent_alert_key = silent_key
                silent_sec = int(ctx.silent_ms / 1000.0)
                self.state.show_notice(
                    title="流式响应静默超时",
                    body=f"当前已静默 {silent_sec} 秒未收到模型输出，可能存在网络波动或排队。",
                    level="alert",
                    duration_sec=30.0,
                    source_badge="静默告警",
                    sub_tag="异常监控",
                    right_value=f"{silent_sec}s",
                    right_label="静默",
                    meta_text=meta_txt,
                    bar_ratio=0.85,
                    notice_key="ai:silent",
                )

        # 3. Long task completion feedback (5s green notice; avoid preempting user overlays)
        if (
            ai_cfg.alert_on_task_done
            and ctx.conversation_id
            and self._last_ai_conv_id == ctx.conversation_id
            and self._last_ai_status == "running"
            and ctx.status == "complete"
            and ctx.elapsed_ms is not None
            and ctx.elapsed_ms >= ai_cfg.long_task_notify_sec * 1000.0
        ):
            active_ov = self.state.get_active_overlay()
            has_user_overlay = active_ov is not None and not (
                isinstance(active_ov, NoticeOverlay) and (active_ov.notice_key or "").startswith("ai:")
            )
            if not has_user_overlay:
                dur_txt = PageRenderer._format_duration_short(ctx.elapsed_ms)
                used_str = PageRenderer._format_tokens_short(ctx.used_tokens)
                max_str = PageRenderer._format_tokens_short(ctx.max_tokens) if ctx.max_tokens > 0 else "--"
                step_part = f"共完成 {ctx.completed}/{ctx.total} 步 · " if ctx.total > 0 else ""
                if ctx.used_percent is not None:
                    ctx_line = f"当前上下文占用 {ctx.used_percent:.1f}% ({used_str} / {max_str})"
                else:
                    ctx_line = f"当前已用上下文 {used_str} (容量未知)"
                body = f"{step_part}耗时 {dur_txt} · 调用工具 {ctx.tool_count} 次\n{ctx_line}"
                self.state.show_notice(
                    title=ctx.task_title or "本轮 AI 任务已完成",
                    body=body,
                    level="ok",
                    duration_sec=5.0,
                    source_badge="任务完成",
                    sub_tag=repo_short,
                    right_value="5s",
                    right_label="后恢复",
                    meta_text=f"来源: parseSessionData · {ctx.model_badge}".strip(" ·"),
                    notice_key="ai:task_done",
                )

        self._last_ai_conv_id = ctx.conversation_id
        self._last_ai_status = ctx.status
        self._last_ai_phase = ctx.phase
        self._last_ai_phase_detail = ctx.phase_detail

    def poll_ai_context_once(self, now_mono: float | None = None, *, force: bool = False) -> bool:
        """Poll local Antigravity session context and drive AI HUD state + alerts."""
        if self._ai_collector is None:
            return False
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        prev_ctx = self.state.get_ai_context()
        prev_auto = self.state.ai_auto_active

        try:
            ctx = self._ai_collector.poll(force=force, now_mono=now_m)
        except Exception as exc:
            _LOGGER.warning("AI collector poll failed unexpectedly: %s", exc)
            ctx = None

        raw_streak = getattr(self._ai_collector, "fail_streak", 0)
        fail_streak = raw_streak if isinstance(raw_streak, int) else 0
        raw_err = getattr(self._ai_collector, "last_error", "")
        last_err = raw_err if isinstance(raw_err, str) else ""
        self.state.ai_collector_ok = fail_streak < 3
        self.state.ai_last_error = last_err if fail_streak > 0 else ""

        if ctx is None:
            cur = prev_ctx
            degraded = False
            if fail_streak >= 3 and cur.status == "running":
                self.state.set_ai_context(
                    replace(cur, status="stale"),
                    updated_at=self.state.ai_last_updated_at or now_m,
                )
                cur = self.state.get_ai_context()
                degraded = True
            idle_sec = max(0.0, float(self.config.ai_hud.idle_return_sec))
            if (
                self.state.ai_auto_active
                and cur.status != "running"
                and self.state.ai_last_updated_at > 0
                and (now_m - self.state.ai_last_updated_at) >= idle_sec
            ):
                self.state.ai_auto_active = False
                self.state.ai_auto_suppressed = False
                return True
            return degraded

        self.state.set_ai_context(ctx, updated_at=now_m)
        auto_enabled = bool(self.config.ai_hud.auto_switch)
        # Cold-start / unchanged complete sessions must not pop the HUD: only a
        # running session can activate takeover, while an already-active HUD
        # keeps its normal 90s idle tail after finishing.
        next_auto = auto_enabled and (ctx.status == "running" or prev_auto)
        self.state.ai_auto_active = next_auto
        if not auto_enabled:
            self.state.ai_auto_suppressed = False
        self._handle_ai_alerts(ctx)

        return (
            next_auto != prev_auto
            or ctx.conversation_id != prev_ctx.conversation_id
            or ctx.status != prev_ctx.status
            or ctx.phase != prev_ctx.phase
            or ctx.phase_detail != prev_ctx.phase_detail
            or ctx.used_tokens != prev_ctx.used_tokens
            or ctx.completed != prev_ctx.completed
            or ctx.total != prev_ctx.total
            or ctx.recent_activity != prev_ctx.recent_activity
            or ctx.retry_count != prev_ctx.retry_count
            or ctx.active_subagents != prev_ctx.active_subagents
        )

    def start(self) -> None:
        """Connect hardware (best-effort), start MQTT & HA polling, and start render loop."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._wake_event.clear()
        self._present_event.clear()
        self._clear_pending_frame()
        self._entity_labels_seeded = False
        self._host_sleeping = False
        self._power_before_host_sleep = None
        self.connect_hardware()
        self.start_mqtt()
        self.poll_ha_once(render=False)
        self.poll_ha_forecast_once()
        self.poll_ha_events_once()
        self.poll_media_once()
        self.poll_ai_context_once()
        self._present_thread = threading.Thread(
            target=self._present_loop, name="turing-hw-presenter", daemon=True
        )
        self._present_thread.start()
        self.render_once(push_hardware=True, sample_system=False)
        self._thread = threading.Thread(target=self._run_loop, name="turing-render-loop", daemon=True)
        self._thread.start()
        if self._media_collector is not None:
            self._media_thread = threading.Thread(target=self._media_loop, name="turing-media-loop", daemon=True)
            self._media_thread.start()
        if self._ai_collector is not None:
            self._ai_thread = threading.Thread(target=self._ai_context_loop, name="turing-ai-loop", daemon=True)
            self._ai_thread.start()
        if self._sleep_watcher is not None:
            self._sleep_watcher.start()

    def stop(self) -> None:
        """Stop background loop, MQTT bridge, and close hardware port."""
        self._stop_event.set()
        self._wake_event.set()
        self._power_on_event.set()
        self._present_event.set()
        if self._sleep_watcher is not None:
            try:
                self._sleep_watcher.stop()
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        if self._media_thread is not None and self._media_thread.is_alive():
            self._media_thread.join(timeout=2.0)
        if self._ai_thread is not None and self._ai_thread.is_alive():
            self._ai_thread.join(timeout=2.0)
        if self._present_thread is not None and self._present_thread.is_alive():
            self._present_thread.join(timeout=3.0)
        self._thread = None
        self._media_thread = None
        self._ai_thread = None
        self._present_thread = None
        if self._media_collector is not None and hasattr(self._media_collector, "close"):
            try:
                self._media_collector.close()
            except Exception:
                pass
        if self._ha_collector is not None and hasattr(self._ha_collector, "close"):
            try:
                self._ha_collector.close()
            except Exception:
                pass
        self.stop_mqtt()
        self.disconnect_hardware()

    def _media_loop(self) -> None:
        interval = max(1.0, float(self.config.media.poll_interval_sec))
        while not self._stop_event.is_set():
            if not self.state.screen_on:
                self._power_on_event.wait(timeout=30.0)
                continue
            if self.poll_media_once():
                self.wake_loop()
            self._stop_event.wait(interval)

    def _ai_context_loop(self) -> None:
        active_interval = max(0.5, float(self.config.ai_hud.poll_interval_sec))
        while not self._stop_event.is_set():
            if not self.state.screen_on:
                self._power_on_event.wait(timeout=30.0)
                continue
            if self.poll_ai_context_once():
                self.wake_loop()
            sleep_sec = (
                active_interval
                if self.state.get_ai_context().status == "running"
                else max(active_interval, 10.0)
            )
            self._stop_event.wait(sleep_sec)

    def _run_loop(self) -> None:
        interval = self.config.display.refresh_interval_sec
        while not self._stop_event.is_set():
            t0 = time.monotonic()
            reconnected = False
            if (
                self.enable_hardware
                and not self.state.hardware_connected
                and not self._host_sleeping
                and self.state.screen_on
            ):
                if t0 - self._last_reconnect_attempt >= self.reconnect_interval_sec:
                    self._last_reconnect_attempt = t0
                    reconnected = self.connect_hardware()
            if self._ha_collector is not None and self.state.screen_on:
                if t0 - self._last_ha_poll >= self.config.ha_api.poll_interval_sec:
                    self.poll_ha_once(render=False)
                if t0 - self._last_forecast_poll >= self.config.ha_api.forecast_interval_sec:
                    self.poll_ha_forecast_once()
            if self._media_collector is not None and self.state.media_auto_active:
                media = self.state.get_media()
                if not media.is_playing and media.stopped_at is not None:
                    if (t0 - media.stopped_at) >= self.config.media.return_delay_sec:
                        self.state.media_auto_active = False
                        self.state.media_auto_suppressed = False
            if self.state.ai_auto_active:
                ai_ctx = self.state.get_ai_context()
                if (
                    ai_ctx.status != "running"
                    and self.state.ai_last_updated_at > 0
                    and (t0 - self.state.ai_last_updated_at) >= self.config.ai_hud.idle_return_sec
                ):
                    self.state.ai_auto_active = False
                    self.state.ai_auto_suppressed = False
            if self.state.screen_on:
                try:
                    self.render_once(
                        push_hardware=True,
                        sample_system=self._active_view_needs_system_metrics(),
                        force_full=reconnected,
                    )
                except Exception:
                    _LOGGER.exception("Render failed in background loop; falling back to desk_home")
                    try:
                        self._render_fallback_desk_home(push_hardware=True, force_full=reconnected)
                    except Exception:
                        _LOGGER.exception("Fallback desk_home render also failed")
            elapsed = time.monotonic() - t0
            wait = max(0.05, interval - elapsed)
            rem_overlay = self.state.get_overlay_remaining_sec()
            if rem_overlay is not None:
                wait = min(wait, max(0.05, rem_overlay + 0.05))
            else:
                media = self.state.get_media()
                active_page = self.renderer._pages_by_id.get(self.state.active_page_id) or self.config.pages[0]
                showing_ai_hud = (
                    active_page.type == "ai_hud"
                    or (
                        active_page.type == "desk_home"
                        and self.config.ai_hud.enabled
                        and self.config.ai_hud.auto_switch
                        and self.state.ai_auto_active
                        and not self.state.ai_auto_suppressed
                    )
                )
                showing_playing_music = media.is_playing and (
                    active_page.type == "now_playing"
                    or showing_ai_hud
                    or (
                        active_page.type == "desk_home"
                        and self.state.media_auto_active
                        and not self.state.media_auto_suppressed
                        and self.config.media.auto_switch
                    )
                )
                if showing_playing_music:
                    play_wait = max(0.2, float(self.config.media.playing_refresh_interval_sec) - elapsed)
                    wait = min(wait, play_wait)
                if showing_ai_hud and self.state.get_ai_context().status == "running":
                    ai_wait = max(0.2, float(self.config.ai_hud.poll_interval_sec) - elapsed)
                    wait = min(wait, ai_wait)
            if self.state.media_auto_active:
                media = self.state.get_media()
                if not media.is_playing and media.stopped_at is not None:
                    rem_media = max(0.0, self.config.media.return_delay_sec - (time.monotonic() - media.stopped_at))
                    wait = min(wait, max(0.05, rem_media + 0.05))
            if self.state.ai_auto_active:
                ai_ctx = self.state.get_ai_context()
                if ai_ctx.status != "running" and self.state.ai_last_updated_at > 0:
                    rem_ai = max(
                        0.0,
                        self.config.ai_hud.idle_return_sec - (time.monotonic() - self.state.ai_last_updated_at),
                    )
                    wait = min(wait, max(0.05, rem_ai + 0.05))
            if not self.state.screen_on:
                wait = max(wait, 30.0)
            self._wake_event.wait(timeout=wait)
            self._wake_event.clear()

    def _active_view_needs_system_metrics(self) -> bool:
        """Skip host vm_stat/psutil sampling when active page/overlay does not display CPU/memory."""
        if self.state.get_active_overlay() is not None:
            return False
        active_page = self.renderer._pages_by_id.get(self.state.active_page_id) or self.config.pages[0]
        if active_page.type == "desk_home":
            if (
                self.config.ai_hud.enabled
                and self.config.ai_hud.auto_switch
                and self.state.ai_auto_active
                and not self.state.ai_auto_suppressed
            ):
                return False
            if self.state.media_auto_active and not self.state.media_auto_suppressed and self.config.media.auto_switch:
                return False
            return True
        return active_page.type in ("system", "overview", "homelab", "custom")

    def _update_png_cache(self, img: Image.Image) -> None:
        frame_bytes = img.tobytes()
        if frame_bytes == self._last_frame_bytes and self._latest_png:
            return
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        png_bytes = buf.getvalue()
        with self._png_lock:
            self._latest_png = png_bytes
            self._frame_seq += 1
        self._last_frame_bytes = frame_bytes

    def _render_fallback_desk_home(
        self,
        *,
        push_hardware: bool = True,
        force_full: bool = False,
    ) -> Image.Image:
        """Render desk_home directly as an emergency fallback if primary rendering fails."""
        sync_present = False
        with self._render_lock:
            width, height = self.config.display.orientation.dimensions
            page = self.renderer._pages_by_id.get("desk_home") or self.config.pages[0]
            img = self.renderer._render_desk_home_page(page, self.state, datetime.now(), width, height)
            self._update_png_cache(img)
            if push_hardware and self._screen is not None and self.state.screen_on:
                if not self._enqueue_latest_frame(img, force_full=force_full):
                    sync_present = True
        if sync_present:
            self._present_frame_to_hardware(img, force_full=force_full)
        return img

    def render_once(
        self,
        push_hardware: bool = True,
        sample_system: bool = True,
        now: datetime | None = None,
        force_full: bool = False,
    ) -> Image.Image:
        """Render the current frame, update PNG preview buffer, and optionally push to hardware."""
        sync_present = False
        with self._render_lock:
            if sample_system:
                self.state.update_system(self.collector.collect())
            self.state.maybe_auto_rotate()

            img = self.renderer.render(self.state, now=now)
            self._update_png_cache(img)

            if push_hardware and self._screen is not None and self.state.screen_on:
                if not self._enqueue_latest_frame(img, force_full=force_full):
                    sync_present = True
        if sync_present:
            self._present_frame_to_hardware(img, force_full=force_full)
        return img

    def get_latest_png(self) -> bytes:
        with self._png_lock:
            return self._latest_png

    def get_latest_frame(self) -> tuple[bytes, int]:
        """Return (png_bytes, frame_seq) atomically under the PNG cache lock."""
        with self._png_lock:
            return self._latest_png, self._frame_seq

    def get_frame_seq(self) -> int:
        """Return the monotonically increasing sequence number of the cached PNG frame."""
        with self._png_lock:
            return self._frame_seq

    def get_frame_epoch(self) -> str:
        """Return this runtime's cache epoch so restarts never collide with old cached frames."""
        return self._frame_epoch

    def _sync_ai_suppression_for_page(self, page_id: str) -> None:
        page_cfg = self.renderer._pages_by_id.get(page_id)
        if page_cfg is not None and page_cfg.type in ("desk_home", "ai_hud"):
            self.state.ai_auto_suppressed = False
        else:
            self.state.ai_auto_suppressed = True

    def _is_cleanly_showing_page(self, page_id: str) -> bool:
        if self.state.get_active_overlay() is not None:
            return False
        if self.state.active_page_id != page_id:
            return False
        page_cfg = self.renderer._pages_by_id.get(page_id)
        if page_cfg is not None and page_cfg.type == "desk_home":
            ai_covers = (
                self.config.ai_hud.enabled
                and self.config.ai_hud.auto_switch
                and self.state.ai_auto_active
                and not self.state.ai_auto_suppressed
            )
            media_covers = (
                self.config.media.auto_switch
                and self.state.media_auto_active
                and not self.state.media_auto_suppressed
            )
            if ai_covers or media_covers:
                return False
        return True

    def set_page(self, page_id: str) -> str:
        res = self.state.set_page(page_id)
        self.state.clear_overlay()
        self.state.clear_return_snapshot()
        self.state.media_auto_suppressed = False
        self._sync_ai_suppression_for_page(res)
        self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
        self._notify_state_listeners()
        self.wake_loop()
        return res

    def next_page(self) -> str:
        res = self.state.next_page()
        self.state.clear_overlay()
        self.state.clear_return_snapshot()
        self._sync_ai_suppression_for_page(res)
        self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
        self._notify_state_listeners()
        self.wake_loop()
        return res

    def prev_page(self) -> str:
        ids = list(self.state.page_ids)
        if not ids:
            return self.state.active_page_id
        try:
            idx = ids.index(self.state.active_page_id)
        except ValueError:
            idx = 0
        return self.set_page(ids[(idx - 1) % len(ids)])

    def toggle_page(self, page_a: str = "desk_home", page_b: str = "event_feed") -> str:
        """Peek into page_b and restore the exact prior view (including unexpired overlay / music / AI HUD) on second press."""
        if page_a not in self.state.page_ids:
            raise ValueError(f"Unknown page id: {page_a}")
        if page_b not in self.state.page_ids:
            raise ValueError(f"Unknown page id: {page_b}")

        target = page_b
        cleanly_on_target = self._is_cleanly_showing_page(target)

        # Second press on the active peek target -> restore original snapshot (1A: expired overlays drop naturally)
        if (
            self.state.return_snapshot is not None
            and self.state.return_target_page_id == target
            and cleanly_on_target
        ):
            restored = self.state.restore_return_snapshot()
            res = restored if restored is not None else self.state.active_page_id
            self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
            self._notify_state_listeners()
            self.wake_loop()
            return res

        # Not cleanly showing target -> capture initial snapshot (2A: single-layer) and peek into target
        if not cleanly_on_target:
            self.state.capture_return_snapshot(target)
            self.state.clear_overlay()
            res = self.state.set_page(target)
            target_cfg = self.renderer._pages_by_id.get(target)
            if target_cfg is not None and target_cfg.type == "desk_home":
                # Force raw desk_home view by temporarily suppressing auto-takeovers
                self.state.media_auto_suppressed = True
                self.state.ai_auto_suppressed = True
            else:
                self.state.media_auto_suppressed = False
                self._sync_ai_suppression_for_page(res)
            self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
            self._notify_state_listeners()
            self.wake_loop()
            return res

        # Already cleanly on target with no saved snapshot -> classic fallback to page_a (or no-op if page_a == target)
        if page_a != target:
            return self.set_page(page_a)
        return target

    def set_brightness(self, percent: int) -> int:
        clamped = max(0, min(100, int(percent)))
        self.state.brightness = clamped
        with self._hw_op_lock:
            if self._screen is not None and self.state.screen_on:
                try:
                    self._screen.set_brightness(clamped)
                except Exception as exc:
                    _LOGGER.warning("Hardware brightness write failed, reconnecting: %s", exc)
                    self.disconnect_hardware()
        self.render_once(
            push_hardware=(self.state.hardware_connected and self.state.screen_on),
            sample_system=False,
        )
        self._notify_state_listeners()
        return clamped

    def handle_host_sleep(self) -> None:
        """Power off the screen when host display/system sleeps while preserving manual intent."""
        if self._host_sleeping:
            return
        self._host_sleeping = True
        self._power_before_host_sleep = self.state.screen_on
        if self.enable_sleep_sync and sys.platform == "darwin":
            try:
                self._sd_log_offset_before_sleep = get_log_size()
            except Exception:
                self._sd_log_offset_before_sleep = None
        if self.state.screen_on:
            self.set_power(False, _from_host_sleep=True)

    def handle_host_wake(self) -> None:
        """Restore screen power on host wake only if it was on before sleep (or turned on manually)."""
        if not self._host_sleeping:
            return
        self._host_sleeping = False
        should_restore = bool(self._power_before_host_sleep)
        self._power_before_host_sleep = None
        log_offset = self._sd_log_offset_before_sleep
        self._sd_log_offset_before_sleep = None
        if self.enable_hardware and self._screen is not None:
            # Display sleep can cut or re-enumerate the screen's USB device
            # (e.g. when it is plugged into a monitor USB hub), leaving a stale handle.
            self.disconnect_hardware()
        if should_restore and not self.state.screen_on:
            self.set_power(True, _from_host_sleep=True)
        elif should_restore and self.state.screen_on and self.enable_hardware and self._screen is None:
            if self.connect_hardware():
                self.render_once(push_hardware=True, sample_system=False, force_full=True)
                self.wake_loop()
        if (
            self.enable_sleep_sync
            and sys.platform == "darwin"
            and self.config.display.streamdeck_auto_wake
        ):
            # Give the monitor USB hub / Elgato app a moment to re-enumerate,
            # then recover both USB devices if their connection did not come back.
            with self._sd_recovery_lock:
                if self._sd_recovery_thread is None or not self._sd_recovery_thread.is_alive():
                    def _recover_after_wake() -> None:
                        if self._stop_event.wait(8.0) or self._host_sleeping:
                            return
                        for idx in range(4):
                            if self._stop_event.is_set() or self._host_sleeping:
                                return
                            try:
                                if not streamdeck_log_needs_reset(min_offset=log_offset):
                                    return
                                maybe_reset_streamdeck_usb(min_offset=log_offset)
                            except Exception:
                                pass
                            if idx < 3:
                                if self._stop_event.wait(16.0) or self._host_sleeping:
                                    return

                    thread = threading.Thread(
                        target=_recover_after_wake,
                        name="turing-streamdeck-recovery",
                        daemon=True,
                    )
                    self._sd_recovery_thread = thread
                    thread.start()

    def set_power(self, on: bool, *, _from_host_sleep: bool = False) -> bool:
        if not _from_host_sleep and self._host_sleeping:
            self._power_before_host_sleep = bool(on)
        self.state.screen_on = bool(on)
        if not self.state.screen_on:
            self._clear_pending_frame()
        elif self.enable_hardware and self._screen is None and not self._host_sleeping:
            self.connect_hardware()
        with self._hw_op_lock:
            if self._screen is not None:
                try:
                    if self.state.screen_on:
                        self._screen.screen_on()
                        self._screen.set_brightness(self.state.brightness)
                    else:
                        self._screen.set_brightness(0)
                        self._screen.to_black()
                        self._screen.screen_off()
                except Exception as exc:
                    _LOGGER.warning("Hardware power write failed, reconnecting: %s", exc)
                    self.disconnect_hardware()
        if self.state.screen_on:
            self._power_on_event.set()
            self.render_once(push_hardware=self.state.hardware_connected, sample_system=False, force_full=True)
            self.wake_loop()
        else:
            self._power_on_event.clear()
        self._notify_state_listeners()
        return self.state.screen_on

    def set_sensor(self, key: str, value: str, unit: str | None = None, label: str | None = None) -> None:
        self.state.set_sensor(key=key, value=value, unit=unit, label=label)
        self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)

    def set_chart_theme(self, chart_theme: str) -> str:
        resolved = normalize_chart_theme_name(chart_theme, strict=True)
        self.state.chart_theme = resolved
        self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
        self._notify_state_listeners()
        return resolved

    def toggle_chart_theme(self, show_feedback: bool = True) -> str:
        next_theme = "inverted" if self.state.chart_theme == "phosphor" else "phosphor"
        resolved = normalize_chart_theme_name(next_theme, strict=True)
        self.state.chart_theme = resolved
        if show_feedback and not isinstance(self.state.get_active_overlay(), ChartOverlay):
            label = (
                "方案 5 · 倒色亮底 (inverted)"
                if resolved == "inverted"
                else "方案 4 · 示波器磷绿 (phosphor)"
            )
            self.state.show_notice(
                title="图表配色已切换",
                body=f"当前：{label}",
                level="info",
                duration_sec=3.0,
            )
        self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
        self._notify_state_listeners()
        return resolved

    def show_notice(
        self,
        title: str,
        body: str,
        level: str = "info",
        duration_sec: float | None = None,
    ) -> None:
        resolved_duration = (
            float(self.config.notice.duration_sec)
            if duration_sec is None
            else float(duration_sec)
        )
        self.state.show_notice(
            title=title,
            body=body,
            level=level,
            duration_sec=max(0.0, resolved_duration),
        )
        self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
        self.wake_loop()

    def apply_to_black_patch(self, enabled: bool) -> None:
        self.config.display.to_black_patch = bool(enabled)
        with self._hw_op_lock:
            if self._screen is not None:
                try:
                    self._screen.set_to_black_patch(bool(enabled))
                except Exception as exc:
                    _LOGGER.warning("Failed to apply to_black_patch setting: %s", exc)
                    self.disconnect_hardware()

    def show_card(
        self,
        title: str,
        items: list[CardItem],
        chart_values: list[float] | None = None,
        footer: str = "",
        duration_sec: float = 15.0,
    ) -> None:
        self.state.show_card(
            title=title,
            items=items,
            chart_values=chart_values,
            footer=footer,
            duration_sec=duration_sec,
        )
        self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
        self.wake_loop()

    def show_image(
        self,
        img: Image.Image,
        caption: str = "",
        duration_sec: float = 15.0,
        overlay_key: str = "",
        show_bar: bool | None = None,
        fit: str = "contain",
    ) -> None:
        self.state.show_image(
            image=img,
            caption=caption,
            duration_sec=duration_sec,
            overlay_key=overlay_key,
            show_bar=show_bar,
            fit=fit,
        )
        self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
        self.wake_loop()

    def clear_overlay(self) -> None:
        self.state.clear_overlay()
        self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
        self.wake_loop()

    def show_chart(
        self,
        title: str,
        series: list[ChartSeries],
        start_ts: float,
        end_ts: float,
        hours: float = 24.0,
        footer: str = "",
        chart_key: str = "",
        status_badge: str = "",
        theme: str = "",
        duration_sec: float = 30.0,
    ) -> None:
        self.state.show_chart(
            title=title,
            series=series,
            start_ts=start_ts,
            end_ts=end_ts,
            hours=hours,
            footer=footer,
            chart_key=chart_key,
            status_badge=status_badge,
            theme=theme,
            duration_sec=duration_sec,
        )
        self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
        self.wake_loop()

    def show_ha_history_chart(
        self,
        title: str,
        series_specs: list[dict[str, object]],
        hours: float = 24.0,
        duration_sec: float = 30.0,
        status_entity_id: str | None = None,
        status_label: str = "",
        status_entity_id2: str | None = None,
        status_label2: str = "",
        toggle: bool = True,
        chart_key: str | None = None,
        theme: str = "",
        async_fetch: bool = True,
    ) -> dict[str, object]:
        """Fetch HA history (optionally async) and display a ChartOverlay; repeat press toggles off."""
        clamped_hours = max(0.5, min(168.0, float(hours)))
        clamped_duration = max(3.0, min(300.0, float(duration_sec)))
        specs = [dict(s) for s in series_specs if isinstance(s, dict) and str(s.get("entity_id", "")).strip()][:3]
        if not specs:
            raise ValueError("At least one series with entity_id is required")

        hours_str = f"{int(clamped_hours) if clamped_hours.is_integer() else clamped_hours:g}"
        effective_key = chart_key or f"{','.join(str(s['entity_id']).strip() for s in specs)}:{hours_str}"

        if toggle:
            active = self.state.get_active_overlay()
            if isinstance(active, ChartOverlay) and active.chart_key == effective_key:
                self.clear_overlay()
                return {"ok": True, "action": "cleared", "chart_key": effective_key}

        with self._chart_fetch_lock:
            self._chart_fetch_seq += 1
            my_seq = self._chart_fetch_seq

        def _load_and_show() -> None:
            if self._ha_collector is None:
                with self._chart_fetch_lock:
                    if my_seq != self._chart_fetch_seq:
                        return
                self.show_notice(
                    title="无法加载曲线",
                    body="Home Assistant REST API 未启用",
                    level="warn",
                    duration_sec=5.0,
                )
                return
            try:
                entity_ids = [str(s["entity_id"]).strip() for s in specs]
                history = self._ha_collector.fetch_history(entity_ids, hours=clamped_hours)
                with self._chart_fetch_lock:
                    if my_seq != self._chart_fetch_seq:
                        return
                end_ts = time.time()
                start_ts = end_ts - clamped_hours * 3600.0

                default_colors = ("#FBBF24", "#38BDF8", "#34D399")
                chart_series: list[ChartSeries] = []
                for idx, spec in enumerate(specs):
                    eid = str(spec["entity_id"]).strip()
                    dec_raw = spec.get("decimals")
                    decimals = int(dec_raw) if dec_raw is not None else 1
                    min_span_raw = spec.get("min_span")
                    min_span = float(min_span_raw) if min_span_raw is not None else None
                    color = str(spec.get("color") or "").strip() or default_colors[idx % len(default_colors)]
                    sub_text = str(spec.get("sub_text") or "").strip()
                    sub_eid = str(spec.get("sub_entity_id") or "").strip()
                    if not sub_text and sub_eid:
                        sub_raw = self._ha_collector.fetch_entity_state(sub_eid)
                        if sub_raw is not None:
                            sub_fmt = sub_raw
                            try:
                                num = float(sub_raw)
                            except ValueError:
                                num = None
                            if num is not None:
                                sub_dec_raw = spec.get("sub_decimals")
                                if sub_dec_raw is not None:
                                    sub_dec = int(sub_dec_raw)
                                    sub_fmt = f"{round(num):.0f}" if sub_dec <= 0 else f"{num:.{sub_dec}f}"
                                elif num.is_integer():
                                    sub_fmt = f"{int(num)}"
                            sub_text = f"{sub_fmt}{str(spec.get('sub_unit') or '')}"
                    chart_series.append(
                        ChartSeries(
                            label=str(spec.get("label") or eid),
                            unit=str(spec.get("unit") or ""),
                            color=color,
                            points=history.get(eid, []),
                            decimals=decimals,
                            min_span=min_span,
                            sub_text=sub_text,
                        )
                    )

                footer_parts = [f"近 {hours_str}h"]
                badge_parts: list[str] = []
                for st_eid, st_lbl in (
                    (status_entity_id, status_label),
                    (status_entity_id2, status_label2),
                ):
                    if st_eid and str(st_eid).strip():
                        st_val = self._ha_collector.fetch_entity_state(str(st_eid).strip())
                        if st_val is not None:
                            low = st_val.lower()
                            mapped = "开" if low == "on" else ("关" if low == "off" else st_val)
                            lbl_clean = st_lbl or "状态"
                            footer_parts.append(f"{lbl_clean}: {mapped}")
                            badge_parts.append(f"{lbl_clean}:{mapped}")
                status_badge = " | ".join(badge_parts)
                if toggle:
                    footer_parts.append("再按可关闭")

                with self._chart_fetch_lock:
                    if my_seq != self._chart_fetch_seq:
                        return
                self.show_chart(
                    title=title,
                    series=chart_series,
                    start_ts=start_ts,
                    end_ts=end_ts,
                    hours=clamped_hours,
                    footer=" · ".join(footer_parts),
                    chart_key=effective_key,
                    status_badge=status_badge,
                    theme=theme,
                    duration_sec=clamped_duration,
                )
            except Exception as exc:
                with self._chart_fetch_lock:
                    if my_seq != self._chart_fetch_seq:
                        return
                self.show_notice(
                    title="历史曲线获取失败",
                    body=str(exc)[:120],
                    level="warn",
                    duration_sec=5.0,
                )

        if async_fetch:
            with self._chart_fetch_lock:
                if self._chart_fetch_running >= 2:
                    return {"ok": True, "action": "busy", "chart_key": effective_key}
                self._chart_fetch_running += 1

            def _worker() -> None:
                try:
                    _load_and_show()
                finally:
                    with self._chart_fetch_lock:
                        self._chart_fetch_running = max(0, self._chart_fetch_running - 1)

            threading.Thread(target=_worker, name="turing-ha-chart", daemon=True).start()
            return {"ok": True, "action": "loading", "chart_key": effective_key}

        _load_and_show()
        return {"ok": True, "action": "shown", "chart_key": effective_key}

    def show_camera_url(
        self,
        image_url: str,
        caption: str = "门前画面",
        duration_sec: float | None = None,
        toggle: bool = False,
        overlay_key: str | None = None,
        async_fetch: bool = True,
        automatic: bool = True,
    ) -> dict[str, object]:
        """Fetch an image from an allowed HA/LAN URL (async) and display an ImageOverlay."""
        url = image_url.strip()
        if not url:
            raise ValueError("image_url is required")

        if automatic:
            camera_cfg = getattr(self.config, "camera", None)
            if camera_cfg is not None:
                if not camera_cfg.auto_overlay:
                    return {"ok": True, "action": "disabled"}
                resolved_duration = float(camera_cfg.duration_sec)
            else:
                resolved_duration = float(duration_sec if duration_sec is not None else 20.0)
        else:
            camera_cfg = getattr(self.config, "camera", None)
            fallback = float(camera_cfg.duration_sec) if camera_cfg is not None else 20.0
            resolved_duration = float(duration_sec if duration_sec is not None else fallback)

        clamped_duration = max(3.0, min(300.0, resolved_duration))
        effective_key = overlay_key or "camera:auto"

        if toggle:
            active = self.state.get_active_overlay()
            if isinstance(active, ImageOverlay) and active.overlay_key == effective_key:
                self.clear_overlay()
                return {"ok": True, "action": "cleared", "overlay_key": effective_key}

        with self._camera_fetch_lock:
            self._camera_fetch_seq += 1
            my_seq = self._camera_fetch_seq

        def _load_and_show() -> None:
            try:
                raw = fetch_camera_image_url(url, ha_cfg=self.config.ha_api, timeout=5.0)
                img = Image.open(io.BytesIO(raw)).convert("RGB")
                with self._camera_fetch_lock:
                    if my_seq != self._camera_fetch_seq:
                        return
                ts_str = datetime.now().strftime("%H:%M:%S")
                parts = [caption.strip() or "摄像头画面", ts_str]
                if toggle:
                    parts.append("再按关闭")
                self.show_image(
                    img,
                    caption=" · ".join(parts),
                    duration_sec=clamped_duration,
                    overlay_key=effective_key,
                )
            except Exception as exc:
                if automatic:
                    _LOGGER.warning("Automatic camera image_url fetch failed: %s", exc)
                    return
                self.show_notice(
                    title="摄像头抓拍失败",
                    body=str(exc)[:120],
                    level="warn",
                    duration_sec=5.0,
                )

        if async_fetch:
            threading.Thread(target=_load_and_show, name="turing-camera-url", daemon=True).start()
            return {"ok": True, "action": "loading", "overlay_key": effective_key}

        _load_and_show()
        return {"ok": True, "action": "shown", "overlay_key": effective_key}

    def show_ha_camera_snapshot(
        self,
        entity_id: str,
        caption: str = "门前画面",
        duration_sec: float = 20.0,
        toggle: bool = True,
        overlay_key: str | None = None,
        async_fetch: bool = True,
        automatic: bool = False,
    ) -> dict[str, object]:
        """Fetch an HA camera snapshot (optionally async) and display an ImageOverlay; repeat press toggles off."""
        eid = entity_id.strip()
        if not eid:
            raise ValueError("entity_id is required")

        if automatic:
            camera_cfg = getattr(self.config, "camera", None)
            if camera_cfg is not None:
                if not camera_cfg.auto_overlay:
                    return {"ok": True, "action": "disabled"}
                duration_sec = float(camera_cfg.duration_sec)
        clamped_duration = max(3.0, min(300.0, float(duration_sec)))
        effective_key = overlay_key or f"camera:{eid}"

        if toggle:
            active = self.state.get_active_overlay()
            if isinstance(active, ImageOverlay) and active.overlay_key == effective_key:
                self.clear_overlay()
                return {"ok": True, "action": "cleared", "overlay_key": effective_key}

        with self._camera_fetch_lock:
            self._camera_fetch_seq += 1
            my_seq = self._camera_fetch_seq

        def _load_and_show() -> None:
            if self._ha_collector is None:
                if automatic:
                    _LOGGER.warning("Automatic HA camera fetch skipped: HA REST API disabled")
                    return
                self.show_notice(
                    title="无法获取抓拍",
                    body="Home Assistant REST API 未启用",
                    level="warn",
                    duration_sec=5.0,
                )
                return
            try:
                raw = self._ha_collector.fetch_camera_snapshot(eid)
                img = Image.open(io.BytesIO(raw)).convert("RGB")
                with self._camera_fetch_lock:
                    if my_seq != self._camera_fetch_seq:
                        return
                ts_str = datetime.now().strftime("%H:%M:%S")
                parts = [caption.strip() or eid, ts_str]
                if toggle:
                    parts.append("再按关闭")
                self.show_image(
                    img,
                    caption=" · ".join(parts),
                    duration_sec=clamped_duration,
                    overlay_key=effective_key,
                )
            except Exception as exc:
                if automatic:
                    _LOGGER.warning("Automatic HA camera snapshot failed (%s): %s", eid, exc)
                    return
                self.show_notice(
                    title="摄像头抓拍失败",
                    body=str(exc)[:120],
                    level="warn",
                    duration_sec=5.0,
                )

        if async_fetch:
            threading.Thread(target=_load_and_show, name="turing-ha-camera", daemon=True).start()
            return {"ok": True, "action": "loading", "overlay_key": effective_key}

        _load_and_show()
        return {"ok": True, "action": "shown", "overlay_key": effective_key}

    def show_ai_trends(self, duration_sec: float = 30.0, toggle: bool = True) -> dict[str, object]:
        """Display Demo 8 AI session health & context growth curve overlay; repeat call toggles off."""
        clamped_duration = max(3.0, min(300.0, float(duration_sec)))
        if toggle and isinstance(self.state.get_active_overlay(), AiTrendsOverlay):
            self.clear_overlay()
            return {"ok": True, "action": "cleared"}

        if self._ai_collector is not None:
            try:
                self.poll_ai_context_once(force=True)
            except Exception:
                pass

        ai = self.state.get_ai_context()
        avg_ttft_sec = round(ai.avg_ttft_ms / 1000.0, 1) if ai.avg_ttft_ms is not None else None
        elapsed_text = PageRenderer._format_elapsed_mmss(ai.elapsed_ms)
        self.state.show_ai_trends(
            model_badge=ai.model_badge,
            request_count=ai.request_count,
            elapsed_text=elapsed_text,
            latest_tps=ai.latest_tps,
            avg_ttft_sec=avg_ttft_sec,
            cache_hit_percent=ai.cache_hit_percent,
            thinking_percent=ai.thinking_ratio_percent,
            context_history=ai.context_history,
            max_tokens=ai.max_tokens,
            duration_sec=clamped_duration,
        )
        self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
        self.wake_loop()
        return {
            "ok": True,
            "action": "shown",
            "request_count": ai.request_count,
            "turns": len(ai.context_history),
        }

    def cycle_ai_view(self, duration_sec: float = 30.0) -> dict[str, object]:
        """Cycle AI views: AI HUD (A1/A2) -> AI Trends (Demo 8) -> desk_home/now_playing -> AI HUD."""
        active_ov = self.state.get_active_overlay()
        if isinstance(active_ov, AiTrendsOverlay):
            self.state.clear_overlay()
            self.state.clear_return_snapshot()
            self.state.ai_auto_suppressed = True
            self.state.media_auto_suppressed = False
            if "desk_home" in self.state.page_ids:
                self.state.set_page("desk_home")
            self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
            self._notify_state_listeners()
            self.wake_loop()
            view = "now_playing" if (self.state.media_auto_active and self.config.media.auto_switch) else "desk_home"
            return {
                "ok": True,
                "view": view,
                "active_page_id": self.state.active_page_id,
                "ai_auto_suppressed": True,
            }

        active_page = self.renderer._pages_by_id.get(self.state.active_page_id) or self.config.pages[0]
        showing_ai_hud = active_ov is None and (
            active_page.type == "ai_hud"
            or (
                active_page.type == "desk_home"
                and self.config.ai_hud.enabled
                and self.config.ai_hud.auto_switch
                and self.state.ai_auto_active
                and not self.state.ai_auto_suppressed
            )
        )
        if showing_ai_hud:
            res = self.show_ai_trends(duration_sec=duration_sec, toggle=False)
            return {
                "ok": True,
                "view": "ai_trends",
                "request_count": res.get("request_count", 0),
                "turns": res.get("turns", 0),
            }

        self.state.clear_overlay()
        self.state.clear_return_snapshot()
        if self._ai_collector is not None:
            try:
                self.poll_ai_context_once(force=True)
            except Exception:
                pass
        self.state.ai_auto_suppressed = False
        self.state.ai_auto_active = True
        self.state.ai_last_updated_at = time.monotonic()

        if active_page.type != "ai_hud":
            if self.config.ai_hud.enabled and self.config.ai_hud.auto_switch and "desk_home" in self.state.page_ids:
                self.state.set_page("desk_home")
            else:
                ai_page = next((p.id for p in self.config.pages if p.type == "ai_hud"), None)
                if ai_page is not None:
                    self.state.set_page(ai_page)

        self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
        self._notify_state_listeners()
        self.wake_loop()
        return {
            "ok": True,
            "view": "ai_hud",
            "active_page_id": self.state.active_page_id,
            "ai_auto_active": True,
            "ai_auto_suppressed": False,
        }
