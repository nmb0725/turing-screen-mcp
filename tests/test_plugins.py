"""Tests for the in-process plugin framework, PixelCatPlugin, DeskConsolePlugin, and /settings UI."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from turing_screen.app import DisplayRuntime
from turing_screen.plugins import (
    DeskConsolePlugin,
    PixelCatPlugin,
    PluginHostContext,
    PluginManager,
    PluginStatus,
    RuntimePlugin,
)
from turing_screen.preview import create_app
from turing_screen.renderer.config import (
    AppConfig,
    load_config,
    update_yaml_config_text,
)
from turing_screen.state import MediaPlaybackState
from turing_screen.voice.xiaoai import XiaoaiSpeakerConfig


def _make_runtime(
    tmp_path: Path,
    yaml_text: str,
    *,
    enable_mqtt: bool = False,
    enable_ha_api: bool = False,
    enable_desk_console: bool = True,
) -> tuple[DisplayRuntime, Path]:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml_text, encoding="utf-8")
    cfg = load_config(cfg_path)
    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=enable_mqtt,
        enable_ha_api=enable_ha_api,
        enable_media=False,
        enable_ai_hud=False,
        enable_codex_hud=False,
        enable_dsh_hud=False,
        enable_ha_voice=False,
        enable_desk_console=enable_desk_console,
        enable_sleep_sync=False,
    )
    return rt, cfg_path


def _dummy_host(cfg: AppConfig | None = None) -> PluginHostContext:
    return PluginHostContext(
        config=cfg or AppConfig(),
        get_ai_context=lambda: None,
        get_codex_context=lambda: None,
        get_dsh_context=lambda: None,
        get_system_metrics=lambda: None,
        get_media_state=lambda: None,
        is_mqtt_enabled=lambda: False,
        is_mqtt_connected=lambda: False,
        publish_mqtt=lambda _t, _p, _q=0, _r=False: False,
        is_ha_api_enabled=lambda: False,
        is_ha_api_configured=lambda: False,
        fetch_ha_states=None,
        fetch_ha_camera=None,
        is_host_mic_busy=lambda: False,
        stop_host_playback=lambda: False,
        get_host_xiaoai_cfg=lambda: XiaoaiSpeakerConfig(),
        wake_loop=lambda: None,
    )


class _BrokenPlugin(RuntimePlugin):
    plugin_id = "broken"
    name = "Broken"

    def on_start(self) -> None:
        raise RuntimeError("boom start")

    def on_tick(self, now_mono: float) -> None:
        raise RuntimeError("boom tick")

    def on_host_sleep(self, now_mono: float) -> None:
        raise RuntimeError("boom sleep")

    def on_stop(self) -> None:
        raise RuntimeError("boom stop")

    def get_status(self) -> PluginStatus:
        return PluginStatus(state="running", label="运行中", tone="ok")


def test_plugin_manager_isolates_failures() -> None:
    pm = PluginManager(_dummy_host())
    pm.register(_BrokenPlugin())
    pm.start_all()
    pm.tick_all(1.0)
    pm.on_host_sleep(2.0)
    pm.stop_all()

    desc = pm.describe_all()
    assert len(desc) == 1
    assert desc[0]["status"]["state"] == "start_failed"
    assert "boom start" in desc[0]["status"]["detail"]


def test_nested_yaml_update_creates_and_preserves_comments() -> None:
    base = """display:
  brightness: 30  # keep

plugins: {}  # empty plugins
"""
    updated = update_yaml_config_text(
        base,
        {
            ("plugins", "pixel_cat", "enabled"): True,
            ("plugins", "pixel_cat", "event_topic"): "pixel_cat/custom",
            ("plugins", "other_plugin", "enabled"): False,
        },
    )
    assert "plugins: {}" not in updated
    assert "# empty plugins" in updated
    assert "  pixel_cat:\n" in updated
    assert "    enabled: true\n" in updated
    assert '    event_topic: "pixel_cat/custom"\n' in updated
    assert "  other_plugin:\n" in updated
    assert "    enabled: false\n" in updated

    updated2 = update_yaml_config_text(
        updated,
        {("plugins", "pixel_cat", "min_publish_gap_sec"): 2.5},
    )
    assert "    min_publish_gap_sec: 2.5\n" in updated2
    assert "    enabled: false\n" in updated2


def test_config_merges_legacy_pixel_cat_and_plugins_section(tmp_path: Path) -> None:
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(
        """pixel_cat_bridge:
  enabled: false
  event_topic: "legacy/cat"
  cpu_threshold_percent: 90

plugins:
  pixel_cat:
    enabled: true
    refresh_interval_sec: 20

desk_console:
  xiaoai_enabled: true
  xiaoai_label: "客厅小爱"
  xiaoai_play_notify_entity_id: "notify.room_play"
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    assert cfg.pixel_cat_bridge.enabled is True
    assert cfg.pixel_cat_bridge.event_topic == "legacy/cat"
    assert cfg.pixel_cat_bridge.cpu_threshold_percent == 90.0
    assert cfg.pixel_cat_bridge.refresh_interval_sec == 20.0
    # Backward-compatible xiaoai fallback resolves inside load_config into ha_voice.
    assert cfg.ha_voice.xiaoai_enabled is True
    assert cfg.ha_voice.xiaoai_label == "客厅小爱"
    assert cfg.ha_voice.xiaoai_play_notify_entity_id == "notify.room_play"


def test_pixel_cat_plugin_status_warnings_and_persistence(tmp_path: Path) -> None:
    rt, cfg_path = _make_runtime(
        tmp_path,
        """mqtt:
  enabled: false
plugins:
  pixel_cat:
    enabled: false
    event_topic: "pixel_cat/event"
""",
    )
    client = TestClient(create_app(rt, manage_lifecycle=False))
    plugin = rt.get_plugin_manager().get("pixel_cat")
    assert isinstance(plugin, PixelCatPlugin)
    assert plugin.get_status().state == "disabled"

    # Offline enable allowed when MQTT is disabled; persists under plugins.pixel_cat.
    res = client.post(
        "/api/settings",
        json={
            "plugins": {
                "pixel_cat": {
                    "enabled": True,
                    "event_topic": "my/cat",
                    "ai_enabled": False,
                    "system_enabled": False,
                    "media_enabled": False,
                    "lock_enabled": False,
                    "work_min": 45,
                    "min_publish_gap_sec": 0.5,
                    "refresh_interval_sec": 20,
                }
            }
        },
    )
    assert res.status_code == 200
    body = res.json()
    pdesc = next(p for p in body["plugins"] if p["id"] == "pixel_cat")
    assert pdesc["status"]["state"] == "mqtt_disabled"
    assert pdesc["warnings"] == ["未选择事件源"]
    assert pdesc["settings"]["min_publish_gap_sec"] == 0.5
    assert pdesc["settings"]["refresh_interval_sec"] == 20

    reloaded = load_config(cfg_path)
    assert reloaded.pixel_cat_bridge.enabled is True
    restored = PixelCatPlugin()
    restored.attach(_dummy_host(reloaded))
    assert restored.get_settings()["work_min"] == 45
    assert restored.get_settings()["lock_enabled"] is False
    assert reloaded.pixel_cat_bridge.event_topic == "my/cat"
    assert reloaded.pixel_cat_bridge.min_publish_gap_sec == 0.5
    assert reloaded.pixel_cat_bridge.refresh_interval_sec == 20.0

    # Invalid range returns 422 with structured plugin error and does not mutate config.
    bad = client.post(
        "/api/settings",
        json={"plugins": {"pixel_cat": {"cpu_threshold_percent": 5}}},
    )
    assert bad.status_code == 422
    assert bad.json()["detail"]["plugin_id"] == "pixel_cat"
    assert bad.json()["detail"]["field"] == "cpu_threshold_percent"

    bad_topic = client.post(
        "/api/settings",
        json={"plugins": {"pixel_cat": {"event_topic": "   "}}},
    )
    assert bad_topic.status_code == 422


def test_pixel_cat_plugin_live_mqtt_status_last_activity_and_disable_clear(tmp_path: Path) -> None:
    sent: list[tuple[str, str]] = []
    connected = {"ok": False}

    class _FakeMqtt:
        def is_connected(self) -> bool:
            return connected["ok"]

        def publish_raw(self, topic: str, payload: str, *, qos: int = 0, retain: bool = False) -> bool:
            if not connected["ok"]:
                return False
            sent.append((topic, payload))
            return True

    rt, _ = _make_runtime(
        tmp_path,
        """mqtt:
  enabled: true
plugins:
  pixel_cat:
    enabled: true
    event_topic: "pixel_cat/event"
""",
        enable_mqtt=True,
    )
    rt._mqtt_bridge = _FakeMqtt()
    plugin = rt.get_plugin_manager().get("pixel_cat")
    assert isinstance(plugin, PixelCatPlugin)
    assert plugin.get_status().state == "mqtt_disconnected"
    assert plugin.get_status().last_activity == ""

    connected["ok"] = True
    assert plugin.get_status().state == "running"

    rt.state.set_media(MediaPlaybackState(is_playing=True))
    rt.get_plugin_manager().tick_all(10.0)
    assert sent == [("pixel_cat/event", "mac:music")]
    st = plugin.get_status()
    assert st.last_activity == "mac:music"
    assert st.last_activity_at is not None

    # Only release the Mac lease.
    plugin.apply_settings({"enabled": False})
    assert sent[-1] == ("pixel_cat/event", "mac:clear")
    assert plugin.get_status().state == "disabled"


def test_desk_console_plugin_routes_aliases_and_settings_html(tmp_path: Path) -> None:
    rt, cfg_path = _make_runtime(
        tmp_path,
        """ha_api:
  enabled: false
desk_console:
  enabled: true
  orca_enabled: false
""",
        enable_desk_console=True,
    )
    client = TestClient(create_app(rt, manage_lifecycle=False))
    desk_plugin = rt.get_plugin_manager().get("desk_console")
    assert isinstance(desk_plugin, DeskConsolePlugin)

    assert client.get("/api/desk/health").status_code == 200
    assert client.get("/api/plugins/status").status_code == 200
    status_map = client.get("/api/plugins/status").json()["plugins"]
    assert status_map["desk_console"]["status"]["state"] == "ha_unconfigured"
    assert status_map["pixel_cat"]["status"]["state"] == "disabled"

    # Toggle via plugins.desk_console and confirm legacy payload mirrors it.
    r1 = client.post(
        "/api/settings",
        json={"plugins": {"desk_console": {"enabled": False, "orca_enabled": True}}},
    )
    assert r1.status_code == 200
    assert r1.json()["settings"]["desk_console_enabled"] is False
    assert r1.json()["settings"]["desk_console_orca_enabled"] is True
    assert client.get("/desk").status_code == 404
    assert load_config(cfg_path).desk_console.enabled is False

    # Re-enable via legacy keys.
    r2 = client.post("/api/settings", json={"desk_console_enabled": True})
    assert r2.status_code == 200
    assert client.get("/api/desk/health").status_code == 200

    # Verify /settings HTML contains all 4 categories, legacy 28 opt-* IDs, 11 pixel_cat IDs, and classic option.
    html = client.get("/settings").text
    for cat_id in ("panel-automation", "panel-display", "panel-voice", "panel-plugins"):
        assert f'id="{cat_id}"' in html
    assert '<option value="classic">经典</option>' in html
    legacy_ids = (
        "media_auto_switch",
        "media_return_delay_sec",
        "camera_auto_overlay",
        "camera_overlay_duration_sec",
        "ai_hud_auto_switch",
        "ai_hud_idle_return_sec",
        "ai_hud_enabled",
        "codex_hud_enabled",
        "codex_hud_bot_mode",
        "dsh_hud_enabled",
        "dsh_hud_bot_mode",
        "ai_hud_auto_show_trends",
        "ai_hud_auto_trends_duration_sec",
        "stream_auto_wake",
        "theme_mode",
        "light_hour",
        "dark_hour",
        "brightness",
        "notice_duration_sec",
        "to_black_patch",
        "ipad_enabled",
        "ha_voice_enabled",
        "ha_voice_output_mode",
        "ha_voice_auto_overlay",
        "ha_voice_reply_duration_sec",
        "ha_voice_allow_lan",
    )
    for key in legacy_ids:
        assert f'id="opt-{key}"' in html, f"missing opt-{key}"
    # Desk & PixelCat plugin fields are emitted in INITIAL_PLUGINS schema with exact legacy keys.
    assert '"legacy_setting_key": "desk_console_enabled"' in html
    assert '"legacy_setting_key": "desk_console_orca_enabled"' in html
    for pkey in (
        "enabled",
        "event_topic",
        "ai_enabled",
        "system_enabled",
        "media_enabled",
        "cpu_threshold_percent",
        "cpu_sustain_sec",
        "download_threshold_kbps",
        "download_sustain_sec",
        "refresh_interval_sec",
        "min_publish_gap_sec",
    ):
        assert f'"key": "{pkey}"' in html, f"missing pixel_cat schema key {pkey}"
    # Top index nav also dynamically includes plugin nav link.
    assert 'href="/desk"' in client.get("/").text


def test_pixel_cat_panel_scoped_events(tmp_path):
    rt, _ = _make_runtime(tmp_path, "plugins:\n  pixel_cat:\n    enabled: true\n")
    client = TestClient(create_app(rt, manage_lifecycle=False))
    plugin = rt.get_plugin_manager().get("pixel_cat")
    host = plugin.host
    sent = []
    assert client.get("/pixel-cat").status_code == 200
    assert client.get("/api/pixel-cat").json()["state"] == "mqtt_disabled"
    headers = {"X-Pixel-Cat": "test"}
    assert client.post("/api/pixel-cat/think", headers=headers).status_code == 409
    host.is_mqtt_enabled = host.is_mqtt_connected = lambda: True
    host.publish_mqtt = lambda *args: sent.append(args) or True
    assert client.post("/api/pixel-cat/clear", headers=headers).status_code == 400
    assert client.post("/api/pixel-cat/think").status_code == 400
    assert client.post("/api/pixel-cat/confirm", headers=headers).status_code == 200
    assert sent == [("pixel_cat/event", "confirm", 0, False)]
    plugin.apply_settings({"manual_meeting": True})
    assert client.post("/api/pixel-cat/meow_test", headers=headers).status_code == 409


def test_pixel_cat_presence_saved_and_sampled(tmp_path):
    rt, path = _make_runtime(tmp_path, "plugins:\n  pixel_cat:\n    enabled: true\n")
    client = TestClient(create_app(rt, manage_lifecycle=False))
    body = {"plugins": {"pixel_cat": {"presence_entity": "sensor.invalid"}}}
    assert client.post("/api/settings", json=body).status_code == 422
    body["plugins"]["pixel_cat"].update(presence_entity="binary_sensor.office",work_enabled=True)
    assert client.post("/api/settings", json=body).status_code == 200
    plugin = PixelCatPlugin()
    host = _dummy_host(load_config(path))
    host.is_ha_api_enabled = host.is_ha_api_configured = lambda: True
    host.fetch_ha_states = lambda: [{"entity_id":"binary_sensor.office","state":"off"}]
    plugin.attach(host)
    try:
        assert plugin.get_settings()["presence_entity"] == "binary_sensor.office"
        plugin._sample(100,plugin.bridge.options)
        plugin._presence_future.result(timeout=5)
        assert plugin._sample(101,plugin.bridge.options).present is False
        plugin.apply_settings({"presence_entity": "disabled"})
        assert plugin._sample(102,plugin.bridge.options).present is None
    finally:
        plugin.on_stop()
