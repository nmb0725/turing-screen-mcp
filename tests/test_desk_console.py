"""Tests for the /desk LAN touch console, monitor snapshot, and optional Orca plugin."""

from __future__ import annotations

import json
import re
import threading
import time
from typing import Any

from fastapi.testclient import TestClient

from turing_screen.app import DisplayRuntime
from turing_screen.desk import (
    DeskMonitorCache,
    DeskOrcaPlugin,
    OrcaProxyClient,
    SuggestBridge,
    build_ha_monitor_snapshot,
)
from turing_screen.preview import create_app
from turing_screen.renderer.config import DeskConsoleConfig, HaApiConfig, load_config
from turing_screen.voice.audio import MacAudioPlayer, MacMicRecorder, TTSAudioCache
from turing_screen.voice.ha_client import AssistResult, HaVoiceClient, STTResult, TTSAudio
from turing_screen.voice.service import HaVoiceService


_SAMPLE_STATES = [
    {"entity_id": "weather.home", "state": "partlycloudy", "attributes": {"temperature": 23.4}},
    {"entity_id": "light.living_main", "state": "on", "attributes": {"friendly_name": "客厅主灯"}},
    {"entity_id": "light.panel_indicator_light", "state": "on", "attributes": {"friendly_name": "面板指示灯"}},
    {"entity_id": "light.study_lamp", "state": "off", "attributes": {"friendly_name": "书房灯"}},
    {
        "entity_id": "binary_sensor.entry_door",
        "state": "on",
        "attributes": {"friendly_name": "入户门窗传感器", "device_class": "door"},
    },
    {
        "entity_id": "binary_sensor.dishwasher_door",
        "state": "on",
        "attributes": {"friendly_name": "洗碗机门", "device_class": "door"},
    },
    {
        "entity_id": "binary_sensor.living_presence",
        "state": "on",
        "attributes": {"friendly_name": "客厅有人传感器", "device_class": "occupancy"},
    },
    {
        "entity_id": "cover.living_curtain",
        "state": "open",
        "attributes": {"friendly_name": "客厅窗帘"},
    },
    {
        "entity_id": "cover.balcony_airer",
        "state": "open",
        "attributes": {"friendly_name": "阳台晾衣架"},
    },
    {
        "entity_id": "climate.living_ac",
        "state": "cool",
        "attributes": {"friendly_name": "客厅空调", "current_temperature": 25.2},
    },
    {
        "entity_id": "camera.front_door",
        "state": "idle",
        "attributes": {"friendly_name": "门口摄像机"},
    },
    {
        "entity_id": "media_player.desk_speaker",
        "state": "playing",
        "attributes": {"friendly_name": "桌面音箱", "media_title": "Test Track"},
    },
    {
        "entity_id": "sensor.router_cpu_temp",
        "state": "58",
        "attributes": {"friendly_name": "Router CPU", "device_class": "temperature"},
    },
    {
        "entity_id": "sensor.living_room_temperature",
        "state": "24.2",
        "attributes": {"friendly_name": "客厅温度", "device_class": "temperature"},
    },
    {
        "entity_id": "sensor.living_room_humidity",
        "state": "51.6",
        "attributes": {"friendly_name": "客厅湿度", "device_class": "humidity"},
    },
    {
        "entity_id": "sensor.study_temperature",
        "state": "22.0",
        "attributes": {"friendly_name": "书房温度", "device_class": "temperature"},
    },
    {
        "entity_id": "sensor.custom_traffic",
        "state": "120",
        "attributes": {"unit_of_measurement": "GB"},
    },
]


class _FakeVoiceClient(HaVoiceClient):
    def __init__(self) -> None:
        self.configured = True
        self.calls: list[tuple[str, str]] = []

    def is_configured(self) -> bool:
        return self.configured

    def ask_assist(self, text: str, *, language: str | None = None, agent_id: str | None = None) -> AssistResult:
        self.calls.append(("assist", text))
        return AssistResult(ok=True, reply=f"收到：{text}", response_type="action_done", agent_id="conversation.qw38")

    def synthesize_tts(self, text: str, *, language: str | None = None) -> TTSAudio:
        self.calls.append(("tts", text))
        return TTSAudio(
            ok=True,
            audio_bytes=b"ID3fake-mp3-data",
            content_type="audio/mpeg",
            ext=".mp3",
            engine_id="tts.openai",
        )

    def transcribe_stt(self, wav_bytes: bytes, *, language: str | None = None) -> STTResult:
        self.calls.append(("stt", str(len(wav_bytes))))
        return STTResult(ok=True, text="打开客厅灯", engine_id="stt.openai", language="zh")

    def close(self) -> None:
        pass


class _FakePlayer(MacAudioPlayer):
    def __init__(self) -> None:
        super().__init__()
        self.played: list[tuple[bytes, str]] = []

    def play(self, audio_bytes: bytes, ext: str = ".mp3", *, on_finished: Any = None) -> bool:
        self.played.append((audio_bytes, ext))
        return True

    def stop(self) -> None:
        pass

    def is_playing(self) -> bool:
        return False


class _FakeRecorder(MacMicRecorder):
    def __init__(self) -> None:
        super().__init__()
        self._active = False
        self._on_complete: Any = None
        self._sid = ""

    def is_recording(self) -> bool:
        return self._active

    def start(self, session_id: str, **kwargs: Any) -> bool:
        if self._active:
            return False
        self._active = True
        self._sid = session_id
        self._on_complete = kwargs.get("on_complete")
        return True

    def finish(self, wav_bytes: bytes = b"RIFFfakewav") -> None:
        cb = self._on_complete
        sid = self._sid
        self._active = False
        if cb is not None:
            cb(sid, wav_bytes, None, False)

    def stop(self) -> None:
        self.finish()

    def cancel(self) -> None:
        self._active = False

    def shutdown(self, timeout: float = 2.0) -> None:
        self._active = False


class _FakeOrcaProxy(OrcaProxyClient):
    def __init__(self, *, offline: bool = False) -> None:
        super().__init__(base_url="http://127.0.0.1:17492")
        self.offline = offline
        self.posts: list[tuple[str, dict[str, Any]]] = []

    def get_state(self, since: str | None = None) -> tuple[int, dict[str, Any] | None]:
        if self.offline:
            return 200, self.offline_state()
        return 200, {"offline": False, "seq": 5, "status": "idle", "draft": "hi", "followFocus": True}

    def post_json(self, path: str, payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        self.posts.append((path, dict(payload or {})))
        if self.offline:
            return 503, {"ok": False, "offline": True, "error": "Orca 插件未启用"}
        return 200, {"ok": True, "offline": False, "message": "已投递", "state": {"offline": False, "seq": 6}}


def _make_runtime(tmp_path, *, orca_enabled: bool = False, desk_enabled: bool = True):
    tmp_path.mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        f"""display:
  port: auto
  orientation: reverse_landscape
  brightness: 30

ha_api:
  enabled: true
  url: "http://127.0.0.1:8123"
  token: "secret-ha-token-123"

ha_voice:
  enabled: true
  mac_play: true
  auto_overlay: false

desk_console:
  enabled: {"true" if desk_enabled else "false"}
  orca_enabled: {"true" if orca_enabled else "false"}
  orca_suggest_enabled: true

pages:
  - id: desk_home
    title: "Home"
    type: desk_home
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    runtime = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_ai_hud=False,
        enable_codex_hud=False,
        enable_dsh_hud=False,
        enable_ha_voice=False,
        enable_desk_console=False,
        enable_sleep_sync=False,
    )
    fake_client = _FakeVoiceClient()
    fake_player = _FakePlayer()
    fake_recorder = _FakeRecorder()
    voice_svc = HaVoiceService(
        cfg.ha_api,
        cfg.ha_voice,
        client=fake_client,
        player=fake_player,
        recorder=fake_recorder,
        cache=TTSAudioCache(),
    )
    runtime._ha_voice_service = voice_svc
    runtime._desk_monitor = DeskMonitorCache(
        cfg.ha_api,
        cfg.desk_console,
        fetch_states_fn=lambda: list(_SAMPLE_STATES),
        fetch_camera_fn=lambda _eid: b"\xff\xd8\xff\xe0fake-jpeg",
    )
    fake_proxy = _FakeOrcaProxy(offline=True)

    def _fake_orca_runner(cmd: list[str], _timeout: float) -> tuple[int, str, str]:
        method = cmd[5]
        if method == "suggest.get":
            return 0, json.dumps(
                {
                    "ok": True,
                    "result": {
                        "result": {
                            "status": "ready",
                            "model": "local",
                            "suggestions": ["继续检查", "补测试"],
                            "quickPrompts": ["继续"],
                            "workspaceKey": "ws-1",
                            "activeSessionId": "s1",
                            "workspace": {"workspaceName": "demo"},
                            "sessions": [
                                {"orcaSessionId": "s1", "label": "Chat 1", "active": True},
                                {"orcaSessionId": "s2", "label": "Chat 2", "active": False},
                            ],
                        }
                    },
                }
            ), ""
        if method in ("suggest.selectSession", "suggest.refresh"):
            return 0, json.dumps(
                {
                    "ok": True,
                    "result": {
                        "result": {
                            "status": "ready",
                            "suggestions": ["已刷新"],
                            "workspaceKey": "ws-1",
                            "activeSessionId": "s2",
                            "sessions": [
                                {"orcaSessionId": "s1", "label": "Chat 1", "active": False},
                                {"orcaSessionId": "s2", "label": "Chat 2", "active": True},
                            ],
                        }
                    },
                }
            ), ""
        if method == "suggest.send":
            return 0, json.dumps({"ok": True, "result": {"result": {"ok": True, "message": "已发送到会话"}}}), ""
        return 1, "", "unsupported"

    fake_suggest = SuggestBridge(runner=_fake_orca_runner, poll_interval_sec=60.0)
    plugin = DeskOrcaPlugin(
        cfg.desk_console,
        fallback_stt_fn=voice_svc.transcribe_wav,
        proxy=fake_proxy,
        suggest=fake_suggest,
    )
    runtime._desk_orca_plugin = plugin
    return runtime, fake_client, fake_player, fake_recorder, fake_proxy, plugin


def test_build_ha_monitor_snapshot_generic_and_overrides():
    cfg = DeskConsoleConfig(room_priority=["书房"], traffic_entity_id="sensor.custom_traffic")
    snap = build_ha_monitor_snapshot(_SAMPLE_STATES, cfg)

    assert snap["weather"] == "多云 23°C"
    assert snap["lights"] == {"on": 1, "total": 2, "names": ["客厅主"]}
    assert snap["doors"] == {"open_count": 1, "total": 1, "open_names": ["入户"]}
    assert snap["occupancy"] == [{"label": "客厅", "present": True}]
    assert snap["covers"] == [{"label": "客厅", "state": "open"}]
    assert snap["climate"] == {"label": "客厅空调", "state": "cool", "temp": "25°C"}
    assert snap["traffic"] == "120GB"
    assert snap["cameras"] == [{"entity_id": "camera.front_door", "name": "门口摄像机", "state": "idle"}]
    assert snap["playing_media"] == [{"name": "桌面", "title": "Test Track"}]
    assert snap["rooms"][0] == {"label": "书房", "temp": "22°C", "hum": "", "sub": ""}
    assert snap["rooms"][1] == {"label": "客厅", "temp": "24.2°C", "hum": "52%", "sub": "有人"}
    assert all("Router" not in r["label"] for r in snap["rooms"])


def test_monitor_cache_seq_stability_camera_validation_and_redaction():
    ha_cfg = HaApiConfig(enabled=True, url="http://127.0.0.1:8123", token="super-secret-tok")
    desk_cfg = DeskConsoleConfig(monitor_ttl_sec=2.0)
    calls = 0

    def _states():
        nonlocal calls
        calls += 1
        return list(_SAMPLE_STATES)

    def _cam(eid: str) -> bytes:
        if eid == "camera.too_big":
            return b"\xff\xd8" + b"0" * (1024 * 1024 + 5)
        if eid == "camera.err":
            raise RuntimeError("boom super-secret-tok")
        return b"\x89PNG\r\n\x1a\npng-data"

    cache = DeskMonitorCache(ha_cfg, desk_cfg, fetch_states_fn=_states, fetch_camera_fn=_cam)
    s1 = cache.get_snapshot()
    s2 = cache.get_snapshot()
    assert calls == 1
    assert s1["seq"] == 1
    assert s2["seq"] == 1
    s3 = cache.get_snapshot(force=True)
    assert calls == 2
    assert s3["seq"] == 1  # unchanged payload keeps seq stable

    code_bad, _, _ = cache.fetch_camera_snapshot("../etc/passwd")
    assert code_bad == 400
    code_ok, ctype_ok, body_ok = cache.fetch_camera_snapshot("camera.front_door")
    assert code_ok == 200 and ctype_ok == "image/png" and body_ok.startswith(b"\x89PNG")
    code_big, _, _ = cache.fetch_camera_snapshot("camera.too_big")
    assert code_big == 502
    code_err, _, body_err = cache.fetch_camera_snapshot("camera.err")
    assert code_err == 502
    assert b"super-secret-tok" not in body_err
    assert b"<REDACTED>" in body_err


def test_desk_html_es5_no_pin_and_orca_tab_gating(tmp_path):
    rt_off, *_ = _make_runtime(tmp_path, orca_enabled=False, desk_enabled=True)
    client_off = TestClient(create_app(rt_off, manage_lifecycle=False))
    resp = client_off.get("/desk")
    assert resp.status_code == 200
    html = resp.text
    assert "HA 桌面台" in html
    assert "输入访问码" not in html
    assert "rerollVoiceBtn" not in html
    assert "var ORCA_ENABLED = false;" in html
    assert 'id="tabOrcaBtn" class="tab-btn" style="display:none;"' in html

    scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html, flags=re.S)
    assert len(scripts) >= 2
    for script in scripts:
        for forbidden in (r"\bconst\b", r"\blet\b", r"=>", r"`", r"\basync\b", r"\bawait\b", r"\bfetch\("):
            assert re.search(forbidden, script) is None, f"ES6 token {forbidden} found in /desk script"

    rt_on, *_ = _make_runtime(tmp_path / "on", orca_enabled=True, desk_enabled=True)
    html_on = TestClient(create_app(rt_on, manage_lifecycle=False)).get("/desk").text
    assert "HA + Orca 桌面台" in html_on
    assert "var ORCA_ENABLED = true;" in html_on
    assert 'id="tabOrcaBtn" class="tab-btn" style=""' in html_on

    rt_dis, *_ = _make_runtime(tmp_path / "dis", desk_enabled=False)
    assert TestClient(create_app(rt_dis, manage_lifecycle=False)).get("/desk").status_code == 404


def test_desk_api_open_access_playback_and_shared_mic_mutex(tmp_path):
    rt, fake_client, fake_player, fake_recorder, fake_proxy, plugin = _make_runtime(
        tmp_path, orca_enabled=False, desk_enabled=True
    )
    client = TestClient(create_app(rt, manage_lifecycle=False))

    # Open access with no token/cookie (even simulating LAN client header)
    health = client.get("/api/desk/health").json()
    assert health["ok"] is True
    assert health["desk_enabled"] is True
    assert health["orca_enabled"] is False
    assert health["ha_configured"] is True

    mon = client.get("/api/desk/monitor")
    assert mon.status_code == 200
    mon_seq = mon.json()["seq"]
    assert client.get(f"/api/desk/monitor?since={mon_seq}").status_code == 304

    cam = client.get("/api/desk/camera/camera.front_door")
    assert cam.status_code == 200
    assert cam.headers["content-type"].startswith("image/jpeg")

    # Assist in browser mode yields Mac afplay and serves clip without auth
    ask_browser = client.post(
        "/api/desk/ha/assist",
        json={"text": "现在几点", "language": "zh-CN", "playback": "browser"},
    )
    assert ask_browser.status_code == 200
    data_b = ask_browser.json()
    assert data_b["ok"] is True
    assert data_b["audio_played"] is False
    assert len(fake_player.played) == 0
    clip_id = data_b["state"]["assist"]["tts_clip_id"]
    assert clip_id
    clip_resp = client.get(f"/api/desk/tts/{clip_id}")
    assert clip_resp.status_code == 200
    assert clip_resp.content == b"ID3fake-mp3-data"
    assert client.get(f"/api/desk/ha/state?since={data_b['state']['seq']}").status_code == 304

    # Assist in mac mode plays on Mac afplay
    ask_mac = client.post(
        "/api/desk/ha/assist",
        json={"text": "你好", "language": "zh-CN", "playback": "mac"},
    )
    assert ask_mac.status_code == 200
    assert ask_mac.json()["audio_played"] is True
    assert len(fake_player.played) == 1

    # Assist in off mode skips Mac playback
    ask_off = client.post(
        "/api/desk/ha/assist",
        json={"text": "静音测试", "language": "zh-CN", "playback": "off"},
    )
    assert ask_off.status_code == 200
    assert ask_off.json()["audio_played"] is False
    assert len(fake_player.played) == 1

    # Orca routes return 503 while plugin disabled
    assert client.get("/api/desk/orca/state").status_code == 503
    assert client.post("/api/desk/mic/start", json={"target": "orca"}).status_code == 503

    # Hot-enable Orca plugin via /api/settings
    res_on = client.post("/api/settings", json={"desk_console_orca_enabled": True})
    assert res_on.status_code == 200
    assert res_on.json()["settings"]["desk_console_orca_enabled"] is True

    # Shared mic mutex: HA mic start blocks Orca mic start with 409
    r_ha = client.post("/api/desk/mic/start", json={"target": "ha", "playback": "browser"})
    assert r_ha.status_code == 200
    r_orca_busy = client.post("/api/desk/mic/start", json={"target": "orca"})
    assert r_orca_busy.status_code == 409
    fake_recorder.finish(b"RIFFwav")

    # Now Orca mic dictation works, falls back to HA STT, and stages draft on Orca proxy
    r_orca = client.post("/api/desk/mic/start", json={"target": "orca"})
    assert r_orca.status_code == 200
    fake_recorder.finish(b"RIFFwav2")
    mic_st = client.get("/api/desk/mic/status").json()
    assert mic_st["state"] == "done"
    assert mic_st["target"] == "orca"
    assert mic_st["text"] == "打开客厅灯"
    assert ("/api/v1/remote/draft", {"text": "打开客厅灯", "stage": True}) in fake_proxy.posts

    # Offline fallback from Orca proxy 17492 to SuggestBridge on send & target/next
    s_send = client.post("/api/desk/orca/send", json={"text": "继续"})
    assert s_send.status_code == 200
    assert s_send.json()["via"] == "suggest"
    s_next = client.post("/api/desk/orca/target/next", json={})
    assert s_next.status_code == 200
    assert s_next.json()["via"] == "suggest"

    # Hot-disable Orca plugin stops polling cleanly
    res_off = client.post("/api/settings", json={"desk_console_orca_enabled": False})
    assert res_off.status_code == 200
    assert plugin.is_enabled() is False
    assert client.get("/api/desk/orca/state").status_code == 503
    assert any(kind == "stt" for kind, _ in fake_client.calls)
