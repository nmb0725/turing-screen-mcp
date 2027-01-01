"""Tests for persisted runtime settings and their live application."""

from __future__ import annotations

import io
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
from PIL import Image

from turing_screen.app import DisplayRuntime
from turing_screen.preview import create_app
from turing_screen.renderer.config import (
    DEFAULT_CONFIG_PATH,
    load_config,
    update_yaml_config_file,
    update_yaml_config_text,
)


_BASE_CONFIG = """display:
  port: auto
  transport: auto  # transport comment
  orientation: reverse_landscape
  brightness: 25  # keep brightness comment
  mirror: false
  invert: false
  refresh_interval_sec: 30.0
  auto_rotate: false
  rotate_interval_sec: 15.0

media:
  enabled: true
  auto_switch: true
  poll_interval_sec: 4.0
  return_delay_sec: 15.0

ai_hud:
  enabled: true
  auto_switch: true
  poll_interval_sec: 3.0
  idle_return_sec: 90.0

pages:
  - id: desk_home
    title: "桌面主屏"
    type: desk_home
"""


def test_update_yaml_text_preserves_comments_and_adds_sections():
    updated = update_yaml_config_text(
        _BASE_CONFIG,
        {
            ("display", "brightness"): 42,
            ("display", "to_black_patch"): True,
            ("display", "streamdeck_auto_wake"): False,
            ("display", "ipad_enabled"): True,
            ("media", "auto_switch"): False,
            ("media", "return_delay_sec"): 25.0,
            ("ai_hud", "auto_switch"): True,
            ("ai_hud", "idle_return_sec"): 120.0,
            ("camera", "auto_overlay"): False,
            ("camera", "duration_sec"): 35.0,
            ("notice", "duration_sec"): 18.0,
        },
    )
    assert "# keep brightness comment" in updated
    assert "# transport comment" in updated
    assert "brightness: 42" in updated
    assert "to_black_patch: true" in updated
    assert "streamdeck_auto_wake: false" in updated
    assert "camera:" in updated
    assert "auto_overlay: false" in updated
    assert "notice:" in updated
    assert "duration_sec: 18.0" in updated


def test_settings_api_persists_and_applies_live(tmp_path):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(_BASE_CONFIG, encoding="utf-8")
    cfg = load_config(cfg_path)
    runtime = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_sleep_sync=False,
    )
    app = create_app(runtime, manage_lifecycle=False)
    client = TestClient(app)

    initial = client.get("/api/settings").json()["settings"]
    assert initial == {
        "theme_mode": "classic",
        "light_hour": 6,
        "dark_hour": 19,
        "stream_auto_wake": True,
        "to_black_patch": True,
        "brightness": 25,
        "ipad_enabled": True,
        "media_auto_switch": True,
        "media_return_delay_sec": 15,
        "camera_auto_overlay": True,
        "camera_overlay_duration_sec": 20,
        "ai_hud_enabled": True,
        "ai_hud_auto_switch": True,
        "ai_hud_idle_return_sec": 90,
        "ai_hud_auto_show_trends": True,
        "ai_hud_auto_trends_duration_sec": 10,
        "codex_hud_enabled": False,
        "codex_hud_auto_switch": True,
        "codex_hud_idle_return_sec": 20,
        "codex_hud_bot_mode": "deprioritize",
        "dsh_hud_enabled": False,
        "dsh_hud_auto_switch": True,
        "dsh_hud_idle_return_sec": 20,
        "dsh_hud_bot_mode": "deprioritize",
        "ha_voice_enabled": False,
        "ha_voice_mac_play": True,
        "ha_voice_output_mode": "mac",
        "ha_voice_auto_overlay": True,
        "ha_voice_allow_lan": False,
        "ha_voice_reply_duration_sec": 15,
        "desk_console_enabled": True,
        "desk_console_orca_enabled": False,
        "notice_duration_sec": 10,
    }

    resp = client.post(
        "/api/settings",
        json={
            "stream_auto_wake": False,
            "to_black_patch": False,
            "brightness": 42,
            "ipad_enabled": False,
            "media_auto_switch": False,
            "media_return_delay_sec": 25,
            "camera_auto_overlay": False,
            "camera_overlay_duration_sec": 35,
            "ai_hud_auto_switch": False,
            "ai_hud_idle_return_sec": 120,
            "ai_hud_auto_show_trends": False,
            "ai_hud_auto_trends_duration_sec": 15,
            "desk_console_enabled": False,
            "desk_console_orca_enabled": True,
            "notice_duration_sec": 18,
        },
    )
    assert resp.status_code == 200
    saved = resp.json()["settings"]
    assert saved["brightness"] == 42
    assert saved["to_black_patch"] is False
    assert saved["media_auto_switch"] is False
    assert saved["camera_overlay_duration_sec"] == 35
    assert saved["ai_hud_auto_show_trends"] is False
    assert saved["ai_hud_auto_trends_duration_sec"] == 15
    assert saved["desk_console_enabled"] is False
    assert saved["desk_console_orca_enabled"] is True
    assert saved["notice_duration_sec"] == 18

    # Live runtime config + current brightness applied
    assert runtime.config.display.brightness == 42
    assert runtime.config.display.to_black_patch is False
    assert runtime.config.display.streamdeck_auto_wake is False
    assert runtime.config.display.ipad_enabled is False
    assert runtime.config.media.return_delay_sec == 25.0
    assert runtime.config.camera.duration_sec == 35.0
    assert runtime.config.ai_hud.idle_return_sec == 120.0
    assert runtime.config.ai_hud.auto_show_trends is False
    assert runtime.config.ai_hud.auto_trends_duration_sec == 15.0
    assert runtime.config.notice.duration_sec == 18.0
    assert runtime.state.brightness == 42

    # Persisted to YAML and reloadable
    assert "# keep brightness comment" in cfg_path.read_text(encoding="utf-8")
    reloaded = load_config(cfg_path)
    assert reloaded.display.brightness == 42
    assert reloaded.display.to_black_patch is False
    assert reloaded.display.streamdeck_auto_wake is False
    assert reloaded.display.ipad_enabled is False
    assert reloaded.media.auto_switch is False
    assert reloaded.media.return_delay_sec == 25.0
    assert reloaded.camera.auto_overlay is False
    assert reloaded.camera.duration_sec == 35.0
    assert reloaded.ai_hud.auto_switch is False
    assert reloaded.ai_hud.idle_return_sec == 120.0
    assert reloaded.ai_hud.auto_show_trends is False
    assert reloaded.ai_hud.auto_trends_duration_sec == 15.0
    assert reloaded.notice.duration_sec == 18.0

    # iPad page toggle takes effect immediately
    assert client.get("/ipad").status_code == 404

    resp_toggle = client.post(
        "/api/settings",
        json={"ai_hud_enabled": False, "dsh_hud_enabled": True, "dsh_hud_bot_mode": "ignore"},
    )
    assert resp_toggle.status_code == 200
    assert resp_toggle.json()["settings"]["ai_hud_enabled"] is False
    assert resp_toggle.json()["settings"]["dsh_hud_enabled"] is True
    assert resp_toggle.json()["settings"]["dsh_hud_bot_mode"] == "ignore"
    reloaded_toggles = load_config(cfg_path)
    assert reloaded_toggles.ai_hud.enabled is False
    assert reloaded_toggles.dsh_hud.enabled is True
    assert reloaded_toggles.dsh_hud.bot_mode == "ignore"
    assert client.post(
        "/api/settings",
        json={"ai_hud_enabled": True, "dsh_hud_enabled": False, "dsh_hud_bot_mode": "deprioritize"},
    ).status_code == 200
    assert load_config(cfg_path).ai_hud.enabled is True
    assert load_config(cfg_path).dsh_hud.bot_mode == "deprioritize"
    assert client.post("/api/settings", json={"dsh_hud_bot_mode": "invalid"}).status_code == 422

    resp_cdx = client.post(
        "/api/settings",
        json={"codex_hud_enabled": True, "codex_hud_bot_mode": "ignore"},
    )
    assert resp_cdx.status_code == 200
    assert resp_cdx.json()["settings"]["codex_hud_enabled"] is True
    assert resp_cdx.json()["settings"]["codex_hud_bot_mode"] == "ignore"
    assert load_config(cfg_path).codex_hud.enabled is True
    assert load_config(cfg_path).codex_hud.bot_mode == "ignore"
    assert client.post("/api/settings", json={"codex_hud_bot_mode": "invalid"}).status_code == 422

    resp_voice = client.post(
        "/api/settings",
        json={
            "ha_voice_enabled": True,
            "ha_voice_mac_play": False,
            "ha_voice_auto_overlay": False,
            "ha_voice_allow_lan": True,
            "ha_voice_reply_duration_sec": 25,
        },
    )
    assert resp_voice.status_code == 200
    voice_saved = resp_voice.json()["settings"]
    assert voice_saved["ha_voice_enabled"] is True
    assert voice_saved["ha_voice_mac_play"] is False
    assert voice_saved["ha_voice_output_mode"] == "off"
    assert voice_saved["ha_voice_auto_overlay"] is False
    assert voice_saved["ha_voice_allow_lan"] is True
    assert voice_saved["ha_voice_reply_duration_sec"] == 25
    reloaded_voice = load_config(cfg_path)
    assert reloaded_voice.ha_voice.enabled is True
    assert reloaded_voice.ha_voice.mac_play is False
    assert reloaded_voice.ha_voice.output_mode == "off"
    assert reloaded_voice.ha_voice.auto_overlay is False
    assert reloaded_voice.ha_voice.allow_lan is True
    assert reloaded_voice.ha_voice.reply_duration_sec == 25.0
    resp_xiaoai_mode = client.post("/api/settings", json={"ha_voice_output_mode": "xiaoai"})
    assert resp_xiaoai_mode.status_code == 200
    assert resp_xiaoai_mode.json()["settings"]["ha_voice_output_mode"] == "xiaoai"
    assert resp_xiaoai_mode.json()["settings"]["ha_voice_mac_play"] is False
    assert load_config(cfg_path).ha_voice.output_mode == "xiaoai"
    assert load_config(cfg_path).ha_voice.mac_play is False
    assert client.post("/api/settings", json={"ha_voice_output_mode": "invalid"}).status_code == 422
    assert client.post("/api/settings", json={"ha_voice_reply_duration_sec": 1}).status_code == 422

    # Notice default duration comes from config
    runtime.show_notice("提醒", "测试内容")
    overlay = runtime.state.get_active_overlay()
    assert overlay is not None and overlay.duration_sec == 18.0
    runtime.clear_overlay()

    # Automatic camera overlay respects the toggle and configured duration
    runtime.config.camera.auto_overlay = False
    res_disabled = runtime.show_ha_camera_snapshot(
        entity_id="camera.front_door_n1", async_fetch=False, automatic=True
    )
    assert res_disabled["action"] == "disabled"
    assert runtime.state.get_active_overlay() is None

    buf = io.BytesIO()
    Image.new("RGB", (64, 36), (20, 80, 140)).save(buf, format="JPEG")
    mock_collector = MagicMock()
    mock_collector.fetch_camera_snapshot.return_value = buf.getvalue()
    runtime._ha_collector = mock_collector

    runtime.config.camera.auto_overlay = True
    res_shown = runtime.show_ha_camera_snapshot(
        entity_id="camera.front_door_n1",
        duration_sec=99.0,
        async_fetch=False,
        automatic=True,
    )
    assert res_shown["action"] == "shown"
    remaining = runtime.state.get_overlay_remaining_sec()
    assert remaining is not None and 30.0 < remaining <= 36.0


def test_update_yaml_edge_cases_and_seed_from(tmp_path):
    edge_yaml = """display:
  brightness: 25  # keep "outer" # comment
  nested:
    brightness: 99
    keep_me: "value # inside quotes"

camera: {}  # empty map
"""
    updated = update_yaml_config_text(
        edge_yaml,
        {
            ("display", "brightness"): 60,
            ("display", "keep_me"): "abc # still quoted",
            ("camera", "auto_overlay"): False,
        },
    )
    assert "  brightness: 60  # keep \"outer\" # comment" in updated
    # Nested subkey with the same name must stay untouched
    assert "    brightness: 99" in updated
    assert "camera:" in updated and "camera: {}" not in updated
    assert "  auto_overlay: false" in updated
    assert "# empty map" in updated

    # First-time bootstrap from default_pages.yaml keeps orientation, pages, theme, refresh_interval_sec
    new_cfg = tmp_path / "config.yaml"
    update_yaml_config_file(
        new_cfg,
        {("display", "brightness"): 33},
        seed_from=DEFAULT_CONFIG_PATH,
    )
    loaded = load_config(new_cfg)
    assert loaded.display.brightness == 33
    assert loaded.display.orientation.name == "REVERSE_LANDSCAPE"
    assert loaded.display.refresh_interval_sec >= 1.0
    assert any(p.id == "desk_home" for p in loaded.pages)


def test_settings_live_wake_and_screen_off_brightness_guard(tmp_path):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(_BASE_CONFIG, encoding="utf-8")
    cfg = load_config(cfg_path)
    runtime = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_sleep_sync=False,
    )
    mock_screen = MagicMock()
    runtime._screen = mock_screen
    runtime.state.hardware_connected = True
    runtime.set_power(False)
    mock_screen.reset_mock()

    app = create_app(runtime, manage_lifecycle=False)
    client = TestClient(app)
    runtime._wake_event.clear()

    resp = client.post(
        "/api/settings",
        json={"brightness": 55, "media_auto_switch": False, "ai_hud_auto_switch": False},
    )
    assert resp.status_code == 200
    assert runtime.state.brightness == 55
    assert runtime.state.screen_on is False
    # Screen is OFF: hardware brightness / present must NOT be triggered
    mock_screen.set_brightness.assert_not_called()
    mock_screen.present.assert_not_called()
    assert runtime._wake_event.is_set() is True


def test_appearance_settings_persist_and_change_frame_once(tmp_path, monkeypatch):
    from turing_screen.renderer import appearance

    monkeypatch.setattr(appearance, "_mac_appearance", lambda: "dark")
    path = tmp_path / "config.yaml"
    path.write_text(_BASE_CONFIG, encoding="utf-8")
    runtime = DisplayRuntime(
        config=load_config(path), enable_hardware=False, enable_mqtt=False,
        enable_ha_api=False, enable_media=False, enable_sleep_sync=False,
    )
    client = TestClient(create_app(runtime, manage_lifecycle=False))
    html = client.get("/settings").text
    for key in ("theme_mode", "light_hour", "dark_hour"):
        assert f'id="opt-{key}"' in html
    runtime._screen = MagicMock()
    runtime.state.hardware_connected = True
    frames = []
    def enqueue(img, *, force_full):
        frames.append((img.getpixel((0, 0)), force_full))
        return True

    monkeypatch.setattr(runtime, "_enqueue_latest_frame", enqueue)
    runtime.render_once(sample_system=False)
    for mode in ("light", "classic", "auto", "system", "dark"):
        payload = {"theme_mode": mode, "light_hour": 7, "dark_hour": 21}
        assert client.post("/api/settings", json=payload).status_code == 200
        display = load_config(path).display
        assert (display.theme_mode, display.light_hour, display.dark_hour) == (mode, 7, 21)
        assert "# keep brightness comment" in path.read_text()
    assert frames[1] == ((255, 247, 232), True)
    assert frames[-1] == ((8, 24, 41), False)
    runtime.config.display.theme_mode = "light"
    runtime.render_once(sample_system=False, push_hardware=False)
    runtime.render_once(sample_system=False)
    assert frames[-1][1] is True
    for invalid in ({"theme_mode": "unknown"}, {"light_hour": -1}, {"dark_hour": 24}):
        assert client.post("/api/settings", json=invalid).status_code == 422


def test_appearance_boundaries_and_cached_system_fallback(monkeypatch):
    from datetime import datetime
    from turing_screen.renderer import appearance
    from turing_screen.renderer.config import DisplayConfig

    cfg = DisplayConfig(theme_mode="auto", light_hour=22, dark_hour=7)
    resolver = appearance.Appearance()

    def at(hour):
        return resolver.resolve(cfg, datetime(2026, 1, 1, hour))

    assert [at(h) for h in (21, 22, 0, 6, 7)] == ["dark", "light", "light", "light", "dark"]
    cfg.light_hour = cfg.dark_hour = 8
    assert [at(h) for h in (5, 6, 18, 19)] == ["dark", "light", "light", "dark"]
    cfg.theme_mode = "system"
    read = MagicMock(side_effect=["dark", None, "light"])
    monkeypatch.setattr(appearance, "_mac_appearance", read)
    clock = MagicMock(return_value=100)
    monkeypatch.setattr(appearance, "time", MagicMock(monotonic=clock))
    assert at(12) == at(13) == "dark"
    read.assert_called_once()
    clock.return_value = 131
    assert at(12) == "light" and at(23) == "dark"
    clock.return_value = 162
    assert at(23) == "light"


def test_classic_default_and_round_trip_preserve_cache_and_settings(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(_BASE_CONFIG, encoding="utf-8")
    runtime = DisplayRuntime(
        config=load_config(path), enable_hardware=False, enable_mqtt=False,
        enable_ha_api=False, enable_media=False, enable_sleep_sync=False,
    )
    client = TestClient(create_app(runtime, manage_lifecycle=False))
    assert runtime.config.display.theme_mode == "classic"
    assert 'value="classic">经典' in client.get("/settings").text
    from datetime import datetime
    now = datetime(2026, 12, 20, 18, 40)
    def render():
        return runtime.render_once(push_hardware=False, sample_system=False, now=now).tobytes()

    original = render()
    seq = runtime.get_frame_seq()
    assert render() == original and runtime.get_frame_seq() == seq
    for mode in ("light", "dark", "classic"):
        assert client.post("/api/settings", json={"theme_mode": mode}).status_code == 200
        assert load_config(path).display.theme_mode == mode
        assert (render() == original) == (mode == "classic")
    assert runtime.config.display.brightness == 25
    assert runtime.get_frame_seq() >= seq + 3
