"""Application runtime coordinating collectors, renderer, preview buffer, and hardware driver."""

from __future__ import annotations

import io
import threading
import time
from datetime import datetime
from typing import Callable

from PIL import Image

from .collectors.ha_rest import HaRestCollector
from .collectors.system import SystemCollector
from .driver import TuringScreen
from .renderer.config import AppConfig, load_config
from .renderer.engine import PageRenderer
from .state import AppState, CardItem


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
        reconnect_interval_sec: float = 5.0,
    ) -> None:
        self.config = config or load_config()
        self.enable_hardware = enable_hardware
        self.port_override = port
        self.transport_override = transport
        self.enable_mqtt = enable_mqtt
        self.enable_ha_api = enable_ha_api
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
        )
        self.collector = SystemCollector()
        self.renderer = PageRenderer(self.config)

        self._screen: TuringScreen | None = None
        self._render_lock = threading.RLock()
        self._png_lock = threading.Lock()
        self._latest_png: bytes = b""
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_reconnect_attempt: float = 0.0
        self._last_ha_poll: float = 0.0
        self._ha_collector: HaRestCollector | None = (
            HaRestCollector(self.config.ha_api)
            if (self.enable_ha_api and self.config.ha_api.enabled and self.config.ha_api.token)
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

        target_port = self.port_override or self.config.display.port
        if target_port.lower() in ("none", "off", "virtual"):
            return False

        target_transport = self.transport_override or self.config.display.transport
        try:
            screen = TuringScreen(
                port=target_port,
                orientation=self.config.display.orientation,
                transport=target_transport,
            )
            dev = screen.initialize(
                orientation=self.config.display.orientation,
                brightness=self.state.brightness,
                mirror=self.config.display.mirror,
                invert=self.config.display.invert,
            )
            self._screen = screen
            self.state.hardware_connected = True
            self.state.hardware_port = dev.port
            return True
        except Exception:
            self._screen = None
            self.state.hardware_connected = False
            self.state.hardware_port = None
            return False

    def disconnect_hardware(self) -> None:
        if self._screen is not None:
            try:
                self._screen.close()
            finally:
                self._screen = None
                self.state.hardware_connected = False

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
        if self._mqtt_bridge is not None:
            try:
                self._mqtt_bridge.stop()
            finally:
                self._mqtt_bridge = None

    def poll_ha_once(self, render: bool = False) -> int:
        """Poll configured Home Assistant REST entities once and update AppState."""
        if self._ha_collector is None:
            return 0
        try:
            values = self._ha_collector.fetch_all()
            for key, val in values.items():
                self.state.set_sensor(key, val)
            if values:
                self.state.ha_connected = True
            self._last_ha_poll = time.monotonic()
            if render:
                self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
            return len(values)
        except Exception:
            return 0

    def start(self) -> None:
        """Connect hardware (best-effort), start MQTT & HA polling, and start render loop."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self.connect_hardware()
        self.start_mqtt()
        self.poll_ha_once(render=False)
        self.render_once(push_hardware=True, sample_system=False)
        self._thread = threading.Thread(target=self._run_loop, name="turing-render-loop", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop background loop, MQTT bridge, and close hardware port."""
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        self._thread = None
        self.stop_mqtt()
        self.disconnect_hardware()

    def _run_loop(self) -> None:
        interval = self.config.display.refresh_interval_sec
        while not self._stop_event.is_set():
            t0 = time.monotonic()
            reconnected = False
            if self.enable_hardware and not self.state.hardware_connected:
                if t0 - self._last_reconnect_attempt >= self.reconnect_interval_sec:
                    self._last_reconnect_attempt = t0
                    reconnected = self.connect_hardware()
            if self._ha_collector is not None:
                if t0 - self._last_ha_poll >= self.config.ha_api.poll_interval_sec:
                    self.poll_ha_once(render=False)
            try:
                self.render_once(push_hardware=True, sample_system=True, force_full=reconnected)
            except Exception:
                pass
            elapsed = time.monotonic() - t0
            wait = max(0.05, interval - elapsed)
            self._stop_event.wait(wait)

    def render_once(
        self,
        push_hardware: bool = True,
        sample_system: bool = True,
        now: datetime | None = None,
        force_full: bool = False,
    ) -> Image.Image:
        """Render the current frame, update PNG preview buffer, and optionally push to hardware."""
        with self._render_lock:
            if sample_system:
                self.state.update_system(self.collector.collect())
            self.state.maybe_auto_rotate()

            img = self.renderer.render(self.state, now=now)
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            png_bytes = buf.getvalue()
            with self._png_lock:
                self._latest_png = png_bytes

            if push_hardware and self._screen is not None and self.state.screen_on:
                try:
                    stats = self._screen.present(img, force_full=force_full)
                    self.state.last_present_stats = stats
                except Exception:
                    self.disconnect_hardware()
            return img

    def get_latest_png(self) -> bytes:
        with self._png_lock:
            return self._latest_png

    def set_page(self, page_id: str) -> str:
        res = self.state.set_page(page_id)
        self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
        self._notify_state_listeners()
        return res

    def next_page(self) -> str:
        res = self.state.next_page()
        self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
        self._notify_state_listeners()
        return res

    def set_brightness(self, percent: int) -> int:
        clamped = max(0, min(100, int(percent)))
        self.state.brightness = clamped
        if self._screen is not None:
            try:
                self._screen.set_brightness(clamped)
            except Exception:
                self.disconnect_hardware()
        self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
        self._notify_state_listeners()
        return clamped

    def set_power(self, on: bool) -> bool:
        self.state.screen_on = bool(on)
        if self._screen is not None:
            try:
                if self.state.screen_on:
                    self._screen.screen_on()
                    self._screen.set_brightness(self.state.brightness)
                else:
                    self._screen.screen_off()
            except Exception:
                self.disconnect_hardware()
        if self.state.screen_on:
            self.render_once(push_hardware=self.state.hardware_connected, sample_system=False, force_full=True)
        self._notify_state_listeners()
        return self.state.screen_on

    def set_sensor(self, key: str, value: str, unit: str = "", label: str = "") -> None:
        self.state.set_sensor(key=key, value=value, unit=unit, label=label)
        self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)

    def show_notice(
        self,
        title: str,
        body: str,
        level: str = "info",
        duration_sec: float = 10.0,
    ) -> None:
        self.state.show_notice(title=title, body=body, level=level, duration_sec=duration_sec)
        self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)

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

    def show_image(
        self,
        img: Image.Image,
        caption: str = "",
        duration_sec: float = 15.0,
    ) -> None:
        self.state.show_image(image=img, caption=caption, duration_sec=duration_sec)
        self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)

    def clear_overlay(self) -> None:
        self.state.clear_overlay()
        self.render_once(push_hardware=self.state.hardware_connected, sample_system=False)
