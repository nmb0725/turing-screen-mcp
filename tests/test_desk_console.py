"""Tests for the rewritten /desk modules (ha_rooms, orca_hub, router, web assets)."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import math
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
import threading
import time
from typing import Any

from fastapi.testclient import TestClient
import httpx
from PIL import Image

from turing_screen.app import DisplayRuntime
from turing_screen.desk import (
    DeskOrcaHub,
    DeskRoomsStore,
    DeskVoiceBridge,
    LocalSuggestClient,
    build_ha_rooms_snapshot,
    fetch_ha_ws_registry,
)
from turing_screen.preview import create_app
from turing_screen.renderer.config import DeskConsoleConfig, HaApiConfig, load_config
from turing_screen.voice.audio import (
    MacAudioPlayer,
    MacMicRecorder,
    TTSAudioCache,
    build_wav_16k_mono,
    find_ffmpeg_bin,
    normalize_tts_audio,
)
from turing_screen.voice.ha_client import AssistResult, HaVoiceClient, STTResult, TTSAudio
from turing_screen.voice.service import HaVoiceService

_WEB_DIR = Path(__file__).resolve().parents[1] / "src" / "turing_screen" / "desk" / "web"


class _FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, sec: float) -> None:
        self.now += sec


class _FakeVoiceClient(HaVoiceClient):
    def __init__(self) -> None:
        self.configured = True
        self.calls: list[tuple[str, str]] = []
        self.states: dict[str, dict[str, Any]] = {
            "input_boolean.test_use_tts": {"entity_id": "input_boolean.test_use_tts", "state": "off"}
        }
        self.service_calls: list[tuple[str, str, dict[str, Any]]] = []

    def is_configured(self) -> bool:
        return self.configured

    def ask_assist(self, text: str, *, language: str | None = None, agent_id: str | None = None) -> AssistResult:
        self.calls.append(("assist", text))
        return AssistResult(ok=True, reply=f"收到：{text}", response_type="action_done", agent_id="conversation.qw38")

    def synthesize_tts(self, text: str, *, language: str | None = None) -> TTSAudio:
        self.calls.append(("tts", text))
        return TTSAudio(ok=True, audio_bytes=b"ID3fake", content_type="audio/mpeg", ext=".mp3", engine_id="tts.openai")

    def transcribe_stt(self, wav_bytes: bytes, *, language: str | None = None) -> STTResult:
        self.calls.append(("stt", str(len(wav_bytes))))
        return STTResult(ok=True, text="打开客厅灯", engine_id="stt.openai", language="zh")

    def get_entity_state(self, entity_id: str, *, timeout: float = 5.0) -> tuple[dict[str, Any] | None, str]:
        self.calls.append(("get_state", entity_id))
        obj = self.states.get(entity_id)
        if obj is None:
            return None, f"missing {entity_id}"
        return dict(obj), ""

    def call_service(
        self,
        domain: str,
        service: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float = 10.0,
    ) -> tuple[bool, str]:
        data = dict(payload or {})
        self.service_calls.append((domain, service, data))
        if domain == "input_boolean" and service in ("turn_on", "turn_off"):
            eid = str(data.get("entity_id") or "")
            if eid:
                self.states[eid] = {"entity_id": eid, "state": "on" if service == "turn_on" else "off"}
        return True, ""

    def close(self) -> None:
        pass


class _FakePlayer(MacAudioPlayer):
    def __init__(self) -> None:
        super().__init__()
        self.played: list[tuple[bytes, str]] = []
        self.stopped_count = 0
        self._active = False

    def play(self, audio_bytes: bytes, ext: str = ".mp3", *, on_finished: Any = None) -> bool:
        self.played.append((audio_bytes, ext))
        self._active = True
        return True

    def stop(self) -> None:
        self.stopped_count += 1
        self._active = False

    def is_playing(self) -> bool:
        return self._active


class _FakeRecorder(MacMicRecorder):
    def is_recording(self) -> bool:
        return False

    def start(self, session_id: str, **kwargs: Any) -> bool:
        return True

    def stop(self) -> None:
        pass

    def cancel(self) -> None:
        pass

    def shutdown(self, timeout: float = 2.0) -> None:
        pass


class _ControllableRecorder(MacMicRecorder):
    def __init__(self) -> None:
        super().__init__()
        self._active = False
        self.last_sid = ""
        self.on_progress: Any = None
        self.on_complete: Any = None
        self.cancelled = False

    def is_recording(self) -> bool:
        return self._active

    def start(
        self,
        session_id: str,
        *,
        on_progress: Any = None,
        on_complete: Any = None,
        **kwargs: Any,
    ) -> bool:
        if self._active:
            return False
        self._active = True
        self.cancelled = False
        self.last_sid = session_id
        self.on_progress = on_progress
        self.on_complete = on_complete
        return True

    def stop(self) -> bool:
        if not self._active:
            return False
        return True

    def cancel(self) -> bool:
        if not self._active:
            return False
        self.cancelled = True
        self._active = False
        if self.on_complete is not None:
            self.on_complete(self.last_sid, None, None, True)
        return True

    def finish(self, wav_bytes: bytes | None, err: str | None = None) -> None:
        self._active = False
        if self.on_complete is not None:
            self.on_complete(self.last_sid, wav_bytes, err, False)

    def shutdown(self, timeout: float = 2.0) -> None:
        self._active = False


def _make_tone_wav(duration_sec: float = 0.5, amp: int = 6000) -> bytes:
    n = int(16000 * duration_sec)
    pcm = bytearray()
    for i in range(n):
        sample = int(amp * math.sin(2.0 * math.pi * 440.0 * i / 16000.0))
        pcm.extend(struct.pack("<h", sample))
    return build_wav_16k_mono(bytes(pcm), sample_rate=16000)


def _make_silent_wav(duration_sec: float = 0.5) -> bytes:
    n = int(16000 * duration_sec)
    return build_wav_16k_mono(b"\x00\x00" * n, sample_rate=16000)


def _sample_registry() -> dict[str, Any]:
    return {
        "areas": [
            {"area_id": "shu_fang", "name": "书房"},
            {"area_id": "ke_ting", "name": "客厅"},
            {"area_id": "can_ting", "name": "餐厅"},
            {"area_id": "men_qian", "name": "门前"},
        ],
        "entity_to_area": {
            "camera.front_door_n1": ("men_qian", "门前"),
            "binary_sensor.study_presence": ("shu_fang", "书房"),
            "light.study_screen": ("shu_fang", "书房"),
            "light.unexposed_secret": ("shu_fang", "书房"),
            "sensor.study_temp": ("shu_fang", "书房"),
            "sensor.study_hum": ("shu_fang", "书房"),
            "sensor.wine_main_t": ("can_ting", "餐厅"),
            "sensor.wine_top_t": ("can_ting", "餐厅"),
            "sensor.wine_bot_t": ("can_ting", "餐厅"),
            "sensor.weak_t": ("men_qian", "门前"),
            "switch.weak_fan": ("men_qian", "门前"),
            "cover.living_curtain": ("ke_ting", "客厅"),
            "climate.living_ac": ("ke_ting", "客厅"),
        },
        "exposed_ids": {
            "light.study_screen",
            "sensor.study_temp",
            "sensor.study_hum",
            "sensor.wine_main_t",
            "sensor.wine_top_t",
            "sensor.wine_bot_t",
            "sensor.weak_t",
            "switch.weak_fan",
            "cover.living_curtain",
            "climate.living_ac",
        },
        "hidden_or_disabled_ids": set(),
    }


def _sample_states() -> list[dict[str, Any]]:
    return [
        {"entity_id": "weather.home", "state": "cloudy", "attributes": {"temperature": 6.2}},
        {
            "entity_id": "camera.front_door_n1",
            "state": "idle",
            "attributes": {
                "friendly_name": "摄像机 N1",
                "connection_status": "error",
                "last_error": "Xiaomi cloud HTTP error 426",
                "last_snapshot_error": "FFmpeg did not produce a complete snapshot",
                "access_token": "never-leak-me",
                "entity_picture": "/api/camera_proxy/camera.front_door_n1?token=never-leak-me",
            },
        },
        {"entity_id": "binary_sensor.study_presence", "state": "on", "attributes": {"friendly_name": "书房有人", "device_class": "occupancy"}},
        {"entity_id": "light.study_screen", "state": "on", "attributes": {"friendly_name": "屏幕灯 灯"}},
        {"entity_id": "light.unexposed_secret", "state": "on", "attributes": {"friendly_name": "未暴露灯"}},
        {"entity_id": "sensor.study_temp", "state": "21.6", "attributes": {"friendly_name": "温湿度计 温度", "device_class": "temperature"}},
        {"entity_id": "sensor.study_hum", "state": "55.2", "attributes": {"friendly_name": "温湿度计 湿度", "device_class": "humidity"}},
        {"entity_id": "sensor.wine_main_t", "state": "12.5", "attributes": {"friendly_name": "酒柜 温度", "device_class": "temperature"}},
        {"entity_id": "sensor.wine_top_t", "state": "10.3", "attributes": {"friendly_name": "酒柜上层 温度", "device_class": "temperature"}},
        {"entity_id": "sensor.wine_bot_t", "state": "7.6", "attributes": {"friendly_name": "酒柜底层 温度", "device_class": "temperature"}},
        {"entity_id": "sensor.weak_t", "state": "22.0", "attributes": {"friendly_name": "弱电箱 温度", "device_class": "temperature"}},
        {"entity_id": "switch.weak_fan", "state": "off", "attributes": {"friendly_name": "弱电箱风扇 开关"}},
        {"entity_id": "cover.living_curtain", "state": "open", "attributes": {"friendly_name": "客厅窗帘"}},
        {"entity_id": "climate.living_ac", "state": "off", "attributes": {"friendly_name": "客厅空调"}},
    ]


def _make_runtime(
    tmp_path: Path,
    *,
    orca_enabled: bool = False,
    desk_enabled: bool = True,
    xiaoai_enabled: bool = False,
    clock: _FakeClock | None = None,
):
    tmp_path.mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "config.yaml"
    xiaoai_yaml = ""
    if xiaoai_enabled:
        xiaoai_yaml = """  xiaoai_enabled: true
  xiaoai_label: "小爱Pro"
  xiaoai_play_notify_entity_id: "notify.test_xiaoai_play_text"
  xiaoai_stop_notify_entity_id: "notify.test_xiaoai_stop"
  xiaoai_media_player_entity_id: "media_player.test_xiaoai_play_control"
  xiaoai_use_tts_entity_id: "input_boolean.test_use_tts"
"""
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
  monitor_ttl_sec: 10.0
  orca_enabled: {"true" if orca_enabled else "false"}
  orca_suggest_enabled: true
  orca_suggest_poll_sec: 3.0
{xiaoai_yaml}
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
    clk = clock or _FakeClock()
    fake_client = _FakeVoiceClient()
    fake_player = _FakePlayer()
    voice_svc = HaVoiceService(
        cfg.ha_api,
        cfg.ha_voice,
        client=fake_client,
        player=fake_player,
        recorder=_FakeRecorder(),
        cache=TTSAudioCache(),
    )
    runtime._ha_voice_service = voice_svc
    states = _sample_states()
    registry = _sample_registry()
    runtime._desk_rooms = DeskRoomsStore(
        cfg.ha_api,
        cfg.desk_console,
        fetch_states_fn=lambda: states,
        fetch_registry_fn=lambda: registry,
        fetch_camera_fn=lambda _eid: b"\xff\xd8\xff\xe0fake-jpeg",
        clock_fn=clk,
    )
    suggest = LocalSuggestClient(
        ttl_sec=cfg.desk_console.orca_suggest_poll_sec,
        clock_fn=clk,
        runner=lambda _cmd, _to: (
            0,
            json.dumps(
                {
                    "ok": True,
                    "result": {
                        "result": {
                            "status": "ready",
                            "model": "local",
                            "suggestions": ["继续检查", "补测试"],
                            "quickPrompts": ["继续"],
                            "workspaceKey": "ws-1",
                            "activeSessionId": "session-a-111",
                            "workspace": {"workspaceName": "demo"},
                            "sessions": [
                                {"orcaSessionId": "session-a-111", "label": "Chat A", "active": True},
                                {"orcaSessionId": "session-b-222", "label": "Chat B", "active": False},
                            ],
                        }
                    },
                }
            ),
            "",
        ),
    )
    hub = DeskOrcaHub(cfg.desk_console, suggest=suggest, clock_fn=clk)
    runtime._desk_orca_hub = hub
    desk_client = _FakeVoiceClient()
    desk_player = _FakePlayer()
    desk_recorder = _ControllableRecorder()
    runtime._desk_voice = DeskVoiceBridge(
        cfg.ha_api,
        cfg.ha_voice,
        cfg.desk_console,
        ha_client=desk_client,
        mac_player=desk_player,
        mac_recorder=desk_recorder,
        cache=TTSAudioCache(max_clips=6),
        external_mic_busy_fn=lambda: bool(voice_svc.get_status().get("recording")),
        on_stop_external_playback=lambda: bool(voice_svc.stop_playback().get("stopped")),
    )
    return runtime, fake_client, fake_player, hub, clk


def test_rooms_ttl_before_etag_and_toggle_avoids_ws_reload(tmp_path):
    clk = _FakeClock()
    rt, *_ = _make_runtime(tmp_path, clock=clk)
    states = _sample_states()
    registry = _sample_registry()
    state_fetches = 0
    reg_fetches = 0
    called_services: list[tuple[str, str, dict[str, Any]]] = []

    def _fetch_states():
        nonlocal state_fetches
        state_fetches += 1
        return list(states)

    def _fetch_reg():
        nonlocal reg_fetches
        reg_fetches += 1
        return dict(registry)

    def _call_svc(domain: str, service: str, data: dict[str, Any]) -> None:
        called_services.append((domain, service, data))
        eid = data["entity_id"]
        for st in states:
            if st["entity_id"] == eid:
                if domain == "cover":
                    st["state"] = "closed" if service == "close_cover" else "open"
                elif domain == "climate":
                    st["state"] = "cool" if service == "turn_on" else "off"
                else:
                    st["state"] = "off" if st["state"] == "on" else "on"

    rt._desk_rooms = DeskRoomsStore(
        rt.config.ha_api,
        rt.config.desk_console,
        fetch_states_fn=_fetch_states,
        fetch_registry_fn=_fetch_reg,
        call_service_fn=_call_svc,
        registry_ttl_sec=60.0,
        clock_fn=clk,
    )
    client = TestClient(create_app(rt, manage_lifecycle=False))

    # First fetch populates cache (seq=1)
    r1 = client.get("/api/desk/rooms")
    assert r1.status_code == 200
    assert state_fetches == 1 and reg_fetches == 1
    d1 = r1.json()
    seq1 = d1["seq"]
    assert "alerts" not in d1 and "safety" not in d1 and "has_alert" not in d1
    room_map = {r["id"]: r for r in d1["rooms"]}
    assert room_map["shu_fang"]["temp"] == "21.6°C"
    assert "有人" in room_map["shu_fang"]["meta"]
    assert any(m["name"] == "酒柜" and "上10.3°" in m["sub"] and "底7.6°" in m["sub"] for m in d1["micro_envs"])
    assert any(m["name"] == "弱电箱" and "风扇关" in m["sub"] for m in d1["micro_envs"])

    # Within TTL -> 304 without calling HA again
    clk.advance(5.0)
    assert client.get(f"/api/desk/rooms?since={seq1}").status_code == 304
    assert state_fetches == 1 and reg_fetches == 1

    # Past TTL with unchanged HA data -> re-fetches /api/states, keeps seq, returns 304
    clk.advance(6.0)
    assert client.get(f"/api/desk/rooms?since={seq1}").status_code == 304
    assert state_fetches == 2 and reg_fetches == 1

    # Past TTL with changed HA data -> MUST return 200 with updated temp (fixes old 304 deadlock!)
    for st in states:
        if st["entity_id"] == "sensor.study_temp":
            st["state"] = "23.1"
    clk.advance(11.0)
    r_fresh = client.get(f"/api/desk/rooms?since={seq1}")
    assert r_fresh.status_code == 200
    assert state_fetches == 3 and reg_fetches == 1
    d_fresh = r_fresh.json()
    assert d_fresh["seq"] > seq1
    assert {r["id"]: r for r in d_fresh["rooms"]}["shu_fang"]["temp"] == "23.1°C"

    # Simulate external state change past TTL before toggle -> cover direction uses fresh state!
    for st in states:
        if st["entity_id"] == "cover.living_curtain":
            st["state"] = "closed"
    clk.advance(12.0)
    t_cover = client.post("/api/desk/ha/toggle", json={"entity_id": "cover.living_curtain", "action": "toggle"})
    assert t_cover.status_code == 200
    assert t_cover.json()["service"] == "cover.open_cover"
    # Registry MUST NOT be re-fetched by toggle_entity
    assert reg_fetches == 1

    assert client.post("/api/desk/ha/toggle", json={"entity_id": "invalid"}).status_code == 400
    assert client.post("/api/desk/ha/toggle", json={"entity_id": "light.unexposed_secret"}).status_code == 404
    t_ac = client.post("/api/desk/ha/toggle", json={"entity_id": "climate.living_ac", "action": "toggle"})
    assert t_ac.status_code == 200 and t_ac.json()["service"] == "climate.turn_on"
    assert reg_fetches == 1
    assert len(called_services) == 2


def test_fetch_ha_ws_registry_fragmented_frames_and_ping_pong():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    pong_received = bytearray()
    server_errors: list[str] = []

    def _send_raw_frame(conn: socket.socket, fin: bool, opcode: int, payload: bytes) -> None:
        hdr = bytearray([(0x80 if fin else 0x00) | opcode])
        n = len(payload)
        if n < 126:
            hdr.append(n)
        elif n < 65536:
            hdr.append(126)
            hdr.extend(struct.pack("!H", n))
        else:
            hdr.append(127)
            hdr.extend(struct.pack("!Q", n))
        conn.sendall(bytes(hdr) + payload)

    def _recv_client_frame(conn: socket.socket) -> tuple[int, bytes]:
        b1, b2 = conn.recv(2)
        op = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack("!H", conn.recv(2))[0]
        mask = conn.recv(4) if masked else b""
        data = bytearray()
        while len(data) < length:
            chunk = conn.recv(length - len(data))
            if not chunk:
                break
            data.extend(chunk)
        if masked:
            data = bytearray(b ^ mask[i % 4] for i, b in enumerate(data))
        return op, bytes(data)

    def _serve() -> None:
        try:
            conn, _ = srv.accept()
            with conn:
                buf = b""
                while b"\r\n\r\n" not in buf:
                    buf += conn.recv(4096)
                m = re.search(r"Sec-WebSocket-Key:\s*([^\r\n]+)", buf.decode("latin1"), re.I)
                assert m is not None
                accept = base64.b64encode(
                    hashlib.sha1((m.group(1).strip() + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
                ).decode("ascii")
                conn.sendall(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode("ascii")
                )
                _send_raw_frame(conn, True, 0x1, json.dumps({"type": "auth_required"}).encode())
                _op, auth_raw = _recv_client_frame(conn)
                assert json.loads(auth_raw.decode())["access_token"] == "tok-test"
                _send_raw_frame(conn, True, 0x1, json.dumps({"type": "auth_ok"}).encode())

                responses = {
                    1: [{"area_id": "shu_fang", "name": "书房"}],
                    2: [{"id": "dev1", "area_id": "shu_fang"}],
                    3: [{"entity_id": "light.desk", "device_id": "dev1", "area_id": None}],
                    4: {"exposed_entities": {"light.desk": {"conversation": True}}},
                }
                for _ in range(4):
                    _op, req_raw = _recv_client_frame(conn)
                    req = json.loads(req_raw.decode())
                    rid = req["id"]
                    payload = json.dumps({"id": rid, "type": "result", "success": True, "result": responses[rid]}).encode()
                    if rid == 3:
                        # Fragment payload across two frames with an interleaved ping frame
                        mid = len(payload) // 2
                        _send_raw_frame(conn, False, 0x1, payload[:mid])
                        _send_raw_frame(conn, True, 0x9, b"hb")
                        op_pong, pong_data = _recv_client_frame(conn)
                        assert op_pong == 0xA
                        pong_received.extend(pong_data)
                        _send_raw_frame(conn, True, 0x0, payload[mid:])
                    else:
                        _send_raw_frame(conn, True, 0x1, payload)
        except Exception as exc:
            server_errors.append(repr(exc))
        finally:
            srv.close()

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    reg = fetch_ha_ws_registry(f"http://127.0.0.1:{port}", "tok-test", timeout=4.0)
    t.join(timeout=4.0)
    assert not server_errors, server_errors
    assert bytes(pong_received) == b"hb"
    assert reg["entity_to_area"]["light.desk"] == ("shu_fang", "书房")
    assert "light.desk" in reg["exposed_ids"]


def test_camera_health_diagnostics_and_cache_preservation_on_error(tmp_path):
    rt, *_ = _make_runtime(tmp_path, orca_enabled=False, desk_enabled=True)
    mode = {"behavior": "ok"}
    cam_calls = 0

    def _fetch_cam(eid: str) -> bytes:
        nonlocal cam_calls
        cam_calls += 1
        if eid == "camera.too_big":
            return b"\xff\xd8" + b"0" * (1024 * 1024 + 5)
        if eid == "camera.secret_err":
            raise RuntimeError("boom secret-ha-token-123")
        if mode["behavior"] == "http500":
            req = httpx.Request("GET", "http://127.0.0.1:8123/api/camera_proxy/" + eid)
            resp = httpx.Response(500, request=req)
            raise httpx.HTTPStatusError("500", request=req, response=resp)
        return b"\xff\xd8\xff\xe0jpeg-frame-" + str(cam_calls).encode("ascii")

    cache_dir = str(tmp_path / "cam_cache")
    rt._desk_rooms = DeskRoomsStore(
        rt.config.ha_api,
        rt.config.desk_console,
        fetch_states_fn=_sample_states,
        fetch_registry_fn=_sample_registry,
        fetch_camera_fn=_fetch_cam,
        camera_cache_dir=cache_dir,
    )
    client = TestClient(create_app(rt, manage_lifecycle=False))

    # Camera health diagnostics extracted safely (never leaks access_token/entity_picture)
    rooms_json = client.get("/api/desk/rooms").json()
    cam_meta = rooms_json["cameras"][0]
    assert cam_meta["entity_id"] == "camera.front_door_n1"
    assert cam_meta["healthy"] is False
    assert cam_meta["connection_status"] == "error"
    assert cam_meta["last_error"] == "Xiaomi cloud HTTP error 426"
    assert cam_meta["last_snapshot_error"] == "FFmpeg did not produce a complete snapshot"
    assert "access_token" not in cam_meta and "entity_picture" not in cam_meta
    assert "never-leak-me" not in json.dumps(rooms_json)

    # Initial cached read -> 404
    assert client.get("/api/desk/camera/camera.front_door_n1?cached=1").status_code == 404

    # Fresh snapshot caches image to memory + disk
    fresh = client.get("/api/desk/camera/camera.front_door_n1")
    assert fresh.status_code == 200
    assert fresh.content == b"\xff\xd8\xff\xe0jpeg-frame-1"
    assert fresh.headers.get("x-snapshot-time")
    assert cam_calls == 1

    # Cached read serves cached frame without calling HA again
    cached = client.get("/api/desk/camera/camera.front_door_n1?cached=1")
    assert cached.status_code == 200 and cached.content == b"\xff\xd8\xff\xe0jpeg-frame-1"
    assert cam_calls == 1

    # Upstream HA 500 -> returns 500 JSON with HA error details + X-Camera-Has-Cache: 1, preserves cache!
    mode["behavior"] = "http500"
    failed = client.get("/api/desk/camera/camera.front_door_n1?t=99")
    assert failed.status_code == 500
    assert failed.headers.get("x-camera-has-cache") == "1"
    err_json = failed.json()
    assert err_json["has_cache"] is True
    assert "Xiaomi cloud HTTP error 426" in err_json["error"]
    assert "FFmpeg did not produce a complete snapshot" in err_json["error"]

    # Cache must STILL be intact!
    still_cached = client.get("/api/desk/camera/camera.front_door_n1?cached=1")
    assert still_cached.status_code == 200 and still_cached.content == b"\xff\xd8\xff\xe0jpeg-frame-1"

    # Disk reload works
    reloaded = DeskRoomsStore(
        rt.config.ha_api,
        rt.config.desk_console,
        fetch_states_fn=_sample_states,
        fetch_camera_fn=_fetch_cam,
        camera_cache_dir=cache_dir,
    )
    code_d, ctype_d, data_d, ts_d = reloaded.get_cached_camera_snapshot("camera.front_door_n1")
    assert code_d == 200 and ctype_d == "image/jpeg" and data_d == b"\xff\xd8\xff\xe0jpeg-frame-1" and ts_d > 0

    # Validation & secret redaction
    assert client.get("/api/desk/camera/..bad").status_code == 400
    assert client.get("/api/desk/camera/camera.too_big").status_code == 502
    red = client.get("/api/desk/camera/camera.secret_err")
    assert red.status_code == 502
    assert b"secret-ha-token-123" not in red.content
    assert b"<REDACTED>" in red.content


def test_orca_hub_on_demand_suggest_sync_and_compact(tmp_path):
    clk = _FakeClock()
    rt, *_, hub, _ = _make_runtime(tmp_path, orca_enabled=False, desk_enabled=True, clock=clk)
    calls: list[list[str]] = []
    suggest_calls: list[list[str]] = []
    now_ms = int(clk() * 1000)
    active_sid = {"id": "session-a-111"}

    def _suggest_runner(cmd: list[str], _timeout: float) -> tuple[int, str, str]:
        suggest_calls.append(cmd)
        method = cmd[5]
        if method == "suggest.get":
            return 0, json.dumps(
                {
                    "ok": True,
                    "result": {
                        "result": {
                            "status": "ready",
                            "model": "local",
                            "suggestions": ["继续"],
                            "workspaceKey": "ws-1",
                            "activeSessionId": active_sid["id"],
                            "contextUsage": {"available": True, "usedPercent": 72.5, "modelLabel": "Neon"},
                            "contextAction": {"command": "/compact", "label": "压缩", "confirmLabel": "确认压缩?"},
                        }
                    },
                }
            ), ""
        if method == "suggest.selectSession":
            data = json.loads(cmd[cmd.index("--data") + 1])
            active_sid["id"] = data["orcaSessionId"]
            return 0, json.dumps(
                {
                    "ok": True,
                    "result": {
                        "result": {
                            "status": "ready",
                            "model": "local",
                            "suggestions": ["切好了"],
                            "workspaceKey": "ws-1",
                            "activeSessionId": active_sid["id"],
                            "contextUsage": {"available": True, "usedPercent": 68.0, "modelLabel": "Neon"},
                            "contextAction": {"command": "/compact", "label": "压缩", "confirmLabel": "确认压缩?"},
                        }
                    },
                }
            ), ""
        if method == "suggest.contextAction":
            return 0, json.dumps({"ok": True, "result": {"result": {"ok": True, "message": "已发起压缩"}}}), ""
        return 1, "", "unsupported"

    def _agent_runner(cmd: list[str], _timeout: float) -> tuple[int, str, str]:
        calls.append(cmd)
        sub = cmd[2]
        if sub == "list":
            return 0, json.dumps(
                {
                    "ok": True,
                    "result": {
                        "agents": [
                            {"orcaSessionId": "done-session-111", "kind": "chat", "agent": "pi", "state": "done", "workspace": "Deck", "title": "Add button", "lastAssistantMessage": "Done", "updatedAt": now_ms - 5000},
                            {"orcaSessionId": "wait-session-222", "kind": "chat", "agent": "antigravity", "state": "waiting", "workspace": "turing-screen-mcp", "title": "iPad", "lastAssistantMessage": "Review", "updatedAt": now_ms - 10000},
                            {"orcaSessionId": "work-session-333", "kind": "chat", "agent": "codex", "state": "working", "workspace": "gateway", "title": "Logs", "lastAssistantMessage": "Working", "updatedAt": now_ms - 2000},
                        ]
                    },
                }
            ), ""
        if sub == "read":
            return 0, json.dumps(
                {
                    "ok": True,
                    "result": {
                        "agent": "antigravity",
                        "kind": "chat",
                        "state": "waiting",
                        "entries": [
                            {"kind": "message", "role": "user", "text": "Hi"},
                            {"kind": "tool", "name": "bash", "state": "completed"},
                            {"kind": "message", "role": "assistant", "text": "Hello!"},
                        ],
                    },
                }
            ), ""
        if sub == "send":
            return 0, json.dumps({"ok": True, "result": {"accepted": True}}), ""
        return 1, "", "unsupported"

    hub.suggest._runner = _suggest_runner
    hub._agent_runner = _agent_runner
    hub._custom_options_fn = True
    hub._session_options_fn = lambda _sids: {
        "wait-session-222": {"model": "gemini-pro-orchestrator-neon", "effort": "high"},
    }
    client = TestClient(create_app(rt, manage_lifecycle=False))

    # Disabled by default -> 503
    assert client.get("/api/desk/orca/conversations").status_code == 503
    assert client.get("/api/desk/suggest/state").status_code == 503

    # Hot-enable via /api/settings spawns ZERO background threads.
    # Note: Starlette's TestClient lazily spawns "AnyIO worker thread" on the
    # first sync-endpoint call, which is test-harness plumbing, not an Orca
    # hub thread; exclude anyio/asyncio infrastructure threads from the diff.
    def _app_threads():
        return {
            t.name
            for t in threading.enumerate()
            if t.is_alive() and "anyio" not in t.name.lower()
        }

    threads_before = _app_threads()
    res_on = client.post("/api/settings", json={"desk_console_orca_enabled": True})
    assert res_on.status_code == 200
    hub.start()
    threads_after = _app_threads()
    assert threads_after == threads_before

    # On-demand suggest TTL caching + since=304
    s1 = client.get("/api/desk/suggest/state")
    assert s1.status_code == 200
    assert len(suggest_calls) == 1
    s_seq = s1.json()["seq"]
    clk.advance(1.0)
    assert client.get(f"/api/desk/suggest/state?since={s_seq}").status_code == 304
    assert len(suggest_calls) == 1
    clk.advance(5.0)
    assert client.get(f"/api/desk/suggest/state?since={s_seq}").status_code == 304
    assert len(suggest_calls) == 2

    # Conversations sorted waiting -> working -> done
    r_list = client.get("/api/desk/orca/conversations?limit=8")
    assert r_list.status_code == 200
    convs = r_list.json()["conversations"]
    assert [c["id"] for c in convs] == ["wait-session-222", "work-session-333", "done-session-111"]
    assert convs[0]["model_label"] == "Orchestrator (Neon)"
    assert convs[0]["effort_label"] == "高"

    assert client.get("/api/desk/orca/conversations/bad!id").status_code == 400
    r_detail = client.get("/api/desk/orca/conversations/wait-session-222")
    assert r_detail.status_code == 200
    assert r_detail.json()["messages"] == [
        {"role": "user", "text": "Hi", "truncated": False},
        {"role": "assistant", "text": "Hello!", "truncated": False},
    ]

    r_send = client.post("/api/desk/orca/conversations/wait-session-222/send", json={"text": "开工吧"})
    assert r_send.status_code == 200 and r_send.json()["via"] == "agent_send"

    # Compact automatically selects target session before triggering suggest.contextAction!
    suggest_calls.clear()
    r_compact = client.post("/api/desk/orca/conversations/wait-session-222/compact", json={})
    assert r_compact.status_code == 200
    assert r_compact.json()["via"] == "suggest_context_action"
    methods = [c[5] for c in suggest_calls]
    assert methods == ["suggest.selectSession", "suggest.contextAction", "suggest.get"]

    # Hot-disable clears access
    res_off = client.post("/api/settings", json={"desk_console_orca_enabled": False})
    assert res_off.status_code == 200 and hub.is_enabled() is False
    assert client.get("/api/desk/suggest/state").status_code == 503


def test_desk_html_css_js_ios12_es5_and_assets(tmp_path):
    rt_off, *_ = _make_runtime(tmp_path, orca_enabled=False, desk_enabled=True)
    client_off = TestClient(create_app(rt_off, manage_lifecycle=False))
    resp = client_off.get("/desk")
    assert resp.status_code == 200
    html = resp.text
    assert "HA 房间中控台" in html
    assert 'id="modeOrcaBtn" style="display:none;"' in html
    assert 'id="haInput"' in html and 'id="haSend"' in html and 'id="haQaQ"' in html and 'id="haQaA"' in html
    assert 'id="haRoomChips"' in html and 'id="rightCamSnapBtn"' in html and 'id="openCamRightBtn"' in html
    assert 'id="orcaCompactBtn"' in html and 'id="orcaClearBtn"' in html and 'id="suggToggleBtn"' in html and 'id="orcaFontDecBtn"' in html
    assert 'id="orcaTidyBtn"' in html and 'id="orcaDrBtn"' in html and 'id="orcaHelperBtn"' in html
    assert 'id="orcaDrModal"' in html and 'id="orcaHpModal"' in html
    assert 'id="orcaEnvBar"' in html and 'id="threadEnvPill"' in html and "/api/desk/orca/environments" in html
    assert "/tidy" in html and "/deep-review" in html and "/helper" in html
    assert "/api/desk/ipad2/conversations/" in html and "/api/desk/orca/conversations?limit=20" in html
    assert "ctx-chip" in html and "conv-branch" in html
    assert "syncSuggestSession" in html and "isSuggestSynced" in html and "syncFromRooms" in html
    assert "需要维护的设备" in html and "maint-card" in html
    for required_token in (
        'id="voicePlaybackBtn"',
        'id="voiceMicBtn"',
        'id="haMicBtn"',
        'id="haReplayBtn"',
        'id="haStopBtn"',
        'id="orcaMicBtn"',
        "DeskVoice",
    ):
        assert required_token in html, f"Expected token {required_token} missing in /desk HTML"
    for removed_token in (
        "playbackBtn",
        "haAudio",
        'id="haMic"',
        "haStopAudio",
        "orcaDictateBtn",
        "xhrUploadWav",
        "createFreshAudioCtx",
        "onFirstGestureUnlock",
        "SILENT_WAV",
        "<audio",
        "/api/desk/ha/state",
        "/api/desk/ha/playback",
    ):
        assert removed_token not in html, f"Removed token {removed_token} found in /desk HTML"

    manifest = client_off.get("/desk/manifest.webmanifest")
    assert manifest.status_code == 200 and manifest.json()["display"] == "standalone"
    for icon_path, expected_size in (
        ("/desk/apple-touch-icon.png", (180, 180)),
        ("/desk/apple-touch-icon-152.png", (152, 152)),
    ):
        icon_resp = client_off.get(icon_path)
        assert icon_resp.status_code == 200 and icon_resp.content.startswith(b"\x89PNG")
        assert Image.open(io.BytesIO(icon_resp.content)).size == expected_size

    # Strict ES5 checks on raw app.js, voice.js, and rendered <script> blocks
    raw_js = (_WEB_DIR / "app.js").read_text(encoding="utf-8")
    raw_voice_js = (_WEB_DIR / "voice.js").read_text(encoding="utf-8")
    scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html, flags=re.S)
    assert len(scripts) >= 4
    for src in [raw_js, raw_voice_js] + scripts:
        for forbidden in (r"\bconst\b", r"\blet\b", r"=>", r"`", r"\basync\b", r"\bawait\b", r"\bfetch\("):
            assert re.search(forbidden, src) is None, f"ES6 token {forbidden} found in /desk JS"

    # Strict iOS 12 CSS checks on raw style.css and rendered <style> blocks
    raw_css = (_WEB_DIR / "style.css").read_text(encoding="utf-8")
    styles = re.findall(r"<style(?:\s[^>]*)?>(.*?)</style>", html, flags=re.S)
    for css in [raw_css] + styles:
        for forbidden_css in (r"\bgap\s*:", r"\brow-gap\s*:", r"\bcolumn-gap\s*:", r"\binset\s*:", r"display\s*:\s*contents"):
            assert re.search(forbidden_css, css) is None, f"iOS 12 incompatible CSS {forbidden_css} found"

    node_bin = shutil.which("node")
    if node_bin:
        for idx, src in enumerate([raw_js, raw_voice_js] + scripts):
            js_path = tmp_path / f"desk_{idx}.js"
            js_path.write_text(src, encoding="utf-8")
            chk = subprocess.run([node_bin, "--check", str(js_path)], capture_output=True, text=True, check=False)
            assert chk.returncode == 0, f"node --check failed #{idx}:\n{chk.stderr}"

    rt_on, *_ = _make_runtime(tmp_path / "on", orca_enabled=True, desk_enabled=True)
    html_on = TestClient(create_app(rt_on, manage_lifecycle=False)).get("/desk").text
    assert "HA + Orca 中控台" in html_on and "orcaEnabled: true" in html_on
    assert 'id="modeOrcaBtn" style=""' in html_on

    rt_dis, *_ = _make_runtime(tmp_path / "dis", desk_enabled=False)
    assert TestClient(create_app(rt_dis, manage_lifecycle=False)).get("/desk").status_code == 404


def test_desk_orca_cards_clear_and_sqlite_reader():
    node = shutil.which("node")
    if not node:
        return
    js = (_WEB_DIR / "app.js").read_text(encoding="utf-8")
    util_src = js[js.index("  var Util = {"):js.index("  var Api = {")]
    orca_src = js[js.index("  var OrcaView = {"):js.index("  var Poll = {")]
    script = """
var assert = require("node:assert/strict");
var ORCA_ENABLED = true;
var ORCA_FONT_STEPS = [11, 12.5, 14];
var els = {};
function makeEl(id) {
  return {
    id: id,
    className: "",
    textContent: "",
    innerHTML: "",
    title: "",
    disabled: false,
    type: "",
    style: { display: "" },
    children: [],
    scrollHeight: 200,
    scrollTop: 0,
    clientHeight: 100,
    appendChild: function (c) { this.children.push(c); },
    onclick: null
  };
}
[
  "orcaCompactBtn", "orcaClearBtn", "orcaStatusTxt", "threadDot",
  "threadName", "threadStatePill", "threadAgentPill", "threadModelPill",
  "threadEffortPill", "threadCtxPill", "orcaTranscript", "orcaEarlierBtn",
  "orcaConvVertical", "orcaConvCount", "orcaTopDot", "orcaTopSummary"
].forEach(function (id) { els[id] = makeEl(id); });
var document = {
  getElementById: function (id) { return els[id] || null; },
  createElement: function (tag) {
    var el = makeEl(tag);
    el.tagName = tag;
    return el;
  }
};
var HaView = { updateTopSummary: function () {} };
var Poll = { conversations: function () {}, suggest: function () {} };
var State = {
  orcaConvs: [],
  orcaWaitingCount: 0,
  orcaWorkingCount: 0,
  activeConvId: "",
  activeConvMeta: null,
  activeConvFilter: "all",
  orcaMessages: [],
  orcaHasMore: false,
  orcaNextBefore: "",
  orcaSyncKey: "",
  orcaLoadedEarlier: false,
  orcaSqliteCtxPct: null,
  orcaDetailGen: 0,
  lastSuggest: null,
  suggestSyncing: false,
  compactArmed: false,
  compactArmTimer: null,
  compactBusy: false,
  clearArmed: false,
  clearArmTimer: null,
  clearBusy: false
};
var calls = [];
var nextApiResp = null;
var Api = {
  json: function (method, url, payload, timeout, cb) {
    calls.push({ method: method, url: url, payload: payload });
    if (nextApiResp) {
      var r = nextApiResp;
      nextApiResp = null;
      cb(r.err || null, r.status || 200, r.data || null);
    }
  }
};
var timerId = 0;
function setTimeout() { return ++timerId; }
function clearTimeout() {}
""" + util_src + orca_src + """
// 1. buildConvCard: branch visibility + ctx-chip thresholds
var cMain = { id: "s1", workspace: "proj", branch: "main", title: "T1", agent: "Codex", state: "done", state_label: "已完成", context_percent: 42 };
var cardMain = OrcaView.buildConvCard(cMain);
assert.equal(cardMain.innerHTML.indexOf("conv-branch"), -1);
assert.ok(cardMain.innerHTML.indexOf('<span class="ctx-chip">42%</span>') >= 0);

var cMaster = { id: "s2", workspace: "proj", branch: "master", title: "T2", agent: "Pi", state: "done", state_label: "已完成", context_percent: 70 };
var cardMaster = OrcaView.buildConvCard(cMaster);
assert.equal(cardMaster.innerHTML.indexOf("conv-branch"), -1);
assert.ok(cardMaster.innerHTML.indexOf('<span class="ctx-chip warn">70%</span>') >= 0);

var cFeat = { id: "s3", workspace: "proj", branch: "feat/ui", title: "T3", agent: "Antigravity", state: "waiting", state_label: "待回复", context_percent: 88 };
var cardFeat = OrcaView.buildConvCard(cFeat);
assert.ok(cardFeat.innerHTML.indexOf('<span class="conv-branch">feat/ui</span>') >= 0);
assert.ok(cardFeat.innerHTML.indexOf('<span class="ctx-chip danger">88%</span>') >= 0);

// 2. getEffectiveCtxPct + renderHeader fallback vs synced suggest
State.orcaConvs = [cFeat];
State.activeConvId = "s3";
State.activeConvMeta = cFeat;
State.lastSuggest = null;
State.orcaSqliteCtxPct = 66;
assert.equal(OrcaView.getEffectiveCtxPct(), 66);
OrcaView.renderHeader();
assert.equal(els.threadCtxPill.textContent, "上下文 66%");
assert.equal(els.threadCtxPill.className, "pill warn");
assert.equal(els.threadCtxPill.style.display, "inline-block");

State.lastSuggest = { available: true, activeSessionId: "other-sid", contextPercent: 12 };
assert.equal(OrcaView.getEffectiveCtxPct(), 66);
State.lastSuggest = { available: true, activeSessionId: "s3", contextPercent: 91 };
assert.equal(OrcaView.getEffectiveCtxPct(), 91);
OrcaView.renderHeader();
assert.equal(els.threadCtxPill.textContent, "上下文 91%");
assert.equal(els.threadCtxPill.className, "pill red");

// 3. compact & clear mutually exclusive two-step arming + clear resets syncKey
State.orcaSyncKey = "k-123";
OrcaView.compact();
assert.equal(State.compactArmed, true);
assert.equal(State.clearArmed, false);
OrcaView.clearConv();
assert.equal(State.compactArmed, false);
assert.equal(State.clearArmed, true);
assert.equal(els.orcaClearBtn.textContent, "确认清空?");
nextApiResp = { data: { ok: true, message: "ok" } };
OrcaView.clearConv();
assert.equal(calls[calls.length - 1].method, "POST");
assert.equal(calls[calls.length - 1].url, "/api/desk/orca/conversations/s3/clear");
assert.equal(State.orcaSyncKey, "");
assert.equal(State.clearArmed, false);

// 4. loadDetail initial + unchanged skip + earlier prepend preserves scroll offset
State.orcaSqliteCtxPct = null;
State.lastSuggest = null;
nextApiResp = {
  data: {
    ok: true,
    agent: "Antigravity",
    sync_key: "sql-1",
    has_more: true,
    next_before: "1:0:10",
    context_percent: 55,
    messages: [
      { id: "m2", role: "assistant", time_label: "17:40", html: "<h3>标题</h3><p>正文</p>" }
    ]
  }
};
OrcaView.loadDetail("s3", "initial");
assert.equal(calls[calls.length - 1].url, "/api/desk/ipad2/conversations/s3?limit=50");
assert.equal(State.orcaSyncKey, "sql-1");
assert.equal(State.orcaSqliteCtxPct, 55);
assert.equal(els.orcaTranscript.children.length, 2);
assert.equal(els.orcaTranscript.children[0].className, "orca-earlier-wrap");
assert.ok(els.orcaTranscript.children[1].innerHTML.indexOf("<h3>标题</h3>") >= 0);
assert.ok(els.orcaTranscript.children[1].innerHTML.indexOf("msg-time") >= 0);
assert.ok(els.orcaTranscript.children[1].innerHTML.indexOf("17:40") >= 0);

var prevChildren = els.orcaTranscript.children.slice();
nextApiResp = { data: { ok: true, unchanged: true, sync_key: "sql-1" } };
OrcaView.loadDetail("s3", "poll");
assert.equal(calls[calls.length - 1].url, "/api/desk/ipad2/conversations/s3?limit=50&if_key=sql-1");
assert.equal(els.orcaTranscript.children.length, prevChildren.length);
assert.equal(els.orcaTranscript.children[1], prevChildren[1]);

els.orcaTranscript.scrollTop = 30;
els.orcaTranscript.scrollHeight = 200;
var origRender = OrcaView.renderMessages;
OrcaView.renderMessages = function (name) {
  origRender(name);
  els.orcaTranscript.scrollHeight = 320;
};
nextApiResp = {
  data: {
    ok: true,
    agent: "Antigravity",
    has_more: false,
    next_before: "",
    messages: [
      { id: "m1", role: "user", time_label: "17:39", html: "<p>更早</p>" }
    ]
  }
};
OrcaView.loadDetail("s3", "earlier");
assert.equal(calls[calls.length - 1].url, "/api/desk/ipad2/conversations/s3?limit=50&before=1%3A0%3A10");
assert.equal(State.orcaMessages.length, 2);
assert.equal(State.orcaMessages[0].id, "m1");
assert.equal(els.orcaTranscript.scrollTop, 150);
assert.equal(State.orcaLoadedEarlier, true);
assert.equal(els.orcaStatusTxt.textContent, "已加载 1 条更早消息");
"""
    subprocess.run([node, "-"], input=script, text=True, check=True, timeout=10)


def test_desk_orca_skills_td_dr_and_helper():
    node = shutil.which("node")
    if not node:
        return
    js = (_WEB_DIR / "app.js").read_text(encoding="utf-8")
    util_src = js[js.index("  var Util = {"):js.index("  var Api = {")]
    orca_src = js[js.index("  var OrcaView = {"):js.index("  var Poll = {")]
    poll_src = js[js.index("  var Poll = {"):js.index("  var App = {")]
    script = """
var assert = require("node:assert/strict");
var ORCA_ENABLED = true;
var ORCA_FONT_STEPS = [11, 12.5, 14];
var els = {};
function makeEl(id) {
  return {
    id: id,
    className: "",
    textContent: "",
    innerHTML: "",
    value: "",
    title: "",
    disabled: false,
    type: "",
    style: { display: "" },
    children: [],
    attrs: {},
    queryButtons: [],
    scrollHeight: 200,
    scrollTop: 0,
    clientHeight: 100,
    getAttribute: function (k) { return this.attrs[k] || ""; },
    querySelectorAll: function () { return this.queryButtons; },
    appendChild: function (c) { this.children.push(c); },
    onclick: null
  };
}
[
  "orcaCompactBtn", "orcaClearBtn", "orcaTidyBtn", "orcaDrBtn", "orcaHelperBtn",
  "orcaStatusTxt", "threadDot", "threadName", "threadStatePill", "threadAgentPill",
  "threadModelPill", "threadEffortPill", "threadCtxPill", "orcaTranscript",
  "orcaConvVertical", "orcaConvCount", "orcaTopDot", "orcaTopSummary",
  "orcaDrModal", "orcaDrWsTag", "orcaDrSameAgentBtn", "orcaDrScopeInput",
  "orcaDrErrMsg", "orcaDrGoBtn", "orcaDrCancelBtn", "orcaDrCloseBtn",
  "orcaDrEngines", "orcaDrEfforts",
  "orcaHpModal", "orcaHpWsTag", "orcaHpModelTag", "orcaHpRouteTag",
  "orcaHpPrompts", "orcaHpInput", "orcaHpAutoSwitchBtn", "orcaHpErrMsg",
  "orcaHpGoBtn", "orcaHpCancelBtn", "orcaHpCloseBtn",
  "suggBox", "suggToggleBtn", "suggTitle", "suggList", "orcaQuickRow"
].forEach(function (id) { els[id] = makeEl(id); });
var drEngSame = makeEl("e0"); drEngSame.attrs["data-dr-agent"] = "";
var drEngCodex = makeEl("e1"); drEngCodex.attrs["data-dr-agent"] = "codex";
els.orcaDrEngines.queryButtons = [drEngSame, drEngCodex];
var drEffDef = makeEl("f0"); drEffDef.attrs["data-dr-effort"] = "";
var drEffHigh = makeEl("f1"); drEffHigh.attrs["data-dr-effort"] = "high";
els.orcaDrEfforts.queryButtons = [drEffDef, drEffHigh];

var document = {
  hidden: false,
  getElementById: function (id) { return els[id] || null; },
  createElement: function (tag) {
    var el = makeEl(tag);
    el.tagName = tag;
    return el;
  }
};
var HaView = { updateTopSummary: function () {} };
var c3 = { id: "s3", workspace: "proj", branch: "feat/ui", title: "T3", agent: "Codex", state: "waiting", state_label: "待回复", context_percent: 40 };
var cNew = { id: "s-dr", workspace: "proj", branch: "feat/ui", title: "DR", agent: "Codex", state: "working", state_label: "运行中", context_percent: 1 };
var State = {
  dimmed: false,
  activeMode: "orca",
  orcaConvs: [c3],
  orcaWaitingCount: 1,
  orcaWorkingCount: 0,
  activeConvId: "s3",
  activeConvMeta: c3,
  activeConvFilter: "all",
  orcaMessages: [],
  orcaHasMore: false,
  orcaNextBefore: "",
  orcaSyncKey: "k-init",
  orcaLoadedEarlier: false,
  orcaSqliteCtxPct: null,
  orcaDetailGen: 0,
  lastSuggest: null,
  suggestSyncing: false,
  compactArmed: false,
  compactArmTimer: null,
  compactBusy: false,
  clearArmed: false,
  clearArmTimer: null,
  clearBusy: false,
  tidyArmed: false,
  tidyArmTimer: null,
  tidyBusy: false,
  drOpen: false,
  drBusy: false,
  drAgent: "",
  drEffort: "",
  hpOpen: false,
  hpBusy: false,
  hpPrompts: [],
  hpPickedIdx: -1,
  hpAutoSwitch: true,
  hpLoadGen: 0,
  lastOrcaListPollAt: 0,
  lastOrcaDetailPollAt: 0
};
var calls = [];
var respQueue = [];
var timers = [];
var Api = {
  json: function (method, url, payload, timeout, cb) {
    calls.push({ method: method, url: url, payload: payload });
    if (respQueue.length > 0) {
      var r = respQueue.shift();
      cb(r.err || null, r.status || 200, r.data || null);
    }
  }
};
function setTimeout(fn, ms) { timers.push({ fn: fn, ms: ms }); return timers.length; }
function clearTimeout() {}
""" + util_src + orca_src + poll_src + """
// 1. TD two-step confirm + mutually exclusive arming + POST /tidy + resets orcaSyncKey
OrcaView.compact();
assert.equal(State.compactArmed, true);
OrcaView.triggerTidy();
assert.equal(State.compactArmed, false);
assert.equal(State.tidyArmed, true);
assert.equal(els.orcaTidyBtn.textContent, "确认");
respQueue.push({ data: { ok: true, message: "已触发 tidy" } });
OrcaView.triggerTidy();
assert.equal(calls[calls.length - 1].method, "POST");
assert.equal(calls[calls.length - 1].url, "/api/desk/ipad2/conversations/s3/tidy");
assert.equal(State.orcaSyncKey, "");
assert.equal(State.tidyArmed, false);
assert.equal(els.orcaStatusTxt.textContent, "已触发 tidy");

// 2. DR modal open formatting, engine/effort submit, and switchToLaunchedConv retry-on-miss
OrcaView.openDrModal();
assert.equal(State.drOpen, true);
assert.equal(els.orcaDrWsTag.textContent, "目标工作区：proj (feat/ui)");
assert.equal(els.orcaDrSameAgentBtn.textContent, "同当前 (Codex)");
assert.equal(els.orcaDrModal.className, "overlay sheet-modal show");
State.drAgent = "codex";
State.drEffort = "high";
els.orcaDrScopeInput.value = "only desk";
OrcaView.syncDrBtns();
assert.equal(drEngCodex.className, "sheet-opt on");
assert.equal(drEffHigh.className, "sheet-opt on");

// Queue responses: launch -> list missing new conv -> retry list contains new conv -> detail + suggest
respQueue.push({ data: { ok: true, new_session_id: "s-dr" } });
respQueue.push({ data: { ok: true, conversations: [c3], waiting_count: 1, working_count: 0 } });
timers = [];
OrcaView.launchDr();
assert.equal(State.drOpen, false);
assert.equal(calls[1].url, "/api/desk/ipad2/conversations/s3/deep-review");
assert.deepEqual(calls[1].payload, { agent: "codex", scope: "only desk", effort: "high" });
assert.equal(calls[2].url, "/api/desk/orca/conversations?limit=20&refresh=1");
assert.equal(timers.length, 1);
respQueue.push({ data: { ok: true, conversations: [c3, cNew], waiting_count: 1, working_count: 1 } });
timers[0].fn();
assert.equal(State.activeConvId, "s-dr");

// Immediate switch when already in State.orcaConvs
State.activeConvId = "s3";
State.activeConvMeta = c3;
OrcaView.switchToLaunchedConv("s-dr");
assert.equal(State.activeConvId, "s-dr");

// 3. LT helper modal GET sync + auto-fill + dispatch (stay vs auto-switch)
State.activeConvId = "s3";
State.activeConvMeta = c3;
calls = [];
respQueue = [
  { data: { ok: true, workspace: "proj", model_label: "Flash", route_label: "复用", route_mode: "suggest", quick_prompts: ["检查并 commit", "推送分支"] } }
];
OrcaView.openHelperModal();
assert.equal(State.hpOpen, true);
assert.equal(calls[0].method, "GET");
assert.equal(calls[0].url, "/api/desk/ipad2/conversations/s3/helper");
assert.equal(els.orcaHpModelTag.textContent, "模型：Flash");
assert.equal(els.orcaHpRouteTag.className, "sheet-chip route-sync");
assert.equal(els.orcaHpInput.value, "检查并 commit");
assert.equal(els.orcaHpGoBtn.disabled, false);

// Toggle auto-switch off -> dispatch stays on s3
State.hpAutoSwitch = false;
OrcaView.syncHpControls();
assert.equal(els.orcaHpAutoSwitchBtn.textContent, "留在当前主对话");
respQueue.push({ data: { ok: true, session_id: "s-lt", message: "已派发" } });
OrcaView.dispatchHelper();
assert.equal(calls[1].method, "POST");
assert.equal(calls[1].url, "/api/desk/ipad2/conversations/s3/helper");
assert.deepEqual(calls[1].payload, { text: "检查并 commit" });
assert.equal(State.hpOpen, false);
assert.equal(State.activeConvId, "s3");

// Toggle auto-switch on -> dispatch switches to s-lt when present
State.hpAutoSwitch = true;
State.orcaConvs.push({ id: "s-lt", workspace: "proj", branch: "main", title: "LT", agent: "Pi", state: "working", state_label: "运行中" });
els.orcaHpInput.value = "推送分支";
respQueue.push({ data: { ok: true, session_id: "s-lt", message: "已派发" } });
OrcaView.dispatchHelper();
assert.equal(State.activeConvId, "s-lt");
"""
    subprocess.run([node, "-"], input=script, text=True, check=True, timeout=10)


def test_desk_api_open_access_text_assist_and_removed_routes(tmp_path):
    rt, fake_client, fake_player, *_ = _make_runtime(tmp_path, orca_enabled=False, desk_enabled=True)
    client = TestClient(create_app(rt, manage_lifecycle=False))

    health = client.get("/api/desk/health").json()
    assert health["ok"] is True and health["ha_configured"] is True
    assert "mic" not in health and "voice_available" in health and "ffmpeg_available" in health

    ask = client.post("/api/desk/ha/assist", json={"text": "现在几点", "language": "zh-CN"})
    assert ask.status_code == 200
    data = ask.json()
    assert data["ok"] is True and data["reply"] == "收到：现在几点"
    assert not any(k == "tts" for k, _ in fake_client.calls)
    assert len(fake_player.played) == 0
    assert not any(k == "tts" for k, _ in rt._desk_voice._ha_client.calls)
    assert len(rt._desk_voice._player.played) == 0

    for method, path in (
        ("GET", "/api/desk/monitor"),
        ("GET", "/api/desk/ha/state"),
        ("POST", "/api/desk/ha/playback"),
        ("POST", "/api/desk/ha/stop"),
        ("GET", "/api/desk/tts/clip_1"),
        ("POST", "/api/desk/ha/voice-audio"),
        ("POST", "/api/desk/orca/voice-audio"),
        ("GET", "/api/desk/mic/status"),
        ("POST", "/api/desk/mic/start"),
        ("POST", "/api/desk/mic/stop"),
        ("GET", "/api/desk/orca/state"),
        ("POST", "/api/desk/orca/send"),
        ("POST", "/api/desk/suggest/send"),
    ):
        assert client.request(method, path).status_code == 404, f"Expected 404 for {method} {path}"


def test_normalize_tts_audio_loudnorm(tmp_path):
    b_mock, ct_mock, ext_mock = normalize_tts_audio(b"ID3fake-mp3-data", "audio/mpeg", ".mp3")
    assert (b_mock, ct_mock, ext_mock) == (b"ID3fake-mp3-data", "audio/mpeg", ".mp3")

    ffmpeg_bin = find_ffmpeg_bin()
    if not ffmpeg_bin:
        return
    pcm = bytearray()
    for i in range(16000):
        sample = int(800 * math.sin(2.0 * math.pi * 440.0 * i / 16000.0))
        pcm.extend(struct.pack("<h", sample))
    quiet_wav = build_wav_16k_mono(bytes(pcm), sample_rate=16000)
    norm_b, norm_ct, norm_ext = normalize_tts_audio(quiet_wav, "audio/wav", ".wav", ffmpeg_bin=ffmpeg_bin)
    assert norm_ct == "audio/mpeg" and norm_ext == ".mp3"
    assert norm_b != quiet_wav and len(norm_b) > 512
    in_p = tmp_path / "quiet.wav"
    out_p = tmp_path / "norm.mp3"
    in_p.write_bytes(quiet_wav)
    out_p.write_bytes(norm_b)

    def _mean_db(path: Path) -> float:
        proc = subprocess.run(
            [ffmpeg_bin, "-i", str(path), "-af", "volumedetect", "-f", "null", "-"],
            capture_output=True,
            text=True,
            check=False,
        )
        m = re.search(r"mean_volume:\s*([-\d.]+)\s*dB", proc.stderr)
        assert m is not None, proc.stderr
        return float(m.group(1))

    assert _mean_db(out_p) > _mean_db(in_p) + 10.0


def test_desk_voice_ha_ask_three_playback_modes(tmp_path):
    rt, ha_svc_client, ha_svc_player, *_ = _make_runtime(tmp_path, orca_enabled=True, desk_enabled=True)
    voice_svc = rt.get_ha_voice_service()
    assert voice_svc is not None
    before_session = dict(voice_svc.get_status()["session"])
    desk_client = rt._desk_voice._ha_client
    desk_player = rt._desk_voice._player
    client = TestClient(create_app(rt, manage_lifecycle=False))

    # 1. playback="off" -> skips TTS & Mac playback completely
    r_off = client.post("/api/desk/voice/ha-ask", json={"text": "关灯", "playback": "off"})
    assert r_off.status_code == 200
    d_off = r_off.json()
    assert d_off["ok"] is True and d_off["reply"] == "收到：关灯"
    assert d_off["playback"] == "off" and d_off["clip_url"] == "" and d_off["audio_played"] is False
    assert not any(k == "tts" for k, _ in desk_client.calls)
    assert len(desk_player.played) == 0

    # 2. playback="ipad" -> synthesizes clip, serves bytes, NEVER plays on Mac
    r_ipad = client.post("/api/desk/voice/ha-ask", json={"text": "查温度", "playback": "ipad"})
    assert r_ipad.status_code == 200
    d_ipad = r_ipad.json()
    assert d_ipad["ok"] is True and d_ipad["tts_ok"] is True
    assert d_ipad["clip_url"].startswith("/api/desk/voice/clips/")
    assert d_ipad["audio_played"] is False
    assert len(desk_player.played) == 0
    clip_resp = client.get(d_ipad["clip_url"])
    assert clip_resp.status_code == 200 and clip_resp.content == b"ID3fake"
    assert client.get("/api/desk/voice/clips/bad!id").status_code == 404

    # 3. playback="mac" -> plays on Mac player & stop cuts it off
    r_mac = client.post("/api/desk/voice/ha-ask", json={"text": "播报一下", "playback": "mac"})
    assert r_mac.status_code == 200
    d_mac = r_mac.json()
    assert d_mac["ok"] is True and d_mac["audio_played"] is True
    assert len(desk_player.played) == 1
    r_stop = client.post("/api/desk/voice/stop", json={})
    assert r_stop.status_code == 200 and r_stop.json()["ok"] is True and r_stop.json()["stopped"] is True
    assert desk_player.is_playing() is False

    # Zero mutation to HaVoiceService (Stream Deck / /ipad)
    assert voice_svc.get_status()["session"] == before_session
    assert ha_svc_client.calls == [] and ha_svc_player.played == []


def test_desk_voice_ha_audio_and_silent_guard(tmp_path):
    rt, *_ = _make_runtime(tmp_path, orca_enabled=False, desk_enabled=True)
    desk_client = rt._desk_voice._ha_client
    desk_player = rt._desk_voice._player
    client = TestClient(create_app(rt, manage_lifecycle=False))

    # Empty upload -> 400
    r_empty = client.post("/api/desk/voice/ha-audio?playback=ipad", content=b"", headers={"Content-Type": "audio/wav"})
    assert r_empty.status_code == 400

    # Too short -> rejected before STT
    short_wav = _make_tone_wav(duration_sec=0.05)
    r_short = client.post("/api/desk/voice/ha-audio?playback=ipad", content=short_wav, headers={"Content-Type": "audio/wav"})
    assert r_short.status_code == 200 and r_short.json()["ok"] is False
    assert "太短" in r_short.json()["error"]
    assert desk_client.calls == []

    # Silent -> rejected before STT
    silent_wav = _make_silent_wav(duration_sec=0.5)
    r_sil = client.post("/api/desk/voice/ha-audio?playback=ipad", content=silent_wav, headers={"Content-Type": "audio/wav"})
    assert r_sil.status_code == 200 and r_sil.json()["ok"] is False
    assert "静音" in r_sil.json()["error"]
    assert desk_client.calls == []

    # Valid tone WAV with playback=ipad
    good_wav = _make_tone_wav(duration_sec=0.5)
    r_ok = client.post("/api/desk/voice/ha-audio?playback=ipad", content=good_wav, headers={"Content-Type": "audio/wav"})
    assert r_ok.status_code == 200
    d_ok = r_ok.json()
    assert d_ok["ok"] is True and d_ok["stt_text"] == "打开客厅灯" and d_ok["reply"] == "收到：打开客厅灯"
    assert d_ok["clip_url"].startswith("/api/desk/voice/clips/") and d_ok["audio_played"] is False
    assert len(desk_player.played) == 0

    # Valid tone WAV with playback=off skips TTS
    desk_client.calls.clear()
    r_off = client.post("/api/desk/voice/ha-audio?playback=off", content=good_wav, headers={"Content-Type": "audio/wav"})
    assert r_off.status_code == 200 and r_off.json()["ok"] is True
    assert r_off.json()["clip_url"] == ""
    assert not any(k == "tts" for k, _ in desk_client.calls)


def test_desk_voice_orca_transcribe_stateless(tmp_path):
    rt, ha_svc_client, ha_svc_player, *_ = _make_runtime(tmp_path, orca_enabled=True, desk_enabled=True)
    voice_svc = rt.get_ha_voice_service()
    assert voice_svc is not None
    before_session = dict(voice_svc.get_status()["session"])
    desk_client = rt._desk_voice._ha_client
    desk_player = rt._desk_voice._player
    client = TestClient(create_app(rt, manage_lifecycle=False))

    # Empty & silent guard
    assert client.post("/api/desk/voice/transcribe", content=b"").status_code == 400
    r_sil = client.post("/api/desk/voice/transcribe", content=_make_silent_wav(0.5), headers={"Content-Type": "audio/wav"})
    assert r_sil.status_code == 200 and r_sil.json()["ok"] is False
    assert desk_client.calls == []

    # Fallback to HA STT when orca_asr_url is empty — NEVER calls Assist/TTS/player
    good_wav = _make_tone_wav(0.5)
    r_ha = client.post("/api/desk/voice/transcribe", content=good_wav, headers={"Content-Type": "audio/wav"})
    assert r_ha.status_code == 200
    d_ha = r_ha.json()
    assert d_ha["ok"] is True and d_ha["text"] == "打开客厅灯" and d_ha["source"] == "ha_stt"
    assert [k for k, _ in desk_client.calls] == ["stt"]
    assert desk_player.played == []

    # Configured orca_asr_url routes through openai_transcribe_fn without calling HA
    desk_client.calls.clear()
    seen_calls: list[dict[str, Any]] = []

    def _fake_openai_asr(wav: bytes, **kwargs: Any) -> dict[str, Any]:
        seen_calls.append({"len": len(wav), **kwargs})
        return {"ok": True, "text": "继续重构语音模块", "error": ""}

    rt.config.desk_console.orca_asr_url = "http://127.0.0.1:17495/v1"
    rt._desk_voice._openai_transcribe_fn = _fake_openai_asr
    r_orca = client.post("/api/desk/voice/transcribe?language=zh", content=good_wav, headers={"Content-Type": "audio/wav"})
    assert r_orca.status_code == 200
    d_orca = r_orca.json()
    assert d_orca["ok"] is True and d_orca["text"] == "继续重构语音模块" and d_orca["source"] == "orca_asr"
    assert len(seen_calls) == 1 and seen_calls[0]["url"] == "http://127.0.0.1:17495/v1"
    assert desk_client.calls == [] and desk_player.played == []
    assert voice_svc.get_status()["session"] == before_session
    assert ha_svc_client.calls == [] and ha_svc_player.played == []


def test_desk_voice_mac_mic_isolated_jobs(tmp_path):
    rt, *_ = _make_runtime(tmp_path, orca_enabled=True, desk_enabled=True)
    voice_svc = rt.get_ha_voice_service()
    assert voice_svc is not None
    before_session = dict(voice_svc.get_status()["session"])
    rec = rt._desk_voice._recorder
    desk_client = rt._desk_voice._ha_client
    desk_player = rt._desk_voice._player
    client = TestClient(create_app(rt, manage_lifecycle=False))

    # 409 when external Stream Deck mic is busy
    rt._desk_voice._external_mic_busy_fn = lambda: True
    assert client.post("/api/desk/voice/mac-mic/start", json={"target": "ha", "playback": "ipad"}).status_code == 409
    rt._desk_voice._external_mic_busy_fn = lambda: False

    # Job ID validation
    assert client.get("/api/desk/voice/mac-mic/jobs/bad!id").status_code == 400
    assert client.get("/api/desk/voice/mac-mic/jobs/djob_missing_000").status_code == 404

    # 1. Orca job: transcribe only, never Assist/TTS
    s1 = client.post("/api/desk/voice/mac-mic/start", json={"target": "orca", "playback": "ipad"})
    assert s1.status_code == 200 and s1.json()["ok"] is True
    j1 = s1.json()["job_id"]
    rec.finish(_make_tone_wav(0.5))
    r_j1 = client.get(f"/api/desk/voice/mac-mic/jobs/{j1}").json()["job"]
    assert r_j1["state"] == "done" and r_j1["text"] == "打开客厅灯" and r_j1["reply"] == ""
    assert [k for k, _ in desk_client.calls] == ["stt"]

    # 2. HA playback="off" job: Assist only, zero TTS/player
    desk_client.calls.clear()
    s2 = client.post("/api/desk/voice/mac-mic/start", json={"target": "ha", "playback": "off"})
    assert s2.status_code == 200
    j2 = s2.json()["job_id"]
    rec.finish(_make_tone_wav(0.5))
    r_j2 = client.get(f"/api/desk/voice/mac-mic/jobs/{j2}").json()["job"]
    assert r_j2["state"] == "done" and r_j2["reply"] == "收到：打开客厅灯" and r_j2["clip_url"] == ""
    assert not any(k == "tts" for k, _ in desk_client.calls) and desk_player.played == []

    # 3. HA playback="ipad" job: produces clip_url, zero Mac playback
    desk_client.calls.clear()
    s3 = client.post("/api/desk/voice/mac-mic/start", json={"target": "ha", "playback": "ipad"})
    assert s3.status_code == 200
    j3 = s3.json()["job_id"]
    rec.finish(_make_tone_wav(0.5))
    r_j3 = client.get(f"/api/desk/voice/mac-mic/jobs/{j3}").json()["job"]
    assert r_j3["state"] == "done" and r_j3["clip_url"].startswith("/api/desk/voice/clips/")
    assert r_j3["audio_played"] is False and desk_player.played == []

    # 4. Cancel job immediately marks cancelled
    s4 = client.post("/api/desk/voice/mac-mic/start", json={"target": "ha", "playback": "mac"})
    assert s4.status_code == 200
    j4 = s4.json()["job_id"]
    c4 = client.post("/api/desk/voice/mac-mic/stop", json={"job_id": j4, "cancel": True})
    assert c4.status_code == 200 and c4.json()["action"] == "cancelled"
    assert client.get(f"/api/desk/voice/mac-mic/jobs/{j4}").json()["job"]["state"] == "cancelled"
    assert voice_svc.get_status()["session"] == before_session


def test_desk_mic_stop_checks_owner_and_preserves_cancel(tmp_path, monkeypatch):
    rt, *_ = _make_runtime(tmp_path, orca_enabled=True, desk_enabled=True)
    bridge = rt._desk_voice
    rec = bridge._recorder
    first = bridge.start_mac_mic(target="orca")[1]["job_id"]
    rec.finish(_make_tone_wav(0.5))
    second = bridge.start_mac_mic(target="orca")[1]["job_id"]
    for stale in (first, "djob_missing_000"):
        for cancel in (False, True):
            assert bridge.stop_mac_mic(job_id=stale, cancel=cancel)["action"] == "idle"
    assert rec.is_recording() and bridge.get_mac_job(first)[1]["job"]["state"] == "done"
    assert bridge.stop_mac_mic()["action"] == "stopping"

    def cancel_during_asr(*args, **kwargs):
        assert bridge.stop_mac_mic(job_id=second, cancel=True)["action"] == "cancelled"
        return {"ok": True, "text": "late"}

    monkeypatch.setattr(bridge, "transcribe_audio", cancel_during_asr)
    rec.finish(_make_tone_wav(0.5))
    assert bridge.get_mac_job(second)[1]["job"]["state"] == "cancelled"
    third = bridge.start_mac_mic(target="orca")[1]["job_id"]
    assert bridge.stop_mac_mic(job_id=second, cancel=True)["action"] == "idle"
    assert rec.is_recording() and rec.last_sid == third
    assert bridge.stop_mac_mic(cancel=True)["action"] == "cancelled"
    assert not rec.is_recording()

    monkeypatch.setattr(bridge, "_stop_external_playback", lambda: bridge.stop_mac_mic(cancel=True))
    assert bridge.start_mac_mic(target="orca")[1]["job"]["state"] == "cancelled"
    assert not rec.is_recording()


def test_ipad2_cancel_pending_mic_start():
    node = shutil.which("node")
    if not node:
        return
    js = (_WEB_DIR / "ipad2.js").read_text(encoding="utf-8")
    mic = js[js.index("  function clearMicTimers()"):js.index("  /* Single-canvas")]
    script = """
var assert = require("node:assert/strict");
var State = {micGen: 0, micPhase: "idle", micJobId: ""};
var AUTO_SYNC_IDLE_MS = 8000, MIC_POLL_MS = 500, timers = 0, starts = [], stops = [];
function noop() {}
var setStrip = noop, syncReplyControls = noop, scheduleAutoSync = noop;
var stopPostPoll = noop, stopAutoSync = noop;
function setTimeout() { return ++timers; }
function setInterval() { return ++timers; }
function xhrJson(method, url, payload, timeout, cb) {
    if (url.endsWith("/start")) starts.push(cb);
    else stops.push(payload);
}
""" + mic + """
toggleMic();
cancelMic();
starts.shift()(null, 200, {ok:true, job_id:"a"});
assert.equal(State.micPhase, "idle");
assert.equal(timers, 0);
toggleMic();
cancelMic();
toggleMic();
starts[1](null, 200, {ok:true, job_id:"c"});
starts[0](null, 200, {ok:true, job_id:"b"});
assert.equal(State.micJobId, "c");
assert.equal(State.micPhase, "recording");
assert.equal(timers, 2);
assert.deepEqual(stops, [{job_id:"a", cancel:true}, {job_id:"b", cancel:true}]);
"""
    subprocess.run([node, "-"], input=script, text=True, check=True, timeout=10)


def test_ipad2_mic_append_and_undo_segment():
    node = shutil.which("node")
    if not node:
        return
    js = (_WEB_DIR / "ipad2.js").read_text(encoding="utf-8")
    sync_fn = js[js.index("  function syncReplyControls()"):js.index("  function sendTextReply()")]
    mic = js[js.index("  function clearMicTimers()"):js.index("  /* Single-canvas")]
    script = """
var assert = require("node:assert/strict");
var els = {
  replyInput: { value: "", placeholder: "", className: "" },
  sendBtn: { disabled: true, textContent: "" },
  suggCycleBtn: { textContent: "", style: { display: "" } },
  micBtn: { className: "", disabled: false, textContent: "" }
};
var strip = { mode: "idle", text: "", btnLabel: "", onBtn: null };
var State = {
  activeConvId: "conv-1",
  suggestSessionId: "",
  suggestions: [],
  suggIdx: 0,
  micGen: 0,
  micPhase: "idle",
  micJobId: "",
  micSec: 0,
  micPollTimer: null,
  micSecTimer: null,
  postPollTimer: null
};
var DEFAULT_PLACEHOLDER = "输入回复，或点 + 添加图片…";
var AUTO_SYNC_IDLE_MS = 8000, MIC_POLL_MS = 500;
function noop() {}
function byId(id) { return els[id]; }
function trim(s) { return String(s || "").replace(/^\\s+|\\s+$/g, ""); }
function currentSuggestion() { return ""; }
function setStrip(mode, text, btnLabel, onBtn) {
  strip = { mode: mode, text: text || "", btnLabel: btnLabel || "", onBtn: onBtn || null };
}
var scheduleAutoSync = noop, stopPostPoll = noop, stopAutoSync = noop;
var clearTimeout = noop, clearInterval = noop;
function setTimeout() { return 1; }
function setInterval() { return 1; }
var nextJob = null;
function xhrJson(method, url, payload, timeout, cb) {
  if (method === "GET") cb(null, 200, { job: nextJob });
}
""" + sync_fn + mic + """
function runDone(jobId, text) {
  State.micJobId = jobId;
  nextJob = { state: "done", text: text };
  pollMicJob(jobId);
}

// 1. Empty input first dictation -> fill without leading space, 续录 + 撤销本段
els.replyInput.value = "";
runDone("j1", "你好世界");
assert.equal(els.replyInput.value, "你好世界");
assert.equal(els.micBtn.textContent, "续录");
assert.equal(strip.mode, "review");
assert.ok(strip.text.indexOf("已填入识别文字") >= 0);
assert.equal(strip.btnLabel, "撤销本段");
strip.onBtn();
assert.equal(els.replyInput.value, "");
assert.equal(els.micBtn.textContent, "Mac 录音");
assert.equal(strip.mode, "idle");

// 2. Existing text without trailing space -> append with single space, undo restores original
els.replyInput.value = "帮我检查";
runDone("j2", "提交代码");
assert.equal(els.replyInput.value, "帮我检查 提交代码");
assert.ok(strip.text.indexOf("已追加识别文字") >= 0);
assert.equal(strip.btnLabel, "撤销本段");
assert.equal(els.micBtn.textContent, "续录");
strip.onBtn();
assert.equal(els.replyInput.value, "帮我检查");
assert.equal(els.micBtn.textContent, "Mac 录音");

// 3. Existing text already ending with space -> no double space, undo restores trailing space
els.replyInput.value = "帮我检查 ";
runDone("j3", "提交代码");
assert.equal(els.replyInput.value, "帮我检查 提交代码");
strip.onBtn();
assert.equal(els.replyInput.value, "帮我检查 ");

// 4. Whitespace-only input -> treated as empty
els.replyInput.value = "   ";
runDone("j4", "第一句");
assert.equal(els.replyInput.value, "第一句");
assert.ok(strip.text.indexOf("已填入识别文字") >= 0);
strip.onBtn();
assert.equal(els.replyInput.value, "");

// 5. Two consecutive dictations -> undo removes only second segment
els.replyInput.value = "";
runDone("j5", "第一句");
runDone("j6", "第二句");
assert.equal(els.replyInput.value, "第一句 第二句");
assert.ok(strip.text.indexOf("已追加识别文字") >= 0);
strip.onBtn();
assert.equal(els.replyInput.value, "第一句");

// 6. Manual edit before appended segment -> undo removes only trailing appended segment
els.replyInput.value = "";
runDone("j7", "第一句");
runDone("j8", "第二句");
els.replyInput.value = "改过第一句 第二句";
strip.onBtn();
assert.equal(els.replyInput.value, "改过第一句");

// 7. Empty ASR result -> leaves existing input untouched
els.replyInput.value = "保留这段";
runDone("j9", "   ");
assert.equal(els.replyInput.value, "保留这段");
assert.equal(strip.mode, "error");
assert.equal(strip.text, "未识别到有效文字");
assert.equal(State.micPhase, "idle");
"""
    subprocess.run([node, "-"], input=script, text=True, check=True, timeout=10)


def test_desk_mic_test_page_es5_and_ios12_css(tmp_path):
    rt, *_ = _make_runtime(tmp_path, orca_enabled=True, desk_enabled=True)
    client = TestClient(create_app(rt, manage_lifecycle=False))
    resp = client.get("/desk/mic-test")
    assert resp.status_code == 200
    html = resp.text
    for required in (
        "模式 A",
        "模式 B",
        "模式 C",
        "模式 D",
        "MediaRecorder",
        "decodeAudioData",
        "/api/desk/voice/transcribe",
        "/api/desk/voice/ha-audio",
        "/api/desk/voice/mac-mic/start",
        "/api/desk/voice/mic-report",
        'id="sendMacBtn"',
        "reused=",
    ):
        assert required in html, f"Missing {required} in /desk/mic-test"
    for forbidden in ("<audio", "SILENT_WAV", "onFirstGestureUnlock"):
        assert forbidden not in html, f"Forbidden token {forbidden} in /desk/mic-test"

    scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html, flags=re.S)
    assert len(scripts) >= 2
    for src in scripts:
        for es6 in (r"\bconst\b", r"\blet\b", r"=>", r"`", r"\basync\b", r"\bawait\b", r"\bfetch\("):
            assert re.search(es6, src) is None, f"ES6 token {es6} found in /desk/mic-test JS"

    styles = re.findall(r"<style(?:\s[^>]*)?>(.*?)</style>", html, flags=re.S)
    assert len(styles) >= 1
    for css in styles:
        for bad_css in (r"\bgap\s*:", r"\brow-gap\s*:", r"\bcolumn-gap\s*:", r"\binset\s*:", r"display\s*:\s*contents"):
            assert re.search(bad_css, css) is None, f"iOS 12 incompatible CSS {bad_css} in /desk/mic-test"

    node_bin = shutil.which("node")
    if node_bin:
        for idx, src in enumerate(scripts):
            js_path = tmp_path / f"mic_test_{idx}.js"
            js_path.write_text(src, encoding="utf-8")
            chk = subprocess.run([node_bin, "--check", str(js_path)], capture_output=True, text=True, check=False)
            assert chk.returncode == 0, f"node --check failed mic_test #{idx}:\n{chk.stderr}"

    rt_dis, *_ = _make_runtime(tmp_path / "dis", desk_enabled=False)
    assert TestClient(create_app(rt_dis, manage_lifecycle=False)).get("/desk/mic-test").status_code == 404


def test_desk_voice_mic_report_roundtrip(tmp_path):
    rt, *_ = _make_runtime(tmp_path, orca_enabled=False, desk_enabled=True)
    client = TestClient(create_app(rt, manage_lifecycle=False))

    init = client.get("/api/desk/voice/mic-report")
    assert init.status_code == 200
    assert init.json()["ok"] is True and init.json()["has_report"] is False

    assert client.post("/api/desk/voice/mic-report", json={"report": ""}).status_code == 422

    saved = client.post(
        "/api/desk/voice/mic-report",
        json={"report": "mode A maxPeak=0.34", "meta": {"modeStats": {"A": "ok"}}},
    )
    assert saved.status_code == 200
    s_json = saved.json()
    assert s_json["ok"] is True and s_json["seq"] == 1

    fetched = client.get("/api/desk/voice/mic-report")
    assert fetched.status_code == 200
    f_json = fetched.json()
    assert f_json["has_report"] is True and f_json["seq"] == 1
    assert f_json["report"] == "mode A maxPeak=0.34"
    assert f_json["meta"] == {"modeStats": {"A": "ok"}}


def test_ha_rooms_maintenance_items():
    reg = {
        "areas": [
            {"area_id": "men_qian", "name": "门前"},
            {"area_id": "wei_sheng", "name": "卫生间"},
            {"area_id": "chu_fang", "name": "厨房"},
            {"area_id": "ke_ting", "name": "客厅"},
            {"area_id": "bei_yong", "name": "备用"},
        ],
        "entity_to_area": {
            "sensor.door_sensor_battery": ("men_qian", "门前"),
            "sensor.toilet_sw2_battery": ("wei_sheng", "卫生间"),
            "sensor.toilet_sw1_battery": ("men_qian", "门前"),
            "sensor.curtain_battery": ("ke_ting", "客厅"),
            "sensor.phone_battery": ("ke_ting", "客厅"),
            "sensor.spare_battery": ("bei_yong", "备用"),
            "sensor.enum_battery_level": ("ke_ting", "客厅"),
            "binary_sensor.bin_low_batt": ("men_qian", "门前"),
            "sensor.filter_low": ("chu_fang", "厨房"),
            "sensor.filter_ok": ("chu_fang", "厨房"),
            "binary_sensor.oven_problem_on": ("chu_fang", "厨房"),
            "binary_sensor.oven_problem_off": ("chu_fang", "厨房"),
            "sensor.plug_fault_ok": ("ke_ting", "客厅"),
            "sensor.plug_fault_en_ok": ("ke_ting", "客厅"),
            "sensor.washer_fault_real": ("chu_fang", "厨房"),
            "camera.front_door_n1": ("men_qian", "门前"),
            "camera.back_offline": ("chu_fang", "厨房"),
            "event.low_battery_hist": ("men_qian", "门前"),
            "sensor.unplugged_filter": ("ke_ting", "客厅"),
        },
        "exposed_ids": {"sensor.dummy_exposed"},
        "hidden_or_disabled_ids": set(),
    }
    states = [
        {"entity_id": "sensor.door_sensor_battery", "state": "5", "attributes": {"device_class": "battery", "unit_of_measurement": "%", "friendly_name": "小米门窗传感器2  电量 电池电量"}},
        {"entity_id": "sensor.toilet_sw2_battery", "state": "20", "attributes": {"device_class": "battery", "unit_of_measurement": "%", "friendly_name": "马桶开关2  电池 电池电量"}},
        {"entity_id": "sensor.toilet_sw1_battery", "state": "30", "attributes": {"device_class": "battery", "unit_of_measurement": "%", "friendly_name": "马桶开关1  电池 电池电量"}},
        {"entity_id": "sensor.curtain_battery", "state": "62", "attributes": {"device_class": "battery", "unit_of_measurement": "%", "friendly_name": "窗帘  电池 电池电量"}},
        {"entity_id": "sensor.phone_battery", "state": "10", "attributes": {"device_class": "battery", "unit_of_measurement": "%", "friendly_name": "NMB iPhone14Pro Battery Level"}},
        {"entity_id": "sensor.spare_battery", "state": "3", "attributes": {"device_class": "battery", "unit_of_measurement": "%", "friendly_name": "备用设备 电池电量"}},
        {"entity_id": "sensor.enum_battery_level", "state": "low", "attributes": {"device_class": "enum", "friendly_name": "光照传感器 电池电量"}},
        {"entity_id": "binary_sensor.bin_low_batt", "state": "on", "attributes": {"device_class": "battery", "friendly_name": "门磁低电 电池"}},
        {"entity_id": "sensor.filter_low", "state": "18", "attributes": {"unit_of_measurement": "%", "friendly_name": "净水器 RO滤芯剩余寿命"}},
        {"entity_id": "sensor.filter_ok", "state": "56", "attributes": {"unit_of_measurement": "%", "friendly_name": "净水器 PPC滤芯剩余寿命"}},
        {"entity_id": "binary_sensor.oven_problem_on", "state": "on", "attributes": {"device_class": "problem", "friendly_name": "烤箱 缺水"}},
        {"entity_id": "binary_sensor.oven_problem_off", "state": "off", "attributes": {"device_class": "problem", "friendly_name": "烤箱 水箱弹出"}},
        {"entity_id": "sensor.plug_fault_ok", "state": "正常", "attributes": {"device_class": "enum", "friendly_name": "插座 开关 故障"}},
        {"entity_id": "sensor.plug_fault_en_ok", "state": "No Faults", "attributes": {"device_class": "enum", "friendly_name": "窗帘 故障"}},
        {"entity_id": "sensor.washer_fault_real", "state": "E04", "attributes": {"device_class": "enum", "friendly_name": "洗衣机 故障"}},
        {"entity_id": "camera.front_door_n1", "state": "idle", "attributes": {"friendly_name": "门前摄像机", "connection_status": "error", "last_error": "HTTP 426"}},
        {"entity_id": "camera.back_offline", "state": "unavailable", "attributes": {"friendly_name": "后门摄像机"}},
        {"entity_id": "event.low_battery_hist", "state": "2026-10-13T06:10:44+00:00", "attributes": {"friendly_name": "弱电箱 电池 电量低"}},
        {"entity_id": "sensor.unplugged_filter", "state": "unavailable", "attributes": {"unit_of_measurement": "%", "friendly_name": "净化器 滤芯剩余寿命"}},
    ]

    snap = build_ha_rooms_snapshot(states, reg)
    items = snap["maintenance_items"]
    by_eid = {it["entity_id"]: it for it in items}

    # Expected included
    assert "camera.front_door_n1" in by_eid and by_eid["camera.front_door_n1"]["value"] == "异常"
    assert "camera.back_offline" in by_eid and by_eid["camera.back_offline"]["value"] == "离线"
    assert "binary_sensor.oven_problem_on" in by_eid and by_eid["binary_sensor.oven_problem_on"]["severity"] == "crit"
    assert "sensor.washer_fault_real" in by_eid and by_eid["sensor.washer_fault_real"]["value"] == "E04"
    assert "sensor.door_sensor_battery" in by_eid
    assert by_eid["sensor.door_sensor_battery"]["name"] == "小米门窗传感器2"
    assert by_eid["sensor.door_sensor_battery"]["value"] == "5%"
    assert by_eid["sensor.door_sensor_battery"]["severity"] == "crit"
    assert "sensor.toilet_sw2_battery" in by_eid and by_eid["sensor.toilet_sw2_battery"]["severity"] == "warn"
    assert "sensor.toilet_sw1_battery" in by_eid and by_eid["sensor.toilet_sw1_battery"]["value"] == "30%"
    assert "sensor.enum_battery_level" in by_eid and by_eid["sensor.enum_battery_level"]["value"] == "电量低"
    assert "binary_sensor.bin_low_batt" in by_eid and by_eid["binary_sensor.bin_low_batt"]["severity"] == "crit"
    assert "sensor.filter_low" in by_eid and by_eid["sensor.filter_low"]["value"] == "18%"

    # Expected excluded
    for excluded in (
        "sensor.curtain_battery",
        "sensor.phone_battery",
        "sensor.spare_battery",
        "sensor.filter_ok",
        "binary_sensor.oven_problem_off",
        "sensor.plug_fault_ok",
        "sensor.plug_fault_en_ok",
        "event.low_battery_hist",
        "sensor.unplugged_filter",
    ):
        assert excluded not in by_eid, f"Should exclude {excluded}"

    # Sort order: crit (camera/problem/fault -> battery) before warn (battery -> consumable)
    order = [it["entity_id"] for it in items]
    assert order.index("camera.back_offline") < order.index("sensor.door_sensor_battery")
    assert order.index("binary_sensor.oven_problem_on") < order.index("sensor.door_sensor_battery")
    assert order.index("sensor.door_sensor_battery") < order.index("sensor.toilet_sw2_battery")
    assert order.index("sensor.toilet_sw2_battery") < order.index("sensor.toilet_sw1_battery")
    assert order.index("sensor.toilet_sw1_battery") < order.index("sensor.filter_low")


def test_desk_xiaoai_html_es5_ios12_and_playback_flows(tmp_path):
    rt, ha_svc_client, ha_svc_player, *_ = _make_runtime(
        tmp_path,
        orca_enabled=True,
        desk_enabled=True,
        xiaoai_enabled=True,
    )
    voice_svc = rt.get_ha_voice_service()
    assert voice_svc is not None
    before_session = dict(voice_svc.get_status()["session"])
    desk_client = rt._desk_voice._ha_client
    desk_player = rt._desk_voice._player
    rec = rt._desk_voice._recorder
    client = TestClient(create_app(rt, manage_lifecycle=False))

    # 1. HTML / config / ES5 / iOS 12 checks when xiaoai_enabled=True
    html = client.get("/desk").text
    assert "xiaoaiEnabled: true" in html
    assert 'xiaoaiLabel: "小爱Pro"' in html
    assert 'id="xiaoaiTtsBtn"' in html
    assert "voice-hdr-right" in html
    raw_voice_js = (_WEB_DIR / "voice.js").read_text(encoding="utf-8")
    raw_css = (_WEB_DIR / "style.css").read_text(encoding="utf-8")
    for forbidden in (r"\bconst\b", r"\blet\b", r"=>", r"`", r"\basync\b", r"\bawait\b", r"\bfetch\("):
        assert re.search(forbidden, raw_voice_js) is None
    for forbidden_css in (r"\bgap\s*:", r"\brow-gap\s*:", r"\bcolumn-gap\s*:", r"\binset\s*:", r"display\s*:\s*contents"):
        assert re.search(forbidden_css, raw_css) is None
    node_bin = shutil.which("node")
    if node_bin:
        js_path = tmp_path / "voice_xiaoai.js"
        js_path.write_text(raw_voice_js, encoding="utf-8")
        chk = subprocess.run([node_bin, "--check", str(js_path)], capture_output=True, text=True, check=False)
        assert chk.returncode == 0, chk.stderr

    # Keep §4.3 unlock order (getUserMedia before unlockDummy) & non-running ("suspended"/"interrupted") guard
    assert 'ctx.state !== "running" && ctx.state !== "closed"' in raw_voice_js
    start_mic_fn = raw_voice_js.split("function startIpadMic(", 1)[1].split("function pollMacJob(", 1)[0]
    assert start_mic_fn.index("getUserMedia(") < start_mic_fn.index("unlockAudioCtxDummy(recCtx)")
    toggle_mic_fn = raw_voice_js.split("function toggleMic(", 1)[1].split("function askHaText(", 1)[0]
    assert "xiaoaiPlayingActive" in toggle_mic_fn
    assert "话筒音频被 Safari 挂起" in raw_voice_js

    raw_mic_test = (_WEB_DIR / "mic_test.html").read_text(encoding="utf-8")
    assert 'ctx.state !== "running" && ctx.state !== "closed"' in raw_mic_test
    mt_start_fn = raw_mic_test.split("function startWebAudioMode(", 1)[1].split("function startMediaRecorderMode(", 1)[0]
    assert mt_start_fn.index("getUserMedia(") < mt_start_fn.index("unlockDummy(recCtx)")

    caps = client.get("/api/desk/health").json()["voice"]
    assert caps["xiaoai_configured"] is True
    assert caps["xiaoai_label"] == "小爱Pro"
    assert caps["xiaoai_use_tts_configurable"] is True

    # 2. Native voice mode (input_boolean=off): notify.send_message + Markdown clean + zero volume calls
    r_state0 = client.get("/api/desk/voice/xiaoai-voice").json()
    assert r_state0["ok"] is True and r_state0["use_tts"] is False

    r_native = client.post(
        "/api/desk/voice/ha-ask",
        json={"text": "**客厅**\n- [温度](http://x) 24°C\n```code```", "playback": "xiaoai"},
    )
    assert r_native.status_code == 200
    d_native = r_native.json()
    assert d_native["ok"] is True and d_native["playback"] == "xiaoai"
    assert d_native["tts_ok"] is True and d_native["audio_played"] is True
    assert d_native["xiaoai_mode"] == "native" and d_native["clip_url"] == ""
    assert not any(k == "tts" for k, _ in desk_client.calls)
    assert len(desk_player.played) == 0
    assert len(desk_client.service_calls) == 1
    dom, svc, payload = desk_client.service_calls[0]
    assert (dom, svc) == ("notify", "send_message")
    assert payload["entity_id"] == "notify.test_xiaoai_play_text"
    msg_arr = json.loads(payload["message"])
    assert isinstance(msg_arr, list) and len(msg_arr) == 1
    assert "**" not in msg_arr[0] and "```" not in msg_arr[0] and "http://x" not in msg_arr[0]
    assert "客厅" in msg_arr[0] and "温度" in msg_arr[0] and "24°C" in msg_arr[0]

    # Stop during active xiaoai window sends stop directive + media_pause, never volume calls
    desk_client.service_calls.clear()
    r_stop_active = client.post("/api/desk/voice/stop", json={}).json()
    assert r_stop_active["ok"] is True and r_stop_active["xiaoai_stopped"] is True
    assert [(d, s) for d, s, _ in desk_client.service_calls] == [
        ("notify", "send_message"),
        ("media_player", "media_pause"),
    ]
    assert desk_client.service_calls[0][2]["entity_id"] == "notify.test_xiaoai_stop"
    assert desk_client.service_calls[0][2]["message"] == '["闭嘴", true]'
    assert desk_client.service_calls[1][2]["entity_id"] == "media_player.test_xiaoai_play_control"

    # Inactive stop (iPad/Mac mode) MUST NOT disturb XiaoAi
    desk_client.service_calls.clear()
    r_stop_idle = client.post("/api/desk/voice/stop", json={}).json()
    assert r_stop_idle["ok"] is True and r_stop_idle["xiaoai_stopped"] is False
    assert desk_client.service_calls == []

    # 3. Toggle custom voice ON -> tts.speak without `language` and without volume/mute calls
    r_on = client.post("/api/desk/voice/xiaoai-voice", json={"use_tts": True}).json()
    assert r_on["ok"] is True and r_on["use_tts"] is True and r_on["state"] == "on"
    assert client.get("/api/desk/voice/xiaoai-voice").json()["use_tts"] is True

    desk_client.service_calls.clear()
    r_tts = client.post("/api/desk/voice/ha-ask", json={"text": "今天几度", "playback": "xiaoai"})
    assert r_tts.status_code == 200
    d_tts = r_tts.json()
    assert d_tts["ok"] is True and d_tts["xiaoai_mode"] == "ha_tts" and d_tts["audio_played"] is True
    assert len(desk_client.service_calls) == 1
    dom2, svc2, payload2 = desk_client.service_calls[0]
    assert (dom2, svc2) == ("tts", "speak")
    assert payload2["entity_id"] == "tts.openai"
    assert payload2["media_player_entity_id"] == "media_player.test_xiaoai_play_control"
    assert payload2["cache"] is True
    assert "language" not in payload2
    assert not any("volume" in s for _, s, _ in desk_client.service_calls)

    # 4. Replay endpoint + ha-audio?playback=xiaoai + mac-mic playback=xiaoai
    desk_client.service_calls.clear()
    r_replay = client.post("/api/desk/voice/xiaoai-speak", json={"text": "重播一句"})
    assert r_replay.status_code == 200 and r_replay.json()["ok"] is True
    assert r_replay.json()["xiaoai_mode"] == "ha_tts"
    assert desk_client.service_calls[-1][0:2] == ("tts", "speak")

    desk_client.service_calls.clear()
    r_audio = client.post(
        "/api/desk/voice/ha-audio?playback=xiaoai",
        content=_make_tone_wav(0.5),
        headers={"Content-Type": "audio/wav"},
    )
    assert r_audio.status_code == 200 and r_audio.json()["ok"] is True
    assert r_audio.json()["xiaoai_mode"] == "ha_tts" and r_audio.json()["clip_url"] == ""
    assert desk_client.service_calls[-1][0:2] == ("tts", "speak")

    # Toggle back OFF -> mac-mic job uses native mode
    client.post("/api/desk/voice/xiaoai-voice", json={"use_tts": False})
    desk_client.service_calls.clear()
    s_mac = client.post("/api/desk/voice/mac-mic/start", json={"target": "ha", "playback": "xiaoai"})
    assert s_mac.status_code == 200
    jid = s_mac.json()["job_id"]
    # Active xiaoai playback was stopped before opening the mic
    assert any(s == "media_pause" for _, s, _ in desk_client.service_calls)
    desk_client.service_calls.clear()
    rec.finish(_make_tone_wav(0.5))
    j_done = client.get(f"/api/desk/voice/mac-mic/jobs/{jid}").json()["job"]
    assert j_done["state"] == "done" and j_done["xiaoai_mode"] == "native" and j_done["audio_played"] is True
    assert [(d, s) for d, s, _ in desk_client.service_calls] == [("notify", "send_message")]

    # Explicit playback="xiaoai" stop works even after active timer expires
    desk_client.service_calls.clear()
    rt._desk_voice._xiaoai_active_until = 0.0
    r_force_stop = client.post("/api/desk/voice/stop", json={"playback": "xiaoai"}).json()
    assert r_force_stop["ok"] is True and r_force_stop["xiaoai_stopped"] is True
    assert [(d, s) for d, s, _ in desk_client.service_calls] == [
        ("notify", "send_message"),
        ("media_player", "media_pause"),
    ]

    # Zero mutation to HaVoiceService (Stream Deck / /ipad)
    assert voice_svc.get_status()["session"] == before_session
    assert ha_svc_client.calls == [] and ha_svc_player.played == []


def test_reader_markdown_renderer_safe_and_structured():
    from turing_screen.desk.reader_md import render_markdown_to_html, render_message_blocks_html

    md = (
        "# Title <script>alert(1)</script>\n\n"
        "Use `x < y` and **bold** and [doc](https://example.com) and [file](file:///tmp/a.py)\n\n"
        "> quoted line\n\n"
        "- [x] done item\n"
        "- [ ] todo item\n\n"
        "| col1 | col2 |\n"
        "| --- | --- |\n"
        "| **a** | `b` |\n\n"
        "```python\n"
        "print('<b>raw</b>')\n"
        "```\n"
    )
    rendered = render_markdown_to_html(md)
    assert "<script>" not in rendered and "&lt;script&gt;" in rendered
    assert "<h3>Title &lt;script&gt;alert(1)&lt;/script&gt;</h3>" in rendered
    assert "<code>x &lt; y</code>" in rendered
    assert "<strong>bold</strong>" in rendered
    # Links never render clickable <a> tags that break iOS 9 standalone fullscreen
    assert "<a " not in rendered
    assert '<span class="md-link">doc</span>' in rendered
    assert "<code>file</code>" in rendered
    assert "<blockquote>quoted line</blockquote>" in rendered
    assert 'class="chk done"' in rendered and 'class="chk"' in rendered
    assert '<div class="tbl-wrap"><table>' in rendered
    assert '<div class="code-box"><div class="code-hdr">python</div>' in rendered
    assert "&lt;b&gt;raw&lt;/b&gt;" in rendered

    blocks_html = render_message_blocks_html(
        [
            {"type": "text", "text": "Look here"},
            {"type": "image-ref", "path": "/secret/path/shot_123.png"},
        ]
    )
    assert "<p>Look here</p>" in blocks_html
    assert "/secret/path/" not in blocks_html
    assert "shot_123.png" in blocks_html and 'class="img-chip"' in blocks_html

    interrupted = render_markdown_to_html("1. 第一步\n- 子项\n2. 第二步\n3. 第三步")
    assert "<ol><li>第一步</li></ol>" in interrupted
    assert "<ul><li>子项</li></ul>" in interrupted
    assert '<ol start="2"><li>第二步</li><li>第三步</li></ol>' in interrupted


def test_ipad2_sqlite_pagination_context_and_fallback(tmp_path):
    import sqlite3

    db_path = tmp_path / "agent-session-domain.db"
    con = sqlite3.connect(str(db_path))
    con.executescript(
        """
        CREATE TABLE agent_session_records (session_id TEXT PRIMARY KEY, record_json TEXT NOT NULL);
        CREATE TABLE journal_chat_state (session_id TEXT PRIMARY KEY, workspace_id TEXT, epoch TEXT, last_activity_at INTEGER DEFAULT 0);
        CREATE TABLE journal_items (
          session_id TEXT, epoch TEXT, item_id TEXT, ordinal INTEGER, sequence INTEGER,
          sequence_index INTEGER, hidden INTEGER, root INTEGER, kind TEXT, message_role TEXT,
          context_window INTEGER, lifecycle_state TEXT, live_work INTEGER, payload_json TEXT
        );
        """
    )
    sid = "sess-sqlite-12345"
    con.execute(
        "INSERT INTO agent_session_records VALUES (?, ?)",
        (
            sid,
            json.dumps(
                {
                    "provider": "antigravity",
                    "conversationName": "iPad 2 Reader",
                    "launchDirectory": "/Users/test/turing-screen-mcp",
                    "options": {"model": "gemini-pro-orchestrator-neon", "effort": "high"},
                }
            ),
        ),
    )
    con.execute("INSERT INTO journal_chat_state VALUES (?, ?, ?, ?)", (sid, "ws1", "ep1", 1000))
    con.execute("INSERT INTO journal_chat_state VALUES (?, ?, ?, ?)", ("sess-other-999", "ws1", "ep-other", 2000))

    clk = _FakeClock()
    now_ms = int(clk() * 1000)
    # 15 pure messages (alternating user/assistant) + 3 tool-calls + 1 reasoning + 1 context_window
    for idx in range(15):
        role = "user" if idx % 2 == 0 else "assistant"
        long_txt = f"msg-{idx} " + ("x" * 2600 if idx == 14 else "body")
        con.execute(
            "INSERT INTO journal_items VALUES (?, ?, ?, ?, ?, ?, 0, 1, 'message', ?, 0, NULL, 0, ?)",
            (
                sid,
                "ep1",
                f"it-{idx}",
                idx,
                idx + 1,
                0,
                role,
                json.dumps(
                    {
                        "observedAt": now_ms,
                        "body": {"blocks": [{"type": "text", "text": long_txt}]},
                    }
                ),
            ),
        )
    for t_idx in range(3):
        con.execute(
            "INSERT INTO journal_items VALUES (?, ?, ?, ?, ?, ?, 0, 1, 'tool-call', NULL, 0, NULL, 0, '{}')",
            (sid, "ep1", f"tool-{t_idx}", 100 + t_idx, 100 + t_idx, 0),
        )
    con.execute(
        "INSERT INTO journal_items VALUES (?, ?, ?, 110, 110, 0, 0, 1, 'message', 'reasoning', 0, NULL, 0, '{}')",
        (sid, "ep1", "reason-1"),
    )
    con.execute(
        "INSERT INTO journal_items VALUES (?, ?, ?, 120, 120, 0, 0, 1, 'turn', NULL, 1, NULL, 0, ?)",
        (
            sid,
            "ep1",
            "cw-1",
            json.dumps(
                {
                    "body": {
                        "contextUsage": {
                            "used": {
                                "kind": "estimate",
                                "usage": {"inputTokens": 420000, "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0, "outputTokens": 0},
                            },
                            "window": {"tokens": 1000000},
                        }
                    }
                }
            ),
        ),
    )
    con.commit()
    con.close()

    rt, *_, hub, _ = _make_runtime(tmp_path, orca_enabled=True, desk_enabled=True, clock=clk)
    hub._domain_db_path = db_path
    hub._custom_options_fn = True
    hub._agent_runner = lambda cmd, _t: (
        0,
        json.dumps(
            {
                "ok": True,
                "result": {
                    "agent": "codex",
                    "entries": [{"kind": "message", "role": "assistant", "text": "fallback **ok**"}],
                },
            }
        ),
        "",
    )
    client = TestClient(create_app(rt, manage_lifecycle=False))

    # Page 1: newest 10 of 15 pure messages; no 2400-char truncation!
    p1 = client.get(f"/api/desk/ipad2/conversations/{sid}?limit=10")
    assert p1.status_code == 200
    d1 = p1.json()
    assert d1["ok"] is True and d1["source"] == "sqlite"
    assert d1["unchanged"] is False and d1["sync_key"]
    assert d1["total_messages"] == 15 and d1["filtered_count"] == 5
    assert d1["has_more"] is True and d1["next_before"]
    assert d1["context_percent"] == 42.0
    assert d1["is_working"] is False
    assert d1["model_label"] == "Orchestrator (Neon)" and d1["effort_label"] == "高"
    assert d1["workspace"] == "turing-screen-mcp" and d1["title"] == "iPad 2 Reader"
    assert len(d1["messages"]) == 10
    assert "msg-5 " in d1["messages"][0]["html"]
    assert "x" * 2600 in d1["messages"][-1]["html"]

    # Conditional sync short-circuit when sync_key matches (still carries other-session update signal)
    psame = client.get(f"/api/desk/ipad2/conversations/{sid}?limit=10&if_key={d1['sync_key']}&list_ts=1500")
    assert psame.status_code == 200
    dsame = psame.json()
    assert dsame["ok"] is True and dsame["unchanged"] is True and dsame["is_working"] is False
    assert dsame["global_activity_at"] == 2000
    assert dsame["other_updated_count"] == 1
    assert dsame["other_updated_ids"] == ["sess-other-999"]
    assert "messages" not in dsame

    # Page 2: older 5 pure messages via before cursor
    p2 = client.get(f"/api/desk/ipad2/conversations/{sid}?limit=10&before={d1['next_before']}")
    assert p2.status_code == 200
    d2 = p2.json()
    assert d2["has_more"] is False and len(d2["messages"]) == 5
    assert "msg-0 " in d2["messages"][0]["html"] and "msg-4 " in d2["messages"][-1]["html"]

    # Inserting an active live_work item flips is_working to True and busts sync_key
    con_w = sqlite3.connect(str(db_path))
    con_w.execute(
        "INSERT INTO journal_items VALUES (?, 'ep1', 'live-1', 130, 130, 0, 0, 1, 'tool-call', NULL, 0, 'running', 1, '{}')",
        (sid,),
    )
    con_w.commit()
    con_w.close()
    pw = client.get(f"/api/desk/ipad2/conversations/{sid}?limit=10&if_key={d1['sync_key']}")
    assert pw.status_code == 200
    dw = pw.json()
    assert dw["unchanged"] is False and dw["is_working"] is True and dw["sync_key"] != d1["sync_key"]
    pw_same = client.get(f"/api/desk/ipad2/conversations/{sid}?limit=10&if_key={dw['sync_key']}")
    assert pw_same.status_code == 200
    assert pw_same.json()["unchanged"] is True and pw_same.json()["is_working"] is True

    # Unknown session falls back cleanly to CLI read
    pf = client.get("/api/desk/ipad2/conversations/missing-sess-999?limit=10")
    assert pf.status_code == 200
    df = pf.json()
    assert df["source"] == "cli_fallback"
    assert "<strong>ok</strong>" in df["messages"][0]["html"]


def test_ipad2_list_context_clear_and_deep_review(tmp_path):
    import sqlite3

    db_path = tmp_path / "agent-session-domain.db"
    con = sqlite3.connect(str(db_path))
    con.executescript(
        """
        CREATE TABLE agent_session_records (session_id TEXT PRIMARY KEY, record_json TEXT NOT NULL);
        CREATE TABLE journal_chat_state (session_id TEXT PRIMARY KEY, workspace_id TEXT, epoch TEXT, last_activity_at INTEGER DEFAULT 0);
        CREATE TABLE journal_items (
          session_id TEXT, epoch TEXT, item_id TEXT, ordinal INTEGER, sequence INTEGER,
          sequence_index INTEGER, hidden INTEGER, root INTEGER, kind TEXT, message_role TEXT,
          context_window INTEGER, lifecycle_state TEXT, live_work INTEGER, payload_json TEXT
        );
        """
    )
    con.execute("INSERT INTO journal_chat_state VALUES ('sess-git-111', 'ws1', 'ep1', 1000)")
    con.execute("INSERT INTO journal_chat_state VALUES ('sess-fld-222', 'ws2', 'ep2', 900)")
    con.execute(
        "INSERT INTO journal_items VALUES ('sess-git-111', 'ep1', 'cw1', 1, 1, 0, 0, 1, 'turn', NULL, 1, NULL, 0, ?)",
        (
            json.dumps(
                {
                    "body": {
                        "contextUsage": {
                            "used": {"kind": "report", "percentage": 42.3},
                        }
                    }
                }
            ),
        ),
    )
    con.commit()
    con.close()

    clk = _FakeClock()
    now_ms = int(clk() * 1000)
    agent_calls: list[list[str]] = []
    suggest_calls: list[list[str]] = []
    suggest_mode = {"clear_ok": True}

    def _suggest_runner(cmd: list[str], _t: float) -> tuple[int, str, str]:
        suggest_calls.append(cmd)
        method = cmd[5]
        if method == "suggest.selectSession":
            data = json.loads(cmd[cmd.index("--data") + 1])
            return 0, json.dumps(
                {
                    "ok": True,
                    "result": {
                        "result": {
                            "status": "ready",
                            "workspaceKey": "ws-1",
                            "activeSessionId": data["orcaSessionId"],
                        }
                    },
                }
            ), ""
        if method == "suggest.contextAction":
            data = json.loads(cmd[cmd.index("--data") + 1])
            if not suggest_mode["clear_ok"]:
                return 0, json.dumps({"ok": True, "result": {"result": {"ok": False, "message": "unsupported"}}}), ""
            return 0, json.dumps(
                {
                    "ok": True,
                    "result": {"result": {"ok": True, "message": f"cleared {data['command']}"}},
                }
            ), ""
        if method == "suggest.get":
            return 0, json.dumps(
                {"ok": True, "result": {"result": {"status": "ready", "workspaceKey": "ws-1", "activeSessionId": "sess-git-111"}}}
            ), ""
        return 1, "", "unsupported"

    def _agent_runner(cmd: list[str], _t: float) -> tuple[int, str, str]:
        agent_calls.append(cmd)
        sub = cmd[2]
        if sub == "list":
            return 0, json.dumps(
                {
                    "ok": True,
                    "result": {
                        "agents": [
                            {
                                "orcaSessionId": "sess-git-111",
                                "kind": "chat",
                                "agent": "antigravity",
                                "state": "waiting",
                                "worktreeId": "repo-uuid::/Users/test/turing-screen-mcp",
                                "workspace": "main",
                                "title": "Git session",
                                "updatedAt": now_ms,
                            },
                            {
                                "orcaSessionId": "sess-fld-222",
                                "kind": "chat",
                                "agent": "pi",
                                "state": "done",
                                "worktreeId": "folder:fld-uuid-123",
                                "workspace": "Obs",
                                "title": "Folder session",
                                "updatedAt": now_ms - 1000,
                            },
                            {
                                "orcaSessionId": "sess-dsh-444",
                                "kind": "chat",
                                "agent": "dsh",
                                "state": "done",
                                "worktreeId": "folder:fld-dsh-444",
                                "workspace": "Lab",
                                "title": "DSH session",
                                "updatedAt": now_ms - 2000,
                            },
                        ]
                    },
                }
            ), ""
        if sub == "show":
            return 0, json.dumps(
                {
                    "ok": True,
                    "result": {
                        "orcaSessionId": "sess-show-333",
                        "places": [
                            {
                                "orcaSessionId": "sess-show-333",
                                "agent": "codex",
                                "worktreeId": "repo-show::/Users/test/demo",
                                "workspace": "demo",
                            }
                        ],
                    },
                }
            ), ""
        if sub == "launch":
            return 0, json.dumps(
                {"ok": True, "result": {"session": {"orcaSessionId": "sess-dr-new-999"}}}
            ), ""
        if sub == "models":
            return 0, json.dumps(
                {
                    "ok": True,
                    "result": [
                        {
                            "agent": "codex",
                            "defaultModel": None,
                            "models": [
                                {"id": "gpt-6.3-astra", "label": "GPT-6.3-Astra", "efforts": [{"value": "low"}, {"value": "medium"}, {"value": "high"}, {"value": "xhigh"}]},
                            ],
                        },
                        {
                            "agent": "antigravity",
                            "defaultModel": None,
                            "models": [
                                {"id": "gemini-4-neon", "label": "Gemini Neon", "efforts": [{"value": "low"}, {"value": "medium"}, {"value": "high"}, {"value": "xhigh"}]},
                                {"id": "gemini-pro-orchestrator-neon", "label": "Orchestrator (Neon)", "efforts": []},
                            ],
                        },
                        {
                            "agent": "pi",
                            "defaultModel": None,
                            "models": [
                                {"id": "omlx/qw38", "label": "qw38", "efforts": [{"value": "off"}, {"value": "low"}, {"value": "medium"}, {"value": "high"}]},
                            ],
                        },
                        {
                            "agent": "dsh",
                            "defaultModel": None,
                            "models": [
                                {"id": '["deepseek-official","deepseek-flash"]', "label": "DeepSeek-V4.1-Flash", "efforts": [{"value": "off"}, {"value": "low"}, {"value": "high"}, {"value": "max"}]},
                            ],
                        },
                    ],
                }
            ), ""
        if sub == "send":
            return 0, json.dumps({"ok": True, "result": {"accepted": True}}), ""
        return 1, "", "unsupported"

    rt, *_, hub, _ = _make_runtime(tmp_path, orca_enabled=True, desk_enabled=True, clock=clk)
    hub._domain_db_path = db_path
    hub._custom_options_fn = True
    hub._session_options_fn = lambda _sids: {}
    hub._agent_runner = _agent_runner
    hub.suggest._runner = _suggest_runner
    client = TestClient(create_app(rt, manage_lifecycle=False))

    # 1. Batch SQLite context_percent + agent_id + worktree_id in list_conversations
    r_list = client.get("/api/desk/orca/conversations?limit=8&refresh=1")
    assert r_list.status_code == 200
    convs = {c["id"]: c for c in r_list.json()["conversations"]}
    assert convs["sess-git-111"]["context_percent"] == 42.3
    assert convs["sess-git-111"]["agent_id"] == "antigravity"
    assert convs["sess-git-111"]["worktree_id"] == "repo-uuid::/Users/test/turing-screen-mcp"
    assert convs["sess-git-111"]["workspace"] == "turing-screen-mcp"
    assert convs["sess-git-111"]["branch"] == "main"
    assert convs["sess-fld-222"]["context_percent"] is None
    assert convs["sess-fld-222"]["worktree_id"] == "folder:fld-uuid-123"
    assert convs["sess-fld-222"]["workspace"] == "Obs"
    assert convs["sess-fld-222"]["branch"] == ""
    assert DeskOrcaHub._resolve_project_and_branch("repo::/Users/test/magicinput", "feat-voice") == ("magicinput", "feat-voice")
    assert DeskOrcaHub._resolve_project_and_branch("repo::/Users/test/.orca/worktrees/turing-screen-mcp/feat-ui", "feat-ui") == ("turing-screen-mcp", "feat-ui")

    # 2. Clear via suggest.contextAction('/clear') when available
    r_clr = client.post("/api/desk/orca/conversations/sess-git-111/clear", json={})
    assert r_clr.status_code == 200 and r_clr.json()["ok"] is True
    assert r_clr.json()["command"] == "/clear"
    ctx_cmds = [json.loads(c[c.index("--data") + 1]) for c in suggest_calls if c[5] == "suggest.contextAction"]
    assert ctx_cmds[-1]["command"] == "/clear"

    # 3. Clear fallback to agent send '/clear' when suggest returns non-ok
    suggest_mode["clear_ok"] = False
    agent_calls.clear()
    r_clr_fb = client.post("/api/desk/orca/conversations/sess-git-111/clear", json={})
    assert r_clr_fb.status_code == 200 and r_clr_fb.json()["via"] == "agent_send"
    send_cmds = [c for c in agent_calls if c[2] == "send"]
    assert len(send_cmds) == 1 and send_cmds[0][send_cmds[0].index("--text") + 1] == "/clear"

    # 4. Deep-review normalizes repo::path -> id:repo::path, omits --focus, uses native skill prefix per agent
    agent_calls.clear()
    r_dr_git = client.post(
        "/api/desk/ipad2/conversations/sess-git-111/deep-review",
        json={"agent": "codex", "scope": "仅审 desk/ipad2"},
    )
    assert r_dr_git.status_code == 200
    d_git = r_dr_git.json()
    assert d_git["ok"] is True and d_git["new_session_id"] == "sess-dr-new-999"
    launch_git = [c for c in agent_calls if c[2] == "launch"][0]
    assert "--focus" not in launch_git
    assert launch_git[launch_git.index("--agent") + 1] == "codex"
    assert launch_git[launch_git.index("--worktree") + 1] == "id:repo-uuid::/Users/test/turing-screen-mcp"
    assert launch_git[launch_git.index("--surface") + 1] == "chat"
    assert launch_git[launch_git.index("--prompt") + 1] == "$deep-review 仅审 desk/ipad2"
    assert "--model" not in launch_git and "--effort" not in launch_git
    assert not any(c[2] == "models" for c in agent_calls)

    # 5. Deep-review keeps folder:<uuid> unchanged and maps pi -> /skill:deep-review
    agent_calls.clear()
    r_dr_fld = client.post("/api/desk/ipad2/conversations/sess-fld-222/deep-review", json={})
    assert r_dr_fld.status_code == 200
    launch_fld = [c for c in agent_calls if c[2] == "launch"][0]
    assert launch_fld[launch_fld.index("--agent") + 1] == "pi"
    assert launch_fld[launch_fld.index("--worktree") + 1] == "folder:fld-uuid-123"
    assert launch_fld[launch_fld.index("--prompt") + 1] == "/skill:deep-review"

    # 5b. Deep-review maps antigravity -> /deep-review and dsh -> pure-text fallback
    agent_calls.clear()
    assert client.post("/api/desk/ipad2/conversations/sess-git-111/deep-review", json={}).status_code == 200
    launch_agy = [c for c in agent_calls if c[2] == "launch"][0]
    assert launch_agy[launch_agy.index("--prompt") + 1] == "/deep-review"

    agent_calls.clear()
    assert client.post("/api/desk/ipad2/conversations/sess-dsh-444/deep-review", json={"scope": "desk"}).status_code == 200
    launch_dsh = [c for c in agent_calls if c[2] == "launch"][0]
    assert launch_dsh[launch_dsh.index("--prompt") + 1] == "请使用 deep-review 技能，先执行第一阶段只读审计并输出编号重构清单。审查范围：desk"

    # 6. Cache miss resolves via `orca agent show` places[0]
    agent_calls.clear()
    r_dr_show = client.post("/api/desk/ipad2/conversations/sess-show-333/deep-review", json={})
    assert r_dr_show.status_code == 200
    assert any(c[2] == "show" for c in agent_calls)
    launch_show = [c for c in agent_calls if c[2] == "launch"][0]
    assert launch_show[launch_show.index("--agent") + 1] == "codex"
    assert launch_show[launch_show.index("--worktree") + 1] == "id:repo-show::/Users/test/demo"
    assert launch_show[launch_show.index("--prompt") + 1] == "$deep-review"

    # 7. Tidy uses native skill prefix per agent + pure-text fallback for dsh
    expected_tidy = [
        ("sess-git-111", "/tidy"),
        ("sess-show-333", "$tidy"),
        ("sess-fld-222", "/skill:tidy"),
        ("sess-dsh-444", "请使用 tidy 技能，对当前未提交改动做一次轻重整。"),
    ]
    for t_sid, t_prompt in expected_tidy:
        agent_calls.clear()
        r_td = client.post(f"/api/desk/ipad2/conversations/{t_sid}/tidy", json={})
        assert r_td.status_code == 200 and r_td.json()["prompt"] == t_prompt
        s_cmd = [c for c in agent_calls if c[2] == "send"][0]
        assert s_cmd[s_cmd.index("--text") + 1] == t_prompt

    # 8. Explicit effort resolves compatible --model + --effort per engine
    # 8a. codex + high -> gpt-6.3-astra + high
    agent_calls.clear()
    r_ef_cx = client.post(
        "/api/desk/ipad2/conversations/sess-git-111/deep-review",
        json={"agent": "codex", "effort": "high"},
    )
    assert r_ef_cx.status_code == 200
    assert r_ef_cx.json()["model"] == "gpt-6.3-astra" and r_ef_cx.json()["effort"] == "high"
    launch_ef_cx = [c for c in agent_calls if c[2] == "launch"][0]
    assert launch_ef_cx[launch_ef_cx.index("--model") + 1] == "gpt-6.3-astra"
    assert launch_ef_cx[launch_ef_cx.index("--effort") + 1] == "high"

    # 8b. antigravity on orchestrator (efforts=[]) + high -> picks gemini-4-neon + high
    agent_calls.clear()
    hub._session_options_fn = lambda _sids: {"sess-git-111": {"model": "gemini-pro-orchestrator-neon", "effort": ""}}
    client.get("/api/desk/orca/conversations?limit=8&refresh=1")
    r_ef_agy = client.post(
        "/api/desk/ipad2/conversations/sess-git-111/deep-review",
        json={"effort": "high"},
    )
    assert r_ef_agy.status_code == 200
    assert r_ef_agy.json()["model"] == "gemini-4-neon" and r_ef_agy.json()["effort"] == "high"

    # 8c. dsh + medium -> falls back to high; pi + xhigh -> falls back to high
    r_ef_dsh = client.post(
        "/api/desk/ipad2/conversations/sess-dsh-444/deep-review",
        json={"effort": "medium"},
    )
    assert r_ef_dsh.status_code == 200
    assert r_ef_dsh.json()["model"] == '["deepseek-official","deepseek-flash"]'
    assert r_ef_dsh.json()["effort"] == "high"

    r_ef_pi = client.post(
        "/api/desk/ipad2/conversations/sess-fld-222/deep-review",
        json={"effort": "xhigh"},
    )
    assert r_ef_pi.status_code == 200
    assert r_ef_pi.json()["model"] == "omlx/qw38" and r_ef_pi.json()["effort"] == "high"

    # 9. Invalid agent and effort rejected
    assert client.post("/api/desk/ipad2/conversations/sess-git-111/deep-review", json={"agent": "bad agent!"}).status_code == 400
    assert client.post("/api/desk/ipad2/conversations/sess-git-111/deep-review", json={"effort": "bogus"}).status_code == 400


def test_ipad2_annotation_upload_and_send(tmp_path):
    sent_texts: list[str] = []
    clk = _FakeClock()
    rt, *_, hub, _ = _make_runtime(tmp_path, orca_enabled=True, desk_enabled=True, clock=clk)
    ann_dir = tmp_path / "annotations"
    hub._annotations_dir = ann_dir

    def _agent_runner(cmd: list[str], _t: float) -> tuple[int, str, str]:
        if cmd[2] == "send":
            sent_texts.append(cmd[cmd.index("--text") + 1])
            return 0, json.dumps({"ok": True, "result": {"accepted": True}}), ""
        return 1, "", "unsupported"

    hub._agent_runner = _agent_runner
    client = TestClient(create_app(rt, manage_lifecycle=False))

    # Build a valid small JPEG data URL
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), (189, 87, 53)).save(buf, format="JPEG")
    import base64 as _b64

    jpg_url = "data:image/jpeg;base64," + _b64.b64encode(buf.getvalue()).decode("ascii")
    r_ok = client.post(
        "/api/desk/ipad2/conversations/sess-ann-12345/photo",
        json={"image_data_url": jpg_url, "caption": "红圈这里字再大一点"},
    )
    assert r_ok.status_code == 200
    data = r_ok.json()
    assert data["ok"] is True
    saved_path = Path(data["image_path"])
    assert saved_path.is_file() and saved_path.parent == ann_dir.resolve()
    assert saved_path.suffix == ".jpg"
    assert len(sent_texts) == 1
    assert str(saved_path) in sent_texts[0]
    assert "红圈这里字再大一点" in sent_texts[0]

    # Invalid payload / non-image rejected
    r_bad = client.post(
        "/api/desk/ipad2/conversations/sess-ann-12345/photo",
        json={"image_data_url": "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=", "caption": ""},
    )
    assert r_bad.status_code == 400
    r_corrupt = client.post(
        "/api/desk/ipad2/conversations/sess-ann-12345/photo",
        json={"image_data_url": "data:image/jpeg;base64," + _b64.b64encode(b"not-a-jpeg").decode("ascii")},
    )
    assert r_corrupt.status_code == 400

    # Pruning keeps at most max_keep images
    code_p, _ = hub.save_and_send_annotation("sess-ann-12345", jpg_url, max_keep=1)
    assert code_p == 200
    remaining = [p for p in ann_dir.iterdir() if p.is_file() and p.suffix.lower() in (".jpg", ".png")]
    assert len(remaining) == 1


def test_ipad2_helper_config_routing_and_dispatch(tmp_path):
    assert DeskOrcaHub._parse_helper_route("@pi/omlx/qw38") == ("pi", "omlx/qw38")
    assert DeskOrcaHub._parse_helper_route("@dsh/jx/flash") == ("dsh", "jx/flash")
    assert DeskOrcaHub._parse_helper_route("@default") == ("", "")
    assert DeskOrcaHub._parse_helper_route("omlx/qw38") == ("dsh", "omlx/qw38")
    assert DeskOrcaHub._parse_helper_route("") == ("dsh", "")
    assert DeskOrcaHub._extract_launched_session_id({"outcome": {"kind": "chat", "handle": "orca_session_id:sess-outcome-111"}}) == "sess-outcome-111"
    assert DeskOrcaHub._extract_launched_session_id({"launch": {"outcome": {"kind": "chat", "handle": "orca_session_id:sess-launch-222"}}}) == "sess-launch-222"
    assert DeskOrcaHub._extract_launched_session_id({"outcome": {"kind": "terminal", "handle": "term-abc-123"}}) == ""

    clk = _FakeClock()
    now_ms = int(clk() * 1000)
    agent_calls: list[list[str]] = []
    suggest_calls: list[list[str]] = []
    resolved_after_send = {"sid": ""}

    def _suggest_runner(cmd: list[str], _t: float) -> tuple[int, str, str]:
        suggest_calls.append(cmd)
        method = cmd[5]
        if method == "suggest.get":
            return 0, json.dumps(
                {
                    "ok": True,
                    "result": {
                        "result": {
                            "status": "ready",
                            "workspaceKey": "ws-focus",
                            "activeSessionId": "sess-focus-111",
                            "sessions": [{"orcaSessionId": "sess-focus-111", "label": "Main", "active": True}],
                            "helperModel": "@pi/omlx/qw38",
                            "helperQuickPrompts": ["检查改动并 commit", "推送当前分支 (push)", "release"],
                            "helperTarget": {
                                "model": "@pi/omlx/qw38",
                                "mode": "auto",
                                "resolvedSessionId": resolved_after_send["sid"],
                                "resolvedLabel": "后台新建 · qw38",
                                "resolvedState": "working" if resolved_after_send["sid"] else "",
                            },
                        }
                    },
                }
            ), ""
        if method == "suggest.sendHelper":
            resolved_after_send["sid"] = "sess-hp-sync-888"
            return 0, json.dumps(
                {
                    "ok": True,
                    "result": {"result": {"ok": True, "message": "已后台拉起轻量会话（qw38）并发送"}},
                }
            ), ""
        return 1, "", "unsupported"

    def _agent_runner(cmd: list[str], _t: float) -> tuple[int, str, str]:
        agent_calls.append(cmd)
        sub = cmd[2]
        if sub == "list":
            return 0, json.dumps(
                {
                    "ok": True,
                    "result": {
                        "agents": [
                            {
                                "orcaSessionId": "sess-focus-111",
                                "kind": "chat",
                                "agent": "antigravity",
                                "state": "done",
                                "worktreeId": "repo-a::/Users/test/turing-screen-mcp",
                                "workspace": "main",
                                "title": "Main",
                                "updatedAt": now_ms,
                            },
                            {
                                "orcaSessionId": "sess-other-222",
                                "kind": "chat",
                                "agent": "codex",
                                "state": "done",
                                "worktreeId": "repo-b::/Users/test/orca-suggest",
                                "workspace": "main",
                                "title": "Other",
                                "updatedAt": now_ms - 1000,
                            },
                        ]
                    },
                }
            ), ""
        if sub == "launch":
            return 0, json.dumps(
                {"ok": True, "result": {"outcome": {"kind": "chat", "handle": "orca_session_id:sess-hp-iso-999"}}}
            ), ""
        if sub == "send":
            return 0, json.dumps({"ok": True, "result": {"accepted": True}}), ""
        return 1, "", "unsupported"

    rt, *_, hub, _ = _make_runtime(tmp_path, orca_enabled=True, desk_enabled=True, clock=clk)
    hub._custom_options_fn = True
    hub._session_options_fn = lambda _sids: {}
    hub._agent_runner = _agent_runner
    hub.suggest._runner = _suggest_runner
    client = TestClient(create_app(rt, manage_lifecycle=False))
    client.get("/api/desk/orca/conversations?limit=8&refresh=1")

    # 1. Focused session GET config reports suggest_helper + live quick prompts
    r_cfg_f = client.get("/api/desk/ipad2/conversations/sess-focus-111/helper")
    assert r_cfg_f.status_code == 200
    cf = r_cfg_f.json()
    assert cf["workspace"] == "turing-screen-mcp"
    assert cf["helper_agent"] == "pi" and cf["helper_model_id"] == "omlx/qw38"
    assert cf["quick_prompts"] == ["检查改动并 commit", "推送当前分支 (push)", "release"]
    assert cf["route_mode"] == "suggest_helper"

    # 2. Non-focused session GET config reports isolated_launch
    r_cfg_o = client.get("/api/desk/ipad2/conversations/sess-other-222/helper")
    assert r_cfg_o.status_code == 200
    co = r_cfg_o.json()
    assert co["workspace"] == "orca-suggest"
    assert co["route_mode"] == "isolated_launch"

    # 3. Focused dispatch uses suggest.sendHelper with expectedWorkspaceKey
    suggest_calls.clear()
    r_send_f = client.post(
        "/api/desk/ipad2/conversations/sess-focus-111/helper",
        json={"text": "推送当前分支 (push)"},
    )
    assert r_send_f.status_code == 200
    df = r_send_f.json()
    assert df["ok"] is True and df["via"] == "suggest_helper"
    assert df["session_id"] == "sess-hp-sync-888"
    sh_calls = [c for c in suggest_calls if c[5] == "suggest.sendHelper"]
    assert len(sh_calls) == 1
    assert json.loads(sh_calls[0][sh_calls[0].index("--data") + 1]) == {
        "text": "推送当前分支 (push)",
        "expectedWorkspaceKey": "ws-focus",
    }

    # 4. Non-focused dispatch skips suggest.sendHelper and launches against its own repo without --focus
    suggest_calls.clear()
    agent_calls.clear()
    r_send_o = client.post(
        "/api/desk/ipad2/conversations/sess-other-222/helper",
        json={"text": "检查改动并 commit"},
    )
    assert r_send_o.status_code == 200
    do = r_send_o.json()
    assert do["ok"] is True and do["via"] == "isolated_launch"
    assert do["session_id"] == "sess-hp-iso-999"
    assert not any(c[5] == "suggest.sendHelper" for c in suggest_calls)
    launch_o = [c for c in agent_calls if c[2] == "launch"][0]
    assert "--focus" not in launch_o
    assert launch_o[launch_o.index("--agent") + 1] == "pi"
    assert launch_o[launch_o.index("--model") + 1] == "omlx/qw38"
    assert launch_o[launch_o.index("--worktree") + 1] == "id:repo-b::/Users/test/orca-suggest"

    # 5. Reuse existing open matching helper session (even when suggest resolvedSessionId is empty)
    resolved_after_send["sid"] = ""
    orig_list_runner = hub._agent_runner

    def _agent_runner_with_open_pi(cmd: list[str], t: float) -> tuple[int, str, str]:
        if cmd[2] == "list":
            agent_calls.append(cmd)
            return 0, json.dumps(
                {
                    "ok": True,
                    "result": {
                        "agents": [
                            {
                                "orcaSessionId": "sess-focus-111",
                                "kind": "chat",
                                "agent": "antigravity",
                                "state": "done",
                                "worktreeId": "repo-a::/Users/test/turing-screen-mcp",
                                "workspace": "main",
                                "title": "Main",
                                "updatedAt": now_ms,
                            },
                            {
                                "orcaSessionId": "sess-pi-open-777",
                                "kind": "chat",
                                "agent": "pi",
                                "state": "done",
                                "worktreeId": "repo-a::/Users/test/turing-screen-mcp",
                                "workspace": "main",
                                "title": "检查改动并 commit",
                                "updatedAt": now_ms + 500,
                            },
                        ]
                    },
                }
            ), ""
        return orig_list_runner(cmd, t)

    hub._agent_runner = _agent_runner_with_open_pi
    hub._session_options_fn = lambda _sids: {"sess-pi-open-777": {"model": "omlx/qw38", "effort": ""}}
    clk.advance(5.0)
    client.get("/api/desk/orca/conversations?limit=8&refresh=1")

    r_cfg_reuse = client.get("/api/desk/ipad2/conversations/sess-focus-111/helper")
    assert r_cfg_reuse.status_code == 200
    cr = r_cfg_reuse.json()
    assert cr["route_mode"] == "reuse_helper"
    assert cr["resolved_session_id"] == "sess-pi-open-777"

    suggest_calls.clear()
    agent_calls.clear()
    r_send_reuse = client.post(
        "/api/desk/ipad2/conversations/sess-focus-111/helper",
        json={"text": "推送当前分支 (push)"},
    )
    assert r_send_reuse.status_code == 200
    dr = r_send_reuse.json()
    assert dr["ok"] is True and dr["via"] == "reuse_helper"
    assert dr["session_id"] == "sess-pi-open-777"
    assert not any(c[2] == "launch" for c in agent_calls)
    assert not any(c[5] == "suggest.sendHelper" for c in suggest_calls)
    send_cmds = [c for c in agent_calls if c[2] == "send"]
    assert len(send_cmds) == 1 and "sess-pi-open-777" in send_cmds[0][3]

    # 6. Deleting reused session is detected immediately (even without advancing clock),
    #    and malformed handles from suggest.sendHelper reconcile to the real newly-created session ID
    def _agent_runner_after_delete(cmd: list[str], t: float) -> tuple[int, str, str]:
        if cmd[2] == "list":
            agent_calls.append(cmd)
            agents_now = [
                {
                    "orcaSessionId": "sess-focus-111",
                    "kind": "chat",
                    "agent": "antigravity",
                    "state": "done",
                    "worktreeId": "repo-a::/Users/test/turing-screen-mcp",
                    "workspace": "main",
                    "title": "Main",
                    "updatedAt": now_ms,
                }
            ]
            if resolved_after_send["sid"] == "structured:wrong:handle":
                agents_now.append(
                    {
                        "orcaSessionId": "sess-real-5a3ca3ca",
                        "kind": "chat",
                        "agent": "pi",
                        "state": "working",
                        "worktreeId": "repo-a::/Users/test/turing-screen-mcp",
                        "workspace": "main",
                        "title": "检查改动并 commit",
                        "updatedAt": now_ms + 900,
                    }
                )
            return 0, json.dumps({"ok": True, "result": {"agents": agents_now}}), ""
        return orig_list_runner(cmd, t)

    def _suggest_runner_bad_handle(cmd: list[str], t: float) -> tuple[int, str, str]:
        suggest_calls.append(cmd)
        if cmd[5] == "suggest.sendHelper":
            resolved_after_send["sid"] = "structured:wrong:handle"
            return 0, json.dumps(
                {"ok": True, "result": {"result": {"ok": True, "message": "已后台拉起轻量会话（qw38）并发送"}}}
            ), ""
        if cmd[5] == "suggest.get":
            return 0, json.dumps(
                {
                    "ok": True,
                    "result": {
                        "result": {
                            "status": "ready",
                            "workspaceKey": "ws-focus",
                            "activeSessionId": "sess-focus-111",
                            "sessions": [{"orcaSessionId": "sess-focus-111", "label": "Main", "active": True}],
                            "helperModel": "@pi/omlx/qw38",
                            "helperQuickPrompts": ["检查改动并 commit"],
                            "helperTarget": {
                                "model": "@pi/omlx/qw38",
                                "mode": "auto",
                                "resolvedSessionId": resolved_after_send["sid"],
                                "resolvedLabel": "后台新建 · qw38",
                                "resolvedState": "",
                            },
                        }
                    },
                }
            ), ""
        return _suggest_runner(cmd, t)

    hub._agent_runner = _agent_runner_after_delete
    hub.suggest._runner = _suggest_runner_bad_handle
    resolved_after_send["sid"] = ""
    # Do NOT advance clk — must bypass 3s list cache and notice sess-pi-open-777 was deleted!
    r_cfg_gone = client.get("/api/desk/ipad2/conversations/sess-focus-111/helper")
    assert r_cfg_gone.status_code == 200
    assert r_cfg_gone.json()["route_mode"] == "suggest_helper"
    assert r_cfg_gone.json()["resolved_session_id"] == ""

    r_send_reconcile = client.post(
        "/api/desk/ipad2/conversations/sess-focus-111/helper",
        json={"text": "检查改动并 commit"},
    )
    assert r_send_reconcile.status_code == 200
    drec = r_send_reconcile.json()
    assert drec["ok"] is True and drec["via"] == "suggest_helper"
    assert drec["session_id"] == "sess-real-5a3ca3ca"

    # 7. Empty text rejected
    assert client.post("/api/desk/ipad2/conversations/sess-focus-111/helper", json={"text": "   "}).status_code == 400


def test_ipad2_html_css_js_ios9_es5_and_zero_bloat(tmp_path):
    rt_on, *_ = _make_runtime(tmp_path / "on", orca_enabled=True, desk_enabled=True)
    client = TestClient(create_app(rt_on, manage_lifecycle=False))
    resp = client.get("/desk/ipad2")
    assert resp.status_code == 200
    html_text = resp.text
    for required in (
        'apple-mobile-web-app-capable',
        'id="topCollapseBtn"',
        'id="topExpandBtn"',
        'id="leftRailHandle"',
        'id="railCollapseBtn"',
        'id="railPullHint"',
        'id="railEnvs"',
        'id="tagEnv"',
        '/api/desk/orca/environments',
        'bindRailPullRefresh',
        'RAIL_PULL_TRIGGER_PX',
        'id="leftRailBadge"',
        'id="rightRail"',
        'id="rightRailHandle"',
        'id="rightRailCollapseBtn"',
        'id="rightRailBadge"',
        'id="themeIconPath"',
        'class="ico-18"',
        'class="ico-20"',
        'id="topBtn"',
        'id="lastAiBtn"',
        'id="botBtn"',
        'id="streamFoot"',
        'id="compactBtn"',
        'id="clearBtn"',
        'id="tidyBtn"',
        'id="deepReviewBtn"',
        'id="drOverlay"',
        'id="drEngines"',
        'id="drEfforts"',
        'data-effort="high"',
        'id="helperBtn"',
        '>LT<',
        'id="hpOverlay"',
        'id="hpPrompts"',
        'dispatchHelper',
        'M5 12a7 7 0 0 1 12-4.9',
        'ctx-chip',
        'conv-branch',
        'handleClear',
        'handleTidy',
        'launchDeepReview',
        'id="tagModel"',
        'id="tagEffort"',
        'id="tagCtx"',
        'id="micBtn"',
        'id="photoBtn"',
        'id="suggCycleBtn"',
        'id="markupCanvas"',
        'id="mkRotateBtn"',
        'id="mediaOverlay"',
        'id="mvImg"',
        'id="mvStage"',
        'id="mvCloseBtn"',
        "openMediaViewer",
        "closeMediaViewer",
        "BLANK_GIF_URI",
        "scrollToLastAiStart",
        "updateBotBtn",
        "preventBounceTouchStart",
        "AUTO_SYNC_IDLE_MS",
        "POST_IDLE_WAIT_MS",
        "postWatchMuted",
        "if_key",
        "list_ts",
        "suggIdx",
        "orcaEnabled: true",
    ):
        assert required in html_text, f"Missing {required} in /desk/ipad2 HTML"
    assert "POST_SEND_MAX_MS" not in html_text
    rail_hdr_match = re.search(r'<div class="rail-hdr">(.*?)</div>', html_text, flags=re.S)
    assert rail_hdr_match is not None
    rail_hdr_html = rail_hdr_match.group(1)
    assert 'id="railTitle"' in rail_hdr_html
    assert 'id="railCollapseBtn"' in rail_hdr_html
    assert len(re.findall(r"<button\b", rail_hdr_html)) == 1
    assert "M20 11a8 8 0 1 0 2 5.3" not in html_text
    assert "rbtn-sub" not in html_text
    assert ">标注<" not in html_text
    assert "拍照标注" not in html_text
    assert "旋转会清笔迹" in html_text
    assert "max-width: 960px" in html_text
    assert "max-width: 840px" not in html_text
    assert "margin-top: 38px" not in html_text
    assert ".hide-narrow" not in html_text
    assert ".msg.sys" not in html_text
    assert 'id="latestBtn"' not in html_text
    assert 'id="floatRestore"' not in html_text
    assert 'id="floatRefreshBtn"' not in html_text
    assert 'id="floatTopJumpBtn"' not in html_text
    assert 'id="floatLastAiBtn"' not in html_text
    assert 'id="floatBotBtn"' not in html_text
    assert 'id="floatBotJumpBtn"' not in html_text

    # Strict ES5 checks on raw ipad2.js and all rendered <script> blocks
    raw_js = (_WEB_DIR / "ipad2.js").read_text(encoding="utf-8")
    scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html_text, flags=re.S)
    assert len(scripts) >= 2
    for src in [raw_js] + scripts:
        for forbidden in (
            r"\bconst\b",
            r"\blet\b",
            r"=>",
            r"`",
            r"\basync\b",
            r"\bawait\b",
            r"\bfetch\(",
            r"\bPromise\b",
            r"Object\.assign",
            r"Array\.from",
            r"\bclass\s",
        ):
            assert re.search(forbidden, src) is None, f"Non-ES5 token {forbidden} found in ipad2 JS"

    # Strict iOS 9 + zero-bloat CSS checks on raw ipad2.css and rendered <style> blocks
    raw_css = (_WEB_DIR / "ipad2.css").read_text(encoding="utf-8")
    styles = re.findall(r"<style(?:\s[^>]*)?>(.*?)</style>", html_text, flags=re.S)
    for css in [raw_css] + styles:
        for forbidden_css in (
            r"var\(",
            r"\bgap\s*:",
            r"\brow-gap\s*:",
            r"\bcolumn-gap\s*:",
            r"\binset\s*:",
            r"display\s*:\s*grid",
            r"display\s*:\s*contents",
            r"box-shadow",
            r"backdrop-filter",
            r"\btransition\s*:",
            r"@keyframes",
            r"\banimation\s*:",
            r"linear-gradient",
            r"radial-gradient",
        ):
            assert re.search(forbidden_css, css) is None, f"Disallowed CSS {forbidden_css} found in ipad2 CSS"

    node_bin = shutil.which("node")
    if node_bin:
        for idx, src in enumerate([raw_js] + scripts):
            js_path = tmp_path / f"ipad2_{idx}.js"
            js_path.write_text(src, encoding="utf-8")
            chk = subprocess.run([node_bin, "--check", str(js_path)], capture_output=True, text=True, check=False)
            assert chk.returncode == 0, f"node --check failed #{idx}:\n{chk.stderr}"

    # Disabled desk console returns 404
    rt_dis, *_ = _make_runtime(tmp_path / "dis", desk_enabled=False)
    assert TestClient(create_app(rt_dis, manage_lifecycle=False)).get("/desk/ipad2").status_code == 404


def test_ipad2_rail_pull_refresh_behavior():
    node = shutil.which("node")
    if not node:
        return
    js = (_WEB_DIR / "ipad2.js").read_text(encoding="utf-8")
    pull_src = js[js.index("  function setRailPullHint("):js.index("  function handleRefresh()")]
    script = """
var assert = require("node:assert/strict");
var ORCA_ENABLED = true;
var RAIL_PULL_SHOW_PX = 14;
var RAIL_PULL_TRIGGER_PX = 55;
var State = {
  railPullBusy: false,
  railPullTimer: null,
  updatedConvMap: {a: true},
  otherUpdatedCount: 2,
  globalActivityAt: 12345,
  listSeenTs: 100,
  lastConvsRefreshTs: 100
};
var hintEl = {className: "rail-pull", textContent: ""};
var listeners = {};
var listEl = {
  scrollTop: 1,
  addEventListener: function (ev, fn) { listeners[ev] = fn; }
};
var els = {railPullHint: hintEl, convList: listEl};
var loadCalls = [];
var fetchConvCalls = 0;
var leftBadgeCalls = 0;
var renderRailCalls = 0;
var timers = [];
var nextTimerId = 1;
function byId(id) { return els[id] || null; }
function setTimeout(fn, ms) { var id = nextTimerId++; timers.push({id: id, fn: fn, ms: ms}); return id; }
function clearTimeout(id) { timers = timers.filter(function (t) { return t.id !== id; }); }
function loadConvs(force, preserveActive, switchToSid, retryLeft, doneCb) {
  loadCalls.push({force: force, preserveActive: preserveActive, switchToSid: switchToSid, retryLeft: retryLeft, doneCb: doneCb});
}
function fetchConversation() { fetchConvCalls += 1; }
function renderLeftBadge() { leftBadgeCalls += 1; }
function renderRail() { renderRailCalls += 1; }
function mkEv(x, y) {
  var ev = {touches: [{clientX: x, clientY: y}], prevented: false};
  ev.preventDefault = function () { ev.prevented = true; };
  return ev;
}
""" + pull_src + """
bindRailPullRefresh();

// 1. Overflowing list nudged to scrollTop=1: pull -> ready -> release triggers list-only refresh
listeners.touchstart(mkEv(10, 100));
var mv1 = mkEv(10, 120);
listeners.touchmove(mv1);
assert.equal(mv1.prevented, true);
assert.equal(hintEl.className, "rail-pull show");
assert.equal(hintEl.textContent, "↓ 下拉刷新列表");

var mv2 = mkEv(10, 165);
listeners.touchmove(mv2);
assert.equal(mv2.prevented, true);
assert.equal(hintEl.className, "rail-pull show ready");
assert.equal(hintEl.textContent, "↻ 松手刷新列表");

listeners.touchend({});
assert.equal(State.railPullBusy, true);
assert.equal(loadCalls.length, 1);
assert.equal(loadCalls[0].force, true);
assert.equal(loadCalls[0].preserveActive, true);
assert.equal(hintEl.className, "rail-pull show busy");

// Concurrent pull while busy is ignored
listeners.touchstart(mkEv(10, 100));
listeners.touchmove(mkEv(10, 180));
listeners.touchend({});
assert.equal(loadCalls.length, 1);

// Complete refresh
loadCalls[0].doneCb(true, "");
assert.equal(State.railPullBusy, false);
assert.deepEqual(State.updatedConvMap, {});
assert.equal(State.otherUpdatedCount, 0);
assert.equal(State.listSeenTs, 12345);
assert.equal(State.lastConvsRefreshTs, 12345);
assert.equal(leftBadgeCalls, 1);
assert.equal(renderRailCalls, 1);
assert.equal(fetchConvCalls, 0);
assert.equal(hintEl.className, "rail-pull show done");
assert.equal(timers.length, 1);
timers.shift().fn();
assert.equal(hintEl.className, "rail-pull");
assert.equal(hintEl.textContent, "");

// 2. Short pull (dy=30 < 55) hides hint and does not call loadConvs
listeners.touchstart(mkEv(10, 100));
var mvShort = mkEv(10, 130);
listeners.touchmove(mvShort);
assert.equal(mvShort.prevented, true);
assert.equal(hintEl.className, "rail-pull show");
listeners.touchend({});
assert.equal(loadCalls.length, 1);
assert.equal(hintEl.className, "rail-pull");

// 3. Starting scrolled down (scrollTop=40) ignores pull completely
listEl.scrollTop = 40;
listeners.touchstart(mkEv(10, 100));
var mvMid = mkEv(10, 180);
listeners.touchmove(mvMid);
assert.equal(mvMid.prevented, false);
listeners.touchend({});
assert.equal(loadCalls.length, 1);
assert.equal(hintEl.className, "rail-pull");

// 4. Dragging upward from top lets native scroll proceed
listEl.scrollTop = 1;
listeners.touchstart(mkEv(10, 100));
var mvUp = mkEv(10, 70);
listeners.touchmove(mvUp);
assert.equal(mvUp.prevented, false);
listeners.touchend({});
assert.equal(loadCalls.length, 1);
assert.equal(hintEl.className, "rail-pull");

// 5. Non-overflowing short list (scrollTop=0) works identically + error path hides after timer
listEl.scrollTop = 0;
listeners.touchstart(mkEv(10, 100));
var mvZero = mkEv(10, 165);
listeners.touchmove(mvZero);
assert.equal(mvZero.prevented, true);
listeners.touchend({});
assert.equal(loadCalls.length, 2);
loadCalls[1].doneCb(false, "离线");
assert.equal(State.railPullBusy, false);
assert.equal(hintEl.className, "rail-pull show err");
assert.equal(hintEl.textContent, "刷新失败：离线");
assert.equal(timers.length, 1);
timers.shift().fn();
assert.equal(hintEl.className, "rail-pull");
"""
    subprocess.run([node, "-"], input=script, text=True, check=True, timeout=10)


def test_desk_orca_remote_environments_read_and_send(tmp_path):
    clk = _FakeClock()
    rt, *_, hub, _ = _make_runtime(tmp_path, orca_enabled=True, desk_enabled=True, clock=clk)
    env_calls = 0
    agent_calls: list[list[str]] = []
    suggest_send_called = False
    options_called = False
    remote_fail_send = False
    remote_msg_text = "alpha " + ("L" * 2600)
    now_ms = int(clk() * 1000)

    def _suggest_runner(cmd: list[str], _timeout: float) -> tuple[int, str, str]:
        nonlocal suggest_send_called
        if len(cmd) > 5 and cmd[5] == "suggest.send":
            suggest_send_called = True
        return 0, json.dumps({"ok": True, "result": {"result": {"ok": True, "message": "should not happen"}}}), ""

    def _agent_runner(cmd: list[str], _timeout: float) -> tuple[int, str, str]:
        nonlocal env_calls
        agent_calls.append(cmd)
        if cmd[1:3] == ["environment", "list"]:
            env_calls += 1
            return 0, json.dumps(
                {
                    "ok": True,
                    "result": {
                        "environments": [
                            {"id": "env-84", "name": "84", "hostPlatform": "linux", "lastUsedAt": 1000},
                            {"id": "env-249", "name": "192.168.31.249", "hostPlatform": "win32", "lastUsedAt": 3000},
                            {"id": "env-86", "name": "192.168.31.86", "hostPlatform": "win32", "lastUsedAt": 2000},
                        ]
                    },
                }
            ), ""
        if cmd[1:3] == ["agent", "list"]:
            env_val = cmd[cmd.index("--environment") + 1]
            if env_val == "192.168.31.249":
                return 0, json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "agents": [
                                {
                                    "orcaSessionId": "rem-blekey-111",
                                    "kind": "chat",
                                    "agent": "antigravity",
                                    "state": "done",
                                    "worktreeId": "wt::E:\\git\\footkey",
                                    "workspace": "main",
                                    "title": "BLEKey Switch",
                                    "lastAssistantMessage": "OK",
                                    "updatedAt": now_ms - 1000,
                                }
                            ]
                        },
                    }
                ), ""
            return 0, json.dumps(
                {
                    "ok": True,
                    "result": {
                        "agents": [
                            {
                                "orcaSessionId": "local-sess-111",
                                "kind": "chat",
                                "agent": "pi",
                                "state": "done",
                                "worktreeId": "wt::/tmp/local-proj",
                                "workspace": "main",
                                "title": "Local Task",
                                "lastAssistantMessage": "Hi",
                                "updatedAt": now_ms - 2000,
                            }
                        ]
                    },
                }
            ), ""
        if cmd[1:3] == ["agent", "read"]:
            return 0, json.dumps(
                {
                    "ok": True,
                    "result": {
                        "agent": "antigravity",
                        "kind": "chat",
                        "state": "done",
                        "entries": [
                            {"kind": "message", "role": "user", "text": "check blekey"},
                            {"kind": "tool", "name": "read_file", "state": "completed"},
                            {"kind": "message", "role": "assistant", "text": remote_msg_text},
                        ],
                    },
                }
            ), ""
        if cmd[1:3] == ["agent", "send"]:
            if remote_fail_send:
                return 1, "", "remote offline"
            return 0, json.dumps({"ok": True, "result": {"accepted": True}}), ""
        return 1, "", "unsupported"

    def _opts_fn(_sids: list[str]) -> dict[str, dict[str, str]]:
        nonlocal options_called
        options_called = True
        return {}

    hub.suggest._runner = _suggest_runner
    hub._agent_runner = _agent_runner
    hub._custom_options_fn = True
    hub._session_options_fn = _opts_fn
    hub.suggest._state["available"] = True
    hub.suggest._state["activeSessionId"] = "rem-blekey-111"
    hub.suggest._state["workspaceKey"] = "ws-local"

    client = TestClient(create_app(rt, manage_lifecycle=False))

    # 1. Environments: local first, then sorted by lastUsedAt desc, cached 60s, refresh=1 bypasses
    e1 = client.get("/api/desk/orca/environments")
    assert e1.status_code == 200
    envs = e1.json()["environments"]
    assert [e["id"] for e in envs] == ["local", "192.168.31.249", "192.168.31.86", "84"]
    assert envs[0]["short_label"] == "本机" and envs[0]["is_local"] is True
    assert envs[1]["short_label"] == "249" and envs[1]["is_local"] is False
    assert envs[3]["short_label"] == "84"
    assert env_calls == 1
    clk.advance(10.0)
    assert client.get("/api/desk/orca/environments").status_code == 200
    assert env_calls == 1
    assert client.get("/api/desk/orca/environments?refresh=1").status_code == 200
    assert env_calls == 2

    # 2. Invalid env rejected with 400 on list, read, reader, and send
    for bad in ("--bad", "foo bar"):
        assert client.get("/api/desk/orca/conversations", params={"env": bad}).status_code == 400
        assert client.get("/api/desk/orca/conversations/rem-blekey-111", params={"env": bad}).status_code == 400
        assert client.get("/api/desk/ipad2/conversations/rem-blekey-111", params={"env": bad}).status_code == 400
        assert client.post("/api/desk/orca/conversations/rem-blekey-111/send", json={"text": "hi", "env": bad}).status_code == 400

    # 3. Remote list runs --environment, skips local SQLite options, parses Windows backslash path, isolates cache from local
    rl = client.get("/api/desk/orca/conversations?limit=15&env=192.168.31.249")
    assert rl.status_code == 200
    rld = rl.json()
    assert rld["env"] == "192.168.31.249"
    assert len(rld["conversations"]) == 1
    assert rld["conversations"][0]["workspace"] == "footkey"
    assert rld["conversations"][0]["env"] == "192.168.31.249"
    assert options_called is False
    assert agent_calls[-1][1:4] == ["agent", "list", "--environment"]
    assert agent_calls[-1][4] == "192.168.31.249"

    ll = client.get("/api/desk/orca/conversations?limit=15")
    assert ll.status_code == 200
    assert ll.json()["env"] == "local"
    assert ll.json()["conversations"][0]["id"] == "local-sess-111"
    assert options_called is True

    # 4. Remote reader skips local SQLite, requests --limit 100, keeps >2400 chars, content-based sync_key detects same-count change
    p1 = client.get("/api/desk/ipad2/conversations/rem-blekey-111?limit=50&env=192.168.31.249")
    assert p1.status_code == 200
    d1 = p1.json()
    assert d1["ok"] is True and d1["source"] == "remote_cli" and d1["env"] == "192.168.31.249"
    assert d1["title"] == "BLEKey Switch" and d1["workspace"] == "footkey"
    assert d1["context_percent"] is None
    assert "L" * 2600 in d1["messages"][-1]["html"]
    read_cmd = [c for c in agent_calls if c[1:3] == ["agent", "read"]][-1]
    assert "--environment" in read_cmd and read_cmd[read_cmd.index("--environment") + 1] == "192.168.31.249"
    assert read_cmd[read_cmd.index("--limit") + 1] == "100"

    psame = client.get(f"/api/desk/ipad2/conversations/rem-blekey-111?limit=50&env=192.168.31.249&if_key={d1['sync_key']}")
    assert psame.status_code == 200
    assert psame.json()["unchanged"] is True and psame.json()["source"] == "remote_cli"

    remote_msg_text = "beta updated reply"
    pchanged = client.get(f"/api/desk/ipad2/conversations/rem-blekey-111?limit=50&env=192.168.31.249&if_key={d1['sync_key']}")
    assert pchanged.status_code == 200
    dchg = pchanged.json()
    assert dchg["unchanged"] is False and dchg["sync_key"] != d1["sync_key"]
    assert "beta updated reply" in dchg["messages"][-1]["html"]

    # 5. Remote send passes --environment and NEVER falls back to Local Suggest on failure
    sr_ok = client.post("/api/desk/orca/conversations/rem-blekey-111/send", json={"text": "hello 249", "env": "192.168.31.249"})
    assert sr_ok.status_code == 200 and sr_ok.json()["env"] == "192.168.31.249"
    send_cmd = [c for c in agent_calls if c[1:3] == ["agent", "send"]][-1]
    assert send_cmd[send_cmd.index("--environment") + 1] == "192.168.31.249"

    remote_fail_send = True
    sr_fail = client.post("/api/desk/orca/conversations/rem-blekey-111/send", json={"text": "fail 249", "env": "192.168.31.249"})
    assert sr_fail.status_code == 503 and sr_fail.json()["ok"] is False
    assert suggest_send_called is False


def test_desk_orca_env_switch_disables_local_only_controls():
    node = shutil.which("node")
    if not node:
        return
    js = (_WEB_DIR / "app.js").read_text(encoding="utf-8")
    util_src = js[js.index("  var Util = {"):js.index("  var Api = {")]
    orca_src = js[js.index("  var OrcaView = {"):js.index("  var Poll = {")]
    poll_src = js[js.index("  var Poll = {"):js.index("  var App = {")]
    script = """
var assert = require("node:assert/strict");
var ORCA_ENABLED = true;
var ORCA_FONT_STEPS = [11, 12.5, 14];
var els = {};
function makeEl(id) {
  return {
    id: id,
    className: "",
    textContent: "",
    innerHTML: "",
    value: "",
    placeholder: "",
    title: "",
    disabled: false,
    type: "",
    style: { display: "" },
    children: [],
    scrollHeight: 200,
    scrollTop: 0,
    clientHeight: 100,
    appendChild: function (c) { this.children.push(c); },
    onclick: null
  };
}
[
  "orcaEnvBar", "orcaConvVertical", "orcaConvCount", "orcaTopDot", "orcaTopSummary",
  "orcaTranscript", "orcaCompactBtn", "orcaClearBtn", "orcaTidyBtn", "orcaDrBtn",
  "orcaHelperBtn", "suggRefreshBtn", "suggBox", "suggToggleBtn", "suggTitle",
  "suggList", "orcaStatusTxt", "orcaSendBtn", "orcaReplyInput", "threadDot",
  "threadName", "threadStatePill", "threadEnvPill", "threadAgentPill",
  "threadModelPill", "threadEffortPill", "threadCtxPill"
].forEach(function (id) { els[id] = makeEl(id); });
var document = {
  hidden: false,
  getElementById: function (id) { return els[id] || null; },
  createElement: function (tag) { return makeEl(tag); }
};
var HaView = { updateTopSummary: function () {} };
var State = {
  activeMode: "orca",
  dimmed: false,
  orcaEnvs: [
    { id: "local", name: "本机", short_label: "本机", is_local: true },
    { id: "192.168.31.249", name: "192.168.31.249", short_label: "249", is_local: false }
  ],
  activeOrcaEnv: "local",
  activeOrcaEnvLabel: "本机",
  orcaEnvGen: 0,
  orcaConvs: [],
  orcaWaitingCount: 0,
  orcaWorkingCount: 0,
  activeConvId: "local-1",
  activeConvMeta: { id: "local-1", workspace: "local-ws", title: "Local", agent: "Pi", state: "done", state_label: "已完成" },
  activeConvFilter: "all",
  orcaMessages: [],
  orcaHasMore: false,
  orcaNextBefore: "",
  orcaSyncKey: "",
  orcaLoadedEarlier: false,
  orcaSqliteCtxPct: null,
  orcaDetailGen: 0,
  lastSuggest: { available: true, activeSessionId: "local-1", suggestions: ["继续"] },
  suggestSyncing: false,
  suggCollapsed: false,
  compactArmed: false,
  compactArmTimer: null,
  compactBusy: false,
  clearArmed: false,
  clearArmTimer: null,
  clearBusy: false,
  tidyArmed: false,
  tidyArmTimer: null,
  tidyBusy: false,
  drOpen: false,
  drBusy: false,
  hpOpen: false,
  hpBusy: false,
  lastRoomsPollAt: 0,
  lastOrcaListPollAt: 0,
  lastOrcaDetailPollAt: 0
};
var reqs = [];
var Api = {
  json: function (method, url, payload, timeout, cb) {
    reqs.push({ method: method, url: url, payload: payload, cb: cb });
  }
};
function setTimeout() { return 1; }
function clearTimeout() {}
""" + util_src + orca_src + poll_src + """
// 1. Switch to 249 resets state, sends env query, disables local-only buttons, skips suggest
OrcaView.selectEnv("192.168.31.249");
assert.equal(State.activeOrcaEnv, "192.168.31.249");
assert.equal(State.activeOrcaEnvLabel, "249");
assert.equal(State.orcaEnvGen, 1);
assert.equal(els.threadEnvPill.textContent, "远端 249");
assert.equal(els.threadEnvPill.style.display, "inline-block");
assert.equal(els.orcaCompactBtn.disabled, true);
assert.equal(els.orcaClearBtn.disabled, true);
assert.equal(els.orcaTidyBtn.disabled, true);
assert.equal(els.orcaDrBtn.disabled, true);
assert.equal(els.orcaHelperBtn.disabled, true);
assert.equal(els.suggRefreshBtn.disabled, true);
assert.ok(els.suggList.innerHTML.indexOf("暂不支持 Local Suggest") >= 0);
assert.equal(reqs.length, 1);
assert.equal(reqs[0].url, "/api/desk/orca/conversations?limit=20&env=192.168.31.249&refresh=1");

// Deliver 249 list and verify auto-selected detail includes &env= and keeps local-only disabled
reqs[0].cb(null, 200, {
  ok: true,
  conversations: [
    { id: "rem-1", workspace: "blekey-8bit", title: "T", agent: "AGY", state: "done", state_label: "已完成" }
  ]
});
assert.equal(State.activeConvId, "rem-1");
assert.equal(reqs.length, 2);
assert.equal(reqs[1].url, "/api/desk/ipad2/conversations/rem-1?limit=50&env=192.168.31.249");
assert.equal(els.orcaCompactBtn.disabled, true);
assert.equal(els.orcaClearBtn.disabled, true);
assert.equal(els.orcaTidyBtn.disabled, true);
assert.equal(els.orcaDrBtn.disabled, true);
assert.equal(els.orcaHelperBtn.disabled, true);

// Poll.suggest is a no-op on remote env
Poll.suggest(true);
assert.equal(reqs.length, 2);

// sendReply includes env
OrcaView.sendReply("你好 249");
assert.equal(reqs.length, 3);
assert.equal(reqs[2].url, "/api/desk/orca/conversations/rem-1/send");
assert.deepEqual(reqs[2].payload, { text: "你好 249", env: "192.168.31.249" });

// 2. Stale response from previous envGen is ignored after switching back to local
var staleCb = reqs[1].cb;
OrcaView.selectEnv("local");
assert.equal(State.orcaEnvGen, 2);
assert.equal(els.threadEnvPill.style.display, "none");
var prevMsgs = State.orcaMessages;
staleCb(null, 200, { ok: true, agent: "AGY", messages: [{ id: "stale", role: "assistant", html: "<p>stale</p>" }] });
assert.equal(State.orcaMessages, prevMsgs);
"""
    subprocess.run([node, "-"], input=script, text=True, check=True, timeout=10)


def test_reader_markdown_images_gifs_and_media_pills():
    from turing_screen.desk.reader_md import render_markdown_to_html, render_message_blocks_html

    media_map = {
        "docs/a.gif": {
            "thumb_url": "/api/desk/ipad2/media/aaa?mode=thumb&t=1",
            "view_url": "/api/desk/ipad2/media/aaa?mode=gif&t=1",
            "is_gif": True,
            "name": "a.gif",
        },
        "docs/b.png": {
            "thumb_url": "/api/desk/ipad2/media/bbb?mode=thumb&t=2",
            "view_url": "/api/desk/ipad2/media/bbb?mode=view&t=2",
            "is_gif": False,
            "name": "b.png",
        },
        "file:///abs/a.gif": {
            "thumb_url": "/api/desk/ipad2/media/aaa?mode=thumb&t=1",
            "view_url": "/api/desk/ipad2/media/aaa?mode=gif&t=1",
            "is_gif": True,
            "name": "a.gif",
        },
        "/secret/dir/shot.png": {
            "thumb_url": "/api/desk/ipad2/media/ccc?mode=thumb&t=3",
            "view_url": "/api/desk/ipad2/media/ccc?mode=view&t=3",
            "is_gif": False,
            "name": "shot.png",
        },
        "/secret/dir/annot.jpg": {
            "thumb_url": "/api/desk/ipad2/media/ddd?mode=thumb&t=4",
            "view_url": "/api/desk/ipad2/media/ddd?mode=view&t=4",
            "is_gif": False,
            "name": "annot.jpg",
        },
    }

    def _resolver(ref: str):
        return media_map.get(ref)

    md = (
        "![<script> **bold** ~~s~~](docs/a.gif)\n"
        "![Static preview](docs/b.png)\n"
        "![Missing image](docs/missing.png)\n\n"
        "Ref: [a.gif](file:///abs/a.gif) and [a.py](file:///tmp/a.py)\n"
        "Literal `![code](docs/a.gif)`\n\n"
        "请查看我用 iPad 标注的图片：/secret/dir/annot.jpg\n"
    )
    rendered = render_markdown_to_html(md, media_resolver=_resolver)
    assert "<a " not in rendered
    assert "<script>" not in rendered
    assert "/secret/dir/" not in rendered
    assert '<div class="msg-media-row">' in rendered
    assert 'data-view-url="/api/desk/ipad2/media/aaa?mode=gif&amp;t=1"' in rendered
    assert 'src="/api/desk/ipad2/media/aaa?mode=thumb&amp;t=1"' in rendered
    assert '<span class="media-badge gif">GIF &#9654;</span>' in rendered
    assert rendered.count("media-badge gif") == 1
    assert 'data-view-url="/api/desk/ipad2/media/bbb?mode=view&amp;t=2"' in rendered
    # Bold/strike markdown must not corrupt image card attributes or captions
    assert "**bold**" in rendered and "<strong>" not in rendered
    assert "~~s~~" in rendered and "<del>" not in rendered
    # Unresolved image becomes chip without stray '!'
    assert 'class="img-chip">[&#22270;&#29255; &middot; Missing image]' in rendered
    assert "![Missing" not in rendered
    # file:// image link renders clickable pill; non-image file:// stays <code>
    assert 'class="media-pill"' in rendered and "a.gif &middot; GIF" in rendered
    assert "<code>a.py</code>" in rendered
    # Inline code image syntax remains literal code
    assert "<code>![code](docs/a.gif)</code>" in rendered
    # iPad annotation line shows inline thumbnail without leaking directory path
    assert 'src="/api/desk/ipad2/media/ddd?mode=thumb&amp;t=4"' in rendered
    assert "annot.jpg" in rendered

    resolved_blk = render_message_blocks_html(
        [
            {"type": "image-ref", "path": "/secret/dir/shot.png"},
            {"type": "image-ref", "path": "/secret/dir/annot.jpg"},
        ],
        media_resolver=_resolver,
    )
    assert "/secret/dir/" not in resolved_blk
    assert resolved_blk.count('<div class="msg-media-row">') == 1
    assert resolved_blk.count('class="media-card"') == 2

    unresolved_blk = render_message_blocks_html(
        [{"type": "image-ref", "path": "/secret/dir/shot.png"}],
        media_resolver=None,
    )
    assert "/secret/dir/" not in unresolved_blk
    assert 'class="img-chip"' in unresolved_blk


def test_ipad2_chat_media_thumbnails_gif_and_security(tmp_path):
    import io
    import sqlite3
    from PIL import Image

    ws_dir = tmp_path / "workspace"
    docs_dir = ws_dir / "docs"
    docs_dir.mkdir(parents=True)
    attach_dir = tmp_path / "attachments"
    attach_dir.mkdir(parents=True)

    # Tall screenshot 1200x4000
    tall_path = docs_dir / "tall.png"
    tall_img = Image.new("RGB", (1200, 4000), (240, 245, 250))
    tall_img.save(tall_path, format="PNG")

    # Multi-frame animated GIF 720x600, 12 frames
    gif_path = docs_dir / "anim.gif"
    gif_frames = [
        Image.new("RGB", (720, 600), ((idx * 20) % 255, (idx * 35) % 255, 160))
        for idx in range(12)
    ]
    gif_frames[0].save(
        gif_path,
        format="GIF",
        save_all=True,
        append_images=gif_frames[1:],
        duration=80,
        loop=0,
    )

    # Outside file (must be rejected for relative traversal)
    outside_path = tmp_path / "outside.png"
    Image.new("RGB", (300, 300), (255, 0, 0)).save(outside_path, format="PNG")

    # Local image-ref attachment
    att_path = attach_dir / "shot.png"
    Image.new("RGBA", (600, 400), (40, 120, 200, 180)).save(att_path, format="PNG")

    db_path = tmp_path / "agent-session-domain.db"
    con = sqlite3.connect(str(db_path))
    con.executescript(
        """
        CREATE TABLE agent_session_records (session_id TEXT PRIMARY KEY, record_json TEXT NOT NULL);
        CREATE TABLE journal_chat_state (session_id TEXT PRIMARY KEY, workspace_id TEXT, epoch TEXT, last_activity_at INTEGER DEFAULT 0);
        CREATE TABLE journal_items (
          session_id TEXT, epoch TEXT, item_id TEXT, ordinal INTEGER, sequence INTEGER,
          sequence_index INTEGER, hidden INTEGER, root INTEGER, kind TEXT, message_role TEXT,
          context_window INTEGER, lifecycle_state TEXT, live_work INTEGER, payload_json TEXT
        );
        """
    )
    sid = "sess-media-12345"
    con.execute(
        "INSERT INTO agent_session_records VALUES (?, ?)",
        (
            sid,
            json.dumps(
                {
                    "provider": "antigravity",
                    "conversationName": "Media Test",
                    "location": {"workspaceId": f"uuid-123::{ws_dir}"},
                    "options": {},
                }
            ),
        ),
    )
    con.execute("INSERT INTO journal_chat_state VALUES (?, ?, ?, ?)", (sid, f"uuid-123::{ws_dir}", "ep1", 1000))
    con.execute(
        "INSERT INTO journal_items VALUES (?, 'ep1', 'm1', 1, 1, 0, 0, 1, 'message', 'assistant', 0, 'done', 0, ?)",
        (
            sid,
            json.dumps(
                {
                    "observedAt": 1700000000000,
                    "body": {
                        "blocks": [
                            {
                                "type": "text",
                                "text": (
                                    "![动态预览](docs/anim.gif)\n"
                                    "![长截图](docs/tall.png)\n"
                                    "![越权](../outside.png)\n"
                                    f"[anim.gif]({gif_path.as_uri()})\n"
                                ),
                            },
                            {"type": "image-ref", "path": str(att_path)},
                        ]
                    },
                }
            ),
        ),
    )
    con.commit()
    con.close()

    rt, *_, hub, _ = _make_runtime(tmp_path / "rt", orca_enabled=True, desk_enabled=True)
    hub._domain_db_path = db_path
    hub._custom_options_fn = True
    hub._agent_runner = lambda cmd, _t: (
        0,
        json.dumps(
            {
                "ok": True,
                "result": {
                    "agent": "antigravity",
                    "entries": [{"kind": "message", "role": "assistant", "text": f"![remote]({att_path})"}],
                },
            }
        ),
        "",
    )
    client = TestClient(create_app(rt, manage_lifecycle=False))

    resp = client.get(f"/api/desk/ipad2/conversations/{sid}?limit=20")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True and data["workspace"] == "workspace"
    msg_html = data["messages"][0]["html"]
    assert 'class="img-chip">[&#22270;&#29255; &middot; 越权]</div>' in msg_html
    assert "outside.png" not in msg_html
    assert str(ws_dir) not in msg_html and str(att_path) not in msg_html

    gif_m = re.search(r'data-view-url="/api/desk/ipad2/media/([0-9a-f]{24})\?mode=gif&amp;t=\d+"', msg_html)
    view_tokens = re.findall(r'data-view-url="/api/desk/ipad2/media/([0-9a-f]{24})\?mode=view&amp;t=\d+"', msg_html)
    assert gif_m is not None and len(view_tokens) >= 2
    gif_tok = gif_m.group(1)
    assert gif_tok not in view_tokens
    tall_m = re.search(
        r'data-view-url="/api/desk/ipad2/media/([0-9a-f]{24})\?mode=view&amp;t=\d+"[^>]*data-media-name="tall\.png"',
        msg_html,
    )
    assert tall_m is not None
    tall_tok = tall_m.group(1)

    # GIF thumbnail -> single-frame JPEG
    r_gt = client.get(f"/api/desk/ipad2/media/{gif_tok}?mode=thumb")
    assert r_gt.status_code == 200
    assert r_gt.headers["content-type"] == "image/jpeg"
    assert r_gt.headers["cache-control"] == "private, max-age=3600"
    assert r_gt.headers["x-content-type-options"] == "nosniff"
    with Image.open(io.BytesIO(r_gt.content)) as im:
        assert getattr(im, "n_frames", 1) == 1
        assert im.size[0] <= 420 and im.size[1] <= 460

    # GIF view -> budgeted animated GIF
    r_gv = client.get(f"/api/desk/ipad2/media/{gif_tok}?mode=gif")
    assert r_gv.status_code == 200
    assert r_gv.headers["content-type"] == "image/gif"
    with Image.open(io.BytesIO(r_gv.content)) as im:
        assert getattr(im, "n_frames", 1) > 1
        assert max(im.size) <= 520

    # Tall PNG thumbnail -> top-cropped legible width
    r_tt = client.get(f"/api/desk/ipad2/media/{tall_tok}?mode=thumb")
    assert r_tt.status_code == 200 and r_tt.headers["content-type"] == "image/jpeg"
    with Image.open(io.BytesIO(r_tt.content)) as im:
        assert 300 <= im.size[0] <= 360 and im.size[1] <= 420

    # Tall PNG full view -> preserves full tall aspect ratio without cropping
    r_tv = client.get(f"/api/desk/ipad2/media/{tall_tok}?mode=view")
    assert r_tv.status_code == 200 and r_tv.headers["content-type"] == "image/jpeg"
    with Image.open(io.BytesIO(r_tv.content)) as im:
        assert im.size[0] <= 900 and im.size[1] <= 3000
        assert im.size[1] > im.size[0] * 2.5

    # Token and mode validation
    assert client.get("/api/desk/ipad2/media/not-a-valid-token?mode=thumb").status_code == 400
    assert client.get(f"/api/desk/ipad2/media/{'0' * 24}?mode=thumb").status_code == 404
    assert client.get(f"/api/desk/ipad2/media/{gif_tok}?mode=raw").status_code == 400

    # Remote env never resolves local filesystem image paths into tokens
    r_rem = client.get("/api/desk/ipad2/conversations/rem-sess-12345?limit=20&env=192.168.31.249")
    assert r_rem.status_code == 200
    assert "/api/desk/ipad2/media/" not in r_rem.json()["messages"][0]["html"]
