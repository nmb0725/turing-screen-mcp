"""Declarative YAML configuration loader for display and dashboard pages."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ..protocol import Orientation

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[3] / "config" / "default_pages.yaml"
LOCAL_CONFIG_PATH = Path(__file__).resolve().parents[3] / "config.yaml"


@dataclass(slots=True)
class DisplayConfig:
    port: str = "auto"
    transport: str = "auto"
    orientation: Orientation = Orientation.LANDSCAPE
    brightness: int = 50
    mirror: bool = False
    invert: bool = False
    refresh_interval_sec: float = 1.0
    auto_rotate: bool = False
    rotate_interval_sec: float = 15.0
    sleep_with_host: bool = True


@dataclass(slots=True)
class ThemeConfig:
    bg: str = "#0D111C"
    top_bar_bg: str = "#101626"
    card_bg: str = "#151B2B"
    card_border: str = "#26324E"
    track_bg: str = "#24304A"
    text_primary: str = "#F8FAFC"
    text_muted: str = "#94A3B8"
    accent: str = "#38BDF8"
    ok: str = "#34D399"
    warn: str = "#FBBF24"
    danger: str = "#F87171"
    chart_theme: str = "phosphor"


@dataclass(slots=True)
class SensorSlotConfig:
    key: str
    label: str
    unit: str = ""
    color: str = "#38BDF8"


@dataclass(slots=True)
class WeatherConfig:
    city_key: str = "weather_city"
    temp_key: str = "weather_temp"
    desc_key: str = "weather_desc"


@dataclass(slots=True)
class PageConfig:
    id: str
    title: str
    type: str = "system"
    weather: WeatherConfig = field(default_factory=WeatherConfig)
    slots: list[SensorSlotConfig] = field(default_factory=list)
    widgets: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True)
class MqttSubscriptionConfig:
    key: str
    topic: str
    json_path: str | None = None
    unit: str = ""
    label: str = ""


@dataclass(slots=True)
class MqttConfig:
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 1883
    username: str = ""
    password: str = ""
    client_id: str = "turing-screen"
    topic_prefix: str = "turing_screen/desk"
    discovery_prefix: str = "homeassistant"
    device_name: str = "Turing 3.5 Screen"
    device_id: str = "turing_35_desk"
    subscriptions: list[MqttSubscriptionConfig] = field(default_factory=list)


@dataclass(slots=True)
class HaEntityBinding:
    key: str
    entity_id: str
    attribute: str | None = None
    scale: float | None = None
    decimals: int | None = None
    fallback: str = "--"
    translate_weather: bool = False
    label: str = ""


@dataclass(slots=True)
class HaApiConfig:
    enabled: bool = False
    url: str = "http://127.0.0.1:8123"
    token: str = ""
    poll_interval_sec: float = 30.0
    entities: list[HaEntityBinding] = field(default_factory=list)
    weather_entity_id: str = ""
    forecast_interval_sec: float = 1800.0
    event_entities: dict[str, str] = field(default_factory=dict)
    sync_friendly_names: bool = True


@dataclass(slots=True)
class MediaConfig:
    enabled: bool = True
    auto_switch: bool = True
    poll_interval_sec: float = 4.0
    playing_refresh_interval_sec: float = 4.0
    return_delay_sec: float = 15.0
    source_label: str = "网易云音乐"


@dataclass(slots=True)
class AiHudConfig:
    enabled: bool = False
    auto_switch: bool = True
    poll_interval_sec: float = 3.0
    idle_return_sec: float = 90.0
    long_task_notify_sec: float = 30.0
    cache_warn_threshold: float = 40.0
    context_warn_threshold: float = 80.0
    alert_on_waiting: bool = True
    alert_on_retrying: bool = True
    alert_on_silent: bool = True
    silent_alert_sec: float = 90.0
    alert_on_task_done: bool = True
    node_path: str = "node"
    powertools_parser_path: str = "~/.gemini/config/plugins/agy-powertools/lib/session-parser.mjs"
    conversations_dir: str = "~/.gemini/antigravity/conversations"


@dataclass(slots=True)
class AppConfig:
    display: DisplayConfig = field(default_factory=DisplayConfig)
    theme: ThemeConfig = field(default_factory=ThemeConfig)
    demo_sensors: dict[str, str] = field(default_factory=dict)
    pages: list[PageConfig] = field(default_factory=list)
    mqtt: MqttConfig = field(default_factory=MqttConfig)
    ha_api: HaApiConfig = field(default_factory=HaApiConfig)
    media: MediaConfig = field(default_factory=MediaConfig)
    ai_hud: AiHudConfig = field(default_factory=AiHudConfig)


def _parse_transport(raw: Any) -> str:
    mode = str(raw or "auto").strip().lower()
    if mode not in ("auto", "usb", "serial"):
        raise ValueError(f"Unsupported transport mode: {raw!r}")
    return mode


def _parse_orientation(raw: Any) -> Orientation:
    if isinstance(raw, Orientation):
        return raw
    if isinstance(raw, int):
        return Orientation(raw)
    name = str(raw or "landscape").strip().upper()
    mapping = {
        "PORTRAIT": Orientation.PORTRAIT,
        "REVERSE_PORTRAIT": Orientation.REVERSE_PORTRAIT,
        "LANDSCAPE": Orientation.LANDSCAPE,
        "REVERSE_LANDSCAPE": Orientation.REVERSE_LANDSCAPE,
    }
    if name not in mapping:
        raise ValueError(f"Unsupported orientation: {raw!r}")
    return mapping[name]


def load_config(path: str | Path | None = None, prefer_local: bool = False) -> AppConfig:
    """Load YAML configuration, falling back to default_pages.yaml or built-in defaults."""
    if path is not None:
        target = Path(path)
    elif prefer_local and LOCAL_CONFIG_PATH.exists():
        target = LOCAL_CONFIG_PATH
    else:
        target = DEFAULT_CONFIG_PATH
    raw_data: dict[str, Any] = {}
    if target.exists():
        loaded = yaml.safe_load(target.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            raw_data = loaded

    disp_raw = raw_data.get("display", {}) or {}
    display = DisplayConfig(
        port=str(disp_raw.get("port", "auto")),
        transport=_parse_transport(disp_raw.get("transport", "auto")),
        orientation=_parse_orientation(disp_raw.get("orientation", "landscape")),
        brightness=max(0, min(100, int(disp_raw.get("brightness", 50)))),
        mirror=bool(disp_raw.get("mirror", False)),
        invert=bool(disp_raw.get("invert", False)),
        refresh_interval_sec=max(0.2, float(disp_raw.get("refresh_interval_sec", 1.0))),
        auto_rotate=bool(disp_raw.get("auto_rotate", False)),
        rotate_interval_sec=max(2.0, float(disp_raw.get("rotate_interval_sec", 15.0))),
        sleep_with_host=bool(disp_raw.get("sleep_with_host", True)),
    )

    th_raw = raw_data.get("theme", {}) or {}
    theme = ThemeConfig(
        bg=str(th_raw.get("bg", "#0D111C")),
        top_bar_bg=str(th_raw.get("top_bar_bg", "#101626")),
        card_bg=str(th_raw.get("card_bg", "#151B2B")),
        card_border=str(th_raw.get("card_border", "#26324E")),
        track_bg=str(th_raw.get("track_bg", "#24304A")),
        text_primary=str(th_raw.get("text_primary", "#F8FAFC")),
        text_muted=str(th_raw.get("text_muted", "#94A3B8")),
        accent=str(th_raw.get("accent", "#38BDF8")),
        ok=str(th_raw.get("ok", "#34D399")),
        warn=str(th_raw.get("warn", "#FBBF24")),
        danger=str(th_raw.get("danger", "#F87171")),
        chart_theme=str(th_raw.get("chart_theme", "phosphor")),
    )

    demo_raw = raw_data.get("demo_sensors", {}) or {}
    demo_sensors = {str(k): str(v) for k, v in demo_raw.items()}

    pages: list[PageConfig] = []
    for item in raw_data.get("pages", []) or []:
        if not isinstance(item, dict):
            continue
        w_raw = item.get("weather", {}) or {}
        weather = WeatherConfig(
            city_key=str(w_raw.get("city_key", "weather_city")),
            temp_key=str(w_raw.get("temp_key", "weather_temp")),
            desc_key=str(w_raw.get("desc_key", "weather_desc")),
        )
        slots = [
            SensorSlotConfig(
                key=str(s.get("key", "")),
                label=str(s.get("label", s.get("key", ""))),
                unit=str(s.get("unit", "")),
                color=str(s.get("color", theme.accent)),
            )
            for s in (item.get("slots", []) or [])
            if isinstance(s, dict) and s.get("key")
        ]
        pages.append(
            PageConfig(
                id=str(item.get("id", f"page_{len(pages)}")),
                title=str(item.get("title", "Page")),
                type=str(item.get("type", "system")),
                weather=weather,
                slots=slots,
                widgets=list(item.get("widgets", []) or []),
            )
        )

    if not pages:
        pages = [
            PageConfig(id="desk_home", title="桌面主屏", type="desk_home"),
            PageConfig(id="event_feed", title="近期动态", type="event_feed"),
            PageConfig(id="now_playing", title="正在播放", type="now_playing"),
            PageConfig(id="night_clock", title="极简夜钟", type="night_clock"),
        ]

    mqtt_raw = raw_data.get("mqtt", {}) or {}
    subs: list[MqttSubscriptionConfig] = []
    subs_raw = mqtt_raw.get("subscriptions", {}) or {}
    if isinstance(subs_raw, dict):
        for key, item in subs_raw.items():
            if isinstance(item, str):
                subs.append(MqttSubscriptionConfig(key=str(key), topic=item))
            elif isinstance(item, dict) and item.get("topic"):
                subs.append(
                    MqttSubscriptionConfig(
                        key=str(key),
                        topic=str(item["topic"]),
                        json_path=str(item["json_path"]) if item.get("json_path") else None,
                        unit=str(item.get("unit", "")),
                        label=str(item.get("label", key)),
                    )
                )

    mqtt = MqttConfig(
        enabled=bool(mqtt_raw.get("enabled", False)),
        host=str(mqtt_raw.get("host", "127.0.0.1")),
        port=int(mqtt_raw.get("port", 1883)),
        username=str(mqtt_raw.get("username", "")),
        password=str(mqtt_raw.get("password", "")),
        client_id=str(mqtt_raw.get("client_id", "turing-screen")),
        topic_prefix=str(mqtt_raw.get("topic_prefix", "turing_screen/desk")).strip("/"),
        discovery_prefix=str(mqtt_raw.get("discovery_prefix", "homeassistant")).strip("/"),
        device_name=str(mqtt_raw.get("device_name", "Turing 3.5 Screen")),
        device_id=str(mqtt_raw.get("device_id", "turing_35_desk")),
        subscriptions=subs,
    )

    ha_raw = raw_data.get("ha_api", {}) or {}
    ha_entities: list[HaEntityBinding] = []
    ent_raw = ha_raw.get("entities", {}) or {}
    if isinstance(ent_raw, dict):
        for key, item in ent_raw.items():
            if isinstance(item, str):
                ha_entities.append(HaEntityBinding(key=str(key), entity_id=item))
            elif isinstance(item, dict) and item.get("entity_id"):
                ha_entities.append(
                    HaEntityBinding(
                        key=str(key),
                        entity_id=str(item["entity_id"]),
                        attribute=str(item["attribute"]) if item.get("attribute") else None,
                        scale=float(item["scale"]) if item.get("scale") is not None else None,
                        decimals=int(item["decimals"]) if item.get("decimals") is not None else None,
                        fallback=str(item.get("fallback", "--")),
                        translate_weather=bool(item.get("translate_weather", False)),
                        label=str(item.get("label", "") or "").strip(),
                    )
                )

    ev_ent_raw = ha_raw.get("event_entities", {}) or {}
    if isinstance(ev_ent_raw, dict):
        event_entities = {
            str(k).strip(): ("" if v is None else str(v).strip())
            for k, v in ev_ent_raw.items()
            if k is not None and str(k).strip()
        }
    elif isinstance(ev_ent_raw, list):
        event_entities = {
            str(k).strip(): ""
            for k in ev_ent_raw
            if k is not None and str(k).strip()
        }
    else:
        event_entities = {}
    ha_api = HaApiConfig(
        enabled=bool(ha_raw.get("enabled", False)),
        url=str(ha_raw.get("url", "http://127.0.0.1:8123")).rstrip("/"),
        token=str(ha_raw.get("token", "")),
        poll_interval_sec=max(2.0, float(ha_raw.get("poll_interval_sec", 30.0))),
        entities=ha_entities,
        weather_entity_id=str(ha_raw.get("weather_entity_id", "") or "").strip(),
        forecast_interval_sec=max(60.0, float(ha_raw.get("forecast_interval_sec", 1800.0))),
        event_entities=event_entities,
        sync_friendly_names=bool(ha_raw.get("sync_friendly_names", True)),
    )

    media_raw = raw_data.get("media", {}) or {}
    media = MediaConfig(
        enabled=bool(media_raw.get("enabled", True)),
        auto_switch=bool(media_raw.get("auto_switch", True)),
        poll_interval_sec=max(1.0, float(media_raw.get("poll_interval_sec", 4.0))),
        playing_refresh_interval_sec=max(1.0, float(media_raw.get("playing_refresh_interval_sec", 4.0))),
        return_delay_sec=max(0.0, float(media_raw.get("return_delay_sec", 15.0))),
        source_label=str(media_raw.get("source_label", "网易云音乐") or "网易云音乐"),
    )

    ai_raw = raw_data.get("ai_hud", {}) or {}
    ai_hud = AiHudConfig(
        enabled=bool(ai_raw.get("enabled", False)),
        auto_switch=bool(ai_raw.get("auto_switch", True)),
        poll_interval_sec=max(0.5, float(ai_raw.get("poll_interval_sec", 3.0))),
        idle_return_sec=max(0.0, float(ai_raw.get("idle_return_sec", 90.0))),
        long_task_notify_sec=max(0.0, float(ai_raw.get("long_task_notify_sec", 30.0))),
        cache_warn_threshold=max(0.0, min(100.0, float(ai_raw.get("cache_warn_threshold", 40.0)))),
        context_warn_threshold=max(0.0, min(100.0, float(ai_raw.get("context_warn_threshold", 80.0)))),
        alert_on_waiting=bool(ai_raw.get("alert_on_waiting", True)),
        alert_on_retrying=bool(ai_raw.get("alert_on_retrying", True)),
        alert_on_silent=bool(ai_raw.get("alert_on_silent", True)),
        silent_alert_sec=max(5.0, float(ai_raw.get("silent_alert_sec", 90.0))),
        alert_on_task_done=bool(ai_raw.get("alert_on_task_done", True)),
        node_path=str(ai_raw.get("node_path", "node") or "node"),
        powertools_parser_path=str(
            ai_raw.get(
                "powertools_parser_path",
                "~/.gemini/config/plugins/agy-powertools/lib/session-parser.mjs",
            )
            or "~/.gemini/config/plugins/agy-powertools/lib/session-parser.mjs"
        ),
        conversations_dir=str(
            ai_raw.get("conversations_dir", "~/.gemini/antigravity/conversations")
            or "~/.gemini/antigravity/conversations"
        ),
    )

    return AppConfig(
        display=display,
        theme=theme,
        demo_sensors=demo_sensors,
        pages=pages,
        mqtt=mqtt,
        ha_api=ha_api,
        media=media,
        ai_hud=ai_hud,
    )
