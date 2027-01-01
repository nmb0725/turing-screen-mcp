"""Home Assistant MQTT Discovery & bidirectional sensor/control bridge."""

from __future__ import annotations

import base64
import io
import json
import threading
from typing import TYPE_CHECKING, Any

import paho.mqtt.client as mqtt
from PIL import Image

from ..renderer.config import MqttConfig
from ..state import CardItem

if TYPE_CHECKING:
    from ..app import DisplayRuntime


def extract_json_path(payload_text: str, json_path: str | None = None) -> str:
    """Extract a scalar value from plain text or dotted JSON path payload."""
    text = payload_text.strip()
    if not json_path:
        return text
    try:
        cur: Any = json.loads(text)
    except Exception:
        return text

    for part in json_path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return text
    return str(cur)


def build_discovery_messages(cfg: MqttConfig, page_ids: list[str]) -> list[tuple[str, dict[str, Any]]]:
    """Build Home Assistant MQTT Discovery config topics and payloads."""
    prefix = cfg.topic_prefix.strip("/")
    disc = cfg.discovery_prefix.strip("/")
    dev_id = cfg.device_id
    device_block = {
        "identifiers": [dev_id],
        "name": cfg.device_name,
        "manufacturer": "Turing / Custom",
        "model": "3.5-inch USB CDC Smart Screen",
    }
    avail = f"{prefix}/availability"

    light_cfg = {
        "name": "Backlight",
        "default_entity_id": f"light.{dev_id}_backlight",
        "unique_id": f"{dev_id}_backlight",
        "command_topic": f"{prefix}/backlight/set",
        "state_topic": f"{prefix}/backlight/state",
        "payload_on": "ON",
        "payload_off": "OFF",
        "brightness_command_topic": f"{prefix}/brightness/set",
        "brightness_state_topic": f"{prefix}/brightness/state",
        "brightness_scale": 100,
        "availability_topic": avail,
        "device": device_block,
    }
    select_cfg = {
        "name": "Display Page",
        "default_entity_id": f"select.{dev_id}_page",
        "unique_id": f"{dev_id}_page",
        "command_topic": f"{prefix}/page/set",
        "state_topic": f"{prefix}/page/state",
        "options": list(page_ids),
        "availability_topic": avail,
        "device": device_block,
    }
    clear_btn_cfg = {
        "name": "Clear Overlay",
        "default_entity_id": f"button.{dev_id}_clear_overlay",
        "unique_id": f"{dev_id}_clear_overlay",
        "command_topic": f"{prefix}/overlay/clear",
        "payload_press": "PRESS",
        "availability_topic": avail,
        "device": device_block,
    }

    return [
        (f"{disc}/light/{dev_id}/backlight/config", light_cfg),
        (f"{disc}/select/{dev_id}/page/config", select_cfg),
        (f"{disc}/button/{dev_id}/clear_overlay/config", clear_btn_cfg),
    ]


class MqttHaBridge:
    """Connects DisplayRuntime to an MQTT Broker with Home Assistant Discovery."""

    def __init__(self, runtime: DisplayRuntime, cfg: MqttConfig) -> None:
        self.runtime = runtime
        self.cfg = cfg
        self._prefix = cfg.topic_prefix.strip("/")
        self._lock = threading.Lock()
        self._connected_event = threading.Event()
        self._client = self._create_client()
        self._sub_map = {sub.topic: sub for sub in cfg.subscriptions}

    def _create_client(self) -> mqtt.Client:
        client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=self.cfg.client_id,
        )
        if self.cfg.username:
            client.username_pw_set(self.cfg.username, self.cfg.password or None)
        client.will_set(f"{self._prefix}/availability", payload="offline", qos=1, retain=True)
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        return client

    def start(self, wait_connect_sec: float = 0.0) -> bool:
        """Start background MQTT network loop and connect asynchronously."""
        self._connected_event.clear()
        self._client.connect_async(self.cfg.host, self.cfg.port, keepalive=60)
        self._client.loop_start()
        if wait_connect_sec > 0:
            return self._connected_event.wait(timeout=wait_connect_sec)
        return True

    def stop(self) -> None:
        """Publish offline availability and stop MQTT loop cleanly."""
        try:
            if self._client.is_connected():
                self._client.publish(f"{self._prefix}/availability", payload="offline", qos=1, retain=True)
            self._client.disconnect()
        except Exception:
            pass
        finally:
            self._client.loop_stop()
            self.runtime.state.ha_connected = False

    def _on_connect(self, client, userdata, flags, reason_code, properties=None) -> None:
        if getattr(reason_code, "is_failure", False) or int(getattr(reason_code, "value", 0)) != 0:
            self.runtime.state.ha_connected = False
            return

        self.runtime.state.ha_connected = True
        self._connected_event.set()

        # Publish availability & HA discovery entities
        client.publish(f"{self._prefix}/availability", payload="online", qos=1, retain=True)
        for topic, payload in build_discovery_messages(self.cfg, self.runtime.state.page_ids):
            client.publish(topic, payload=json.dumps(payload, ensure_ascii=False), qos=1, retain=True)

        # Subscribe to control, overlay, and sensor topics
        topics = [
            (f"{self._prefix}/backlight/set", 1),
            (f"{self._prefix}/brightness/set", 1),
            (f"{self._prefix}/page/set", 1),
            (f"{self._prefix}/overlay/clear", 1),
            (f"{self._prefix}/notify", 1),
            (f"{self._prefix}/card", 1),
            (f"{self._prefix}/chart", 1),
            (f"{self._prefix}/camera", 1),
            (f"{self._prefix}/image", 1),
            (f"{self._prefix}/sensor/+", 0),
        ]
        for sub_topic in self._sub_map:
            topics.append((sub_topic, 0))
        client.subscribe(topics)
        self.publish_state()

    def _on_disconnect(self, client, userdata, disconnect_flags, reason_code, properties=None) -> None:
        self.runtime.state.ha_connected = False

    def publish_state(self) -> None:
        """Publish retained backlight, brightness, and active page state to MQTT."""
        if not self._client.is_connected():
            return
        st = self.runtime.state
        self._client.publish(
            f"{self._prefix}/backlight/state",
            payload="ON" if st.screen_on else "OFF",
            qos=0,
            retain=True,
        )
        self._client.publish(
            f"{self._prefix}/brightness/state",
            payload=str(st.brightness),
            qos=0,
            retain=True,
        )
        self._client.publish(
            f"{self._prefix}/page/state",
            payload=st.active_page_id,
            qos=0,
            retain=True,
        )

    def is_connected(self) -> bool:
        return bool(self._client.is_connected())

    def publish_raw(self, topic: str, payload: str, *, qos: int = 0, retain: bool = False) -> bool:
        """Publish an arbitrary message on the shared MQTT connection without touching screen topics."""
        if not topic or not self._client.is_connected():
            return False
        info = self._client.publish(topic, payload=payload, qos=qos, retain=retain)
        return getattr(info, "rc", 0) == mqtt.MQTT_ERR_SUCCESS

    def _on_message(self, client, userdata, msg) -> None:
        self.handle_message(
            msg.topic,
            msg.payload,
            retain=bool(getattr(msg, "retain", False)),
        )

    def handle_message(self, topic: str, payload: bytes, *, retain: bool = False) -> None:
        """Process an incoming MQTT message (also directly testable without a live broker)."""
        if retain and topic in (
            f"{self._prefix}/camera",
            f"{self._prefix}/image",
            f"{self._prefix}/notify",
            f"{self._prefix}/card",
            f"{self._prefix}/chart",
        ):
            return

        if topic == f"{self._prefix}/image":
            self._handle_image_payload(payload)
            return

        text = payload.decode("utf-8", errors="replace").strip()

        if topic in self._sub_map:
            sub = self._sub_map[topic]
            val = extract_json_path(text, sub.json_path)
            self.runtime.set_sensor(sub.key, val, unit=sub.unit or None, label=sub.label or None)
            return

        if topic.startswith(f"{self._prefix}/sensor/"):
            key = topic[len(f"{self._prefix}/sensor/") :]
            if key:
                self.runtime.set_sensor(key, text)
            return

        if topic == f"{self._prefix}/backlight/set":
            self.runtime.set_power(text.upper() in ("ON", "1", "TRUE"))
            return

        if topic == f"{self._prefix}/brightness/set":
            try:
                self.runtime.set_brightness(int(float(text)))
            except ValueError:
                pass
            return

        if topic == f"{self._prefix}/page/set":
            if text in self.runtime.state.page_ids:
                self.runtime.set_page(text)
            return

        if topic == f"{self._prefix}/overlay/clear":
            self.runtime.clear_overlay()
            return

        if topic == f"{self._prefix}/notify":
            try:
                data = json.loads(text)
                if isinstance(data, dict):
                    self.runtime.show_notice(
                        title=str(data.get("title", "Home Assistant 通知")),
                        body=str(data.get("body", "")),
                        level=str(data.get("level", "info")),
                        duration_sec=(
                            float(data["duration_sec"])
                            if data.get("duration_sec") is not None
                            else None
                        ),
                    )
                    return
            except Exception:
                pass
            self.runtime.show_notice(title="Home Assistant 通知", body=text, level="info")
            return

        if topic == f"{self._prefix}/card":
            try:
                data = json.loads(text)
                if isinstance(data, dict):
                    raw_items = data.get("items", []) or []
                    items = [
                        CardItem(
                            label=str(it.get("label", "")),
                            value=str(it.get("value", "")),
                            unit=str(it.get("unit", "")),
                            color=str(it.get("color", "")),
                        )
                        for it in raw_items
                        if isinstance(it, dict)
                    ]
                    charts = [float(x) for x in (data.get("chart_values") or [])]
                    self.runtime.show_card(
                        title=str(data.get("title", "信息卡片")),
                        items=items,
                        chart_values=charts,
                        footer=str(data.get("footer", "")),
                        duration_sec=float(data.get("duration_sec", 15.0)),
                    )
            except Exception:
                pass
            return

        if topic == f"{self._prefix}/chart":
            try:
                data = json.loads(text)
                if isinstance(data, dict) and data.get("series"):
                    self.runtime.show_ha_history_chart(
                        title=str(data.get("title", "传感器趋势")),
                        series_specs=list(data["series"]),
                        hours=float(data.get("hours", 24.0)),
                        duration_sec=float(data.get("duration_sec", 30.0)),
                        status_entity_id=str(data.get("status_entity_id") or "") or None,
                        status_label=str(data.get("status_label", "")),
                        status_entity_id2=str(data.get("status_entity_id2") or "") or None,
                        status_label2=str(data.get("status_label2", "")),
                        toggle=bool(data.get("toggle", True)),
                        chart_key=str(data.get("chart_key") or "") or None,
                        theme=str(data.get("theme") or ""),
                        async_fetch=True,
                    )
            except Exception:
                pass
            return

        if topic == f"{self._prefix}/camera":
            try:
                data = json.loads(text)
                if not isinstance(data, dict):
                    return
                if data.get("image_url"):
                    self.runtime.show_camera_url(
                        image_url=str(data["image_url"]),
                        caption=str(data.get("caption", "门前画面")),
                        duration_sec=(
                            float(data["duration_sec"])
                            if data.get("duration_sec") is not None
                            else None
                        ),
                        toggle=bool(data.get("toggle", False)),
                        overlay_key=str(data.get("overlay_key") or "") or None,
                        async_fetch=True,
                        automatic=True,
                    )
                elif data.get("entity_id"):
                    self.runtime.show_ha_camera_snapshot(
                        entity_id=str(data["entity_id"]),
                        caption=str(data.get("caption", "门前画面")),
                        duration_sec=float(data.get("duration_sec", 20.0)),
                        toggle=bool(data.get("toggle", False)),
                        overlay_key=str(data.get("overlay_key") or "") or None,
                        async_fetch=True,
                        automatic=True,
                    )
            except Exception:
                pass

    def _handle_image_payload(self, payload: bytes) -> None:
        raw_bytes = payload
        caption = ""
        duration_sec = 15.0
        show_bar: bool | None = None
        fit = "contain"
        # Support either raw PNG/JPEG bytes or JSON {"image_base64", "caption", "duration_sec", "show_bar", "fit"}
        if payload.lstrip().startswith(b"{"):
            try:
                data = json.loads(payload.decode("utf-8"))
                b64 = str(data.get("image_base64", ""))
                if "," in b64 and b64.startswith("data:"):
                    b64 = b64.split(",", 1)[1]
                raw_bytes = base64.b64decode(b64)
                caption = str(data.get("caption", ""))
                duration_sec = float(data.get("duration_sec", 15.0))
                if data.get("show_bar") is not None:
                    show_bar = bool(data.get("show_bar"))
                fit = str(data.get("fit", "contain"))
            except Exception:
                return
        try:
            img = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
            self.runtime.show_image(
                img,
                caption=caption,
                duration_sec=duration_sec,
                show_bar=show_bar,
                fit=fit,
            )
        except Exception:
            pass
