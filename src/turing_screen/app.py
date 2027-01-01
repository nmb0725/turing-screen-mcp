"""Application runtime coordinating collectors, renderer, preview buffer, and hardware driver."""

from __future__ import annotations

from dataclasses import replace
import io
import logging
import os
import sys
import threading
import time
import uuid
from datetime import datetime
from typing import Callable

from PIL import Image

from .collectors.ai_context import AiContextCollector
from .collectors.codex_context import CodexContextCollector
from .collectors.dsh_context import DshContextCollector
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
    is_streamdeck_usb_present,
    maybe_reset_streamdeck_usb,
    streamdeck_log_needs_reset,
)
from .collectors.system import SystemCollector
from .driver import TuringScreen
from .plugins import DeskConsolePlugin, PixelCatPlugin, PluginHostContext, PluginManager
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
    DshContextState,
    DshTrendsOverlay,
    HomeEvent,
    ImageOverlay,
    MediaPlaybackState,
    NoticeOverlay,
)
from .voice import HaVoiceService, XiaoaiSpeakerConfig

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
        enable_codex_hud: bool = True,
        enable_dsh_hud: bool = True,
        enable_ha_voice: bool = True,
        enable_desk_console: bool = True,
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
        self.enable_codex_hud = enable_codex_hud
        self.enable_dsh_hud = enable_dsh_hud
        self.enable_ha_voice = enable_ha_voice
        self.enable_desk_console = enable_desk_console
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
        self._queued_appearance: str | None = None
        self._presented_appearance: str | None = None

        self._screen: TuringScreen | None = None
        self._render_lock = threading.RLock()
        self._hw_op_lock = threading.RLock()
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
        self._ai_lifecycle_lock = threading.Lock()
        self._codex_lifecycle_lock = threading.Lock()
        self._dsh_thread: threading.Thread | None = None
        self._dsh_lifecycle_lock = threading.Lock()
        self._last_reconnect_attempt: float = 0.0
        self._last_ha_poll: float = 0.0
        self._last_forecast_poll: float = 0.0
        self._last_ha_poll_error: str | None = None
        self._ha_poll_fail_count: int = 0
        self._forecast_backoff_until: float = 0.0
        self._last_watched_states: dict[str, str] = {}
        self._entity_labels_seeded: bool = False
        self._last_ai_conv_id: str = ""
        self._last_ai_status: str = ""
        self._last_ai_phase: str = ""
        self._last_ai_phase_detail: str = ""
        self._last_ai_turn_count: int = 0
        self._last_ai_retry_count: int = 0
        self._last_ai_silent_alert_key: tuple[str, int] | None = None
        self._ai_idle_start_at: float = 0.0
        self._last_codex_conv_id: str = ""
        self._last_codex_status: str = ""
        self._last_codex_phase: str = ""
        self._last_codex_turn_count: int = 0
        self._codex_idle_start_at: float = 0.0
        self._last_dsh_session_id: str = ""
        self._last_dsh_status: str = ""
        self._last_dsh_phase: str = ""
        self._last_dsh_turn_count: int = 0
        self._last_dsh_waiting_sig: tuple[str, str, str, str] | None = None
        self._last_dsh_retry_count: int = 0
        self._dsh_idle_start_at: float = 0.0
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
        self._codex_collector: CodexContextCollector | None = (
            CodexContextCollector(self.config.codex_hud)
            if (self.enable_codex_hud and self.config.codex_hud.enabled)
            else None
        )
        self._dsh_collector: DshContextCollector | None = (
            DshContextCollector(self.config.dsh_hud)
            if (self.enable_dsh_hud and self.config.dsh_hud.enabled)
            else None
        )
        self._ha_voice_service: HaVoiceService | None = (
            HaVoiceService(
                self.config.ha_api,
                self.config.ha_voice,
                xiaoai_cfg=self._build_ha_voice_xiaoai_cfg(),
                on_overlay_update=self.show_voice_notice,
                on_overlay_clear=self.clear_voice_notice,
            )
            if self.enable_ha_voice
            else None
        )
        self._host_sleeping: bool = False
        self._power_before_host_sleep: bool | None = None
        self._dark_sync_deadline: float = 0.0
        self._dark_sync_fast_until: float = 0.0
        self.dark_sync_timeout_sec: float = 180.0
        self.dark_sync_fast_window_sec: float = 30.0
        self.dark_sync_fast_interval_sec: float = 1.0
        self._sd_recovery_lock = threading.Lock()
        self._sd_recovery_thread: threading.Thread | None = None
        self._sd_log_offset_before_sleep: int | None = None
        self._last_sd_health_check: float = 0.0
        self._sd_recovery_backoff_until: float = 0.0
        self._camera_fetch_lock = threading.Lock()
        self._camera_fetch_seq: int = 0
        self._chart_fetch_lock = threading.Lock()
        self._chart_fetch_seq: int = 0
        self._last_hw_connect_error: str | None = None
        self._hw_connect_fail_count: int = 0
        self._sleep_watcher: MacOsSleepWatcher | None = (
            MacOsSleepWatcher(on_sleep=self.handle_host_sleep, on_wake=self.handle_host_wake)
            if (self.enable_sleep_sync and self.config.display.sleep_with_host and sys.platform == "darwin")
            else None
        )
        self._mqtt_bridge = None
        self._plugin_manager = PluginManager(
            PluginHostContext(
                config=self.config,
                get_ai_context=self.state.get_ai_context,
                get_codex_context=self.state.get_codex_context,
                get_dsh_context=self.state.get_dsh_context,
                get_system_metrics=lambda: self.state.system,
                get_media_state=self.state.get_media,
                is_mqtt_enabled=lambda: bool(self.enable_mqtt and self.config.mqtt.enabled),
                is_mqtt_connected=lambda: bool(
                    self._mqtt_bridge is not None and self._mqtt_bridge.is_connected()
                ),
                publish_mqtt=lambda topic, payload, qos=0, retain=False: (
                    self._mqtt_bridge.publish_raw(topic, payload, qos=qos, retain=retain)
                    if self._mqtt_bridge is not None
                    else False
                ),
                is_ha_api_enabled=lambda: bool(self.enable_ha_api),
                is_ha_api_configured=lambda: bool(
                    self.config.ha_api.enabled and self.config.ha_api.token
                ),
                fetch_ha_states=(
                    self._ha_collector.fetch_states_list if self._ha_collector is not None else None
                ),
                fetch_ha_camera=(
                    self._ha_collector.fetch_camera_snapshot if self._ha_collector is not None else None
                ),
                is_host_mic_busy=lambda: bool(
                    self._ha_voice_service is not None
                    and self._ha_voice_service.get_status().get("recording")
                ),
                stop_host_playback=lambda: (
                    bool(self._ha_voice_service.stop_playback().get("stopped"))
                    if self._ha_voice_service is not None
                    else False
                ),
                get_host_xiaoai_cfg=self._build_ha_voice_xiaoai_cfg,
                wake_loop=self.wake_loop,
            )
        )
        self._plugin_manager.register(
            DeskConsolePlugin(init_services=self.enable_desk_console)
        )
        self._plugin_manager.register(PixelCatPlugin())
        self._state_listeners: list[Callable[[], None]] = []
        self.desk_home_peek_timeout_sec: float = 30.0

        # Seed initial metrics and initial virtual frame so preview works immediately.
        self.state.update_system(self.collector.collect())
        self.render_once(push_hardware=False, sample_system=False)

    def connect_hardware(self) -> bool:
        """Connect and cold-boot initialize the physical display if enabled."""
        if not self.enable_hardware:
            return False

        target_port = self.port_override or self.config.display.port
        if target_port.lower() in ("none", "off", "virtual"):
            return False

        target_transport = self.transport_override or self.config.display.transport
        with self._hw_op_lock:
            if self._screen is not None:
                if self._screen.is_connected:
                    return True
                self.disconnect_hardware()

            screen: TuringScreen | None = None
            try:
                screen = TuringScreen(
                    port=target_port,
                    orientation=self.config.display.orientation,
                    transport=target_transport,
                    to_black_patch=bool(self.config.display.to_black_patch),
                )
                screen_on_snapshot = bool(self.state.screen_on)
                dev = screen.initialize(
                    orientation=self.config.display.orientation,
                    brightness=(self.state.brightness if screen_on_snapshot else 0),
                    mirror=self.config.display.mirror,
                    invert=self.config.display.invert,
                    power_on=screen_on_snapshot,
                )
                if not self.state.screen_on:
                    if screen_on_snapshot:
                        screen.set_brightness(0)
                    screen.to_black()
                    screen.screen_off()
                elif not screen_on_snapshot:
                    screen.screen_on()
                    screen.set_brightness(self.state.brightness)
                self._screen = screen
                self.state.hardware_connected = True
                self.state.hardware_port = dev.port
                self._clear_dark_hardware_sync()
                state_suffix = "" if self.state.screen_on else " [screen off]"
                if self._hw_connect_fail_count > 1:
                    _LOGGER.info(
                        "Hardware connected on %s (after %d failed attempts)%s",
                        dev.port,
                        self._hw_connect_fail_count,
                        state_suffix,
                    )
                else:
                    _LOGGER.info("Hardware connected on %s%s", dev.port, state_suffix)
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
                self._screen = None
                self.state.hardware_connected = False
                self.state.hardware_port = None
                return False

    def disconnect_hardware(self) -> None:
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
                mode = img.info.get("screen_theme")
                if mode and mode != self._presented_appearance:
                    self._presented_appearance = mode
                    logging.getLogger("turing_screen.appearance").info(
                        "mode=%s full=%s bytes=%s ms=%s", mode, stats.full_frame, stats.bytes_sent, stats.elapsed_ms
                    )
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

    def remove_state_listener(self, callback: Callable[[], None]) -> None:
        self._state_listeners = [cb for cb in self._state_listeners if cb != callback]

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
        if self._mqtt_bridge is not None:
            bridge = self._mqtt_bridge
            self.remove_state_listener(bridge.publish_state)
            try:
                bridge.stop()
            finally:
                self._mqtt_bridge = None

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
            if self._ha_poll_fail_count > 0:
                if self._ha_poll_fail_count > 1:
                    _LOGGER.info(
                        "HA REST poll recovered (after %d failed attempts)",
                        self._ha_poll_fail_count,
                    )
                else:
                    _LOGGER.info("HA REST poll recovered")
                self._last_ha_poll_error = None
                self._ha_poll_fail_count = 0
            self._last_ha_poll = time.monotonic()
            if render:
                self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
            return len(values)
        except Exception as exc:
            err_msg = str(exc) or exc.__class__.__name__
            self._ha_poll_fail_count += 1
            if err_msg != self._last_ha_poll_error:
                _LOGGER.warning("HA REST poll failed: %s", err_msg)
                self._last_ha_poll_error = err_msg
            self._last_ha_poll = time.monotonic()
            if self._mqtt_bridge is None or not self._mqtt_bridge._client.is_connected():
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
                self._forecast_backoff_until = 0.0
            return len(days)
        except Exception:
            self._forecast_backoff_until = time.monotonic() + max(self.config.ha_api.poll_interval_sec, 30.0)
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

    def _clear_notice_by_prefix(self, prefix: str) -> None:
        active = self.state.get_active_overlay()
        if isinstance(active, NoticeOverlay) and (active.notice_key or "").startswith(prefix):
            self.state.clear_overlay()

    def _clear_auto_trends_if_type(self, overlay_cls: type) -> None:
        active = self.state.get_active_overlay()
        if isinstance(active, overlay_cls) and getattr(active, "auto_triggered", False):
            self.state.clear_overlay()

    def _ai_idle_base_time(self) -> float:
        return self._ai_idle_start_at if self._ai_idle_start_at > 0 else self.state.ai_last_updated_at

    def _codex_idle_base_time(self) -> float:
        return self._codex_idle_start_at if self._codex_idle_start_at > 0 else self.state.codex_last_updated_at

    def _dsh_idle_base_time(self) -> float:
        return self._dsh_idle_start_at if self._dsh_idle_start_at > 0 else self.state.dsh_last_updated_at

    def _show_ai_trends_from_context(
        self,
        ai: AiContextState,
        *,
        duration_sec: float,
        auto_triggered: bool = False,
    ) -> None:
        clamped_duration = max(3.0, min(300.0, float(duration_sec)))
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
            auto_triggered=auto_triggered,
            duration_sec=clamped_duration,
            source=ai.source or "agy",
            compaction_count=ai.compaction_count,
        )

    def _show_dsh_trends_from_context(
        self,
        dsh: DshContextState,
        *,
        duration_sec: float,
        auto_triggered: bool = False,
    ) -> None:
        clamped_duration = max(3.0, min(300.0, float(duration_sec)))
        avg_ttft_sec = round(dsh.avg_ttft_ms / 1000.0, 1) if dsh.avg_ttft_ms is not None else None
        total_ms = dsh.llm_ms + dsh.tool_ms
        elapsed_text = (
            PageRenderer._format_duration_short(total_ms)
            if total_ms > 0
            else PageRenderer._format_elapsed_mmss(dsh.elapsed_ms)
        )
        tps = dsh.latest_tps if (dsh.latest_tps and dsh.latest_tps > 0) else dsh.avg_tps
        turns_steps = f"{dsh.step_count} 步" if dsh.step_count > 0 else f"{dsh.turn_count} 轮"
        self.state.show_dsh_trends(
            repo_label=dsh.repo_label,
            model_badge=dsh.model_badge,
            is_local_model=dsh.is_local_model,
            turns_steps_badge=turns_steps,
            compaction_count=dsh.compaction_count,
            elapsed_text=elapsed_text,
            latest_tps=tps,
            avg_ttft_sec=avg_ttft_sec,
            cache_hit_percent=dsh.cache_hit_percent,
            thinking_percent=dsh.thinking_ratio_percent,
            llm_ms=dsh.llm_ms,
            tool_ms=dsh.tool_ms,
            context_history=dsh.context_history,
            max_tokens=dsh.max_tokens,
            auto_triggered=auto_triggered,
            duration_sec=clamped_duration,
        )

    def _handle_ai_alerts(self, ctx: AiContextState, now_mono: float | None = None) -> None:
        now_m = time.monotonic() if now_mono is None else float(now_mono)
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
                    show_progress_bar=False,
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
                    show_progress_bar=False,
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
                    show_progress_bar=False,
                    notice_key="ai:silent",
                )

        if ctx.status == "running":
            self._ai_idle_start_at = 0.0
            self._clear_auto_trends_if_type(AiTrendsOverlay)
            self._clear_auto_trends_if_type(DshTrendsOverlay)
            self._clear_notice_by_prefix("codex:")
            self._clear_notice_by_prefix("dsh:")
            self._last_dsh_waiting_sig = None
            self._last_dsh_retry_count = 0

        # 3. Task completion: 10s trends -> 20s bar summary (or legacy 5s task_done notice when auto_show_trends=False)
        fast_turn_done = (
            bool(ctx.conversation_id)
            and self._last_ai_conv_id == ctx.conversation_id
            and ctx.status == "complete"
            and ctx.turn_count > self._last_ai_turn_count > 0
        )
        finished_run = (
            bool(ctx.conversation_id)
            and self._last_ai_conv_id == ctx.conversation_id
            and (
                (self._last_ai_status == "running" and ctx.status != "running")
                or fast_turn_done
            )
        )
        if finished_run and ctx.status == "complete":
            active_ov = self.state.get_active_overlay()
            has_user_overlay = active_ov is not None and not (
                (isinstance(active_ov, NoticeOverlay) and (
                    (active_ov.notice_key or "").startswith("ai:")
                    or (active_ov.notice_key or "") == "dsh:task_done"
                ))
                or (isinstance(active_ov, (AiTrendsOverlay, DshTrendsOverlay)) and active_ov.auto_triggered)
            )
            if ai_cfg.auto_show_trends:
                if ai_cfg.enabled and ai_cfg.auto_switch and not self.state.ai_auto_suppressed and not has_user_overlay:
                    trends_dur = max(3.0, min(300.0, float(ai_cfg.auto_trends_duration_sec)))
                    self._show_ai_trends_from_context(ctx, duration_sec=trends_dur, auto_triggered=True)
                    self._ai_idle_start_at = now_m + trends_dur
                else:
                    self._ai_idle_start_at = now_m
            else:
                self._ai_idle_start_at = now_m
                if (
                    ai_cfg.alert_on_task_done
                    and ctx.elapsed_ms is not None
                    and ctx.elapsed_ms >= ai_cfg.long_task_notify_sec * 1000.0
                    and not has_user_overlay
                ):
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
        elif finished_run:
            self._ai_idle_start_at = now_m

        self._last_ai_conv_id = ctx.conversation_id
        self._last_ai_status = ctx.status
        self._last_ai_phase = ctx.phase
        self._last_ai_phase_detail = ctx.phase_detail
        self._last_ai_turn_count = int(ctx.turn_count)

    def _is_unpeeked_desk_home(self) -> bool:
        active_page = self.renderer._pages_by_id.get(self.state.active_page_id)
        return (
            active_page is not None
            and active_page.type == "desk_home"
            and self.state.return_snapshot is None
        )

    def _should_clear_desk_home_suppression(
        self,
        *,
        status: str,
        prev_status: str,
        session_id: str,
        prev_session_id: str,
        turn_count: int,
        prev_turn_count: int,
        fast_turn_ok: bool = False,
    ) -> bool:
        active_page = self.renderer._pages_by_id.get(self.state.active_page_id)
        if active_page is None or active_page.type != "desk_home":
            return False
        if fast_turn_ok:
            return True
        if status != "running":
            return False
        new_conv = bool(session_id) and bool(prev_session_id) and session_id != prev_session_id
        new_turn = turn_count > prev_turn_count and prev_turn_count > 0
        reentered_running = prev_status not in ("running", "stale")
        return reentered_running or new_conv or new_turn

    def _clear_peek_snapshot_on_new_ai_run(self) -> None:
        snap = self.state.return_snapshot
        if snap is not None and not snap.media_auto_suppressed:
            self.state.media_auto_suppressed = False
        self.state.clear_return_snapshot()

    def poll_ai_context_once(self, now_mono: float | None = None, *, force: bool = False) -> bool:
        """Poll local Antigravity session context and drive AI HUD state + alerts."""
        if not self.config.ai_hud.enabled or self._ai_collector is None:
            return False
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        prev_ctx = self.state.get_ai_context()
        prev_auto = self.state.ai_auto_active
        prev_suppressed = self.state.ai_auto_suppressed
        prev_overlay = self.state.get_active_overlay()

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
            idle_base = self._ai_idle_base_time()
            if (
                self.state.ai_auto_active
                and cur.status != "running"
                and idle_base > 0
                and (now_m - idle_base) >= idle_sec
            ):
                self.state.ai_auto_active = False
                self.state.ai_auto_suppressed = False
                self._ai_idle_start_at = 0.0
                self._clear_auto_trends_if_type(AiTrendsOverlay)
                return True
            if (
                self.state.ai_auto_suppressed
                and not self.state.ai_auto_active
                and cur.status not in ("running", "stale")
                and self._is_unpeeked_desk_home()
            ):
                self.state.ai_auto_suppressed = False
                degraded = True
            return degraded

        meaningful_change = (
            ctx.status == "running"
            or ctx.conversation_id != prev_ctx.conversation_id
            or ctx.status != prev_ctx.status
            or ctx.turn_count != prev_ctx.turn_count
            or ctx.request_count != prev_ctx.request_count
            or ctx.used_tokens != prev_ctx.used_tokens
        )
        upd_at = now_m if meaningful_change else (self.state.ai_last_updated_at or now_m)
        self.state.set_ai_context(ctx, updated_at=upd_at)
        auto_enabled = bool(self.config.ai_hud.auto_switch)
        # Cold-start / unchanged complete sessions must not pop the HUD: only a
        # running session can activate takeover, while an already-active HUD
        # keeps its idle tail after finishing.
        fast_turn_ok = (
            bool(ctx.conversation_id)
            and self._last_ai_conv_id == ctx.conversation_id
            and ctx.status == "complete"
            and ctx.turn_count > self._last_ai_turn_count > 0
        )
        next_auto = auto_enabled and (
            ctx.status == "running"
            or prev_auto
            or fast_turn_ok
        )
        self.state.ai_auto_active = next_auto
        if not auto_enabled:
            self.state.ai_auto_suppressed = False
        elif self.state.ai_auto_suppressed and self._should_clear_desk_home_suppression(
            status=ctx.status,
            prev_status=prev_ctx.status,
            session_id=ctx.conversation_id,
            prev_session_id=prev_ctx.conversation_id,
            turn_count=ctx.turn_count,
            prev_turn_count=prev_ctx.turn_count,
            fast_turn_ok=fast_turn_ok,
        ):
            self.state.ai_auto_suppressed = False
            self._clear_peek_snapshot_on_new_ai_run()
        elif (
            self.state.ai_auto_suppressed
            and not self.state.ai_auto_active
            and ctx.status not in ("running", "stale")
            and self._is_unpeeked_desk_home()
        ):
            self.state.ai_auto_suppressed = False
        self._handle_ai_alerts(ctx, now_mono=now_m)

        idle_sec = max(0.0, float(self.config.ai_hud.idle_return_sec))
        idle_base = self._ai_idle_base_time()
        if (
            self.state.ai_auto_active
            and ctx.status != "running"
            and idle_base > 0
            and (now_m - idle_base) >= idle_sec
        ):
            self.state.ai_auto_active = False
            self.state.ai_auto_suppressed = False
            self._ai_idle_start_at = 0.0
            self._clear_auto_trends_if_type(AiTrendsOverlay)

        return (
            self.state.ai_auto_active != prev_auto
            or self.state.ai_auto_suppressed != prev_suppressed
            or ctx.conversation_id != prev_ctx.conversation_id
            or ctx.status != prev_ctx.status
            or ctx.phase != prev_ctx.phase
            or ctx.phase_detail != prev_ctx.phase_detail
            or ctx.used_tokens != prev_ctx.used_tokens
            or ctx.completed != prev_ctx.completed
            or ctx.total != prev_ctx.total
            or ctx.step_count != prev_ctx.step_count
            or ctx.tool_count != prev_ctx.tool_count
            or ctx.turn_count != prev_ctx.turn_count
            or ctx.recent_activity != prev_ctx.recent_activity
            or ctx.retry_count != prev_ctx.retry_count
            or ctx.active_subagents != prev_ctx.active_subagents
            or (self.state.get_active_overlay() is not prev_overlay)
        )

    def _is_agy_blocking_codex_overlays(self) -> bool:
        """Return True while AGY is actively running or showing an AGY overlay/trends card."""
        ai_cfg = self.config.ai_hud
        if (
            ai_cfg.enabled
            and ai_cfg.auto_switch
            and self.state.ai_auto_active
            and not self.state.ai_auto_suppressed
            and self.state.get_ai_context().status == "running"
        ):
            return True
        active_ov = self.state.get_active_overlay()
        if isinstance(active_ov, AiTrendsOverlay) and (active_ov.source or "agy") != "codex":
            return True
        if isinstance(active_ov, NoticeOverlay) and (active_ov.notice_key or "").startswith("ai:"):
            return True
        return False

    def _is_agy_blocking_dsh_overlays(self) -> bool:
        """Return True while AGY or non-bot Codex is actively running or showing an overlay/trends card."""
        if self._is_agy_blocking_codex_overlays():
            return True
        ai_cfg = self.config.ai_hud
        cdx_cfg = self.config.codex_hud
        cdx_bot_mode = str(cdx_cfg.bot_mode or "deprioritize").strip().lower()
        cdx_ctx = self.state.get_codex_context()
        cdx_is_demoted_bot = bool(cdx_ctx.is_bot and cdx_bot_mode != "include")
        if (
            cdx_cfg.enabled
            and ai_cfg.auto_switch
            and cdx_cfg.auto_switch
            and self.state.codex_auto_active
            and not self.state.codex_auto_suppressed
            and not cdx_is_demoted_bot
            and cdx_ctx.status == "running"
        ):
            return True
        active_ov = self.state.get_active_overlay()
        if isinstance(active_ov, AiTrendsOverlay) and (active_ov.source or "agy") == "codex":
            return True
        if isinstance(active_ov, NoticeOverlay) and (active_ov.notice_key or "").startswith("codex:"):
            return True
        return False

    def _handle_codex_alerts(self, ctx: AiContextState, now_mono: float | None = None) -> None:
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        cdx_cfg = self.config.codex_hud
        ai_cfg = self.config.ai_hud
        if not (cdx_cfg.enabled and ai_cfg.auto_switch and cdx_cfg.auto_switch):
            self._clear_notice_by_prefix("codex:")
            active_ov = self.state.get_active_overlay()
            if isinstance(active_ov, AiTrendsOverlay) and active_ov.auto_triggered and active_ov.source == "codex":
                self.state.clear_overlay()
            self._codex_idle_start_at = 0.0
            self._last_codex_conv_id = ctx.conversation_id
            self._last_codex_status = ctx.status
            self._last_codex_phase = ctx.phase
            self._last_codex_turn_count = int(ctx.turn_count)
            return

        bot_mode = str(cdx_cfg.bot_mode or "deprioritize").strip().lower()
        is_demoted_bot = bool(ctx.is_bot and bot_mode != "include")
        agy_blocking = self._is_agy_blocking_codex_overlays()
        repo_short = (ctx.repo_label or "Codex").split(" · ")[0].strip() or "Codex"

        if ctx.status == "running" and not is_demoted_bot:
            self._codex_idle_start_at = 0.0
            if not agy_blocking:
                active_ov = self.state.get_active_overlay()
                if isinstance(active_ov, AiTrendsOverlay) and active_ov.auto_triggered and active_ov.source == "codex":
                    self.state.clear_overlay()
                self._clear_auto_trends_if_type(DshTrendsOverlay)
                self._clear_notice_by_prefix("dsh:")
                self._last_dsh_waiting_sig = None
                self._last_dsh_retry_count = 0

        fast_turn_done = (
            bool(ctx.conversation_id)
            and self._last_codex_conv_id == ctx.conversation_id
            and ctx.status == "complete"
            and ctx.turn_count > self._last_codex_turn_count > 0
        )
        finished_run = (
            bool(ctx.conversation_id)
            and self._last_codex_conv_id == ctx.conversation_id
            and (
                (self._last_codex_status == "running" and ctx.status != "running")
                or fast_turn_done
            )
        )
        if is_demoted_bot:
            self._codex_idle_start_at = 0.0
        elif finished_run and ctx.status == "complete":
            if agy_blocking:
                self._codex_idle_start_at = now_m
            else:
                active_ov = self.state.get_active_overlay()
                has_user_overlay = active_ov is not None and not (
                    (isinstance(active_ov, NoticeOverlay) and (
                        (active_ov.notice_key or "").startswith("codex:")
                        or (active_ov.notice_key or "").startswith("dsh:")
                    ))
                    or (isinstance(active_ov, (AiTrendsOverlay, DshTrendsOverlay)) and active_ov.auto_triggered)
                )
                if ai_cfg.auto_show_trends:
                    if not self.state.codex_auto_suppressed and not has_user_overlay:
                        trends_dur = max(3.0, min(300.0, float(ai_cfg.auto_trends_duration_sec)))
                        self._show_ai_trends_from_context(ctx, duration_sec=trends_dur, auto_triggered=True)
                        self._codex_idle_start_at = now_m + trends_dur
                    else:
                        self._codex_idle_start_at = now_m
                else:
                    self._codex_idle_start_at = now_m
                    if (
                        cdx_cfg.alert_on_task_done
                        and ctx.elapsed_ms is not None
                        and ctx.elapsed_ms >= cdx_cfg.long_task_notify_sec * 1000.0
                        and not has_user_overlay
                    ):
                        dur_txt = PageRenderer._format_duration_short(ctx.elapsed_ms)
                        used_str = PageRenderer._format_tokens_short(ctx.used_tokens)
                        max_str = PageRenderer._format_tokens_short(ctx.max_tokens) if ctx.max_tokens > 0 else "--"
                        if ctx.used_percent is not None:
                            ctx_line = f"上下文 {ctx.used_percent:.1f}% ({used_str} / {max_str})"
                        else:
                            ctx_line = f"已用上下文 {used_str}"
                        body = f"耗时 {dur_txt} · 调用工具 {ctx.tool_count} 次\n{ctx_line}"
                        self.state.show_notice(
                            title=ctx.task_title or "本轮 Codex 任务已完成",
                            body=body,
                            level="ok",
                            duration_sec=5.0,
                            source_badge="CDX",
                            sub_tag=repo_short,
                            right_value="5s",
                            right_label="后恢复",
                            meta_text=f"Codex · {ctx.model_badge}".strip(" ·"),
                            notice_key="codex:task_done",
                        )
        elif finished_run:
            self._codex_idle_start_at = now_m

        self._last_codex_conv_id = ctx.conversation_id
        self._last_codex_status = ctx.status
        self._last_codex_phase = ctx.phase
        self._last_codex_turn_count = int(ctx.turn_count)

    def poll_codex_context_once(self, now_mono: float | None = None, *, force: bool = False) -> bool:
        """Poll local Codex rollout logs independently from AGY and DSH."""
        if not self.config.codex_hud.enabled or self._codex_collector is None:
            return False
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        prev_ctx = self.state.get_codex_context()
        prev_auto = self.state.codex_auto_active
        prev_suppressed = self.state.codex_auto_suppressed
        prev_overlay = self.state.get_active_overlay()

        bot_mode = str(self.config.codex_hud.bot_mode or "deprioritize").strip().lower()
        prev_was_demoted_bot = bool(prev_ctx.is_bot and bot_mode != "include")
        nonbot_hold_sec = 0.0
        if (
            bool(prev_ctx.conversation_id)
            and not prev_ctx.is_bot
            and (prev_ctx.status == "running" or (prev_auto and not prev_suppressed))
        ):
            trends_s = float(self.config.ai_hud.auto_trends_duration_sec) if self.config.ai_hud.auto_show_trends else 0.0
            nonbot_hold_sec = max(5.0, trends_s + float(self.config.codex_hud.idle_return_sec))

        try:
            ctx = self._codex_collector.poll(
                force=force,
                now_mono=now_m,
                nonbot_review_hold_sec=nonbot_hold_sec,
            )
        except Exception as exc:
            _LOGGER.warning("Codex collector poll failed unexpectedly: %s", exc)
            ctx = None

        raw_streak = getattr(self._codex_collector, "fail_streak", 0)
        fail_streak = raw_streak if isinstance(raw_streak, int) else 0
        raw_err = getattr(self._codex_collector, "last_error", "")
        last_err = raw_err if isinstance(raw_err, str) else ""
        self.state.codex_collector_ok = fail_streak < 3
        self.state.codex_last_error = last_err if fail_streak > 0 else ""

        if ctx is None:
            cur = prev_ctx
            degraded = False
            if fail_streak >= 3 and cur.status == "running":
                self.state.set_codex_context(
                    replace(cur, status="stale"),
                    updated_at=self.state.codex_last_updated_at or now_m,
                )
                cur = self.state.get_codex_context()
                degraded = True
            if self.state.codex_auto_active and cur.status != "running" and prev_was_demoted_bot:
                self.state.codex_auto_active = False
                self.state.codex_auto_suppressed = False
                self._codex_idle_start_at = 0.0
                active_ov = self.state.get_active_overlay()
                if isinstance(active_ov, AiTrendsOverlay) and active_ov.auto_triggered and active_ov.source == "codex":
                    self.state.clear_overlay()
                return True
            idle_sec = max(0.0, float(self.config.codex_hud.idle_return_sec))
            idle_base = self._codex_idle_base_time()
            if (
                self.state.codex_auto_active
                and cur.status != "running"
                and idle_base > 0
                and (now_m - idle_base) >= idle_sec
            ):
                self.state.codex_auto_active = False
                self.state.codex_auto_suppressed = False
                self._codex_idle_start_at = 0.0
                active_ov = self.state.get_active_overlay()
                if isinstance(active_ov, AiTrendsOverlay) and active_ov.auto_triggered and active_ov.source == "codex":
                    self.state.clear_overlay()
                return True
            if (
                self.state.codex_auto_suppressed
                and not self.state.codex_auto_active
                and cur.status not in ("running", "stale")
                and self._is_unpeeked_desk_home()
            ):
                self.state.codex_auto_suppressed = False
                degraded = True
            return degraded

        meaningful_change = (
            ctx.status == "running"
            or ctx.conversation_id != prev_ctx.conversation_id
            or ctx.status != prev_ctx.status
            or ctx.turn_count != prev_ctx.turn_count
            or ctx.request_count != prev_ctx.request_count
            or ctx.used_tokens != prev_ctx.used_tokens
        )
        upd_at = now_m if meaningful_change else (self.state.codex_last_updated_at or now_m)
        self.state.set_codex_context(ctx, updated_at=upd_at)
        auto_enabled = bool(self.config.ai_hud.auto_switch and self.config.codex_hud.auto_switch)
        is_demoted_bot = bool(ctx.is_bot and bot_mode != "include")
        fast_turn_ok = False
        if ctx.status != "running" and (is_demoted_bot or prev_was_demoted_bot):
            next_auto = False
            self.state.codex_auto_suppressed = False
            self._codex_idle_start_at = 0.0
        else:
            fast_turn_ok = (
                (not is_demoted_bot)
                and bool(ctx.conversation_id)
                and self._last_codex_conv_id == ctx.conversation_id
                and ctx.status == "complete"
                and ctx.turn_count > self._last_codex_turn_count > 0
            )
            next_auto = auto_enabled and (
                ctx.status == "running"
                or prev_auto
                or fast_turn_ok
            )
        self.state.codex_auto_active = next_auto
        if not auto_enabled:
            self.state.codex_auto_suppressed = False
        elif self.state.codex_auto_suppressed and self._should_clear_desk_home_suppression(
            status=ctx.status,
            prev_status=prev_ctx.status,
            session_id=ctx.conversation_id,
            prev_session_id=prev_ctx.conversation_id,
            turn_count=ctx.turn_count,
            prev_turn_count=prev_ctx.turn_count,
            fast_turn_ok=fast_turn_ok,
        ):
            self.state.codex_auto_suppressed = False
            self._clear_peek_snapshot_on_new_ai_run()
        elif (
            self.state.codex_auto_suppressed
            and not self.state.codex_auto_active
            and ctx.status not in ("running", "stale")
            and self._is_unpeeked_desk_home()
        ):
            self.state.codex_auto_suppressed = False
        self._handle_codex_alerts(ctx, now_mono=now_m)

        idle_sec = max(0.0, float(self.config.codex_hud.idle_return_sec))
        idle_base = self._codex_idle_base_time()
        if (
            self.state.codex_auto_active
            and ctx.status != "running"
            and idle_base > 0
            and (now_m - idle_base) >= idle_sec
        ):
            self.state.codex_auto_active = False
            self.state.codex_auto_suppressed = False
            self._codex_idle_start_at = 0.0
            active_ov = self.state.get_active_overlay()
            if isinstance(active_ov, AiTrendsOverlay) and active_ov.auto_triggered and active_ov.source == "codex":
                self.state.clear_overlay()

        return (
            self.state.codex_auto_active != prev_auto
            or self.state.codex_auto_suppressed != prev_suppressed
            or ctx.conversation_id != prev_ctx.conversation_id
            or ctx.status != prev_ctx.status
            or ctx.phase != prev_ctx.phase
            or ctx.phase_detail != prev_ctx.phase_detail
            or ctx.used_tokens != prev_ctx.used_tokens
            or ctx.tool_count != prev_ctx.tool_count
            or ctx.turn_count != prev_ctx.turn_count
            or ctx.recent_activity != prev_ctx.recent_activity
            or (self.state.get_active_overlay() is not prev_overlay)
        )

    def _handle_dsh_alerts(self, ctx: DshContextState, now_mono: float | None = None) -> None:
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        dsh_cfg = self.config.dsh_hud
        ai_cfg = self.config.ai_hud
        if not (dsh_cfg.enabled and ai_cfg.auto_switch and dsh_cfg.auto_switch):
            self._clear_notice_by_prefix("dsh:")
            self._clear_auto_trends_if_type(DshTrendsOverlay)
            self._dsh_idle_start_at = 0.0
            self._last_dsh_session_id = ctx.session_id
            self._last_dsh_status = ctx.status
            self._last_dsh_phase = ctx.phase
            self._last_dsh_turn_count = 0
            self._last_dsh_waiting_sig = None
            self._last_dsh_retry_count = 0
            return

        bot_mode = str(dsh_cfg.bot_mode or "deprioritize").strip().lower()
        is_demoted_bot = bool(ctx.is_bot and bot_mode != "include")
        agy_blocking = self._is_agy_blocking_dsh_overlays()

        repo_short = (ctx.repo_label or "DSH").split(" · ")[0].strip() or "DSH"
        meta_parts = [ctx.repo_label, ctx.model_badge, ctx.sandbox_mode]
        meta_txt = " · ".join(p for p in meta_parts if p)

        # 1. Waiting human decision alert (suppressed for demoted bots and while AGY is running/active)
        is_waiting = ctx.status == "running" and ctx.phase == "waiting" and ctx.waiting is not None
        wait_sig = (
            (ctx.session_id, ctx.waiting.kind, ctx.waiting.tool_name, ctx.waiting.reason)
            if (is_waiting and ctx.waiting is not None)
            else None
        )
        if is_demoted_bot or agy_blocking:
            self._clear_ai_notice_if_matching("dsh:waiting")
            wait_sig = None
        elif is_waiting and ctx.waiting is not None and dsh_cfg.alert_on_waiting:
            if wait_sig != self._last_dsh_waiting_sig:
                wait_sec = int(max(0.0, (ctx.phase_elapsed_ms or 0.0) / 1000.0))
                w_kind = ctx.waiting.kind
                w_tool = ctx.waiting.tool_name or "工具调用"
                w_reason = ctx.waiting.reason
                if w_kind == "question":
                    level, sub_tag = "warn", "等你回答"
                    title = "需要你的确认"
                    body = w_reason or "DSH 正在等待你回答问题后继续执行。"
                elif w_kind == "plan_review":
                    level, sub_tag = "plan", "计划评审"
                    title = "等待评审实施计划"
                    body = w_reason or "DSH 已提交实施计划，等待你在端内审阅并批准执行。"
                else:
                    level, sub_tag = "warn", "权限审批"
                    title = f"等待批准: {w_tool}"
                    body = w_reason or "DSH 执行已暂停，等待你在端内点击允许或拒绝。"
                self.state.show_notice(
                    title=title,
                    body=body,
                    level=level,
                    duration_sec=120.0,
                    source_badge="DSH",
                    sub_tag=sub_tag,
                    right_value=f"{wait_sec}s",
                    right_label="已等待",
                    meta_text=meta_txt,
                    show_progress_bar=False,
                    notice_key="dsh:waiting",
                )
        elif self._last_dsh_phase == "waiting" and not is_waiting:
            self._clear_ai_notice_if_matching("dsh:waiting")
        self._last_dsh_waiting_sig = wait_sig

        # 2. Retrying alert (suppressed for demoted bots and while AGY is running/active)
        is_retrying = ctx.status == "running" and ctx.phase == "retrying"
        if is_demoted_bot or agy_blocking:
            self._clear_ai_notice_if_matching("dsh:retrying")
            self._last_dsh_retry_count = 0
        elif is_retrying and dsh_cfg.alert_on_retrying:
            retry_n = max(1, ctx.retry_count)
            if (
                self._last_dsh_phase != "retrying"
                or retry_n > self._last_dsh_retry_count
                or ctx.session_id != self._last_dsh_session_id
            ):
                self._last_dsh_retry_count = retry_n
                silent_sec = int(max(0.0, (ctx.silent_ms or ctx.phase_elapsed_ms or 0.0) / 1000.0))
                retry_meta = " · ".join(p for p in [f"项目: {repo_short}", f"已重试 {retry_n} 次", ctx.model_badge] if p)
                self.state.show_notice(
                    title=ctx.retry_reason or "上游请求异常重试中",
                    body="模型请求遇到临时异常或限流，DSH 正在自动退避重试，无需手动干预。",
                    level="alert",
                    duration_sec=60.0,
                    source_badge=f"重试 #{retry_n}",
                    sub_tag="异常监控",
                    right_value=f"{silent_sec}s",
                    right_label="静默",
                    meta_text=retry_meta,
                    show_progress_bar=False,
                    notice_key="dsh:retrying",
                )
        else:
            if self._last_dsh_phase == "retrying" and not is_retrying:
                self._clear_ai_notice_if_matching("dsh:retrying")
            self._last_dsh_retry_count = 0

        if ctx.status == "running" and not is_demoted_bot:
            self._dsh_idle_start_at = 0.0
            self._clear_auto_trends_if_type(DshTrendsOverlay)

        # 3. Task completion: 10s D4 trends -> 20s D2 bar summary (skipped for demoted bots & when AGY is active)
        fast_turn_done = (
            bool(ctx.session_id)
            and self._last_dsh_session_id == ctx.session_id
            and ctx.status == "complete"
            and ctx.turn_count > self._last_dsh_turn_count > 0
        )
        finished_run = (
            bool(ctx.session_id)
            and self._last_dsh_session_id == ctx.session_id
            and (
                (self._last_dsh_status == "running" and ctx.status != "running")
                or fast_turn_done
            )
        )
        if is_demoted_bot:
            self._dsh_idle_start_at = 0.0
        elif finished_run and ctx.status == "complete":
            if agy_blocking:
                self._dsh_idle_start_at = now_m
            else:
                active_ov = self.state.get_active_overlay()
                has_user_overlay = active_ov is not None and not (
                    (isinstance(active_ov, NoticeOverlay) and (
                        (active_ov.notice_key or "").startswith("dsh:")
                        or (active_ov.notice_key or "") == "ai:task_done"
                    ))
                    or (isinstance(active_ov, (AiTrendsOverlay, DshTrendsOverlay)) and active_ov.auto_triggered)
                )
                if ai_cfg.auto_show_trends:
                    if not self.state.dsh_auto_suppressed and not has_user_overlay:
                        trends_dur = max(3.0, min(300.0, float(ai_cfg.auto_trends_duration_sec)))
                        self._show_dsh_trends_from_context(ctx, duration_sec=trends_dur, auto_triggered=True)
                        self._dsh_idle_start_at = now_m + trends_dur
                    else:
                        self._dsh_idle_start_at = now_m
                else:
                    self._dsh_idle_start_at = now_m
                    if (
                        dsh_cfg.alert_on_task_done
                        and ctx.elapsed_ms is not None
                        and ctx.elapsed_ms >= dsh_cfg.long_task_notify_sec * 1000.0
                        and not has_user_overlay
                    ):
                        dur_txt = PageRenderer._format_duration_short(ctx.elapsed_ms)
                        used_str = PageRenderer._format_tokens_short(ctx.used_tokens)
                        max_str = PageRenderer._format_tokens_short(ctx.max_tokens) if ctx.max_tokens > 0 else "--"
                        step_part = f"完成 {ctx.completed}/{ctx.total} 步 · " if ctx.total > 0 else f"{ctx.step_count} 步 · "
                        split_part = ""
                        if ctx.llm_ms + ctx.tool_ms > 0:
                            split_part = (
                                f"模型 {PageRenderer._format_duration_short(ctx.llm_ms)}"
                                f" · 工具 {PageRenderer._format_duration_short(ctx.tool_ms)}"
                            )
                        if ctx.used_percent is not None:
                            ctx_line = f"上下文 {ctx.used_percent:.1f}% ({used_str} / {max_str})"
                        else:
                            ctx_line = f"已用上下文 {used_str}"
                        second_line = f"{split_part} · {ctx_line}".strip(" ·")
                        body = f"{step_part}耗时 {dur_txt} · 调用工具 {ctx.tool_count} 次\n{second_line}"
                        self.state.show_notice(
                            title=ctx.title or "本轮 DSH 任务已完成",
                            body=body,
                            level="ok",
                            duration_sec=5.0,
                            source_badge="DSH 完成",
                            sub_tag=repo_short,
                            right_value="5s",
                            right_label="后恢复",
                            meta_text=f"DSH · {ctx.model_badge}".strip(" ·"),
                            notice_key="dsh:task_done",
                        )
        elif finished_run:
            self._dsh_idle_start_at = now_m

        self._last_dsh_session_id = ctx.session_id
        self._last_dsh_status = ctx.status
        self._last_dsh_phase = ctx.phase
        self._last_dsh_turn_count = int(ctx.turn_count)

    def poll_dsh_context_once(self, now_mono: float | None = None, *, force: bool = False) -> bool:
        """Poll local DeepSeek Harness (DSH) session logs independently from AGY."""
        if not self.config.dsh_hud.enabled or self._dsh_collector is None:
            return False
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        prev_ctx = self.state.get_dsh_context()
        prev_auto = self.state.dsh_auto_active
        prev_suppressed = self.state.dsh_auto_suppressed
        prev_overlay = self.state.get_active_overlay()

        bot_mode = str(self.config.dsh_hud.bot_mode or "deprioritize").strip().lower()
        prev_was_demoted_bot = bool(prev_ctx.is_bot and bot_mode != "include")
        nonbot_hold_sec = 0.0
        if (
            bool(prev_ctx.session_id)
            and not prev_ctx.is_bot
            and (prev_ctx.status == "running" or (prev_auto and not prev_suppressed))
        ):
            trends_s = float(self.config.ai_hud.auto_trends_duration_sec) if self.config.ai_hud.auto_show_trends else 0.0
            nonbot_hold_sec = max(5.0, trends_s + float(self.config.ai_hud.idle_return_sec))

        try:
            ctx = self._dsh_collector.poll(
                force=force,
                now_mono=now_m,
                nonbot_review_hold_sec=nonbot_hold_sec,
            )
        except Exception as exc:
            _LOGGER.warning("DSH collector poll failed unexpectedly: %s", exc)
            ctx = None

        raw_streak = getattr(self._dsh_collector, "fail_streak", 0)
        fail_streak = raw_streak if isinstance(raw_streak, int) else 0
        raw_err = getattr(self._dsh_collector, "last_error", "")
        last_err = raw_err if isinstance(raw_err, str) else ""
        self.state.dsh_collector_ok = fail_streak < 3
        self.state.dsh_last_error = last_err if fail_streak > 0 else ""

        if ctx is None:
            cur = prev_ctx
            degraded = False
            if fail_streak >= 3 and cur.status == "running":
                self.state.set_dsh_context(
                    replace(cur, status="stale"),
                    updated_at=self.state.dsh_last_updated_at or now_m,
                )
                cur = self.state.get_dsh_context()
                degraded = True
            if self.state.dsh_auto_active and cur.status != "running" and prev_was_demoted_bot:
                self.state.dsh_auto_active = False
                self.state.dsh_auto_suppressed = False
                self._dsh_idle_start_at = 0.0
                self._clear_auto_trends_if_type(DshTrendsOverlay)
                return True
            idle_sec = max(0.0, float(self.config.ai_hud.idle_return_sec))
            idle_base = self._dsh_idle_base_time()
            if (
                self.state.dsh_auto_active
                and cur.status != "running"
                and idle_base > 0
                and (now_m - idle_base) >= idle_sec
            ):
                self.state.dsh_auto_active = False
                self.state.dsh_auto_suppressed = False
                self._dsh_idle_start_at = 0.0
                self._clear_auto_trends_if_type(DshTrendsOverlay)
                return True
            if (
                self.state.dsh_auto_suppressed
                and not self.state.dsh_auto_active
                and cur.status not in ("running", "stale")
                and self._is_unpeeked_desk_home()
            ):
                self.state.dsh_auto_suppressed = False
                degraded = True
            return degraded

        meaningful_change = (
            ctx.status == "running"
            or ctx.session_id != prev_ctx.session_id
            or ctx.status != prev_ctx.status
            or ctx.last_event_seq != prev_ctx.last_event_seq
            or ctx.last_event_time_ms != prev_ctx.last_event_time_ms
            or ctx.turn_count != prev_ctx.turn_count
            or ctx.step_count != prev_ctx.step_count
        )
        upd_at = now_m if meaningful_change else (self.state.dsh_last_updated_at or now_m)
        self.state.set_dsh_context(ctx, updated_at=upd_at)
        auto_enabled = bool(self.config.ai_hud.auto_switch and self.config.dsh_hud.auto_switch)
        is_demoted_bot = bool(ctx.is_bot and bot_mode != "include")
        fast_turn_ok = False
        if ctx.status != "running" and (is_demoted_bot or prev_was_demoted_bot):
            next_auto = False
            self.state.dsh_auto_suppressed = False
            self._dsh_idle_start_at = 0.0
        else:
            fast_turn_ok = (
                (not is_demoted_bot)
                and bool(ctx.session_id)
                and self._last_dsh_session_id == ctx.session_id
                and ctx.status == "complete"
                and ctx.turn_count > self._last_dsh_turn_count > 0
            )
            next_auto = auto_enabled and (
                ctx.status == "running"
                or prev_auto
                or fast_turn_ok
            )
        self.state.dsh_auto_active = next_auto
        if not auto_enabled:
            self.state.dsh_auto_suppressed = False
        elif self.state.dsh_auto_suppressed and self._should_clear_desk_home_suppression(
            status=ctx.status,
            prev_status=prev_ctx.status,
            session_id=ctx.session_id,
            prev_session_id=prev_ctx.session_id,
            turn_count=ctx.turn_count,
            prev_turn_count=prev_ctx.turn_count,
            fast_turn_ok=fast_turn_ok,
        ):
            self.state.dsh_auto_suppressed = False
            self._clear_peek_snapshot_on_new_ai_run()
        elif (
            self.state.dsh_auto_suppressed
            and not self.state.dsh_auto_active
            and ctx.status not in ("running", "stale")
            and self._is_unpeeked_desk_home()
        ):
            self.state.dsh_auto_suppressed = False
        self._handle_dsh_alerts(ctx, now_mono=now_m)

        idle_sec = max(0.0, float(self.config.ai_hud.idle_return_sec))
        idle_base = self._dsh_idle_base_time()
        if (
            self.state.dsh_auto_active
            and ctx.status != "running"
            and idle_base > 0
            and (now_m - idle_base) >= idle_sec
        ):
            self.state.dsh_auto_active = False
            self.state.dsh_auto_suppressed = False
            self._dsh_idle_start_at = 0.0
            self._clear_auto_trends_if_type(DshTrendsOverlay)

        return (
            self.state.dsh_auto_active != prev_auto
            or self.state.dsh_auto_suppressed != prev_suppressed
            or ctx.session_id != prev_ctx.session_id
            or ctx.status != prev_ctx.status
            or ctx.phase != prev_ctx.phase
            or ctx.phase_detail != prev_ctx.phase_detail
            or ctx.used_tokens != prev_ctx.used_tokens
            or ctx.step_count != prev_ctx.step_count
            or ctx.current_step != prev_ctx.current_step
            or ctx.tool_count != prev_ctx.tool_count
            or ctx.turn_count != prev_ctx.turn_count
            or ctx.retry_count != prev_ctx.retry_count
            or ctx.waiting != prev_ctx.waiting
            or ctx.active_jobs != prev_ctx.active_jobs
            or ctx.recent_steps != prev_ctx.recent_steps
            or (self.state.get_active_overlay() is not prev_overlay)
        )

    def set_ai_hud_enabled(self, enabled: bool) -> None:
        """Enable or disable AGY session collection independently without touching DSH."""
        target_enabled = bool(enabled)
        with self._ai_lifecycle_lock:
            self.config.ai_hud.enabled = target_enabled
            if not target_enabled:
                if self._ai_collector is not None and hasattr(self._ai_collector, "close"):
                    try:
                        self._ai_collector.close()
                    except Exception:
                        pass
                self.state.clear_ai_context()
                self.state.ai_auto_active = False
                self.state.ai_auto_suppressed = False
                self.state.ai_collector_ok = True
                self.state.ai_last_error = ""
                self._clear_notice_by_prefix("ai:")
                active_ov = self.state.get_active_overlay()
                if isinstance(active_ov, AiTrendsOverlay) and active_ov.auto_triggered and (active_ov.source or "agy") != "codex":
                    self.state.clear_overlay()
                self._ai_idle_start_at = 0.0
                self._last_ai_conv_id = ""
                self._last_ai_status = ""
                self._last_ai_phase = ""
                self._last_ai_phase_detail = ""
                self._last_ai_turn_count = 0
                self._last_ai_retry_count = 0
                self._last_ai_silent_alert_key = None
            elif self.enable_ai_hud:
                if self._is_unpeeked_desk_home():
                    self.state.ai_auto_suppressed = False
                if self._ai_collector is None:
                    self._ai_collector = AiContextCollector(self.config.ai_hud)
                try:
                    self.poll_ai_context_once(force=True)
                except Exception as exc:
                    _LOGGER.warning("Initial AGY poll on enable failed: %s", exc)
                runtime_alive = self._thread is not None and self._thread.is_alive()
                ai_alive = self._ai_thread is not None and self._ai_thread.is_alive()
                if runtime_alive and not ai_alive:
                    self._ai_thread = threading.Thread(
                        target=self._ai_context_loop, name="turing-ai-loop", daemon=True
                    )
                    self._ai_thread.start()
        if self.state.screen_on:
            self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
        self._notify_state_listeners()
        self.wake_loop()

    def set_codex_hud_enabled(self, enabled: bool) -> None:
        """Enable or disable Codex session collection independently without touching AGY/DSH."""
        target_enabled = bool(enabled)
        with self._codex_lifecycle_lock:
            self.config.codex_hud.enabled = target_enabled
            if not target_enabled:
                self.state.clear_codex_context()
                self.state.codex_auto_active = False
                self.state.codex_auto_suppressed = False
                self.state.codex_collector_ok = True
                self.state.codex_last_error = ""
                self._clear_notice_by_prefix("codex:")
                active_ov = self.state.get_active_overlay()
                if isinstance(active_ov, AiTrendsOverlay) and active_ov.auto_triggered and active_ov.source == "codex":
                    self.state.clear_overlay()
                self._codex_idle_start_at = 0.0
                self._last_codex_conv_id = ""
                self._last_codex_status = ""
                self._last_codex_phase = ""
                self._last_codex_turn_count = 0
            elif self.enable_codex_hud:
                if self._is_unpeeked_desk_home():
                    self.state.codex_auto_suppressed = False
                if self._codex_collector is None:
                    self._codex_collector = CodexContextCollector(self.config.codex_hud)
                try:
                    self.poll_codex_context_once(force=True)
                except Exception as exc:
                    _LOGGER.warning("Initial Codex poll on enable failed: %s", exc)
                runtime_alive = self._thread is not None and self._thread.is_alive()
                with self._ai_lifecycle_lock:
                    ai_alive = self._ai_thread is not None and self._ai_thread.is_alive()
                    if runtime_alive and not ai_alive:
                        self._ai_thread = threading.Thread(
                            target=self._ai_context_loop, name="turing-ai-loop", daemon=True
                        )
                        self._ai_thread.start()
        if self.state.screen_on:
            self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
        self._notify_state_listeners()
        self.wake_loop()

    def set_codex_bot_mode(self, mode: str) -> None:
        """Update Codex Bot handling mode (`deprioritize`, `ignore`, `include`) live at runtime."""
        norm = str(mode or "deprioritize").strip().lower()
        if norm not in ("deprioritize", "ignore", "include"):
            norm = "deprioritize"
        with self._codex_lifecycle_lock:
            self.config.codex_hud.bot_mode = norm
            if self._codex_collector is not None:
                self._codex_collector._last_poll_sig = None
            cur = self.state.get_codex_context()
            if norm == "ignore" and cur.is_bot:
                self.state.clear_codex_context()
                self.state.codex_auto_active = False
                self.state.codex_auto_suppressed = False
                self._clear_notice_by_prefix("codex:")
                active_ov = self.state.get_active_overlay()
                if isinstance(active_ov, AiTrendsOverlay) and active_ov.auto_triggered and active_ov.source == "codex":
                    self.state.clear_overlay()
                self._codex_idle_start_at = 0.0
                self._last_codex_conv_id = ""
                self._last_codex_status = ""
                self._last_codex_phase = ""
                self._last_codex_turn_count = 0
            if self.config.codex_hud.enabled and self.enable_codex_hud and self._codex_collector is not None:
                try:
                    self.poll_codex_context_once(force=True)
                except Exception as exc:
                    _LOGGER.warning("Codex poll after bot_mode change failed: %s", exc)
        if self.state.screen_on:
            self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
        self._notify_state_listeners()
        self.wake_loop()

    def set_dsh_hud_enabled(self, enabled: bool) -> None:
        """Enable or disable DSH session collection at runtime without touching AGY HUD."""
        target_enabled = bool(enabled)
        with self._dsh_lifecycle_lock:
            self.config.dsh_hud.enabled = target_enabled
            if not target_enabled:
                self.state.clear_dsh_context()
                self.state.dsh_auto_active = False
                self.state.dsh_auto_suppressed = False
                self.state.dsh_collector_ok = True
                self.state.dsh_last_error = ""
                self._clear_notice_by_prefix("dsh:")
                self._clear_auto_trends_if_type(DshTrendsOverlay)
                self._dsh_idle_start_at = 0.0
                self._last_dsh_session_id = ""
                self._last_dsh_status = ""
                self._last_dsh_phase = ""
                self._last_dsh_turn_count = 0
                self._last_dsh_waiting_sig = None
                self._last_dsh_retry_count = 0
            elif self.enable_dsh_hud:
                if self._is_unpeeked_desk_home():
                    self.state.dsh_auto_suppressed = False
                if self._dsh_collector is None:
                    self._dsh_collector = DshContextCollector(self.config.dsh_hud)
                try:
                    self.poll_dsh_context_once(force=True)
                except Exception as exc:
                    _LOGGER.warning("Initial DSH poll on enable failed: %s", exc)
                runtime_alive = self._thread is not None and self._thread.is_alive()
                dsh_alive = self._dsh_thread is not None and self._dsh_thread.is_alive()
                if runtime_alive and not dsh_alive:
                    self._dsh_thread = threading.Thread(
                        target=self._dsh_context_loop, name="turing-dsh-loop", daemon=True
                    )
                    self._dsh_thread.start()
        if self.state.screen_on:
            self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
        self._notify_state_listeners()
        self.wake_loop()

    def set_dsh_bot_mode(self, mode: str) -> None:
        """Update DSH Bot handling mode (`deprioritize`, `ignore`, `include`) live at runtime."""
        norm = str(mode or "deprioritize").strip().lower()
        if norm not in ("deprioritize", "ignore", "include"):
            norm = "deprioritize"
        with self._dsh_lifecycle_lock:
            self.config.dsh_hud.bot_mode = norm
            if self._dsh_collector is not None:
                self._dsh_collector._last_poll_sig = None
            cur = self.state.get_dsh_context()
            if norm == "ignore" and cur.is_bot:
                self.state.clear_dsh_context()
                self.state.dsh_auto_active = False
                self.state.dsh_auto_suppressed = False
                self._clear_notice_by_prefix("dsh:")
                self._clear_auto_trends_if_type(DshTrendsOverlay)
                self._dsh_idle_start_at = 0.0
                self._last_dsh_session_id = ""
                self._last_dsh_status = ""
                self._last_dsh_phase = ""
                self._last_dsh_turn_count = 0
                self._last_dsh_waiting_sig = None
                self._last_dsh_retry_count = 0
            if self.config.dsh_hud.enabled and self.enable_dsh_hud and self._dsh_collector is not None:
                try:
                    self.poll_dsh_context_once(force=True)
                except Exception as exc:
                    _LOGGER.warning("DSH poll after bot_mode change failed: %s", exc)
        if self.state.screen_on:
            self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
        self._notify_state_listeners()
        self.wake_loop()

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
        self._clear_dark_hardware_sync()
        self.connect_hardware()
        self.start_mqtt()
        self.poll_ha_once(render=False)
        self.poll_ha_forecast_once()
        self.poll_ha_events_once()
        self.poll_media_once()
        self.poll_ai_context_once()
        self.poll_codex_context_once()
        self.poll_dsh_context_once()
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
        if (
            (self._ai_collector is not None and self.config.ai_hud.enabled)
            or (self._codex_collector is not None and self.config.codex_hud.enabled)
        ):
            with self._ai_lifecycle_lock:
                if self._ai_thread is None or not self._ai_thread.is_alive():
                    self._ai_thread = threading.Thread(target=self._ai_context_loop, name="turing-ai-loop", daemon=True)
                    self._ai_thread.start()
        if self._dsh_collector is not None and self.config.dsh_hud.enabled:
            with self._dsh_lifecycle_lock:
                if self._dsh_thread is None or not self._dsh_thread.is_alive():
                    self._dsh_thread = threading.Thread(
                        target=self._dsh_context_loop, name="turing-dsh-loop", daemon=True
                    )
                    self._dsh_thread.start()
        if self._sleep_watcher is not None:
            self._sleep_watcher.start()
        self._plugin_manager.start_all()
        self._schedule_streamdeck_recovery(
            min_offset=None,
            initial_delay_sec=3.0,
            wait_for_usb_sec=30.0,
        )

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
        if self._dsh_thread is not None and self._dsh_thread.is_alive():
            self._dsh_thread.join(timeout=2.0)
        if self._present_thread is not None and self._present_thread.is_alive():
            self._present_thread.join(timeout=3.0)
        with self._sd_recovery_lock:
            sd_thread = self._sd_recovery_thread
            self._sd_recovery_thread = None
        if sd_thread is not None and sd_thread.is_alive():
            sd_thread.join(timeout=1.0)
        self._thread = None
        self._media_thread = None
        self._ai_thread = None
        self._dsh_thread = None
        self._present_thread = None
        if self._ai_collector is not None and hasattr(self._ai_collector, "close"):
            try:
                self._ai_collector.close()
            except Exception:
                pass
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
        if self._ha_voice_service is not None:
            try:
                self._ha_voice_service.shutdown()
            except Exception:
                pass
        self._plugin_manager.stop_all()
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
        while not self._stop_event.is_set():
            with self._ai_lifecycle_lock:
                agy_on = bool(self.config.ai_hud.enabled and self._ai_collector is not None)
                codex_on = bool(self.config.codex_hud.enabled and self._codex_collector is not None)
                if not agy_on and not codex_on:
                    self._ai_thread = None
                    return
            if not self.state.screen_on:
                self._power_on_event.wait(timeout=30.0)
                continue
            changed = False
            if agy_on and self.poll_ai_context_once():
                changed = True
            if codex_on and self.poll_codex_context_once():
                changed = True
            if changed:
                self.wake_loop()
            waits: list[float] = []
            if agy_on:
                agy_iv = max(0.5, float(self.config.ai_hud.poll_interval_sec))
                waits.append(agy_iv if self.state.get_ai_context().status == "running" else max(agy_iv, 3.0))
            if codex_on:
                cdx_iv = max(0.5, float(self.config.codex_hud.poll_interval_sec))
                waits.append(cdx_iv if self.state.get_codex_context().status == "running" else max(cdx_iv, 2.0))
            sleep_sec = min(waits) if waits else 3.0
            self._stop_event.wait(sleep_sec)

    def _dsh_context_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._dsh_lifecycle_lock:
                if not self.config.dsh_hud.enabled or self._dsh_collector is None:
                    self._dsh_thread = None
                    return
            if not self.state.screen_on:
                self._power_on_event.wait(timeout=30.0)
                continue
            if self.poll_dsh_context_once():
                self.wake_loop()
            sleep_sec = max(0.5, float(self.config.dsh_hud.poll_interval_sec))
            self._stop_event.wait(sleep_sec)

    def _run_loop(self) -> None:
        interval = self.config.display.refresh_interval_sec
        while not self._stop_event.is_set():
            t0 = time.monotonic()
            reconnected = False
            dark_sync_active = self._needs_dark_hardware_sync(t0)
            if (
                self.enable_hardware
                and not self.state.hardware_connected
                and not self._host_sleeping
                and (self.state.screen_on or dark_sync_active)
            ):
                retry_interval = (
                    max(0.05, float(self.dark_sync_fast_interval_sec))
                    if (dark_sync_active and t0 < self._dark_sync_fast_until)
                    else self.reconnect_interval_sec
                )
                if t0 - self._last_reconnect_attempt >= retry_interval:
                    self._last_reconnect_attempt = t0
                    reconnected = self.connect_hardware()
                    if reconnected:
                        self._schedule_streamdeck_recovery(
                            min_offset=None,
                            initial_delay_sec=4.0,
                            wait_for_usb_sec=30.0,
                        )
            if not reconnected:
                self._check_streamdeck_health_periodic(t0)
            if self._ha_collector is not None and self.state.screen_on:
                if t0 - self._last_ha_poll >= self.config.ha_api.poll_interval_sec:
                    self.poll_ha_once(render=False)
                if (
                    t0 >= self._forecast_backoff_until
                    and t0 - self._last_forecast_poll >= self.config.ha_api.forecast_interval_sec
                ):
                    self.poll_ha_forecast_once()
            if self._media_collector is not None and self.state.media_auto_active:
                media = self.state.get_media()
                if not media.is_playing and media.stopped_at is not None:
                    if (t0 - media.stopped_at) >= self.config.media.return_delay_sec:
                        self.state.media_auto_active = False
                        self.state.media_auto_suppressed = False
            if self.state.ai_auto_active:
                ai_ctx = self.state.get_ai_context()
                ai_base = self._ai_idle_base_time()
                if (
                    ai_ctx.status != "running"
                    and ai_base > 0
                    and (t0 - ai_base) >= self.config.ai_hud.idle_return_sec
                ):
                    self.state.ai_auto_active = False
                    self.state.ai_auto_suppressed = False
                    self._ai_idle_start_at = 0.0
                    self._clear_auto_trends_if_type(AiTrendsOverlay)
            if self.state.codex_auto_active:
                cdx_ctx = self.state.get_codex_context()
                cdx_base = self._codex_idle_base_time()
                if (
                    cdx_ctx.status != "running"
                    and cdx_base > 0
                    and (t0 - cdx_base) >= self.config.codex_hud.idle_return_sec
                ):
                    self.state.codex_auto_active = False
                    self.state.codex_auto_suppressed = False
                    self._codex_idle_start_at = 0.0
                    active_ov = self.state.get_active_overlay()
                    if isinstance(active_ov, AiTrendsOverlay) and active_ov.auto_triggered and active_ov.source == "codex":
                        self.state.clear_overlay()
            if self.state.dsh_auto_active:
                dsh_ctx = self.state.get_dsh_context()
                dsh_base = self._dsh_idle_base_time()
                if (
                    dsh_ctx.status != "running"
                    and dsh_base > 0
                    and (t0 - dsh_base) >= self.config.ai_hud.idle_return_sec
                ):
                    self.state.dsh_auto_active = False
                    self.state.dsh_auto_suppressed = False
                    self._dsh_idle_start_at = 0.0
                    self._clear_auto_trends_if_type(DshTrendsOverlay)
            self.maybe_expire_peek(now_mono=t0)
            if not self._host_sleeping:
                self._plugin_manager.tick_all(t0)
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
                hud_src = self.renderer._resolve_active_hud_source(self.state) if active_page.type == "desk_home" else None
                showing_ai_hud = active_page.type == "ai_hud" or hud_src == "agy"
                showing_codex_hud = active_page.type == "codex_hud" or hud_src == "codex"
                showing_dsh_hud = active_page.type == "dsh_hud" or hud_src == "dsh"
                showing_playing_music = media.is_playing and (
                    active_page.type == "now_playing"
                    or showing_ai_hud
                    or showing_codex_hud
                    or showing_dsh_hud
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
                if showing_codex_hud and self.state.get_codex_context().status == "running":
                    cdx_wait = max(0.2, float(self.config.codex_hud.poll_interval_sec) - elapsed)
                    wait = min(wait, cdx_wait)
                if showing_dsh_hud and self.state.get_dsh_context().status == "running":
                    dsh_wait = max(0.2, float(self.config.dsh_hud.poll_interval_sec) - elapsed)
                    wait = min(wait, dsh_wait)
            if self.state.media_auto_active:
                media = self.state.get_media()
                if not media.is_playing and media.stopped_at is not None:
                    rem_media = max(0.0, self.config.media.return_delay_sec - (time.monotonic() - media.stopped_at))
                    wait = min(wait, max(0.05, rem_media + 0.05))
            if self.state.ai_auto_active:
                ai_ctx = self.state.get_ai_context()
                ai_base = self._ai_idle_base_time()
                if ai_ctx.status != "running" and ai_base > 0:
                    rem_ai = max(
                        0.0,
                        self.config.ai_hud.idle_return_sec - (time.monotonic() - ai_base),
                    )
                    wait = min(wait, max(0.05, rem_ai + 0.05))
            if self.state.codex_auto_active:
                cdx_ctx = self.state.get_codex_context()
                cdx_base = self._codex_idle_base_time()
                if cdx_ctx.status != "running" and cdx_base > 0:
                    rem_cdx = max(
                        0.0,
                        self.config.codex_hud.idle_return_sec - (time.monotonic() - cdx_base),
                    )
                    wait = min(wait, max(0.05, rem_cdx + 0.05))
            if self.state.dsh_auto_active:
                dsh_ctx = self.state.get_dsh_context()
                dsh_base = self._dsh_idle_base_time()
                if dsh_ctx.status != "running" and dsh_base > 0:
                    rem_dsh = max(
                        0.0,
                        self.config.ai_hud.idle_return_sec - (time.monotonic() - dsh_base),
                    )
                    wait = min(wait, max(0.05, rem_dsh + 0.05))
            rem_peek = self.state.get_peek_remaining_sec()
            if rem_peek is not None:
                wait = min(wait, max(0.05, rem_peek + 0.05))
            dark_sync_waiting = self._needs_dark_hardware_sync()
            if (
                self.enable_hardware
                and not self.state.hardware_connected
                and not self._host_sleeping
                and (self.state.screen_on or dark_sync_waiting)
            ):
                if dark_sync_waiting:
                    now_wait = time.monotonic()
                    retry_interval = (
                        float(self.dark_sync_fast_interval_sec)
                        if now_wait < self._dark_sync_fast_until
                        else float(self.reconnect_interval_sec)
                    )
                    wait = min(wait, max(0.05, retry_interval))
                else:
                    wait = min(wait, max(0.2, self.reconnect_interval_sec))
            elif not self.state.screen_on:
                wait = max(wait, 30.0)
            self._wake_event.wait(timeout=wait)
            self._wake_event.clear()

    def _active_view_needs_system_metrics(self) -> bool:
        """Skip host vm_stat/psutil sampling when active page/overlay does not display CPU/memory."""
        if self.state.get_active_overlay() is not None:
            return False
        active_page = self.renderer._pages_by_id.get(self.state.active_page_id) or self.config.pages[0]
        if active_page.type == "desk_home":
            if self.renderer._resolve_active_hud_source(self.state) is not None:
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

    def _prepare_appearance(self, img: Image.Image) -> bool:
        """Tag the actual queued frame. Preview-only renders must not consume a full refresh."""
        mode = self.renderer.appearance
        img.info["screen_theme"] = mode
        previous, self._queued_appearance = self._queued_appearance, mode
        return previous is not None and previous != mode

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
            dt = datetime.now()
            self.renderer.resolve_appearance(dt)
            img = self.renderer._render_desk_home_page(page, self.state, dt, width, height)
            self._update_png_cache(img)
            if push_hardware and self._screen is not None and self.state.screen_on:
                force_full = self._prepare_appearance(img) or force_full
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
                force_full = self._prepare_appearance(img) or force_full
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
        if page_cfg is not None and page_cfg.type == "desk_home":
            self.state.ai_auto_suppressed = False
            self.state.codex_auto_suppressed = False
            self.state.dsh_auto_suppressed = False
        elif page_cfg is not None and page_cfg.type == "ai_hud":
            self.state.ai_auto_suppressed = False
            self.state.codex_auto_suppressed = True
            self.state.dsh_auto_suppressed = True
        elif page_cfg is not None and page_cfg.type == "codex_hud":
            self.state.ai_auto_suppressed = True
            self.state.codex_auto_suppressed = False
            self.state.dsh_auto_suppressed = True
        elif page_cfg is not None and page_cfg.type == "dsh_hud":
            self.state.ai_auto_suppressed = True
            self.state.codex_auto_suppressed = True
            self.state.dsh_auto_suppressed = False
        else:
            self.state.ai_auto_suppressed = True
            self.state.codex_auto_suppressed = True
            self.state.dsh_auto_suppressed = True

    def _is_cleanly_showing_page(self, page_id: str) -> bool:
        if self.state.get_active_overlay() is not None:
            return False
        if self.state.active_page_id != page_id:
            return False
        page_cfg = self.renderer._pages_by_id.get(page_id)
        if page_cfg is not None and page_cfg.type == "desk_home":
            hud_covers = self.renderer._resolve_active_hud_source(self.state) is not None
            media_covers = (
                self.config.media.auto_switch
                and self.state.media_auto_active
                and not self.state.media_auto_suppressed
            )
            if hud_covers or media_covers:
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
        self.state.media_auto_suppressed = False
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

    def maybe_expire_peek(self, now_mono: float | None = None) -> bool:
        """Auto-restore an expired temporary desk_home peek snapshot."""
        rem = self.state.get_peek_remaining_sec(now_mono=now_mono)
        if rem is None or rem > 0.0:
            return False
        restored = self.state.restore_return_snapshot()
        if restored is None:
            return False
        self._notify_state_listeners()
        return True

    def toggle_page(
        self,
        page_a: str = "desk_home",
        page_b: str = "event_feed",
        *,
        now_mono: float | None = None,
    ) -> str:
        """Peek into page_b and restore the exact prior view (including unexpired overlay / music / AI HUD) on second press."""
        if page_a not in self.state.page_ids:
            raise ValueError(f"Unknown page id: {page_a}")
        if page_b not in self.state.page_ids:
            raise ValueError(f"Unknown page id: {page_b}")

        target = page_b
        target_cfg = self.renderer._pages_by_id.get(target)
        current_cfg = self.renderer._pages_by_id.get(self.state.active_page_id)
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

        # Returning to desk_home from another page resets cleanly to automatic mode without locking
        if (
            target_cfg is not None
            and target_cfg.type == "desk_home"
            and (current_cfg is None or current_cfg.type != "desk_home")
        ):
            return self.set_page(target)

        # Not cleanly showing target -> capture initial snapshot (2A: single-layer) and peek into target
        if not cleanly_on_target:
            ttl = self.desk_home_peek_timeout_sec if (target_cfg is not None and target_cfg.type == "desk_home") else None
            self.state.capture_return_snapshot(target, ttl_sec=ttl, now_mono=now_mono)
            self.state.clear_overlay()
            res = self.state.set_page(target)
            if target_cfg is not None and target_cfg.type == "desk_home":
                # Force raw desk_home view by temporarily suppressing auto-takeovers
                self.state.media_auto_suppressed = True
                self.state.ai_auto_suppressed = True
                self.state.codex_auto_suppressed = True
                self.state.dsh_auto_suppressed = True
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

    def _clear_dark_hardware_sync(self) -> None:
        self._dark_sync_deadline = 0.0
        self._dark_sync_fast_until = 0.0

    def _needs_dark_hardware_sync(self, now_mono: float | None = None) -> bool:
        if (
            not self.enable_hardware
            or self._host_sleeping
            or self.state.screen_on
            or self.state.hardware_connected
            or self._dark_sync_deadline <= 0.0
        ):
            return False
        now = time.monotonic() if now_mono is None else float(now_mono)
        if now >= self._dark_sync_deadline:
            self._clear_dark_hardware_sync()
            return False
        return True

    def _request_dark_hardware_sync(self, *, try_now: bool = True) -> bool:
        if not self.enable_hardware or self._host_sleeping or self.state.screen_on:
            self._clear_dark_hardware_sync()
            return False
        now = time.monotonic()
        self._dark_sync_deadline = now + max(1.0, float(self.dark_sync_timeout_sec))
        self._dark_sync_fast_until = now + max(1.0, float(self.dark_sync_fast_window_sec))
        if try_now:
            self._last_reconnect_attempt = now
            if self.connect_hardware():
                self._clear_dark_hardware_sync()
                return True
        self.wake_loop()
        return False

    def handle_host_sleep(self) -> None:
        """Power off the screen when host display/system sleeps while preserving manual intent."""
        if self._host_sleeping:
            return
        self._host_sleeping = True
        self._plugin_manager.on_host_sleep(time.monotonic())
        self._clear_dark_hardware_sync()
        self._power_before_host_sleep = self.state.screen_on
        if self.enable_sleep_sync and sys.platform == "darwin":
            try:
                self._sd_log_offset_before_sleep = get_log_size()
            except Exception:
                self._sd_log_offset_before_sleep = None
        if self.state.screen_on:
            self.set_power(False, _from_host_sleep=True)

    def _schedule_streamdeck_recovery(
        self,
        *,
        min_offset: int | None,
        initial_delay_sec: float = 8.0,
        wait_for_usb_sec: float = 180.0,
        max_attempts: int = 3,
        usb_poll_sec: float = 5.0,
        usb_grace_sec: float = 2.5,
        retry_delay_sec: float = 16.0,
    ) -> None:
        if not (
            self.enable_sleep_sync
            and sys.platform == "darwin"
            and self.config.display.streamdeck_auto_wake
        ):
            return
        with self._sd_recovery_lock:
            if self._sd_recovery_thread is not None and self._sd_recovery_thread.is_alive():
                return

            def _recover() -> None:
                if self._stop_event.wait(initial_delay_sec) or self._host_sleeping:
                    return
                effective_offset = min_offset
                wait_deadline = time.monotonic() + max(0.0, wait_for_usb_sec)
                attempts = 0
                waited_for_usb = False
                while attempts < max_attempts:
                    if self._stop_event.is_set() or self._host_sleeping:
                        return
                    try:
                        if not streamdeck_log_needs_reset(min_offset=effective_offset):
                            self._sd_recovery_backoff_until = 0.0
                            return
                        if not is_streamdeck_usb_present():
                            if time.monotonic() >= wait_deadline:
                                return
                            waited_for_usb = True
                            if self._stop_event.wait(usb_poll_sec) or self._host_sleeping:
                                return
                            continue
                        if waited_for_usb:
                            waited_for_usb = False
                            if self._stop_event.wait(usb_grace_sec) or self._host_sleeping:
                                return
                            if not streamdeck_log_needs_reset(min_offset=effective_offset):
                                self._sd_recovery_backoff_until = 0.0
                                return
                        maybe_reset_streamdeck_usb(min_offset=effective_offset)
                        effective_offset = None
                    except Exception:
                        pass
                    attempts += 1
                    if attempts < max_attempts:
                        if self._stop_event.wait(retry_delay_sec) or self._host_sleeping:
                            return

            thread = threading.Thread(
                target=_recover,
                name="turing-streamdeck-recovery",
                daemon=True,
            )
            self._sd_recovery_thread = thread
            thread.start()

    def _check_streamdeck_health_periodic(
        self,
        now_mono: float,
        *,
        check_interval_sec: float = 15.0,
        backoff_sec: float = 300.0,
    ) -> None:
        if not (
            self.enable_sleep_sync
            and sys.platform == "darwin"
            and self.config.display.streamdeck_auto_wake
            and not self._host_sleeping
            and self.state.screen_on
        ):
            return
        if now_mono - self._last_sd_health_check < check_interval_sec:
            return
        with self._sd_recovery_lock:
            if self._sd_recovery_thread is not None and self._sd_recovery_thread.is_alive():
                return
        self._last_sd_health_check = now_mono
        try:
            needs_reset = streamdeck_log_needs_reset(min_offset=None)
        except Exception:
            return
        if not needs_reset:
            self._sd_recovery_backoff_until = 0.0
            return
        if now_mono < self._sd_recovery_backoff_until:
            return
        try:
            present = is_streamdeck_usb_present()
        except Exception:
            return
        if not present:
            self._sd_recovery_backoff_until = 0.0
            return
        self._sd_recovery_backoff_until = now_mono + backoff_sec
        self._schedule_streamdeck_recovery(
            min_offset=None,
            initial_delay_sec=2.5,
            wait_for_usb_sec=15.0,
        )

    def handle_host_wake(self) -> None:
        """Restore screen power on host wake, or silently blank cold-booted hardware when kept off."""
        if not self._host_sleeping:
            # Daemon may have started while the host display was already asleep;
            # still blank cold-booted hardware when kept off and schedule Stream Deck recovery.
            if self.enable_hardware and not self.state.screen_on:
                if self._screen is not None:
                    self.disconnect_hardware()
                self._request_dark_hardware_sync(try_now=True)
            self._schedule_streamdeck_recovery(
                min_offset=None,
                initial_delay_sec=8.0,
                wait_for_usb_sec=180.0,
            )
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
            self._clear_dark_hardware_sync()
            self.set_power(True, _from_host_sleep=True)
        elif should_restore and self.state.screen_on and self.enable_hardware and self._screen is None:
            self._clear_dark_hardware_sync()
            if self.connect_hardware():
                self.render_once(push_hardware=True, sample_system=False, force_full=True)
                self.wake_loop()
        elif not should_restore and not self.state.screen_on and self.enable_hardware:
            self._request_dark_hardware_sync(try_now=True)
        # Give the monitor USB hub / Elgato app a moment to re-enumerate,
        # then recover Stream Deck once its USB device is actually on the bus.
        self._schedule_streamdeck_recovery(
            min_offset=log_offset,
            initial_delay_sec=8.0,
            wait_for_usb_sec=180.0,
        )

    def set_power(self, on: bool, *, _from_host_sleep: bool = False) -> bool:
        if not _from_host_sleep and self._host_sleeping:
            self._power_before_host_sleep = bool(on)
        self.state.screen_on = bool(on)
        if self.state.screen_on:
            self._clear_dark_hardware_sync()
        else:
            self._clear_pending_frame()
        with self._hw_op_lock:
            if self.state.screen_on and self.enable_hardware and self._screen is None and not self._host_sleeping:
                self.connect_hardware()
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
            if self._ai_collector is not None and hasattr(self._ai_collector, "close"):
                try:
                    self._ai_collector.close()
                except Exception:
                    pass
        self._notify_state_listeners()
        return self.state.screen_on

    def set_sensor(self, key: str, value: str, unit: str | None = None, label: str | None = None) -> None:
        self.state.set_sensor(key=key, value=value, unit=unit, label=label)
        self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)

    def set_chart_theme(self, chart_theme: str) -> str:
        resolved = normalize_chart_theme_name(chart_theme, strict=True)
        self.state.chart_theme = resolved
        self.renderer.chart_override = True
        self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
        self._notify_state_listeners()
        return resolved

    def toggle_chart_theme(self, show_feedback: bool = True) -> str:
        next_theme = "inverted" if self.state.chart_theme == "phosphor" else "phosphor"
        resolved = normalize_chart_theme_name(next_theme, strict=True)
        self.state.chart_theme = resolved
        self.renderer.chart_override = True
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

    def _build_ha_voice_xiaoai_cfg(self) -> XiaoaiSpeakerConfig:
        hv = self.config.ha_voice
        play_notify = (hv.xiaoai_play_notify_entity_id or "").strip()
        stop_notify = (hv.xiaoai_stop_notify_entity_id or "").strip()
        media_player = (hv.xiaoai_media_player_entity_id or "").strip()
        use_tts = (hv.xiaoai_use_tts_entity_id or "").strip()
        label = (hv.xiaoai_label or "小爱Pro").strip() or "小爱Pro"
        enabled = bool(hv.xiaoai_enabled and (play_notify or media_player))
        return XiaoaiSpeakerConfig(
            enabled=enabled,
            label=label,
            play_notify_entity_id=play_notify,
            stop_notify_entity_id=stop_notify,
            media_player_entity_id=media_player,
            use_tts_entity_id=use_tts,
        )

    def get_ha_voice_service(self) -> HaVoiceService | None:
        return self._ha_voice_service

    def show_voice_notice(
        self,
        title: str,
        body: str,
        *,
        level: str = "info",
        duration_sec: float | None = None,
        source_badge: str = "HA 语音",
        sub_tag: str = "",
        meta_text: str = "",
        right_value: str = "",
        right_label: str = "",
        show_progress_bar: bool = True,
        notice_key: str = "ha_voice:session",
    ) -> None:
        """Display an HA voice overlay without waking hardware when the screen is off."""
        resolved_duration = (
            float(self.config.ha_voice.reply_duration_sec)
            if duration_sec is None
            else float(duration_sec)
        )
        self.state.show_notice(
            title=title,
            body=body,
            level=level,
            duration_sec=max(0.0, resolved_duration),
            source_badge=source_badge,
            sub_tag=sub_tag,
            meta_text=meta_text,
            right_value=right_value,
            right_label=right_label,
            show_progress_bar=show_progress_bar,
            notice_key=notice_key,
        )
        if self.state.screen_on:
            self.render_once(
                push_hardware=self.state.hardware_connected,
                sample_system=False,
            )
            self.wake_loop()

    def clear_voice_notice(self) -> None:
        """Clear only active `ha_voice:` overlays, preserving unrelated notices."""
        active = self.state.get_active_overlay()
        if not (isinstance(active, NoticeOverlay) and (active.notice_key or "").startswith("ha_voice:")):
            return
        self._clear_notice_by_prefix("ha_voice:")
        if self.state.screen_on:
            self.render_once(
                push_hardware=self.state.hardware_connected,
                sample_system=False,
            )
            self.wake_loop()

    def set_ha_voice_enabled(self, enabled: bool) -> None:
        """Enable or disable HA voice live; cancels active session when turned off."""
        self.config.ha_voice.enabled = bool(enabled)
        if not enabled and self._ha_voice_service is not None:
            self._ha_voice_service.cancel()

    def get_plugin_manager(self) -> PluginManager:
        return self._plugin_manager

    def _get_desk_plugin(self) -> DeskConsolePlugin | None:
        plugin = self._plugin_manager.get("desk_console")
        return plugin if isinstance(plugin, DeskConsolePlugin) else None

    @property
    def _desk_rooms(self):
        plugin = self._get_desk_plugin()
        return plugin.rooms if plugin is not None else None

    @_desk_rooms.setter
    def _desk_rooms(self, value) -> None:
        plugin = self._get_desk_plugin()
        if plugin is not None:
            plugin.rooms = value

    @property
    def _desk_orca_hub(self):
        plugin = self._get_desk_plugin()
        return plugin.orca_hub if plugin is not None else None

    @_desk_orca_hub.setter
    def _desk_orca_hub(self, value) -> None:
        plugin = self._get_desk_plugin()
        if plugin is not None:
            plugin.orca_hub = value

    @property
    def _desk_voice(self):
        plugin = self._get_desk_plugin()
        return plugin.voice if plugin is not None else None

    @_desk_voice.setter
    def _desk_voice(self, value) -> None:
        plugin = self._get_desk_plugin()
        if plugin is not None:
            plugin.voice = value

    def get_desk_rooms(self):
        plugin = self._get_desk_plugin()
        return plugin.get_rooms() if plugin is not None else None

    def get_desk_orca_hub(self):
        plugin = self._get_desk_plugin()
        return plugin.get_orca_hub() if plugin is not None else None

    def get_desk_voice(self):
        plugin = self._get_desk_plugin()
        return plugin.get_voice() if plugin is not None else None

    def set_desk_console_enabled(self, enabled: bool) -> None:
        """Enable or disable /desk live; clears Orca caches and stops desk voice when disabled."""
        plugin = self._get_desk_plugin()
        if plugin is not None:
            plugin.set_enabled(enabled)
        else:
            self.config.desk_console.enabled = bool(enabled)

    def set_desk_orca_enabled(self, enabled: bool) -> None:
        """Hot-toggle the optional Orca hub for /desk."""
        plugin = self._get_desk_plugin()
        if plugin is not None:
            plugin.set_orca_enabled(enabled)
        else:
            self.config.desk_console.orca_enabled = bool(enabled)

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

    def clear_overlay(self, *, now_mono: float | None = None) -> None:
        active = self.state.get_active_overlay()
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        if isinstance(active, AiTrendsOverlay) and active.auto_triggered and self._ai_idle_start_at > 0:
            self._ai_idle_start_at = min(self._ai_idle_start_at, now_m)
        elif isinstance(active, DshTrendsOverlay) and active.auto_triggered and self._dsh_idle_start_at > 0:
            self._dsh_idle_start_at = min(self._dsh_idle_start_at, now_m)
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
                with self._chart_fetch_lock:
                    self._chart_fetch_seq += 1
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
                end_ts = time.time()
                start_ts = end_ts - clamped_hours * 3600.0

                default_colors = ("#38BDF8", "#2DD4BF", "#A78BFA")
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
            threading.Thread(target=_load_and_show, name="turing-ha-chart", daemon=True).start()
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

    def show_ai_trends(
        self,
        duration_sec: float = 30.0,
        toggle: bool = True,
        *,
        source: str | None = None,
    ) -> dict[str, object]:
        """Display Demo 8 AI/Codex session health & context growth curve overlay; repeat call toggles off."""
        clamped_duration = max(3.0, min(300.0, float(duration_sec)))
        if toggle and isinstance(self.state.get_active_overlay(), AiTrendsOverlay):
            self.clear_overlay()
            return {"ok": True, "action": "cleared"}

        target_src = str(source or "").strip().lower()
        if not target_src:
            active_page = self.renderer._pages_by_id.get(self.state.active_page_id) or self.config.pages[0]
            hud_src = self.renderer._resolve_active_hud_source(self.state) if active_page.type == "desk_home" else None
            if active_page.type == "codex_hud" or hud_src == "codex":
                target_src = "codex"
            else:
                target_src = "agy"

        if target_src == "codex":
            if self._codex_collector is not None and self.config.codex_hud.enabled:
                try:
                    self.poll_codex_context_once(force=True)
                except Exception:
                    pass
            ai = self.state.get_codex_context()
        else:
            if self._ai_collector is not None:
                try:
                    self.poll_ai_context_once(force=True)
                except Exception:
                    pass
            ai = self.state.get_ai_context()

        self._show_ai_trends_from_context(ai, duration_sec=clamped_duration, auto_triggered=False)
        self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
        self.wake_loop()
        return {
            "ok": True,
            "action": "shown",
            "source": ai.source or target_src,
            "request_count": ai.request_count,
            "turns": len(ai.context_history),
        }

    def show_dsh_trends(self, duration_sec: float = 30.0, toggle: bool = True) -> dict[str, object]:
        """Display DSH D4 session health, LLM-vs-tool split, and context growth overlay; repeat call toggles off."""
        clamped_duration = max(3.0, min(300.0, float(duration_sec)))
        if toggle and isinstance(self.state.get_active_overlay(), DshTrendsOverlay):
            self.clear_overlay()
            return {"ok": True, "action": "cleared"}

        if self._dsh_collector is not None and self.config.dsh_hud.enabled:
            try:
                self.poll_dsh_context_once(force=True)
            except Exception:
                pass

        dsh = self.state.get_dsh_context()
        self._show_dsh_trends_from_context(dsh, duration_sec=clamped_duration, auto_triggered=False)
        self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
        self.wake_loop()
        return {
            "ok": True,
            "action": "shown",
            "step_count": dsh.step_count,
            "turns": len(dsh.context_history),
        }

    def cycle_ai_view(self, duration_sec: float = 30.0) -> dict[str, object]:
        """Cycle AI views: AGY/Codex/DSH HUD -> Trends Overlay -> desk_home/now_playing -> HUD."""
        active_ov = self.state.get_active_overlay()
        if isinstance(active_ov, (AiTrendsOverlay, DshTrendsOverlay)):
            self.state.clear_overlay()
            self.state.clear_return_snapshot()
            self.state.media_auto_suppressed = False
            agy_running = (
                self.config.ai_hud.enabled
                and self.config.ai_hud.auto_switch
                and self.state.get_ai_context().status in ("running", "stale")
            )
            if agy_running:
                self.state.ai_auto_suppressed = True
            else:
                self.state.ai_auto_active = False
                self.state.ai_auto_suppressed = False
                self._ai_idle_start_at = 0.0

            codex_running = (
                self.config.codex_hud.enabled
                and self.config.ai_hud.auto_switch
                and self.config.codex_hud.auto_switch
                and self.state.get_codex_context().status in ("running", "stale")
            )
            if codex_running:
                self.state.codex_auto_suppressed = True
            else:
                self.state.codex_auto_active = False
                self.state.codex_auto_suppressed = False
                self._codex_idle_start_at = 0.0

            dsh_running = (
                self.config.dsh_hud.enabled
                and self.config.ai_hud.auto_switch
                and self.config.dsh_hud.auto_switch
                and self.state.get_dsh_context().status in ("running", "stale")
            )
            if dsh_running:
                self.state.dsh_auto_suppressed = True
            else:
                self.state.dsh_auto_active = False
                self.state.dsh_auto_suppressed = False
                self._dsh_idle_start_at = 0.0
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
                "ai_auto_suppressed": self.state.ai_auto_suppressed,
                "codex_auto_suppressed": self.state.codex_auto_suppressed,
                "dsh_auto_suppressed": self.state.dsh_auto_suppressed,
            }

        active_page = self.renderer._pages_by_id.get(self.state.active_page_id) or self.config.pages[0]
        hud_src = (
            self.renderer._resolve_active_hud_source(self.state)
            if (active_ov is None and active_page.type == "desk_home")
            else None
        )
        showing_dsh_hud = active_ov is None and (active_page.type == "dsh_hud" or hud_src == "dsh")
        showing_codex_hud = active_ov is None and (active_page.type == "codex_hud" or hud_src == "codex")
        showing_ai_hud = active_ov is None and (active_page.type == "ai_hud" or hud_src == "agy")
        if showing_dsh_hud:
            res = self.show_dsh_trends(duration_sec=duration_sec, toggle=False)
            return {
                "ok": True,
                "view": "dsh_trends",
                "step_count": res.get("step_count", 0),
                "turns": res.get("turns", 0),
            }
        if showing_codex_hud:
            res = self.show_ai_trends(duration_sec=duration_sec, toggle=False, source="codex")
            return {
                "ok": True,
                "view": "codex_trends",
                "request_count": res.get("request_count", 0),
                "turns": res.get("turns", 0),
            }
        if showing_ai_hud:
            res = self.show_ai_trends(duration_sec=duration_sec, toggle=False, source="agy")
            return {
                "ok": True,
                "view": "ai_trends",
                "request_count": res.get("request_count", 0),
                "turns": res.get("turns", 0),
            }

        self.state.clear_overlay()
        self.state.clear_return_snapshot()
        self.state.ai_auto_suppressed = False
        self.state.codex_auto_suppressed = False
        self.state.dsh_auto_suppressed = False
        self.state.media_auto_suppressed = False
        resumed_src = self.renderer._resolve_active_hud_source(self.state)
        use_dsh = resumed_src == "dsh" or bool(
            self.config.dsh_hud.enabled
            and not self.config.ai_hud.enabled
            and not self.config.codex_hud.enabled
        )
        use_codex = (not use_dsh) and (
            resumed_src == "codex"
            or bool(self.config.codex_hud.enabled and not self.config.ai_hud.enabled)
        )
        if use_dsh:
            if self._dsh_collector is not None:
                try:
                    self.poll_dsh_context_once(force=True)
                except Exception:
                    pass
            self.state.dsh_auto_suppressed = False
            self.state.dsh_auto_active = True
            self._dsh_idle_start_at = 0.0
            self.state.dsh_last_updated_at = time.monotonic()
            if active_page.type != "dsh_hud":
                if self.config.ai_hud.auto_switch and self.config.dsh_hud.auto_switch and "desk_home" in self.state.page_ids:
                    self.state.set_page("desk_home")
                else:
                    dsh_page = next((p.id for p in self.config.pages if p.type == "dsh_hud"), None)
                    if dsh_page is not None:
                        self.state.set_page(dsh_page)
            self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
            self._notify_state_listeners()
            self.wake_loop()
            return {
                "ok": True,
                "view": "dsh_hud",
                "active_page_id": self.state.active_page_id,
                "dsh_auto_active": True,
                "dsh_auto_suppressed": False,
            }
        if use_codex:
            if self._codex_collector is not None:
                try:
                    self.poll_codex_context_once(force=True)
                except Exception:
                    pass
            self.state.codex_auto_suppressed = False
            self.state.codex_auto_active = True
            self._codex_idle_start_at = 0.0
            self.state.codex_last_updated_at = time.monotonic()
            if active_page.type != "codex_hud":
                if self.config.ai_hud.auto_switch and self.config.codex_hud.auto_switch and "desk_home" in self.state.page_ids:
                    self.state.set_page("desk_home")
                else:
                    codex_page = next((p.id for p in self.config.pages if p.type == "codex_hud"), None)
                    if codex_page is not None:
                        self.state.set_page(codex_page)
            self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
            self._notify_state_listeners()
            self.wake_loop()
            return {
                "ok": True,
                "view": "codex_hud",
                "active_page_id": self.state.active_page_id,
                "codex_auto_active": True,
                "codex_auto_suppressed": False,
            }

        if self._ai_collector is not None:
            try:
                self.poll_ai_context_once(force=True)
            except Exception:
                pass
        self.state.ai_auto_suppressed = False
        self.state.ai_auto_active = True
        self._ai_idle_start_at = 0.0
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
