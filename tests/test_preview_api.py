"""Tests for the FastAPI browser virtual screen preview and public HTTP API endpoints."""

import base64
import io
import json
import threading
import time
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
from PIL import Image

from turing_screen.app import DisplayRuntime
from turing_screen.driver import PresentStats
from turing_screen.preview import create_app
from turing_screen.renderer.config import DEFAULT_CONFIG_PATH, load_config
from turing_screen.state import ChartSeries, MediaPlaybackState


def test_virtual_preview_and_public_api_endpoints():
    runtime = DisplayRuntime(
        config=load_config(DEFAULT_CONFIG_PATH),
        enable_hardware=False,
        enable_media=False,
    )
    app = create_app(runtime, manage_lifecycle=False)
    client = TestClient(app)

    resp_home = client.get("/")
    assert resp_home.status_code == 200
    assert "虚拟屏预览" in resp_home.text

    resp_settings = client.get("/settings")
    assert resp_settings.status_code == 200
    assert "功能设置" in resp_settings.text
    assert "音乐播放自动插屏" in resp_settings.text
    assert "摄像头自动插屏" in resp_settings.text
    assert "AI HUD 自动插屏" in resp_settings.text
    assert "iPad 页面功能" in resp_settings.text
    assert "息屏硬件快清" in resp_settings.text
    assert "系统通知默认时长" in resp_settings.text

    resp_png = client.get("/preview/frame.png")
    assert resp_png.status_code == 200
    assert resp_png.headers["content-type"] == "image/png"
    im = Image.open(io.BytesIO(resp_png.content))
    assert im.size == (480, 320)

    resp_status = client.get("/api/status")
    assert resp_status.status_code == 200
    st = resp_status.json()
    assert st["active_page_id"] == "desk_home"
    assert st["hardware_connected"] is False

    assert client.post("/preview/page", json={"page_id": "event_feed"}).json()["active_page_id"] == "event_feed"
    assert client.post("/preview/brightness", json={"brightness": 55}).json()["brightness"] == 55
    assert client.post("/preview/power", json={"on": False}).json()["screen_on"] is False
    assert client.post("/preview/power", json={"on": True}).json()["screen_on"] is True

    # /api/sensor
    assert client.post("/api/sensor", json={"key": "living_temp", "value": "26.1"}).status_code == 200
    assert client.get("/api/status").json()["sensors"]["living_temp"] == "26.1"

    # /api/notify
    assert client.post(
        "/api/notify",
        json={"title": "门铃", "body": "快递到了", "level": "info", "duration_sec": 5},
    ).status_code == 200
    assert client.get("/api/status").json()["overlay_type"] == "notice"

    # /api/card
    assert client.post(
        "/api/card",
        json={
            "title": "AI 卡片",
            "items": [{"label": "CPU", "value": "12", "unit": "%"}],
            "chart_values": [10, 20, 15],
            "footer": "test",
            "duration_sec": 5,
        },
    ).status_code == 200
    assert client.get("/api/status").json()["overlay_type"] == "card"

    # /api/image (multipart upload)
    img_buf = io.BytesIO()
    Image.new("RGB", (64, 64), (10, 150, 220)).save(img_buf, format="PNG")
    raw_png = img_buf.getvalue()
    assert client.post(
        "/api/image",
        files={"file": ("snap.png", raw_png, "image/png")},
        data={"caption": "抓拍", "duration_sec": "5"},
    ).status_code == 200
    assert client.get("/api/status").json()["overlay_type"] == "image"

    # /api/image/base64 + /api/control
    b64 = base64.b64encode(raw_png).decode("ascii")
    assert client.post("/api/image/base64", json={"image_base64": b64, "caption": "b64"}).status_code == 200
    assert (
        client.post(
            "/api/image/base64",
            json={"image_base64": b64, "caption": "", "duration_sec": 15, "fit": "cover"},
        ).status_code
        == 200
    )
    ov_b64 = runtime.state.get_active_overlay()
    assert ov_b64 is not None
    assert ov_b64.fit == "cover"
    assert ov_b64.show_bar is None
    assert (
        client.post(
            "/api/image/base64",
            json={"image_base64": b64, "fit": "stretch"},
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/api/image",
            files={"file": ("snap.png", raw_png, "image/png")},
            data={"caption": "标题", "duration_sec": "10", "show_bar": "false", "fit": "cover"},
        ).status_code
        == 200
    )
    ov_form = runtime.state.get_active_overlay()
    assert ov_form is not None
    assert ov_form.show_bar is False
    assert ov_form.fit == "cover"
    ctrl = client.post(
        "/api/control",
        json={"clear_overlay": True, "page_id": "night_clock", "brightness": 15, "power": True},
    )
    assert ctrl.status_code == 200
    ctrl_json = ctrl.json()
    assert ctrl_json["overlay_active"] is False
    assert ctrl_json["active_page_id"] == "night_clock"
    assert ctrl_json["brightness"] == 15
    assert client.get("/api/frame.png").status_code == 200


def test_embedded_streamable_http_mcp_endpoint():
    runtime = DisplayRuntime(config=load_config(DEFAULT_CONFIG_PATH), enable_hardware=False, enable_media=False)
    app = create_app(runtime, manage_lifecycle=False)
    with TestClient(app) as client:
        headers = {"Accept": "application/json, text/event-stream"}
        init_resp = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "1.0"},
                },
            },
        )
        assert init_resp.status_code == 200
        assert "turing-screen" in init_resp.text

        list_resp = client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert list_resp.status_code == 200
        tools = {t["name"] for t in list_resp.json()["result"]["tools"]}
        assert "screen_render_card" in tools
        assert "screen_get_preview" in tools


def test_stream_deck_get_endpoints():
    runtime = DisplayRuntime(config=load_config(DEFAULT_CONFIG_PATH), enable_hardware=False, enable_media=False)
    app = create_app(runtime, manage_lifecycle=False)
    client = TestClient(app)

    assert client.get("/api/sd/page/next").json()["active_page_id"] == "event_feed"
    assert client.get("/api/sd/page/desk_home").json()["active_page_id"] == "desk_home"
    assert client.get("/api/sd/page/toggle").json()["active_page_id"] == "event_feed"
    assert client.get("/api/sd/page/toggle").json()["active_page_id"] == "desk_home"
    assert client.get("/api/sd/page/toggle?a=desk_home&b=night_clock").json()["active_page_id"] == "night_clock"
    assert client.get("/api/sd/page/toggle?a=desk_home&b=night_clock").json()["active_page_id"] == "desk_home"
    assert client.get("/api/sd/page/toggle?a=desk_home&b=missing_page").status_code == 404
    assert client.get("/api/sd/page/nonexistent").status_code == 404

    assert client.get("/api/sd/power/toggle").json()["screen_on"] is False
    assert client.get("/api/sd/power/on").json()["screen_on"] is True
    assert client.get("/api/sd/power/invalid").status_code == 400

    assert client.get("/api/sd/brightness/down").json()["brightness"] == 35
    assert client.get("/api/sd/brightness/20").json()["brightness"] == 20
    assert client.get("/api/sd/brightness/up").json()["brightness"] == 35
    assert client.get("/api/sd/brightness/999").status_code == 400

    assert client.get("/api/sd/notify?title=ON%20AIR&body=Focus&level=warn&duration_sec=10").status_code == 200
    assert client.get("/api/status").json()["overlay_type"] == "notice"

    assert client.get("/api/sd/card/status").status_code == 200
    assert client.get("/api/status").json()["overlay_type"] == "card"

    assert client.get("/api/sd/overlay/clear").status_code == 200
    assert client.get("/api/status").json()["overlay_active"] is False

    # Peek / Toggle-Back while music auto-covers desk_home
    client.get("/api/sd/page/desk_home")
    runtime.state.set_media(MediaPlaybackState(is_playing=True, title="Test Song", artist="Artist", duration_sec=120.0, elapsed_sec=10.0))
    runtime.state.media_auto_active = True
    music_png = runtime.render_once(push_hardware=False, sample_system=False)

    # First press of /toggle peeks into event_feed
    t1 = client.get("/api/sd/page/toggle").json()
    assert t1["active_page_id"] == "event_feed"
    assert t1["media_auto_suppressed"] is False
    assert t1["peeking"] is True

    # Second press restores desk_home with music auto-cover active again
    t2 = client.get("/api/sd/page/toggle").json()
    assert t2["active_page_id"] == "desk_home"
    assert t2["media_auto_suppressed"] is False
    assert t2["peeking"] is False
    assert runtime.render_once(push_hardware=False, sample_system=False).tobytes() == music_png.tobytes()

    # /peek/desk_home (or toggle?b=desk_home) forces raw desk_home by suppressing music auto-cover
    t3 = client.get("/api/sd/page/peek/desk_home").json()
    assert t3["active_page_id"] == "desk_home"
    assert t3["media_auto_suppressed"] is True
    assert t3["peeking"] is True
    home_png = runtime.render_once(push_hardware=False, sample_system=False)
    assert home_png.tobytes() != music_png.tobytes()

    # Second press restores music auto-cover
    t4 = client.get("/api/sd/page/peek/desk_home").json()
    assert t4["active_page_id"] == "desk_home"
    assert t4["media_auto_suppressed"] is False
    assert t4["peeking"] is False
    assert runtime.render_once(push_hardware=False, sample_system=False).tobytes() == music_png.tobytes()


def test_page_switch_clears_active_overlay():
    runtime = DisplayRuntime(config=load_config(DEFAULT_CONFIG_PATH), enable_hardware=False, enable_media=False)
    app = create_app(runtime, manage_lifecycle=False)
    client = TestClient(app)

    def _show_chart() -> None:
        now = time.time()
        runtime.show_chart(
            title="Test Chart",
            series=[ChartSeries(label="Temp", unit="°C", color="#FBBF24", points=[(now - 600, 22.0), (now, 22.5)])],
            start_ts=now - 3600,
            end_ts=now,
            hours=1.0,
            duration_sec=30.0,
        )
        st = client.get("/api/status").json()
        assert st["overlay_active"] is True
        assert st["overlay_type"] == "chart"

    # 1. Direct switch to night_clock clears chart overlay
    _show_chart()
    resp = client.get("/api/sd/page/night_clock")
    assert resp.status_code == 200
    assert resp.json()["active_page_id"] == "night_clock"
    assert client.get("/api/status").json()["overlay_active"] is False

    # 2. Default toggle clears chart overlay
    _show_chart()
    assert client.get("/api/sd/page/toggle").status_code == 200
    assert client.get("/api/status").json()["overlay_active"] is False

    # 3. Parameterized toggle (e.g. desk_home <-> night_clock) clears chart overlay
    _show_chart()
    resp_clock_toggle = client.get("/api/sd/page/toggle?a=desk_home&b=night_clock")
    assert resp_clock_toggle.status_code == 200
    assert resp_clock_toggle.json()["active_page_id"] == "night_clock"
    assert client.get("/api/status").json()["overlay_active"] is False

    # 4. Next page clears notice overlay
    assert client.get("/api/sd/notify?title=Test&duration_sec=30").status_code == 200
    assert client.get("/api/status").json()["overlay_active"] is True
    assert client.get("/api/sd/page/next").status_code == 200
    assert client.get("/api/status").json()["overlay_active"] is False

    # 5. Toggle / peek from overlaid page clears overlay into clean target, then second press restores it
    client.get("/api/sd/page/event_feed")
    runtime.state.set_media(MediaPlaybackState(is_playing=True, title="Song", artist="Artist", duration_sec=100.0, elapsed_sec=10.0))
    runtime.state.media_auto_active = True
    _show_chart()
    t_music = client.get("/api/sd/page/toggle")
    assert t_music.status_code == 200
    assert t_music.json()["active_page_id"] == "event_feed"
    assert t_music.json()["overlay_active"] is False
    assert t_music.json()["peeking"] is True

    # Pressing /peek/desk_home from event_feed returns cleanly to automatic desk_home without locking
    p_desk = client.get("/api/sd/page/peek/desk_home")
    assert p_desk.status_code == 200
    assert p_desk.json()["active_page_id"] == "desk_home"
    assert p_desk.json()["media_auto_suppressed"] is False
    assert p_desk.json()["ai_auto_suppressed"] is False
    assert p_desk.json()["peeking"] is False
    assert p_desk.json()["overlay_active"] is False

    # Pressing /peek/desk_home while desk_home is covered by chart peeks raw desk_home cleanly
    _show_chart()
    p_desk_cover = client.get("/api/sd/page/peek/desk_home")
    assert p_desk_cover.status_code == 200
    assert p_desk_cover.json()["active_page_id"] == "desk_home"
    assert p_desk_cover.json()["media_auto_suppressed"] is True
    assert p_desk_cover.json()["peeking"] is True
    assert p_desk_cover.json()["peek_remaining_sec"] > 0
    assert p_desk_cover.json()["overlay_active"] is False

    # 6. Invalid page requests (404) do NOT clear active overlay
    _show_chart()
    assert client.get("/api/sd/page/nonexistent").status_code == 404
    assert client.get("/api/status").json()["overlay_active"] is True
    assert client.get("/api/sd/page/toggle?a=desk_home&b=missing_page").status_code == 404
    assert client.get("/api/status").json()["overlay_active"] is True


def test_page_toggle_peek_and_restore():
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.ai_hud.enabled = True
    cfg.ai_hud.auto_switch = True
    runtime = DisplayRuntime(config=cfg, enable_hardware=False, enable_media=False)
    app = create_app(runtime, manage_lifecycle=False)
    client = TestClient(app)

    def _show_chart(title: str = "Test Chart") -> None:
        now = time.time()
        runtime.show_chart(
            title=title,
            series=[ChartSeries(label="Temp", unit="°C", color="#FBBF24", points=[(now - 600, 22.0), (now, 22.5)])],
            start_ts=now - 3600,
            end_ts=now,
            hours=1.0,
            duration_sec=30.0,
        )

    # 1. Chart overlay unexpired (1A): peek -> event_feed -> press again restores chart overlay
    client.get("/api/sd/page/desk_home")
    _show_chart("Rack Temp")
    p1 = client.get("/api/sd/page/toggle").json()
    assert p1["active_page_id"] == "event_feed"
    assert p1["overlay_active"] is False
    assert p1["peeking"] is True

    p2 = client.get("/api/sd/page/toggle").json()
    assert p2["active_page_id"] == "desk_home"
    assert p2["overlay_active"] is True
    assert p2["peeking"] is False
    st = client.get("/api/status").json()
    assert st["overlay_type"] == "chart"
    assert runtime.state.get_active_overlay().title == "Rack Temp"

    # 2. Chart overlay expired while peeking (1A): expired chart drops cleanly
    client.get("/api/sd/overlay/clear")
    _show_chart("Old Chart")
    q1 = client.get("/api/sd/page/toggle?a=desk_home&b=night_clock").json()
    assert q1["active_page_id"] == "night_clock"
    assert q1["peeking"] is True
    assert runtime.state.return_snapshot is not None
    assert runtime.state.return_snapshot.overlay is not None
    runtime.state.return_snapshot.overlay.expires_at = time.time() - 1.0

    q2 = client.get("/api/sd/page/toggle?a=desk_home&b=night_clock").json()
    assert q2["active_page_id"] == "desk_home"
    assert q2["overlay_active"] is False
    assert q2["peeking"] is False

    # 3. Single-layer snapshot A -> B (2A): chart -> event_feed -> night_clock -> restores initial chart
    _show_chart("Initial Chart")
    s1 = client.get("/api/sd/page/toggle").json()
    assert s1["active_page_id"] == "event_feed"
    assert s1["peeking"] is True

    s2 = client.get("/api/sd/page/toggle?a=desk_home&b=night_clock").json()
    assert s2["active_page_id"] == "night_clock"
    assert s2["peeking"] is True

    s3 = client.get("/api/sd/page/toggle?a=desk_home&b=night_clock").json()
    assert s3["active_page_id"] == "desk_home"
    assert s3["overlay_active"] is True
    assert s3["peeking"] is False
    assert runtime.state.get_active_overlay().title == "Initial Chart"

    # 4. Peek desk_home over active AI HUD -> second press restores AI HUD
    client.get("/api/sd/overlay/clear")
    client.get("/api/sd/page/desk_home")
    runtime.state.ai_auto_active = True
    runtime.state.ai_auto_suppressed = False
    ai1 = client.get("/api/sd/page/peek/desk_home").json()
    assert ai1["active_page_id"] == "desk_home"
    assert ai1["ai_auto_suppressed"] is True
    assert ai1["peeking"] is True

    ai2 = client.get("/api/sd/page/peek/desk_home").json()
    assert ai2["active_page_id"] == "desk_home"
    assert ai2["ai_auto_suppressed"] is False
    assert ai2["peeking"] is False

    # 5. New overlay during peek invalidates stale return_snapshot
    runtime.state.ai_auto_active = False
    _ = client.get("/api/sd/page/toggle").json()
    assert runtime.state.return_snapshot is not None
    assert client.get("/api/sd/notify?title=New&duration_sec=30").status_code == 200
    assert runtime.state.return_snapshot is None


def test_ha_history_chart_endpoints():
    runtime = DisplayRuntime(config=load_config(DEFAULT_CONFIG_PATH), enable_hardware=False)
    now = time.time()
    mock_collector = MagicMock()
    mock_collector.fetch_history.return_value = {
        "sensor.rack_t": [(now - 3600, 20.1), (now - 300, 20.4)],
        "sensor.rack_h": [(now - 3600, 53.0), (now - 300, 57.0)],
    }
    mock_collector.fetch_entity_state.return_value = "off"
    runtime._ha_collector = mock_collector

    app = create_app(runtime, manage_lifecycle=False)
    client = TestClient(app)

    payload = {
        "title": "弱电箱 · 近24h温湿度",
        "hours": 24,
        "duration_sec": 30,
        "status_entity_id": "switch.rack_fan",
        "status_label": "风扇",
        "chart_key": "rack_env:24",
        "series": [
            {"entity_id": "sensor.rack_t", "label": "温度", "unit": "°C", "color": "#FBBF24", "decimals": 1},
            {"entity_id": "sensor.rack_h", "label": "湿度", "unit": "%", "color": "#38BDF8", "decimals": 0},
        ],
    }
    res1 = client.post("/api/chart/ha", json=payload)
    assert res1.status_code == 200
    assert res1.json()["action"] == "shown"
    assert client.get("/api/status").json()["overlay_type"] == "chart"

    # Second call with same chart_key toggles off the overlay
    res2 = client.post("/api/chart/ha", json=payload)
    assert res2.status_code == 200
    assert res2.json()["action"] == "cleared"
    assert client.get("/api/status").json()["overlay_active"] is False

    # Stream Deck GET endpoint
    sd_res = client.get(
        "/api/sd/chart/ha",
        params={
            "entity_id": "sensor.rack_t",
            "entity_id2": "sensor.rack_h",
            "title": "弱电箱",
            "hours": 24,
            "chart_key": "rack_sd",
        },
    )
    assert sd_res.status_code == 200
    time.sleep(0.1)
    assert client.get("/api/status").json()["overlay_type"] == "chart"

    # Stream Deck GET endpoint with 3 series
    client.post("/api/control", json={"clear_overlay": True})
    sd_res3 = client.get(
        "/api/sd/chart/ha",
        params={
            "entity_id": "sensor.rack_t",
            "entity_id2": "sensor.rack_t",
            "entity_id3": "sensor.rack_h",
            "title": "三曲线测试",
            "label1": "上层",
            "unit1": "°C",
            "label2": "中层",
            "unit2": "°C",
            "label3": "湿度",
            "unit3": "%",
            "chart_key": "three_sd",
        },
    )
    assert sd_res3.status_code == 200
    time.sleep(0.1)
    assert client.get("/api/status").json()["overlay_type"] == "chart"
    overlay = runtime.state.get_active_overlay()
    assert overlay is not None and len(overlay.series) == 3

    # POST /api/chart/ha with sub_entity_id (live secondary readout, no history fetched for sub_entity_id)
    mock_collector.fetch_entity_state.side_effect = lambda eid: "65.2" if eid == "sensor.wine_h1" else "off"
    mock_collector.fetch_history.reset_mock()
    res_sub = client.post(
        "/api/chart/ha",
        json={
            "title": "酒柜",
            "hours": 24,
            "toggle": False,
            "series": [
                {
                    "entity_id": "sensor.rack_t",
                    "label": "上层",
                    "unit": "°C",
                    "decimals": 1,
                    "sub_entity_id": "sensor.wine_h1",
                    "sub_unit": "%",
                    "sub_decimals": 0,
                }
            ],
        },
    )
    assert res_sub.status_code == 200
    mock_collector.fetch_history.assert_called_once_with(["sensor.rack_t"], hours=24.0)
    overlay_sub = runtime.state.get_active_overlay()
    assert overlay_sub is not None and overlay_sub.series[0].sub_text == "65%"

    # Switch global chart_theme between inverted and phosphor via /api/control
    ctrl_inv = client.post("/api/control", json={"chart_theme": "inverted"})
    assert ctrl_inv.status_code == 200
    assert ctrl_inv.json()["chart_theme"] == "inverted"

    ctrl_bad = client.post("/api/control", json={"chart_theme": "nonexistent"})
    assert ctrl_bad.status_code == 400

    ctrl_pho = client.post("/api/control", json={"chart_theme": "phosphor"})
    assert ctrl_pho.status_code == 200
    assert ctrl_pho.json()["chart_theme"] == "phosphor"

    # Per-chart theme override on /api/chart/ha
    res_theme = client.post(
        "/api/chart/ha",
        json={
            "title": "倒色测试",
            "hours": 24,
            "toggle": False,
            "theme": "inverted",
            "series": [{"entity_id": "sensor.rack_t", "label": "温度", "unit": "°C"}],
        },
    )
    assert res_theme.status_code == 200
    ov_theme = runtime.state.get_active_overlay()
    assert ov_theme is not None and ov_theme.theme == "inverted"

    # Stream Deck GET /api/sd/chart_theme/toggle & dual status_entity_id2
    mock_collector.fetch_entity_state.side_effect = (
        lambda eid: "on" if eid == "switch.usb" else ("off" if eid == "switch.plug" else None)
    )
    res_2st = client.post(
        "/api/chart/ha",
        json={
            "title": "门前USB · 近24h功耗",
            "hours": 24,
            "toggle": False,
            "status_entity_id": "switch.usb",
            "status_label": "USB",
            "status_entity_id2": "switch.plug",
            "status_label2": "插座",
            "series": [{"entity_id": "sensor.rack_t", "label": "功率", "unit": "W"}],
        },
    )
    assert res_2st.status_code == 200
    ov_2st = runtime.state.get_active_overlay()
    assert ov_2st is not None and ov_2st.status_badge == "USB:开 | 插座:关"

    tog1 = client.get("/api/sd/chart_theme/toggle")
    assert tog1.status_code == 200 and tog1.json()["chart_theme"] == "inverted"
    tog2 = client.get("/api/sd/chart_theme/toggle")
    assert tog2.status_code == 200 and tog2.json()["chart_theme"] == "phosphor"


def test_ha_camera_snapshot_endpoints():
    runtime = DisplayRuntime(config=load_config(DEFAULT_CONFIG_PATH), enable_hardware=False)
    buf = io.BytesIO()
    Image.new("RGB", (640, 360), (20, 80, 140)).save(buf, format="JPEG")
    jpeg_bytes = buf.getvalue()

    mock_collector = MagicMock()
    mock_collector.fetch_camera_snapshot.return_value = jpeg_bytes
    runtime._ha_collector = mock_collector

    app = create_app(runtime, manage_lifecycle=False)
    client = TestClient(app)

    payload = {
        "entity_id": "camera.front_door_n1",
        "caption": "门前画面",
        "duration_sec": 20,
        "toggle": True,
        "overlay_key": "camera:door",
    }
    res1 = client.post("/api/camera/ha", json=payload)
    assert res1.status_code == 200
    assert res1.json()["action"] == "shown"
    assert client.get("/api/status").json()["overlay_type"] == "image"

    # Repeat press with toggle=True clears overlay
    res2 = client.post("/api/camera/ha", json=payload)
    assert res2.status_code == 200
    assert res2.json()["action"] == "cleared"
    assert client.get("/api/status").json()["overlay_active"] is False

    # toggle=False refreshes without clearing active overlay
    assert client.post("/api/camera/ha", json=payload).json()["action"] == "shown"
    res3 = client.post(
        "/api/camera/ha",
        json={**payload, "duration_sec": 60, "toggle": False},
    )
    assert res3.status_code == 200
    assert res3.json()["action"] == "shown"
    assert client.get("/api/status").json()["overlay_type"] == "image"

    # Stream Deck GET endpoint (clears first, then loads async)
    client.post("/api/control", json={"clear_overlay": True})
    sd_res = client.get(
        "/api/sd/camera/ha",
        params={"entity_id": "camera.front_door_n1", "caption": "门前画面", "overlay_key": "camera:door"},
    )
    assert sd_res.status_code == 200
    time.sleep(0.1)
    assert client.get("/api/status").json()["overlay_type"] == "image"


def test_runtime_media_auto_switch_and_overlay_remaining_wakeup():
    from turing_screen.state import MediaPlaybackState

    cfg = load_config(DEFAULT_CONFIG_PATH)
    runtime = DisplayRuntime(config=cfg, enable_hardware=False, enable_mqtt=False, enable_media=False)
    mock_media = MagicMock()
    runtime._media_collector = mock_media

    mock_media.poll.return_value = MediaPlaybackState(
        is_playing=True,
        title="Test Song",
        artist="Test Artist",
        album="Test Album",
        duration_sec=200.0,
        elapsed_sec=30.0,
        sampled_at=time.time(),
    )
    assert runtime.poll_media_once(now_mono=100.0) is True
    assert runtime.state.media_auto_active is True

    # Late artwork arrival on same song wakes render loop
    mock_media.poll.return_value = MediaPlaybackState(
        is_playing=True,
        title="Test Song",
        artist="Test Artist",
        album="Test Album",
        artwork_id="a1b2c3d4e5f60708",
        duration_sec=200.0,
        elapsed_sec=34.0,
        sampled_at=time.time(),
    )
    assert runtime.poll_media_once(now_mono=102.0) is True

    mock_media.poll.return_value = MediaPlaybackState(is_playing=False, title="Test Song")
    runtime.poll_media_once(now_mono=105.0)
    assert runtime.state.media_auto_active is True  # still inside 15s grace window

    runtime.state.media_auto_suppressed = True
    assert runtime.poll_media_once(now_mono=121.0) is True
    assert runtime.state.media_auto_active is False
    assert runtime.state.media_auto_suppressed is False

    runtime.show_notice("门前有人", "测试倒计时唤醒", duration_sec=2.0)
    rem = runtime.state.get_overlay_remaining_sec()
    assert rem is not None and 0.0 < rem <= 2.0
    runtime.clear_overlay()
    assert runtime.state.get_overlay_remaining_sec() is None


def test_runtime_skips_png_reencode_and_system_metrics_when_unneeded():
    from datetime import datetime
    from turing_screen.state import AiContextState

    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.ai_hud.enabled = True
    cfg.ai_hud.auto_switch = True
    cfg.media.auto_switch = True
    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_ai_hud=False,
    )

    # 1. Only desk_home without AI/music takeover or overlay needs host CPU/mem sampling
    assert rt._active_view_needs_system_metrics() is True
    rt.state.ai_auto_active = True
    rt.state.set_ai_context(AiContextState(conversation_id="c1", status="complete"))
    assert rt._active_view_needs_system_metrics() is False
    rt.state.ai_auto_suppressed = True
    rt.state.media_auto_active = True
    assert rt._active_view_needs_system_metrics() is False
    rt.state.media_auto_suppressed = True
    assert rt._active_view_needs_system_metrics() is True

    rt.set_page("event_feed")
    assert rt._active_view_needs_system_metrics() is False
    rt.set_page("night_clock")
    assert rt._active_view_needs_system_metrics() is False
    rt.set_page("desk_home")
    rt.show_notice("提醒", "内容", duration_sec=10.0)
    assert rt._active_view_needs_system_metrics() is False
    rt.clear_overlay()

    # 2. Identical frame bytes skip redundant PNG re-encoding (same bytes object cached)
    rt.state.ai_auto_active = False
    rt.state.media_auto_active = False
    fixed_dt = datetime(2026, 12, 14, 15, 20, 0)
    rt.render_once(push_hardware=False, sample_system=False, now=fixed_dt)
    png1 = rt.get_latest_png()
    rt.render_once(push_hardware=False, sample_system=False, now=fixed_dt)
    png2 = rt.get_latest_png()
    assert png1 is png2

    # Changing time/minute triggers fresh PNG encode
    rt.render_once(push_hardware=False, sample_system=False, now=datetime(2026, 12, 14, 15, 21, 0))
    png3 = rt.get_latest_png()
    assert png3 != png1


def test_latest_slot_presenter_drops_stale_frames_and_preserves_force_full():
    class _ControllableScreen:
        def __init__(self) -> None:
            self.presented: list[tuple[bytes, bool]] = []
            self.calls: list[str] = []
            self.first_entered = threading.Event()
            self.release_first = threading.Event()
            self.block_next_entered = threading.Event()
            self.release_next = threading.Event()
            self.block_first = True
            self.block_second = False

        def present(self, img: Image.Image, force_full: bool = False) -> PresentStats:
            if self.block_first:
                self.block_first = False
                self.first_entered.set()
                assert self.release_first.wait(timeout=3.0)
            elif self.block_second:
                self.block_second = False
                self.block_next_entered.set()
                assert self.release_next.wait(timeout=3.0)
            self.presented.append((img.tobytes(), force_full))
            return PresentStats(rects=1, bytes_sent=100, elapsed_ms=1.0, full_frame=force_full)

        def set_brightness(self, percent: int) -> None:
            self.calls.append("set_brightness")

        def to_black(self) -> None:
            self.calls.append("to_black")

        def screen_off(self) -> None:
            self.calls.append("screen_off")

        def screen_on(self) -> None:
            self.calls.append("screen_on")

        def close(self) -> None:
            self.calls.append("close")

    rt = DisplayRuntime(
        config=load_config(DEFAULT_CONFIG_PATH),
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_ai_hud=False,
        enable_sleep_sync=False,
    )
    fake_screen = _ControllableScreen()
    rt._screen = fake_screen
    rt.state.hardware_connected = True

    try:
        rt.start()
        assert fake_screen.first_entered.wait(timeout=2.0)

        t0 = time.monotonic()
        rt.state.set_page("event_feed")
        rt.render_once(push_hardware=True, sample_system=False, force_full=True)
        rt.state.set_page("night_clock")
        frame3 = rt.render_once(push_hardware=True, sample_system=False, force_full=False)
        assert (time.monotonic() - t0) < 0.5

        fake_screen.release_first.set()
        assert rt.wait_for_present(timeout=3.0) is True

        assert len(fake_screen.presented) == 2
        assert fake_screen.presented[1][1] is True
        assert fake_screen.presented[1][0] == frame3.tobytes()

        # Power off clears any queued frame while waiting on active present
        presented_before = len(fake_screen.presented)
        fake_screen.block_second = True
        rt.render_once(push_hardware=True, sample_system=False)
        assert fake_screen.block_next_entered.wait(timeout=2.0)

        rt.state.set_page("desk_home")
        rt.render_once(push_hardware=True, sample_system=False)

        power_thread = threading.Thread(target=lambda: rt.set_power(False), daemon=True)
        power_thread.start()
        time.sleep(0.05)
        fake_screen.release_next.set()
        power_thread.join(timeout=3.0)
        assert rt.wait_for_present(timeout=3.0) is True

        assert len(fake_screen.presented) == presented_before + 1
        assert fake_screen.calls[-3:] == ["set_brightness", "to_black", "screen_off"]
    finally:
        fake_screen.release_first.set()
        fake_screen.release_next.set()
        rt.stop()


def test_kiosk_page_and_frame_seq_etag_caching():
    import re
    from datetime import datetime

    rt = DisplayRuntime(
        config=load_config(DEFAULT_CONFIG_PATH),
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_ai_hud=False,
        enable_sleep_sync=False,
    )
    app = create_app(rt, manage_lifecycle=False)
    client = TestClient(app)

    # 1. /ipad renders pure ES5 & iOS 9.3.5 Safari compatible markup/styles
    resp_ipad = client.get("/ipad")
    assert resp_ipad.status_code == 200
    assert client.get("/kiosk").status_code == 404
    html = resp_ipad.text
    assert "apple-mobile-web-app-capable" in html
    assert "/api/frame/meta" in html
    assert "/preview/frame.png" in html
    assert "frame_epoch" in html

    # 1b. iPad bottom nav bar exposes the new quick features: front-door camera & night clock
    assert 'data-action="camera"' in html
    assert "门前镜头" in html
    assert "/api/sd/camera/door" in html
    assert 'data-page="night_clock"' in html
    assert "极简夜钟" in html
    assert 'data-url="/api/sd/page/peek/desk_home"' in html
    assert "/api/sd/page/" in html

    script_match = re.search(r"<script>([\s\S]*?)</script>", html)
    assert script_match is not None
    script_body = script_match.group(1)
    for banned in (
        r"\bconst\b",
        r"\blet\b",
        r"=>",
        r"`",
        r"\basync\b",
        r"\bawait\b",
        r"\bfetch\s*\(",
        r"\bURLSearchParams\b",
        r"\bPromise\b",
        r"\bclass\b",
    ):
        assert re.search(banned, script_body) is None, f"Disallowed ES6+ token in kiosk script: {banned}"

    style_match = re.search(r"<style>([\s\S]*?)</style>", html)
    assert style_match is not None
    style_body = style_match.group(1)
    assert re.search(r"display\s*:\s*grid", style_body) is None
    assert re.search(r"\bgap\s*:", style_body) is None

    # 2. frame_seq exposed in /api/status, /preview/status, /api/frame/meta
    meta1 = client.get("/api/frame/meta")
    assert meta1.status_code == 200
    assert meta1.headers.get("cache-control") == "no-store"
    meta_json = meta1.json()
    seq1 = meta_json["frame_seq"]
    assert isinstance(seq1, int) and seq1 >= 1
    epoch1 = meta_json["frame_epoch"]
    assert isinstance(epoch1, str) and len(epoch1) > 0
    assert meta_json["screen_on"] is True
    assert meta_json["active_page_id"] == "desk_home"
    assert meta_json["overlay_active"] is False
    assert client.get("/api/status").json()["frame_seq"] == seq1
    assert client.get("/api/status").json()["frame_epoch"] == epoch1
    assert client.get("/preview/status").json()["frame_seq"] == seq1
    assert client.get("/preview/status").json()["frame_epoch"] == epoch1

    # 3. Same frame keeps frame_seq unchanged; changed frame increments by 1
    fixed_dt = datetime(2026, 12, 14, 15, 20, 0)
    rt.render_once(push_hardware=False, sample_system=False, now=fixed_dt)
    seq_after_dt1 = rt.get_frame_seq()
    rt.render_once(push_hardware=False, sample_system=False, now=fixed_dt)
    assert rt.get_frame_seq() == seq_after_dt1

    rt.render_once(push_hardware=False, sample_system=False, now=datetime(2026, 12, 14, 15, 21, 0))
    seq2 = rt.get_frame_seq()
    assert seq2 == seq_after_dt1 + 1

    # 4. ETag / X-Frame-Seq / 304 Not Modified behavior on /preview/frame.png & /api/frame.png
    expected_etag = f'"f-{epoch1}-{seq2}"'
    for endpoint in ("/preview/frame.png", "/api/frame.png"):
        r_full = client.get(endpoint)
        assert r_full.status_code == 200
        assert r_full.headers["etag"] == expected_etag
        assert r_full.headers["x-frame-seq"] == str(seq2)
        assert r_full.headers["x-frame-epoch"] == epoch1
        assert r_full.headers["cache-control"] == "no-cache"
        assert len(r_full.content) > 0

        r_304 = client.get(endpoint, headers={"If-None-Match": expected_etag})
        assert r_304.status_code == 304
        assert r_304.content == b""
        assert r_304.headers["etag"] == expected_etag
        assert r_304.headers["x-frame-epoch"] == epoch1
        assert r_304.headers["x-frame-seq"] == str(seq2)

        r_304_weak = client.get(endpoint, headers={"If-None-Match": f"W/{expected_etag}"})
        assert r_304_weak.status_code == 304
        assert r_304_weak.content == b""

    # 5. Stale If-None-Match returns 200 after a page switch renders a new frame
    assert client.post("/preview/page", json={"page_id": "event_feed"}).status_code == 200
    seq3 = rt.get_frame_seq()
    assert seq3 == seq2 + 1
    r_updated = client.get("/preview/frame.png", headers={"If-None-Match": expected_etag})
    assert r_updated.status_code == 200
    assert r_updated.headers["etag"] == f'"f-{epoch1}-{seq3}"'
    assert r_updated.headers["x-frame-seq"] == str(seq3)
    assert len(r_updated.content) > 0

    # 6. A new runtime (service restart) reuses seq starting from 1, but must use a
    #    different cache epoch so stale iPad-cached frames/ETags can never validate.
    rt2 = DisplayRuntime(
        config=load_config(DEFAULT_CONFIG_PATH),
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_ai_hud=False,
        enable_sleep_sync=False,
    )
    app2 = create_app(rt2, manage_lifecycle=False)
    client2 = TestClient(app2)
    meta2 = client2.get("/api/frame/meta").json()
    epoch2 = meta2["frame_epoch"]
    assert epoch2 != epoch1
    r_restarted = client2.get("/preview/frame.png", headers={"If-None-Match": expected_etag})
    assert r_restarted.status_code == 200
    assert epoch2 in r_restarted.headers["etag"]


def test_kiosk_nav_buttons_camera_door_and_prev_page():
    """The iPad nav bar's 门前镜头 button hits /api/sd/camera/door and prev goes back a page."""
    cfg = load_config(DEFAULT_CONFIG_PATH)
    assert cfg.camera.entity_id == "camera.front_door_n1"

    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_ai_hud=False,
        enable_sleep_sync=False,
    )
    buf = io.BytesIO()
    Image.new("RGB", (640, 360), (20, 80, 140)).save(buf, format="JPEG")
    mock_collector = MagicMock()
    mock_collector.fetch_camera_snapshot.return_value = buf.getvalue()
    rt._ha_collector = mock_collector

    client = TestClient(create_app(rt, manage_lifecycle=False))

    # First tap -> async fetch of the configured door camera entity, overlay shown
    res1 = client.get("/api/sd/camera/door")
    assert res1.status_code == 200
    assert res1.json()["action"] == "loading"
    time.sleep(0.15)
    assert client.get("/api/status").json()["overlay_type"] == "image"
    mock_collector.fetch_camera_snapshot.assert_called_with("camera.front_door_n1")

    # Repeat tap -> toggles the same overlay off
    res2 = client.get("/api/sd/camera/door")
    assert res2.status_code == 200
    assert res2.json()["action"] == "cleared"
    assert client.get("/api/status").json()["overlay_active"] is False

    # Missing camera entity -> 404 (and does not crash)
    rt.config.camera.entity_id = ""
    assert client.get("/api/sd/camera/door").status_code == 404

    # prev page wraps around the configured page order
    assert client.get("/api/frame/meta").json()["active_page_id"] == "desk_home"
    prev_res = client.get("/api/sd/page/prev")
    assert prev_res.status_code == 200
    assert prev_res.json()["active_page_id"] == "night_clock"
    assert client.get("/api/sd/page/prev").json()["active_page_id"] == "now_playing"
    assert client.get("/api/sd/page/next").json()["active_page_id"] == "night_clock"


def test_desk_home_peek_auto_bounce_and_smart_return():
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.ai_hud.enabled = True
    cfg.ai_hud.auto_switch = True
    cfg.media.auto_switch = True
    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_ai_hud=False,
        enable_sleep_sync=False,
    )
    app = create_app(rt, manage_lifecycle=False)
    client = TestClient(app)

    # 1. On desk_home covered by music: peek suppresses temporarily with 30s TTL and auto-bounces back
    rt.state.set_media(
        MediaPlaybackState(is_playing=True, title="Test Song", artist="Artist", duration_sec=120.0, elapsed_sec=10.0)
    )
    rt.state.media_auto_active = True
    rt.toggle_page("desk_home", "desk_home", now_mono=100.0)
    assert rt.state.media_auto_suppressed is True
    assert rt.state.ai_auto_suppressed is True
    assert rt.state.return_snapshot is not None
    assert rt.maybe_expire_peek(now_mono=129.0) is False
    assert rt.state.return_snapshot is not None

    assert rt.maybe_expire_peek(now_mono=130.1) is True
    assert rt.state.return_snapshot is None
    assert rt.state.media_auto_suppressed is False
    assert rt.state.ai_auto_suppressed is False

    # 2. From manually pinned pages (now_playing / night_clock), /peek/desk_home returns cleanly unlocked
    for src_page in ("now_playing", "night_clock"):
        client.get(f"/api/sd/page/{src_page}")
        res = client.get("/api/sd/page/peek/desk_home")
        assert res.status_code == 200
        data = res.json()
        assert data["active_page_id"] == "desk_home"
        assert data["peeking"] is False
        assert data["media_auto_suppressed"] is False
        assert data["ai_auto_suppressed"] is False
        assert data["peek_remaining_sec"] is None

    # 3. next_page() clears lingering media_auto_suppressed
    rt.state.media_auto_suppressed = True
    rt.next_page()
    assert rt.state.media_auto_suppressed is False


def test_dsh_settings_toggle_and_state_endpoint(tmp_path):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        """
display:
  brightness: 30
ai_hud:
  enabled: false
""",
        encoding="utf-8",
    )
    sessions_dir = tmp_path / "dsh_sessions"
    sdir = sessions_dir / "--tmp-demo--" / "sess-api-1"
    sdir.mkdir(parents=True)
    now_ms = int(time.time() * 1000) - 1000
    (sdir / "session.v4.jsonl").write_text(
        json.dumps({"type": "session", "id": "sess-api-1", "createdAt": now_ms, "cwd": "/tmp/demo"})
        + "\n"
        + json.dumps({"type": "turn/start", "seq": 1, "time": now_ms + 100, "data": {"turn": 1}})
        + "\n",
        encoding="utf-8",
    )

    cfg = load_config(cfg_path)
    cfg.dsh_hud.sessions_dir = str(sessions_dir)
    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_ai_hud=False,
        enable_sleep_sync=False,
    )
    app = create_app(rt, manage_lifecycle=False)
    client = TestClient(app)

    settings_html = client.get("/settings").text
    assert "AI HUD 自动插屏" in settings_html
    assert "opt-ai_hud_auto_switch" in settings_html
    assert ".item.sub-item" in settings_html
    assert "AGY 会话监控" in settings_html
    assert "opt-ai_hud_enabled" in settings_html
    assert "DSH 会话监控" in settings_html
    assert "opt-dsh_hud_enabled" in settings_html
    assert "opt-dsh_hud_bot_mode" in settings_html
    assert "仅主任务 Bot" in settings_html
    assert "任务结束自动显示趋势图" in settings_html
    assert "opt-ai_hud_auto_show_trends" in settings_html
    assert "opt-ai_hud_auto_trends_duration_sec" in settings_html

    res0 = client.get("/api/dsh/state")
    assert res0.status_code == 200
    assert res0.json()["enabled"] is False
    assert res0.json()["dsh"]["session_id"] == ""

    # Turn on via /api/settings -> persists to tmp config.yaml and starts scanning
    res_on = client.post(
        "/api/settings",
        json={
            "dsh_hud_enabled": True,
            "dsh_hud_auto_switch": False,
            "dsh_hud_idle_return_sec": 45,
            "dsh_hud_bot_mode": "include",
        },
    )
    assert res_on.status_code == 200
    assert res_on.json()["settings"]["dsh_hud_enabled"] is True
    assert res_on.json()["settings"]["dsh_hud_auto_switch"] is False
    assert res_on.json()["settings"]["dsh_hud_idle_return_sec"] == 45
    assert res_on.json()["settings"]["dsh_hud_bot_mode"] == "include"

    reloaded = load_config(cfg_path)
    assert reloaded.dsh_hud.enabled is True
    assert reloaded.dsh_hud.auto_switch is False
    assert reloaded.dsh_hud.idle_return_sec == 45.0
    assert reloaded.dsh_hud.bot_mode == "include"

    res1 = client.get("/api/dsh/state?refresh=true")
    assert res1.status_code == 200
    payload1 = res1.json()
    assert payload1["enabled"] is True
    assert payload1["dsh"]["session_id"] == "sess-api-1"
    assert payload1["dsh"]["status"] == "running"

    # Toggle DSH trends overlay on/off via /api/sd/dsh/trends
    tr_on = client.get("/api/sd/dsh/trends?duration_sec=20&toggle=true")
    assert tr_on.status_code == 200
    assert tr_on.json()["action"] == "shown"
    assert client.get("/api/status").json()["overlay_type"] == "dsh_trends"
    tr_off = client.get("/api/sd/dsh/trends?duration_sec=20&toggle=true")
    assert tr_off.status_code == 200
    assert tr_off.json()["action"] == "cleared"
    assert client.get("/api/status").json()["overlay_active"] is False

    # Turn off via /api/settings -> clears state and persists disabled
    res_off = client.post("/api/settings", json={"dsh_hud_enabled": False})
    assert res_off.status_code == 200
    assert load_config(cfg_path).dsh_hud.enabled is False
    assert client.get("/api/dsh/state").json()["dsh"]["session_id"] == ""
