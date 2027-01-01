"""Declarative YAML configuration loader for display and dashboard pages."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import tempfile
import threading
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
    to_black_patch: bool = True
    streamdeck_auto_wake: bool = True
    ipad_enabled: bool = True
    theme_mode: str = "classic"
    light_hour: int = 6
    dark_hour: int = 19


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
    card_hi: str = "#1E293B"
    text_secondary: str = "#CBD5E1"
    danger_solid: str = "#DC2626"
    media: str = "#F472B6"
    media_bg: str = ""
    night_primary: str = "#8C97AD"
    danger_bg: str = "#3A1A20"
    warn_bg: str = "#3A2C10"
    ok_bg: str = "#10301F"
    info_bg: str = "#0E2A3A"
    ai_bg: str = "#231C3F"
    classic: bool = True

    @property
    def divider(self) -> str:
        return "#1D273E" if self.classic else self.card_border

    @property
    def subdued(self) -> str:
        return "#64748B" if self.classic else self.text_muted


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
class HaVoiceConfig:
    enabled: bool = False
    language: str = "zh-CN"
    assist_agent_id: str = ""
    stt_engine_id: str = "stt.openai"
    tts_engine_id: str = "tts.openai"
    mac_play: bool = True
    output_mode: str = "mac"  # mac | xiaoai | off
    xiaoai_enabled: bool = False
    xiaoai_label: str = ""
    xiaoai_play_notify_entity_id: str = ""
    xiaoai_stop_notify_entity_id: str = ""
    xiaoai_media_player_entity_id: str = ""
    xiaoai_use_tts_entity_id: str = ""
    auto_overlay: bool = True
    reply_duration_sec: float = 15.0
    mic_device: str = ":default"
    max_record_sec: float = 20.0
    vad_enabled: bool = True
    vad_silence_ms: int = 1400
    vad_initial_timeout_ms: int = 8000
    allow_lan: bool = False
    api_token: str = ""
    assist_timeout_sec: float = 60.0
    stt_timeout_sec: float = 30.0
    tts_timeout_sec: float = 30.0


@dataclass(slots=True)
class DeskConsoleConfig:
    enabled: bool = True
    monitor_ttl_sec: float = 10.0
    room_priority: list[str] = field(default_factory=list)
    ignore_light_tokens: list[str] = field(default_factory=list)
    ignore_temp_tokens: list[str] = field(default_factory=list)
    quick_queries: list[dict[str, str]] = field(default_factory=list)
    orca_enabled: bool = False
    orca_suggest_enabled: bool = True
    orca_suggest_plugin_key: str = "local.local-suggest"
    orca_suggest_poll_sec: float = 3.0
    orca_asr_url: str = ""
    orca_asr_model: str = "asr"
    orca_asr_language: str = "zh"
    orca_asr_api_key: str = ""
    orca_asr_timeout_sec: float = 30.0
    xiaoai_enabled: bool = False
    xiaoai_label: str = "小爱Pro"
    xiaoai_play_notify_entity_id: str = ""
    xiaoai_stop_notify_entity_id: str = ""
    xiaoai_media_player_entity_id: str = ""
    xiaoai_use_tts_entity_id: str = ""


@dataclass(slots=True)
class MediaConfig:
    enabled: bool = True
    auto_switch: bool = True
    poll_interval_sec: float = 4.0
    playing_refresh_interval_sec: float = 4.0
    return_delay_sec: float = 15.0
    source_label: str = "系统媒体"


@dataclass(slots=True)
class AiHudConfig:
    enabled: bool = False
    auto_switch: bool = True
    poll_interval_sec: float = 3.0
    idle_return_sec: float = 20.0
    auto_show_trends: bool = True
    auto_trends_duration_sec: float = 10.0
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
    extra_conversations_globs: list[str] = field(default_factory=list)
    persistent_worker: bool = True
    worker_idle_timeout_sec: float = 120.0
    running_reparse_interval_sec: float = 30.0


@dataclass(slots=True)
class CodexHudConfig:
    enabled: bool = False
    auto_switch: bool = True
    poll_interval_sec: float = 2.0
    idle_return_sec: float = 20.0
    long_task_notify_sec: float = 30.0
    stale_running_sec: float = 180.0
    cache_warn_threshold: float = 40.0
    context_warn_threshold: float = 80.0
    alert_on_task_done: bool = True
    sessions_dir: str = "~/.codex/sessions"
    bot_mode: str = "deprioritize"  # deprioritize | include | ignore
    lookback_days: int = 3


@dataclass(slots=True)
class DshHudConfig:
    enabled: bool = False
    auto_switch: bool = True
    poll_interval_sec: float = 2.0
    idle_return_sec: float = 20.0
    long_task_notify_sec: float = 30.0
    stale_running_sec: float = 180.0
    cache_warn_threshold: float = 40.0
    context_warn_threshold: float = 80.0
    alert_on_waiting: bool = True
    alert_on_retrying: bool = True
    alert_on_task_done: bool = True
    sessions_dir: str = "~/.dsh/sessions"
    projcache_dir: str = "~/.dsh/storages/session_projcache/sessions"
    bot_mode: str = "deprioritize"  # deprioritize | include | ignore
    exclude_cwd_globs: list[str] = field(
        default_factory=lambda: ["*acp-tool-free-run*", "*acp-listing-sessions*"]
    )
    zstd_path: str = "zstd"


@dataclass(slots=True)
class CameraConfig:
    auto_overlay: bool = True
    duration_sec: float = 20.0
    entity_id: str = ""


@dataclass(slots=True)
class NoticeConfig:
    duration_sec: float = 10.0


@dataclass(slots=True)
class PixelCatBridgeConfig:
    enabled: bool = False
    event_topic: str = "pixel_cat/event"
    ai_enabled: bool = True
    system_enabled: bool = True
    media_enabled: bool = True
    cpu_threshold_percent: float = 80.0
    cpu_sustain_sec: float = 10.0
    download_threshold_kbps: float = 5120.0
    download_sustain_sec: float = 8.0
    refresh_interval_sec: float = 240.0
    min_publish_gap_sec: float = 1.5


@dataclass(slots=True)
class AppConfig:
    display: DisplayConfig = field(default_factory=DisplayConfig)
    theme: ThemeConfig = field(default_factory=ThemeConfig)
    demo_sensors: dict[str, str] = field(default_factory=dict)
    pages: list[PageConfig] = field(default_factory=list)
    mqtt: MqttConfig = field(default_factory=MqttConfig)
    ha_api: HaApiConfig = field(default_factory=HaApiConfig)
    ha_voice: HaVoiceConfig = field(default_factory=HaVoiceConfig)
    desk_console: DeskConsoleConfig = field(default_factory=DeskConsoleConfig)
    media: MediaConfig = field(default_factory=MediaConfig)
    ai_hud: AiHudConfig = field(default_factory=AiHudConfig)
    codex_hud: CodexHudConfig = field(default_factory=CodexHudConfig)
    dsh_hud: DshHudConfig = field(default_factory=DshHudConfig)
    camera: CameraConfig = field(default_factory=CameraConfig)
    notice: NoticeConfig = field(default_factory=NoticeConfig)
    pixel_cat_bridge: PixelCatBridgeConfig = field(default_factory=PixelCatBridgeConfig)
    source_path: Path | None = None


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
    def hour(key: str, default: int) -> int:
        raw = str(disp_raw.get(key, ""))
        return int(raw) if raw.isdecimal() and len(raw) <= 2 and int(raw) < 24 else default

    mode = str(disp_raw.get("theme_mode", "classic")).strip().lower()
    display = DisplayConfig(
        theme_mode=mode if mode in ("classic", "light", "dark", "system", "auto") else "classic",
        light_hour=hour("light_hour", 6),
        dark_hour=hour("dark_hour", 19),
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
        to_black_patch=bool(disp_raw.get("to_black_patch", True)),
        streamdeck_auto_wake=bool(disp_raw.get("streamdeck_auto_wake", True)),
        ipad_enabled=bool(disp_raw.get("ipad_enabled", True)),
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
        card_hi=str(th_raw.get("card_hi", "#1E293B")),
        text_secondary=str(th_raw.get("text_secondary", "#CBD5E1")),
        danger_solid=str(th_raw.get("danger_solid", "#DC2626")),
        media=str(th_raw.get("media", "#F472B6")),
        media_bg=str(th_raw.get("media_bg", "")),
        night_primary=str(th_raw.get("night_primary", "#8C97AD")),
        danger_bg=str(th_raw.get("danger_bg", "#3A1A20")),
        warn_bg=str(th_raw.get("warn_bg", "#3A2C10")),
        ok_bg=str(th_raw.get("ok_bg", "#10301F")),
        info_bg=str(th_raw.get("info_bg", "#0E2A3A")),
        ai_bg=str(th_raw.get("ai_bg", "#231C3F")),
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
        source_label=str(media_raw.get("source_label", "系统媒体") or "系统媒体"),
    )

    ai_raw = raw_data.get("ai_hud", {}) or {}
    extra_globs_raw = ai_raw.get("extra_conversations_globs", []) or []
    if isinstance(extra_globs_raw, str):
        extra_conversations_globs = [extra_globs_raw.strip()] if extra_globs_raw.strip() else []
    elif isinstance(extra_globs_raw, list):
        extra_conversations_globs = [
            str(item).strip()
            for item in extra_globs_raw
            if item is not None and str(item).strip()
        ]
    else:
        extra_conversations_globs = []
    ai_hud = AiHudConfig(
        enabled=bool(ai_raw.get("enabled", False)),
        auto_switch=bool(ai_raw.get("auto_switch", True)),
        poll_interval_sec=max(0.5, float(ai_raw.get("poll_interval_sec", 3.0))),
        idle_return_sec=max(0.0, float(ai_raw.get("idle_return_sec", 20.0))),
        auto_show_trends=bool(ai_raw.get("auto_show_trends", True)),
        auto_trends_duration_sec=max(3.0, min(300.0, float(ai_raw.get("auto_trends_duration_sec", 10.0)))),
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
        extra_conversations_globs=extra_conversations_globs,
        persistent_worker=bool(ai_raw.get("persistent_worker", True)),
        worker_idle_timeout_sec=max(10.0, float(ai_raw.get("worker_idle_timeout_sec", 120.0))),
        running_reparse_interval_sec=max(3.0, float(ai_raw.get("running_reparse_interval_sec", 30.0))),
    )

    codex_raw = raw_data.get("codex_hud", {}) or {}
    raw_codex_bot_mode = str(codex_raw.get("bot_mode", "deprioritize") or "deprioritize").strip().lower()
    if raw_codex_bot_mode not in ("deprioritize", "include", "ignore"):
        raw_codex_bot_mode = "deprioritize"
    codex_hud = CodexHudConfig(
        enabled=bool(codex_raw.get("enabled", False)),
        auto_switch=bool(codex_raw.get("auto_switch", True)),
        poll_interval_sec=max(0.5, float(codex_raw.get("poll_interval_sec", 2.0))),
        idle_return_sec=max(0.0, float(codex_raw.get("idle_return_sec", 20.0))),
        long_task_notify_sec=max(0.0, float(codex_raw.get("long_task_notify_sec", 30.0))),
        stale_running_sec=max(15.0, float(codex_raw.get("stale_running_sec", 180.0))),
        cache_warn_threshold=max(0.0, min(100.0, float(codex_raw.get("cache_warn_threshold", 40.0)))),
        context_warn_threshold=max(0.0, min(100.0, float(codex_raw.get("context_warn_threshold", 80.0)))),
        alert_on_task_done=bool(codex_raw.get("alert_on_task_done", True)),
        sessions_dir=str(codex_raw.get("sessions_dir", "~/.codex/sessions") or "~/.codex/sessions"),
        bot_mode=raw_codex_bot_mode,
        lookback_days=max(1, int(codex_raw.get("lookback_days", 3))),
    )

    dsh_raw = raw_data.get("dsh_hud", {}) or {}
    if "exclude_cwd_globs" not in dsh_raw:
        dsh_exclude_globs = ["*acp-tool-free-run*", "*acp-listing-sessions*"]
    else:
        raw_excl = dsh_raw.get("exclude_cwd_globs")
        if isinstance(raw_excl, str):
            dsh_exclude_globs = [raw_excl.strip()] if raw_excl.strip() else []
        elif isinstance(raw_excl, list):
            dsh_exclude_globs = [
                str(item).strip()
                for item in raw_excl
                if item is not None and str(item).strip()
            ]
        else:
            dsh_exclude_globs = []
    raw_bot_mode = str(dsh_raw.get("bot_mode", "deprioritize") or "deprioritize").strip().lower()
    if raw_bot_mode not in ("deprioritize", "include", "ignore"):
        raw_bot_mode = "deprioritize"
    dsh_hud = DshHudConfig(
        enabled=bool(dsh_raw.get("enabled", False)),
        auto_switch=bool(dsh_raw.get("auto_switch", True)),
        poll_interval_sec=max(0.5, float(dsh_raw.get("poll_interval_sec", 2.0))),
        idle_return_sec=max(0.0, float(dsh_raw.get("idle_return_sec", 20.0))),
        long_task_notify_sec=max(0.0, float(dsh_raw.get("long_task_notify_sec", 30.0))),
        stale_running_sec=max(15.0, float(dsh_raw.get("stale_running_sec", 180.0))),
        cache_warn_threshold=max(0.0, min(100.0, float(dsh_raw.get("cache_warn_threshold", 40.0)))),
        context_warn_threshold=max(0.0, min(100.0, float(dsh_raw.get("context_warn_threshold", 80.0)))),
        alert_on_waiting=bool(dsh_raw.get("alert_on_waiting", True)),
        alert_on_retrying=bool(dsh_raw.get("alert_on_retrying", True)),
        alert_on_task_done=bool(dsh_raw.get("alert_on_task_done", True)),
        sessions_dir=str(dsh_raw.get("sessions_dir", "~/.dsh/sessions") or "~/.dsh/sessions"),
        projcache_dir=str(
            dsh_raw.get("projcache_dir", "~/.dsh/storages/session_projcache/sessions")
            or "~/.dsh/storages/session_projcache/sessions"
        ),
        bot_mode=raw_bot_mode,
        exclude_cwd_globs=dsh_exclude_globs,
        zstd_path=str(dsh_raw.get("zstd_path", "zstd") or "zstd"),
    )

    camera_raw = raw_data.get("camera", {}) or {}
    camera = CameraConfig(
        auto_overlay=bool(camera_raw.get("auto_overlay", True)),
        duration_sec=max(3.0, min(300.0, float(camera_raw.get("duration_sec", 20.0)))),
        entity_id=str(camera_raw.get("entity_id", "") or ""),
    )

    notice_raw = raw_data.get("notice", {}) or {}
    notice = NoticeConfig(
        duration_sec=max(1.0, min(300.0, float(notice_raw.get("duration_sec", 10.0)))),
    )

    plugins_raw_any = raw_data.get("plugins")
    plugins_raw = plugins_raw_any if isinstance(plugins_raw_any, dict) else {}

    def _merge_plugin_section(legacy_key: str, plugin_key: str) -> dict[str, Any]:
        legacy = raw_data.get(legacy_key)
        scoped = plugins_raw.get(plugin_key)
        merged: dict[str, Any] = {}
        if isinstance(legacy, dict):
            merged.update(legacy)
        if isinstance(scoped, dict):
            merged.update(scoped)
        return merged

    pcb_raw = _merge_plugin_section("pixel_cat_bridge", "pixel_cat")
    pixel_cat_bridge = PixelCatBridgeConfig(
        enabled=bool(pcb_raw.get("enabled", False)),
        event_topic=str(pcb_raw.get("event_topic", "pixel_cat/event") or "pixel_cat/event").strip().strip("/"),
        ai_enabled=bool(pcb_raw.get("ai_enabled", True)),
        system_enabled=bool(pcb_raw.get("system_enabled", True)),
        media_enabled=bool(pcb_raw.get("media_enabled", True)),
        cpu_threshold_percent=max(10.0, min(100.0, float(pcb_raw.get("cpu_threshold_percent", 80.0)))),
        cpu_sustain_sec=max(1.0, min(120.0, float(pcb_raw.get("cpu_sustain_sec", 10.0)))),
        download_threshold_kbps=max(100.0, min(100000.0, float(pcb_raw.get("download_threshold_kbps", 5120.0)))),
        download_sustain_sec=max(1.0, min(120.0, float(pcb_raw.get("download_sustain_sec", 8.0)))),
        refresh_interval_sec=max(15.0, min(3600.0, float(pcb_raw.get("refresh_interval_sec", 240.0)))),
        min_publish_gap_sec=max(0.2, min(30.0, float(pcb_raw.get("min_publish_gap_sec", 1.5)))),
    )

    desk_raw = _merge_plugin_section("desk_console", "desk_console")

    voice_raw = raw_data.get("ha_voice", {}) or {}
    raw_mac_play = bool(voice_raw.get("mac_play", True))
    raw_output_mode = str(voice_raw.get("output_mode", "") or "").strip().lower()
    if raw_output_mode in ("mac", "xiaoai", "off"):
        eff_output_mode = raw_output_mode
        eff_mac_play = eff_output_mode == "mac"
    else:
        eff_output_mode = "mac" if raw_mac_play else "off"
        eff_mac_play = raw_mac_play
    hv_label = str(voice_raw.get("xiaoai_label", "") or "").strip()
    hv_play = str(voice_raw.get("xiaoai_play_notify_entity_id", "") or "").strip()
    hv_stop = str(voice_raw.get("xiaoai_stop_notify_entity_id", "") or "").strip()
    hv_mp = str(voice_raw.get("xiaoai_media_player_entity_id", "") or "").strip()
    hv_tts = str(voice_raw.get("xiaoai_use_tts_entity_id", "") or "").strip()
    if "xiaoai_enabled" in voice_raw:
        hv_xiaoai_enabled = bool(voice_raw.get("xiaoai_enabled"))
    elif hv_play or hv_mp:
        hv_xiaoai_enabled = True
    else:
        hv_xiaoai_enabled = bool(desk_raw.get("xiaoai_enabled", False))
    ha_voice = HaVoiceConfig(
        enabled=bool(voice_raw.get("enabled", False)),
        language=str(voice_raw.get("language", "zh-CN") or "zh-CN").strip(),
        assist_agent_id=str(voice_raw.get("assist_agent_id", "") or "").strip(),
        stt_engine_id=str(voice_raw.get("stt_engine_id", "stt.openai") or "stt.openai").strip(),
        tts_engine_id=str(voice_raw.get("tts_engine_id", "tts.openai") or "tts.openai").strip(),
        mac_play=eff_mac_play,
        output_mode=eff_output_mode,
        xiaoai_enabled=hv_xiaoai_enabled,
        xiaoai_label=hv_label or str(desk_raw.get("xiaoai_label", "") or "").strip(),
        xiaoai_play_notify_entity_id=hv_play or str(
            desk_raw.get("xiaoai_play_notify_entity_id", "") or ""
        ).strip(),
        xiaoai_stop_notify_entity_id=hv_stop or str(
            desk_raw.get("xiaoai_stop_notify_entity_id", "") or ""
        ).strip(),
        xiaoai_media_player_entity_id=hv_mp or str(
            desk_raw.get("xiaoai_media_player_entity_id", "") or ""
        ).strip(),
        xiaoai_use_tts_entity_id=hv_tts or str(
            desk_raw.get("xiaoai_use_tts_entity_id", "") or ""
        ).strip(),
        auto_overlay=bool(voice_raw.get("auto_overlay", True)),
        reply_duration_sec=max(
            3.0,
            min(
                120.0,
                float(
                    15.0
                    if voice_raw.get("reply_duration_sec") is None
                    else voice_raw.get("reply_duration_sec")
                ),
            ),
        ),
        mic_device=str(voice_raw.get("mic_device", ":default") or ":default").strip(),
        max_record_sec=max(
            3.0,
            min(
                60.0,
                float(
                    20.0
                    if voice_raw.get("max_record_sec") is None
                    else voice_raw.get("max_record_sec")
                ),
            ),
        ),
        vad_enabled=bool(voice_raw.get("vad_enabled", True)),
        vad_silence_ms=max(
            300,
            min(
                10000,
                int(
                    1400
                    if voice_raw.get("vad_silence_ms") is None
                    else voice_raw.get("vad_silence_ms")
                ),
            ),
        ),
        vad_initial_timeout_ms=max(
            1000,
            min(
                30000,
                int(
                    8000
                    if voice_raw.get("vad_initial_timeout_ms") is None
                    else voice_raw.get("vad_initial_timeout_ms")
                ),
            ),
        ),
        allow_lan=bool(voice_raw.get("allow_lan", False)),
        api_token=str(voice_raw.get("api_token", "") or "").strip(),
        assist_timeout_sec=max(
            5.0,
            min(
                180.0,
                float(
                    60.0
                    if voice_raw.get("assist_timeout_sec") is None
                    else voice_raw.get("assist_timeout_sec")
                ),
            ),
        ),
        stt_timeout_sec=max(
            5.0,
            min(
                120.0,
                float(
                    30.0
                    if voice_raw.get("stt_timeout_sec") is None
                    else voice_raw.get("stt_timeout_sec")
                ),
            ),
        ),
        tts_timeout_sec=max(
            5.0,
            min(
                120.0,
                float(
                    30.0
                    if voice_raw.get("tts_timeout_sec") is None
                    else voice_raw.get("tts_timeout_sec")
                ),
            ),
        ),
    )

    def _str_list(raw_val: Any) -> list[str]:
        if isinstance(raw_val, str):
            item = raw_val.strip()
            return [item] if item else []
        if isinstance(raw_val, list):
            return [
                str(item).strip()
                for item in raw_val
                if item is not None and str(item).strip()
            ]
        return []

    raw_qq = desk_raw.get("quick_queries")
    quick_queries: list[dict[str, str]] = []
    if isinstance(raw_qq, list):
        for entry in raw_qq:
            if not isinstance(entry, dict):
                continue
            label = str(entry.get("label") or "").strip()
            text = str(entry.get("text") or "").strip()
            if label and text:
                quick_queries.append({"label": label, "text": text})

    desk_console = DeskConsoleConfig(
        enabled=bool(desk_raw.get("enabled", True)),
        monitor_ttl_sec=max(
            2.0,
            min(
                300.0,
                float(
                    10.0
                    if desk_raw.get("monitor_ttl_sec") is None
                    else desk_raw.get("monitor_ttl_sec")
                ),
            ),
        ),
        room_priority=_str_list(desk_raw.get("room_priority")),
        ignore_light_tokens=_str_list(desk_raw.get("ignore_light_tokens")),
        ignore_temp_tokens=_str_list(desk_raw.get("ignore_temp_tokens")),
        quick_queries=quick_queries,
        orca_enabled=bool(desk_raw.get("orca_enabled", False)),
        orca_suggest_enabled=bool(desk_raw.get("orca_suggest_enabled", True)),
        orca_suggest_plugin_key=str(
            desk_raw.get("orca_suggest_plugin_key", "local.local-suggest") or "local.local-suggest"
        ).strip(),
        orca_suggest_poll_sec=max(
            1.0,
            min(
                60.0,
                float(
                    3.0
                    if desk_raw.get("orca_suggest_poll_sec") is None
                    else desk_raw.get("orca_suggest_poll_sec")
                ),
            ),
        ),
        orca_asr_url=str(desk_raw.get("orca_asr_url", "") or "").strip().rstrip("/"),
        orca_asr_model=str(desk_raw.get("orca_asr_model", "asr") or "asr").strip(),
        orca_asr_language=str(desk_raw.get("orca_asr_language", "zh") or "zh").strip(),
        orca_asr_api_key=str(desk_raw.get("orca_asr_api_key", "") or "").strip(),
        orca_asr_timeout_sec=max(
            5.0,
            min(
                120.0,
                float(
                    30.0
                    if desk_raw.get("orca_asr_timeout_sec") is None
                    else desk_raw.get("orca_asr_timeout_sec")
                ),
            ),
        ),
        xiaoai_enabled=bool(desk_raw.get("xiaoai_enabled", False)),
        xiaoai_label=str(desk_raw.get("xiaoai_label", "小爱Pro") or "小爱Pro").strip() or "小爱Pro",
        xiaoai_play_notify_entity_id=str(
            desk_raw.get("xiaoai_play_notify_entity_id", "") or ""
        ).strip(),
        xiaoai_stop_notify_entity_id=str(
            desk_raw.get("xiaoai_stop_notify_entity_id", "") or ""
        ).strip(),
        xiaoai_media_player_entity_id=str(
            desk_raw.get("xiaoai_media_player_entity_id", "") or ""
        ).strip(),
        xiaoai_use_tts_entity_id=str(
            desk_raw.get("xiaoai_use_tts_entity_id", "") or ""
        ).strip(),
    )

    return AppConfig(
        display=display,
        theme=theme,
        demo_sensors=demo_sensors,
        pages=pages,
        mqtt=mqtt,
        ha_api=ha_api,
        ha_voice=ha_voice,
        desk_console=desk_console,
        media=media,
        ai_hud=ai_hud,
        codex_hud=codex_hud,
        dsh_hud=dsh_hud,
        camera=camera,
        notice=notice,
        pixel_cat_bridge=pixel_cat_bridge,
        source_path=target,
    )


_YAML_WRITE_LOCK = threading.Lock()


def _extract_yaml_inline_comment(rest: str) -> str:
    """Return trailing ` # comment` outside single/double YAML quotes, if any."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(rest):
        if escaped:
            escaped = False
            continue
        if in_double and ch == "\\":
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0:
                return rest[idx:]
            if rest[idx - 1].isspace():
                start = idx - 1
                while start > 0 and rest[start - 1].isspace():
                    start -= 1
                return rest[start:]
    return ""


def _format_yaml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{text}"'


def _set_yaml_scalar(text: str, section: str, key: str, raw_value: str) -> str:
    lines = text.splitlines()
    sec_idx: int | None = None
    section_re = re.compile(rf"^{re.escape(section)}\s*:\s*(\{{\s*\}})?\s*(#.*)?$")
    section_empty_braces = False
    section_comment = ""
    for idx, line in enumerate(lines):
        m = section_re.match(line)
        if m:
            sec_idx = idx
            section_empty_braces = bool(m.group(1))
            section_comment = m.group(2) or ""
            break
    if sec_idx is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(f"{section}:")
        lines.append(f"  {key}: {raw_value}")
        return "\n".join(lines) + "\n"

    if section_empty_braces:
        lines[sec_idx] = f"{section}:" + (f" {section_comment}" if section_comment else "")

    sec_end = len(lines)
    for idx in range(sec_idx + 1, len(lines)):
        stripped = lines[idx]
        if stripped and not stripped[0].isspace() and not stripped.startswith("#"):
            sec_end = idx
            break

    indent_default = "  "
    for idx in range(sec_idx + 1, sec_end):
        line = lines[idx]
        if line.strip() and not line.lstrip().startswith("#"):
            leading = re.match(r"^(\s+)", line)
            if leading:
                indent_default = leading.group(1)
            break

    key_re = re.compile(rf"^{re.escape(indent_default)}{re.escape(key)}\s*:\s*(.*)$")
    for idx in range(sec_idx + 1, sec_end):
        line = lines[idx]
        match = key_re.match(line)
        if match:
            rest = match.group(1)
            comment = _extract_yaml_inline_comment(rest)
            lines[idx] = f"{indent_default}{key}: {raw_value}{comment}"
            return "\n".join(lines) + "\n"

    insert_at = sec_end
    while insert_at > sec_idx + 1 and not lines[insert_at - 1].strip():
        insert_at -= 1
    lines.insert(insert_at, f"{indent_default}{key}: {raw_value}")
    return "\n".join(lines) + "\n"


def _set_yaml_nested_scalar(
    text: str, section: str, subsection: str, key: str, raw_value: str
) -> str:
    lines = text.splitlines()
    sec_idx: int | None = None
    section_re = re.compile(rf"^{re.escape(section)}\s*:\s*(\{{\s*\}})?\s*(#.*)?$")
    section_empty_braces = False
    section_comment = ""
    for idx, line in enumerate(lines):
        m = section_re.match(line)
        if m:
            sec_idx = idx
            section_empty_braces = bool(m.group(1))
            section_comment = m.group(2) or ""
            break
    if sec_idx is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(f"{section}:")
        lines.append(f"  {subsection}:")
        lines.append(f"    {key}: {raw_value}")
        return "\n".join(lines) + "\n"

    if section_empty_braces:
        lines[sec_idx] = f"{section}:" + (f" {section_comment}" if section_comment else "")

    sec_end = len(lines)
    for idx in range(sec_idx + 1, len(lines)):
        stripped = lines[idx]
        if stripped and not stripped[0].isspace() and not stripped.startswith("#"):
            sec_end = idx
            break

    sub_indent = "  "
    for idx in range(sec_idx + 1, sec_end):
        line = lines[idx]
        if line.strip() and not line.lstrip().startswith("#"):
            leading = re.match(r"^(\s+)", line)
            if leading:
                sub_indent = leading.group(1)
            break

    sub_idx: int | None = None
    sub_empty_braces = False
    sub_comment = ""
    sub_re = re.compile(
        rf"^{re.escape(sub_indent)}{re.escape(subsection)}\s*:\s*(\{{\s*\}})?\s*(#.*)?$"
    )
    for idx in range(sec_idx + 1, sec_end):
        m = sub_re.match(lines[idx])
        if m:
            sub_idx = idx
            sub_empty_braces = bool(m.group(1))
            sub_comment = m.group(2) or ""
            break

    if sub_idx is None:
        insert_at = sec_end
        while insert_at > sec_idx + 1 and not lines[insert_at - 1].strip():
            insert_at -= 1
        lines.insert(insert_at, f"{sub_indent}{subsection}:")
        lines.insert(insert_at + 1, f"{sub_indent}  {key}: {raw_value}")
        return "\n".join(lines) + "\n"

    if sub_empty_braces:
        lines[sub_idx] = f"{sub_indent}{subsection}:" + (f" {sub_comment}" if sub_comment else "")

    sub_end = sec_end
    sub_indent_len = len(sub_indent)
    for idx in range(sub_idx + 1, sec_end):
        line = lines[idx]
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        leading_len = len(line) - len(line.lstrip(" "))
        if leading_len <= sub_indent_len:
            sub_end = idx
            break

    key_indent = sub_indent + "  "
    for idx in range(sub_idx + 1, sub_end):
        line = lines[idx]
        if line.strip() and not line.lstrip().startswith("#"):
            leading = re.match(r"^(\s+)", line)
            if leading:
                key_indent = leading.group(1)
            break

    key_re = re.compile(rf"^{re.escape(key_indent)}{re.escape(key)}\s*:\s*(.*)$")
    for idx in range(sub_idx + 1, sub_end):
        match = key_re.match(lines[idx])
        if match:
            comment = _extract_yaml_inline_comment(match.group(1))
            lines[idx] = f"{key_indent}{key}: {raw_value}{comment}"
            return "\n".join(lines) + "\n"

    insert_at = sub_end
    while insert_at > sub_idx + 1 and not lines[insert_at - 1].strip():
        insert_at -= 1
    lines.insert(insert_at, f"{key_indent}{key}: {raw_value}")
    return "\n".join(lines) + "\n"


def update_yaml_config_text(
    text: str, updates: dict[tuple[str, ...], Any]
) -> str:
    """Update top-level or one-level-nested YAML scalar values while preserving comments."""
    result = text
    for path, value in updates.items():
        formatted = _format_yaml_scalar(value)
        if len(path) == 2:
            section, key = path
            result = _set_yaml_scalar(result, section, key, formatted)
        elif len(path) == 3:
            section, subsection, key = path
            result = _set_yaml_nested_scalar(result, section, subsection, key, formatted)
        else:
            raise ValueError(f"Unsupported YAML update path depth: {path!r}")
    return result


def update_yaml_config_file(
    path: str | Path,
    updates: dict[tuple[str, ...], Any],
    *,
    seed_from: str | Path | None = None,
) -> Path:
    target = Path(path)
    with _YAML_WRITE_LOCK:
        if target.exists():
            text = target.read_text(encoding="utf-8")
        elif seed_from is not None and Path(seed_from).exists():
            text = Path(seed_from).read_text(encoding="utf-8")
        else:
            text = ""
        updated = update_yaml_config_text(text, updates)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=target.parent,
                prefix=f".{target.name}.",
                suffix=".tmp",
                delete=False,
            ) as fh:
                fh.write(updated)
                tmp_path = fh.name
            os.replace(tmp_path, target)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
    return target
