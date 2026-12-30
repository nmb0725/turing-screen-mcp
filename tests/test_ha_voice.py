"""Unit and API tests for Home Assistant native voice integration."""

from __future__ import annotations

import json
import math
import os
import random
import subprocess
import struct
import threading
import time
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
import httpx

from turing_screen.app import DisplayRuntime
from turing_screen.preview import create_app
from turing_screen.renderer.config import HaApiConfig, HaVoiceConfig, load_config
from turing_screen.state import NoticeOverlay
from turing_screen.voice.audio import (
    MacAudioPlayer,
    MacMicRecorder,
    PCM_SAMPLE_RATE,
    TTSAudioCache,
    _format_ffmpeg_error,
    build_wav_16k_mono,
    compute_pcm_rms,
    ensure_ha_stt_safe_wav,
    find_ffmpeg_bin,
    inspect_wav_pcm,
    is_wav_16k_mono_pcm,
    rms_to_level,
    transcode_to_wav_16k_mono,
)
from turing_screen.voice.ha_client import (
    HaVoiceClient,
    MAX_STT_AUDIO_BYTES,
    detect_preferred_assist_agent,
    guess_audio_content_type_and_ext,
    match_stt_language,
    sanitize_voice_text,
)
from turing_screen.voice.service import HaVoiceService
from turing_screen.voice.xiaoai import XiaoaiSpeakerConfig


def _make_pcm(amplitude: int, duration_ms: int, sample_rate: int = PCM_SAMPLE_RATE) -> bytes:
    count = int(sample_rate * duration_ms / 1000)
    return struct.pack(f"<{count}h", *([amplitude] * count))


def _make_runtime(tmp_path, *, ha_voice_extra: str = ""):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        f"""display:
  port: auto
  orientation: reverse_landscape
  brightness: 30
ha_api:
  enabled: true
  url: "http://ha.local:8123"
  token: "super-secret-ha-token"
ha_voice:
  enabled: true
  language: "zh-CN"
  stt_engine_id: "stt.openai"
  tts_engine_id: "tts.openai"
  mac_play: true
  auto_overlay: true
  reply_duration_sec: 12.0
{ha_voice_extra}
pages:
  - id: desk_home
    title: "桌面主屏"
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
        enable_sleep_sync=False,
    )
    return runtime


def test_ha_voice_config_defaults_and_yaml_parsing(tmp_path):
    default_cfg_path = tmp_path / "empty.yaml"
    default_cfg_path.write_text("pages:\n  - id: desk_home\n    title: Home\n", encoding="utf-8")
    defaults = load_config(default_cfg_path).ha_voice
    assert defaults.enabled is False
    assert defaults.language == "zh-CN"
    assert defaults.stt_engine_id == "stt.openai"
    assert defaults.tts_engine_id == "tts.openai"
    assert defaults.mac_play is True
    assert defaults.output_mode == "mac"
    assert defaults.auto_overlay is True
    assert defaults.reply_duration_sec == 15.0
    assert defaults.mic_device == ":default"
    assert defaults.max_record_sec == 20.0
    assert defaults.vad_enabled is True
    assert defaults.api_token == ""

    custom_path = tmp_path / "custom.yaml"
    custom_path.write_text(
        """ha_voice:
  enabled: true
  language: "en-US"
  assist_agent_id: "conversation.qw38"
  reply_duration_sec: 999
  max_record_sec: 1
  vad_silence_ms: 50
  api_token: "my-lan-token"
""",
        encoding="utf-8",
    )
    custom = load_config(custom_path).ha_voice
    assert custom.enabled is True
    assert custom.language == "en-US"
    assert custom.assist_agent_id == "conversation.qw38"
    assert custom.reply_duration_sec == 120.0
    assert custom.max_record_sec == 3.0
    assert custom.vad_silence_ms == 300
    assert custom.api_token == "my-lan-token"

    legacy_path = tmp_path / "legacy.yaml"
    legacy_path.write_text("ha_voice:\n  enabled: true\n  mac_play: false\n", encoding="utf-8")
    legacy = load_config(legacy_path).ha_voice
    assert legacy.mac_play is False and legacy.output_mode == "off"

    xiaoai_path = tmp_path / "xiaoai.yaml"
    xiaoai_path.write_text('ha_voice:\n  enabled: true\n  output_mode: "xiaoai"\n', encoding="utf-8")
    xcfg = load_config(xiaoai_path).ha_voice
    assert xcfg.output_mode == "xiaoai" and xcfg.mac_play is False


def test_ha_voice_client_helpers():
    assert sanitize_voice_text("  你好\n  世界  ", max_bytes=100) == "你好 世界"
    clipped = sanitize_voice_text("你好世界测试文本", max_bytes=7)
    assert clipped.encode("utf-8")  # valid UTF-8 boundary
    assert len(clipped.encode("utf-8")) <= 7

    assert match_stt_language("zh-CN", ("en", "zh")) == "zh"
    assert match_stt_language("EN-us", ("zh", "en-US")) == "en-US"
    assert match_stt_language("fr-FR", ("zh", "en")) == "zh"

    assert guess_audio_content_type_and_ext("", "/x", b"ID3\x04\x00") == ("audio/mpeg", ".mp3")
    assert guess_audio_content_type_and_ext("", "/x", b"RIFF\x00\x00\x00\x00WAVEfmt ") == ("audio/wav", ".wav")
    assert guess_audio_content_type_and_ext("audio/ogg; codecs=opus", "/x", b"xyz") == ("audio/ogg", ".ogg")
    assert guess_audio_content_type_and_ext("", "/api/tts_proxy/file.flac?t=1", b"xyz") == ("audio/flac", ".flac")


def test_ha_voice_client_assist_stt_and_tts():
    seen_requests: list[httpx.Request] = []
    tts_attempts: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        if request.method == "GET" and request.url.path == "/api/states":
            return httpx.Response(
                200,
                json=[
                    {"entity_id": "conversation.home_assistant", "state": "2026-12-28T00:00:00+00:00"},
                    {"entity_id": "conversation.dead_llm", "state": "unavailable"},
                    {"entity_id": "conversation.qw38", "state": "2026-12-28T04:00:00+00:00"},
                ],
            )
        if request.url.path == "/api/conversation/process":
            body = json.loads(request.content.decode("utf-8"))
            if body["text"] == "触发错误":
                raise httpx.ConnectError(f"boom super-secret-ha-token")
            return httpx.Response(
                200,
                json={
                    "response": {
                        "response_type": "action_done",
                        "speech": {"plain": {"speech": "客厅灯已打开"}},
                    }
                },
            )
        if request.method == "GET" and request.url.path == "/api/stt/stt.openai":
            return httpx.Response(200, json={"languages": ["zh", "en"], "formats": ["wav"]})
        if request.method == "POST" and request.url.path == "/api/stt/stt.openai":
            assert "language=zh" in request.headers["x-speech-content"]
            assert request.headers["content-type"] == "audio/wav"
            return httpx.Response(200, json={"result": "success", "text": "打开客厅灯"})
        if request.url.path == "/api/tts_get_url":
            payload = json.loads(request.content.decode("utf-8"))
            tts_attempts.append(payload)
            # First call omits language; simulate engine requiring fallback on specific text
            if payload["message"] == "需要语言参数" and "language" not in payload:
                return httpx.Response(400, json={"message": "language required"})
            return httpx.Response(200, json={"path": "/api/tts_proxy/clip.mp3"})
        if request.url.path == "/api/tts_proxy/clip.mp3":
            return httpx.Response(200, content=b"ID3testmp3", headers={"content-type": "audio/mpeg"})
        if request.url.path == "/api/tts_proxy/huge.wav":
            return httpx.Response(200, content=b"RIFF" + b"0" * 50, headers={"content-type": "audio/wav"})
        return httpx.Response(404)

    ha_cfg = HaApiConfig(enabled=True, url="http://ha.local:8123", token="super-secret-ha-token")
    voice_cfg = HaVoiceConfig(enabled=True, language="zh-CN", assist_agent_id="auto")
    http_client = httpx.Client(base_url="http://ha.local:8123", transport=httpx.MockTransport(handler))
    client = HaVoiceClient(ha_cfg, voice_cfg, client=http_client)

    # Auto-detect custom LLM agent when configured as "auto" or "" (skipping unavailable ones & caching /api/states)
    res = client.ask_assist("打开客厅灯")
    assert res.ok is True
    assert res.reply == "客厅灯已打开"
    assert res.agent_id == "conversation.qw38"
    sent_assist = json.loads(seen_requests[-1].content.decode("utf-8"))
    assert sent_assist["agent_id"] == "conversation.qw38"

    res2 = client.ask_assist("再问一次")
    assert res2.ok is True and res2.agent_id == "conversation.qw38"
    state_calls = [r for r in seen_requests if r.method == "GET" and r.url.path == "/api/states"]
    assert len(state_calls) == 1

    # "default" forces HA built-in agent (omits agent_id)
    res_def = client.ask_assist("你好", agent_id="default")
    assert res_def.ok is True and res_def.agent_id == ""
    assert "agent_id" not in json.loads(seen_requests[-1].content.decode("utf-8"))

    # Pure helper checks
    sample_states = [
        {"entity_id": "conversation.home_assistant", "state": "ok"},
        {"entity_id": "conversation.bad", "state": "unknown"},
        {"entity_id": "conversation.z_agent", "state": "ok"},
        {"entity_id": "conversation.a_agent", "state": "ok"},
    ]
    assert detect_preferred_assist_agent(sample_states, "") == "conversation.a_agent"
    assert detect_preferred_assist_agent(sample_states, "auto") == "conversation.a_agent"
    assert detect_preferred_assist_agent(sample_states, "default") == ""
    assert detect_preferred_assist_agent(sample_states, "conversation.custom") == "conversation.custom"
    assert detect_preferred_assist_agent([{"entity_id": "conversation.home_assistant", "state": "ok"}], "") == ""

    # Explicit agent_id
    res_agent = client.ask_assist("你好", agent_id="conversation.qw38")
    assert res_agent.ok is True
    assert json.loads(seen_requests[-1].content.decode("utf-8"))["agent_id"] == "conversation.qw38"

    # Error scrubbing
    res_err = client.ask_assist("触发错误")
    assert res_err.ok is False
    assert "super-secret-ha-token" not in res_err.error
    assert "<REDACTED>" in res_err.error

    # STT metadata + transcription (metadata cached on second call)
    wav = build_wav_16k_mono(_make_pcm(600, 300))
    stt1 = client.transcribe_stt(wav)
    stt2 = client.transcribe_stt(wav)
    assert stt1.ok is True and stt1.text == "打开客厅灯" and stt1.language == "zh"
    assert stt2.ok is True
    get_meta_calls = [r for r in seen_requests if r.method == "GET" and r.url.path == "/api/stt/stt.openai"]
    assert len(get_meta_calls) == 1

    # Oversized STT rejected before HTTP
    oversized = client.transcribe_stt(b"0" * (MAX_STT_AUDIO_BYTES + 1))
    assert oversized.ok is False

    # TTS tries without language first
    tts_attempts.clear()
    tts_ok = client.synthesize_tts("客厅灯已打开")
    assert tts_ok.ok is True and tts_ok.ext == ".mp3" and tts_ok.audio_bytes == b"ID3testmp3"
    assert len(tts_attempts) == 1 and "language" not in tts_attempts[0]

    # TTS falls back to including language if first call fails
    tts_attempts.clear()
    tts_fb = client.synthesize_tts("需要语言参数")
    assert tts_fb.ok is True
    assert len(tts_attempts) == 2
    assert "language" not in tts_attempts[0]
    assert tts_attempts[1]["language"] == "zh-CN"

    # Off-origin audio URL rejected
    assert client._resolve_ha_audio_rel_path("/api/tts_proxy/ok.mp3") == "/api/tts_proxy/ok.mp3"
    try:
        client._resolve_ha_audio_rel_path("http://evil.example/a.mp3")
        raise AssertionError("expected ValueError for off-origin URL")
    except ValueError:
        pass

    # Max bytes cap enforced on proxy download
    try:
        client._fetch_tts_proxy_bytes("/api/tts_proxy/huge.wav", max_bytes=16)
        raise AssertionError("expected ValueError for oversized TTS download")
    except ValueError:
        pass

    http_client.close()


def test_ha_voice_client_get_state_and_call_service():
    seen: list[tuple[str, str, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        seen.append((request.method, request.url.path, body))
        if request.method == "GET" and request.url.path == "/api/states/input_boolean.xiaoai_ha_use_tts":
            return httpx.Response(200, json={"entity_id": "input_boolean.xiaoai_ha_use_tts", "state": "on"})
        if request.method == "GET" and request.url.path == "/api/states/sensor.boom":
            raise httpx.ConnectError("connect failed super-secret-ha-token")
        if request.method == "POST" and request.url.path == "/api/services/notify/send_message":
            return httpx.Response(200, json=[])
        if request.method == "POST" and request.url.path == "/api/services/tts/speak":
            raise httpx.ConnectError("tts failed super-secret-ha-token")
        return httpx.Response(404)

    ha_cfg = HaApiConfig(enabled=True, url="http://ha.local:8123", token="super-secret-ha-token")
    voice_cfg = HaVoiceConfig(enabled=True)
    http_client = httpx.Client(base_url="http://ha.local:8123", transport=httpx.MockTransport(handler))
    client = HaVoiceClient(ha_cfg, voice_cfg, client=http_client)

    st, err = client.get_entity_state("input_boolean.xiaoai_ha_use_tts")
    assert err == "" and isinstance(st, dict) and st["state"] == "on"

    st_bad, err_bad = client.get_entity_state("sensor.boom")
    assert st_bad is None and "super-secret-ha-token" not in err_bad and "<REDACTED>" in err_bad

    ok, svc_err = client.call_service("notify", "send_message", {"entity_id": "notify.demo", "message": '["hi"]'})
    assert ok is True and svc_err == ""
    assert seen[-1] == ("POST", "/api/services/notify/send_message", {"entity_id": "notify.demo", "message": '["hi"]'})

    ok_bad, svc_err_bad = client.call_service("tts", "speak", {"entity_id": "tts.openai", "message": "hi"})
    assert ok_bad is False and "super-secret-ha-token" not in svc_err_bad and "<REDACTED>" in svc_err_bad

    assert client.get_entity_state("")[0] is None
    assert client.call_service("", "speak")[0] is False
    http_client.close()


def test_audio_helpers_cache_and_player(monkeypatch):
    loud_pcm = _make_pcm(2000, 200)
    quiet_pcm = _make_pcm(10, 200)
    assert compute_pcm_rms(loud_pcm) > 1500
    assert rms_to_level(compute_pcm_rms(loud_pcm)) > 40
    assert rms_to_level(compute_pcm_rms(quiet_pcm)) == 0

    wav = build_wav_16k_mono(loud_pcm)
    assert wav[:4] == b"RIFF" and wav[8:12] == b"WAVE" and len(wav) == 44 + len(loud_pcm)

    # Cache eviction
    cache = TTSAudioCache(max_clips=2, max_clip_bytes=100)
    c1 = cache.put(b"aaa", "audio/mpeg", ".mp3")
    c2 = cache.put(b"bbb", "audio/mpeg", ".mp3")
    c3 = cache.put(b"ccc", "audio/mpeg", ".mp3")
    assert cache.count() == 2
    assert cache.get(c1) is None
    assert cache.get(c2) is not None and cache.get(c3) is not None

    # Mock MacAudioPlayer
    created_paths: list[str] = []
    done_event = threading.Event()
    release_event = threading.Event()

    class _FakeProc:
        def __init__(self, args, **_kwargs):
            created_paths.append(args[1])
            self.returncode = None
            self._terminated = False

        def poll(self):
            return self.returncode

        def terminate(self):
            self._terminated = True
            self.returncode = -15
            release_event.set()

        def kill(self):
            self._terminated = True
            self.returncode = -9
            release_event.set()

        def wait(self, timeout=None):
            release_event.wait(timeout=timeout or 2.0)
            if self.returncode is None:
                self.returncode = 0
            return self.returncode

    monkeypatch.setattr("turing_screen.voice.audio.find_afplay_bin", lambda: "/usr/bin/afplay")
    monkeypatch.setattr("turing_screen.voice.audio.subprocess.Popen", _FakeProc)

    player = MacAudioPlayer()
    assert player.play(b"ID3abc", ".mp3", on_finished=done_event.set) is True
    assert os.path.exists(created_paths[0])
    assert player.is_playing() is True
    release_event.set()
    assert done_event.wait(timeout=2.0)
    time.sleep(0.05)
    assert not os.path.exists(created_paths[0])

    # Manual stop must NOT fire on_finished and must clean up temp file
    release_event.clear()
    stopped_done = threading.Event()
    assert player.play(b"ID3xyz", ".mp3", on_finished=stopped_done.set) is True
    player.stop()
    assert not os.path.exists(created_paths[1])
    assert stopped_done.wait(timeout=0.1) is False

    err_text = _format_ffmpeg_error(b"Operation not permitted", 1)
    assert "麦克风" in err_text


def test_mac_mic_recorder_stop_cancel_and_vad():
    # 1. Manual stop submits recorded audio even before VAD triggers
    def runner_manual(stop_ev, on_chunk):
        for _ in range(10):
            if not on_chunk(_make_pcm(50, 100)):
                break
            if stop_ev.is_set():
                break

    done = threading.Event()
    outcome = {}
    rec = MacMicRecorder(pcm_runner=runner_manual)
    assert rec.start(
        "s1",
        max_record_sec=5.0,
        vad_enabled=True,
        vad_silence_ms=1400,
        vad_initial_timeout_ms=8000,
        mic_device=":default",
        on_progress=None,
        on_complete=lambda sid, wav, err, cancelled: (outcome.update(sid=sid, wav=wav, err=err, cancelled=cancelled), done.set()),
    )
    assert done.wait(timeout=2.0)
    assert outcome["cancelled"] is False and outcome["wav"] and outcome["err"] is None

    # 2. Cancel discards audio
    release = threading.Event()

    def runner_cancel(stop_ev, on_chunk):
        on_chunk(_make_pcm(1200, 300))
        stop_ev.wait(timeout=2.0)
        release.set()

    done.clear()
    outcome.clear()
    rec2 = MacMicRecorder(pcm_runner=runner_cancel)
    rec2.start(
        "s2",
        max_record_sec=5.0,
        vad_enabled=False,
        vad_silence_ms=1400,
        vad_initial_timeout_ms=8000,
        mic_device=":default",
        on_progress=None,
        on_complete=lambda sid, wav, err, cancelled: (outcome.update(sid=sid, wav=wav, err=err, cancelled=cancelled), done.set()),
    )
    time.sleep(0.05)
    assert rec2.cancel() is True
    assert done.wait(timeout=2.0)
    assert outcome["cancelled"] is True and outcome["wav"] is None

    # 3. VAD auto-stop after speech + silence
    def runner_vad(_stop_ev, on_chunk):
        assert on_chunk(_make_pcm(1200, 300)) is True
        assert on_chunk(_make_pcm(10, 200)) is True
        assert on_chunk(_make_pcm(10, 300)) is False

    done.clear()
    outcome.clear()
    rec3 = MacMicRecorder(pcm_runner=runner_vad)
    rec3.start(
        "s3",
        max_record_sec=5.0,
        vad_enabled=True,
        vad_silence_ms=400,
        vad_initial_timeout_ms=2000,
        mic_device=":default",
        on_progress=None,
        on_complete=lambda sid, wav, err, cancelled: (outcome.update(sid=sid, wav=wav, err=err, cancelled=cancelled), done.set()),
    )
    assert done.wait(timeout=2.0)
    assert outcome["cancelled"] is False and outcome["wav"] is not None

    # 4. Initial silence timeout
    def runner_timeout(_stop_ev, on_chunk):
        assert on_chunk(_make_pcm(10, 600)) is False

    done.clear()
    outcome.clear()
    rec4 = MacMicRecorder(pcm_runner=runner_timeout)
    rec4.start(
        "s4",
        max_record_sec=5.0,
        vad_enabled=True,
        vad_silence_ms=400,
        vad_initial_timeout_ms=500,
        mic_device=":default",
        on_progress=None,
        on_complete=lambda sid, wav, err, cancelled: (outcome.update(sid=sid, wav=wav, err=err, cancelled=cancelled), done.set()),
    )
    assert done.wait(timeout=2.0)
    assert outcome["wav"] is None and "超时" in str(outcome["err"])

    # 5. Short recording error
    def runner_short(_stop_ev, on_chunk):
        on_chunk(_make_pcm(1000, 100))

    done.clear()
    outcome.clear()
    rec5 = MacMicRecorder(pcm_runner=runner_short)
    rec5.start(
        "s5",
        max_record_sec=5.0,
        vad_enabled=False,
        vad_silence_ms=400,
        vad_initial_timeout_ms=2000,
        mic_device=":default",
        on_progress=None,
        on_complete=lambda sid, wav, err, cancelled: (outcome.update(sid=sid, wav=wav, err=err, cancelled=cancelled), done.set()),
    )
    assert done.wait(timeout=2.0)
    assert outcome["wav"] is None and "过短" in str(outcome["err"])


def test_voice_service_and_runtime_overlay_and_screen_off_guard(tmp_path):
    runtime = _make_runtime(tmp_path)
    mock_screen = MagicMock()
    runtime._screen = mock_screen
    runtime.state.hardware_connected = True

    mock_client = MagicMock()
    mock_client.is_configured.return_value = True
    mock_client.transcribe_stt.return_value = MagicMock(ok=True, text="今天天气", engine_id="stt.openai", language="zh", error="")
    mock_client.ask_assist.return_value = MagicMock(ok=True, reply="今天晴，22度", response_type="query_answer", agent_id="", error="")
    mock_client.synthesize_tts.return_value = MagicMock(ok=True, audio_bytes=b"ID3mp3", content_type="audio/mpeg", ext=".mp3", engine_id="tts.openai", error="")

    mock_player = MagicMock()
    mock_player.is_playing.return_value = False
    mock_player.play.return_value = True

    release_mic = threading.Event()
    recorded_done = threading.Event()

    def runner(stop_ev, on_chunk):
        on_chunk(_make_pcm(1500, 300))
        stop_ev.wait(timeout=2.0)
        release_mic.set()

    recorder = MacMicRecorder(pcm_runner=runner)
    svc = HaVoiceService(
        runtime.config.ha_api,
        runtime.config.ha_voice,
        client=mock_client,
        player=mock_player,
        recorder=recorder,
        on_overlay_update=runtime.show_voice_notice,
        on_overlay_clear=runtime.clear_voice_notice,
    )
    runtime._ha_voice_service = svc

    # Toggle 1: idle -> recording
    t1 = svc.toggle_mic()
    assert t1["ok"] is True and t1["action"] == "recording_started"
    mock_player.stop.assert_called_once()
    ov = runtime.state.get_active_overlay()
    assert isinstance(ov, NoticeOverlay) and ov.notice_key == "ha_voice:session" and ov.sub_tag == "聆听中"

    # Toggle 2: recording -> stopping -> submits audio -> playing
    t2 = svc.toggle_mic()
    assert t2["ok"] is True and t2["action"] == "recording_stopping"
    assert release_mic.wait(timeout=2.0)
    deadline = time.time() + 2.0
    while time.time() < deadline and svc.get_status()["session"]["state"] != "playing":
        time.sleep(0.02)
    sess = svc.get_status()["session"]
    assert sess["state"] == "playing"
    assert sess["query"] == "今天天气"
    assert sess["reply"] == "今天晴，22度"
    assert svc.get_clip(sess["clip_id"]) is not None

    # Toggle 3: playing -> barge-in stops playback and starts new recording immediately
    mock_player.is_playing.return_value = True
    prev_sid = sess["session_id"]
    t3 = svc.toggle_mic()
    assert t3["ok"] is True and t3["action"] == "recording_started"
    assert t3["interrupted_playback"] is True and t3["xiaoai_stopped"] is False
    assert t3["session_id"] != prev_sid
    assert mock_player.stop.call_count == 2
    assert svc.get_status()["session"]["state"] == "recording"
    ov_barge = runtime.state.get_active_overlay()
    assert isinstance(ov_barge, NoticeOverlay) and ov_barge.sub_tag == "聆听中"
    mock_player.is_playing.return_value = False
    svc.cancel()

    # Unrelated notice must NOT be cleared by clear_voice_notice
    runtime.show_notice("其他通知", "保持显示", duration_sec=30.0)
    runtime.clear_voice_notice()
    kept = runtime.state.get_active_overlay()
    assert isinstance(kept, NoticeOverlay) and kept.title == "其他通知"

    # Screen-off guard: voice works while screen is OFF without touching hardware
    runtime.set_power(False)
    mock_screen.reset_mock()
    res = svc.ask_text("关屏测试", play_audio=False)
    assert res["ok"] is True
    mock_screen.present.assert_not_called()
    assert runtime.state.screen_on is False
    recorded_done.set()


def test_voice_http_api_auth_and_audio_uploads(tmp_path):
    # 1. No api_token configured: loopback allowed, LAN gets 403
    rt_no_token = _make_runtime(tmp_path)
    fake_svc = MagicMock()
    fake_svc.get_status.return_value = {"enabled": True, "session": {"state": "idle"}}
    fake_svc.ask_text.return_value = {"ok": True, "query": "hi", "assist": {"ok": True, "reply": "hello"}}
    fake_svc.process_audio.return_value = {"ok": True, "stt": {"ok": True, "text": "你好"}}
    fake_svc.speak_text.return_value = {"ok": True, "text": "播报"}
    fake_svc.get_clip.return_value = (b"ID3clip", "audio/mpeg", ".mp3")
    fake_svc.toggle_mic.return_value = {"ok": True, "action": "recording_started"}
    fake_svc.start_mic.return_value = {"ok": True, "action": "recording_started"}
    fake_svc.stop_mic.return_value = {"ok": True, "action": "recording_stopping"}
    fake_svc.cancel.return_value = {"ok": True, "action": "cancelled"}
    rt_no_token._ha_voice_service = fake_svc

    app = create_app(rt_no_token, manage_lifecycle=False)
    loopback = TestClient(app, client=("127.0.0.1", 50000))
    lan = TestClient(app, client=("192.168.31.99", 50000))

    assert loopback.get("/api/voice/status").status_code == 200
    assert loopback.post("/api/voice/ask", json={"text": "hi"}).status_code == 200
    assert loopback.post("/api/voice/tts", json={"text": "播报"}).status_code == 200
    assert loopback.get("/api/voice/clips/clip_1").content == b"ID3clip"
    assert loopback.post("/api/voice/stop").status_code == 200
    fake_svc.cancel.assert_called_once()
    assert loopback.post("/api/voice/stop", json={"submit": True}).status_code == 200
    fake_svc.stop_mic.assert_called_once()
    assert loopback.get("/api/sd/voice/toggle").status_code == 200
    assert loopback.get("/api/sd/voice/start").status_code == 200
    assert loopback.get("/api/sd/voice/stop").status_code == 200
    assert loopback.get("/api/sd/voice/cancel").status_code == 200

    # Raw WAV upload + multipart upload + empty + oversized
    wav = build_wav_16k_mono(_make_pcm(500, 250))
    r_raw = loopback.post("/api/voice/audio?language=zh-CN", content=wav, headers={"Content-Type": "audio/wav"})
    assert r_raw.status_code == 200 and r_raw.json()["ok"] is True
    r_mp = loopback.post("/api/voice/audio", files={"file": ("voice.wav", wav, "audio/wav")})
    assert r_mp.status_code == 200 and r_mp.json()["ok"] is True
    assert loopback.post("/api/voice/audio", content=b"", headers={"Content-Type": "audio/wav"}).status_code == 400
    assert (
        loopback.post(
            "/api/voice/audio",
            content=b"0" * (MAX_STT_AUDIO_BYTES + 1),
            headers={"Content-Type": "audio/wav"},
        ).status_code
        == 413
    )

    assert lan.get("/api/voice/status").status_code == 403
    assert lan.get("/api/sd/voice/toggle").status_code == 403
    lan_ts = TestClient(app, client=("100.99.99.84", 50000))
    assert lan_ts.get("/api/voice/status").status_code == 403

    # 1b. With allow_lan=True and empty api_token: private LAN + Tailscale allowed, public IP still 403
    rt_lan = _make_runtime(tmp_path, ha_voice_extra="  allow_lan: true")
    fake_svc.get_status.return_value = {
        "enabled": True,
        "session": {
            "state": "playing",
            "clip_id": "clip_9",
            "clip_url": "/api/voice/clips/clip_9",
        },
    }
    rt_lan._ha_voice_service = fake_svc
    app_lan = create_app(rt_lan, manage_lifecycle=False)
    for host in ("192.168.31.99", "100.99.99.84"):
        c_priv = TestClient(app_lan, client=(host, 50000))
        assert c_priv.get("/api/voice/status").status_code == 200
        assert c_priv.get("/api/sd/voice/toggle").status_code == 200
        assert c_priv.get("/api/voice/clips/clip_1").status_code == 200
    c_pub = TestClient(app_lan, client=("8.8.8.8", 50000))
    assert c_pub.get("/api/voice/status").status_code == 403

    # /api/frame/meta and /ipad voice hooks
    meta = TestClient(app_lan, client=("192.168.31.99", 50000)).get("/api/frame/meta").json()
    assert meta["voice_enabled"] is True
    assert meta["voice_state"] == "playing"
    assert meta["voice_clip_id"] == "clip_9"
    assert meta["voice_clip_url"] == "/api/voice/clips/clip_9"
    ipad_html = TestClient(app_lan, client=("192.168.31.99", 50000)).get("/ipad").text
    assert 'id="btn-voice-toggle"' in ipad_html
    assert 'id="btn-voice-audio"' in ipad_html
    assert 'id="voice-audio-el"' in ipad_html
    assert "/api/sd/voice/toggle" in ipad_html

    # 2. With api_token configured (even if allow_lan=True): LAN requires Bearer token (or ?token= on clips)
    rt_tok = _make_runtime(tmp_path, ha_voice_extra='  allow_lan: true\n  api_token: "voice-lan-secret"')
    rt_tok._ha_voice_service = fake_svc
    lan_tok = TestClient(create_app(rt_tok, manage_lifecycle=False), client=("192.168.31.99", 50000))
    assert lan_tok.get("/api/voice/status").status_code == 401
    assert lan_tok.get("/api/voice/status", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert lan_tok.get("/api/voice/status", headers={"Authorization": "Bearer voice-lan-secret"}).status_code == 200
    assert lan_tok.get("/api/voice/clips/clip_1?token=voice-lan-secret").status_code == 200
    assert lan_tok.get("/api/voice/clips/clip_1?token=wrong").status_code == 401

    # 3. Disabled returns 503 on actions, 200 on status
    rt_off = _make_runtime(tmp_path)
    rt_off.config.ha_voice.enabled = False
    rt_off._ha_voice_service = fake_svc
    lb_off = TestClient(create_app(rt_off, manage_lifecycle=False), client=("127.0.0.1", 50000))
    assert lb_off.get("/api/voice/status").status_code == 200
    assert lb_off.post("/api/voice/ask", json={"text": "hi"}).status_code == 503
    assert lb_off.get("/api/sd/voice/toggle").status_code == 503


def test_single_green_overlay_and_remote_audio_auto_yield(tmp_path):
    runtime = _make_runtime(tmp_path)
    overlays: list[dict] = []

    mock_client = MagicMock()
    mock_client.is_configured.return_value = True
    mock_client.ask_assist.return_value = MagicMock(ok=True, reply="客厅24度", response_type="query_answer", agent_id="conversation.qw38", error="")
    mock_client.synthesize_tts.return_value = MagicMock(ok=True, audio_bytes=b"ID3mp3", content_type="audio/mpeg", ext=".mp3", engine_id="tts.openai", error="")
    mock_player = MagicMock()
    mock_player.is_playing.return_value = False
    mock_player.play.return_value = True

    svc = HaVoiceService(
        runtime.config.ha_api,
        runtime.config.ha_voice,
        client=mock_client,
        player=mock_player,
        remote_audio_ttl_sec=5.0,
        on_overlay_update=lambda title, body, **kw: overlays.append({"title": title, "body": body, **kw}),
    )
    runtime._ha_voice_service = svc

    # 1. TTS succeeds -> exactly 1 green overlay (final layout with progress bar), no double redraw
    res1 = svc.ask_text("温度多少")
    assert res1["ok"] is True and res1["audio_played"] is True
    ok_overlays = [o for o in overlays if o["level"] == "ok"]
    assert len(overlays) == 2
    assert len(ok_overlays) == 1
    assert ok_overlays[0]["sub_tag"] == "已回复"
    assert ok_overlays[0]["show_progress_bar"] is True
    assert mock_player.play.call_count == 1

    # 2. TTS fails -> emits second green overlay with meta_text error hint
    overlays.clear()
    mock_client.synthesize_tts.return_value = MagicMock(ok=False, audio_bytes=b"", content_type="", ext=".mp3", engine_id="tts.openai", error="upstream 500")
    res2 = svc.ask_text("温度多少")
    assert res2["ok"] is True and res2["tts"]["ok"] is False
    ok_overlays2 = [o for o in overlays if o["level"] == "ok"]
    assert len(ok_overlays2) == 2
    assert "TTS 失败" in ok_overlays2[1]["meta_text"]

    # 3. Remote audio heartbeat auto-yields Mac playback while still caching clip
    mock_client.synthesize_tts.return_value = MagicMock(ok=True, audio_bytes=b"ID3mp3", content_type="audio/mpeg", ext=".mp3", engine_id="tts.openai", error="")
    mock_player.reset_mock()
    svc.note_remote_audio_heartbeat(True, now_mono=100.0)
    assert svc.has_active_remote_audio(now_mono=102.0) is True
    assert svc.has_active_remote_audio(now_mono=106.0) is False
    svc.note_remote_audio_heartbeat(True)
    res_yield = svc.ask_text("避让测试")
    assert res_yield["ok"] is True and res_yield["audio_played"] is False and res_yield["tts"]["clip_url"]
    mock_player.play.assert_not_called()

    # Explicit play_audio=True overrides auto-yield
    res_force = svc.ask_text("强制本机播", play_audio=True)
    assert res_force["audio_played"] is True
    assert mock_player.play.call_count == 1

    # Clearing heartbeat restores default Mac playback
    svc.note_remote_audio_heartbeat(False)
    res_restored = svc.ask_text("恢复本机播")
    assert res_restored["audio_played"] is True
    assert mock_player.play.call_count == 2

    # 4. HTTP /api/frame/meta?audio=1/0 heartbeat & auth protection
    app = create_app(runtime, manage_lifecycle=False)
    lb = TestClient(app, client=("127.0.0.1", 50000))
    lan = TestClient(app, client=("192.168.31.99", 50000))
    assert svc.has_active_remote_audio() is False
    assert lan.get("/api/frame/meta?audio=1").status_code == 200
    assert svc.has_active_remote_audio() is False  # allow_lan is False, cannot spoof heartbeat
    assert lb.get("/api/frame/meta?audio=1").status_code == 200
    assert svc.has_active_remote_audio() is True
    assert lb.get("/api/frame/meta").status_code == 200
    assert svc.has_active_remote_audio() is True  # omitted param must not clear
    assert lb.get("/api/frame/meta?audio=0").status_code == 200
    assert svc.has_active_remote_audio() is False


def test_inspect_wav_pcm_and_ha_stt_safe_wav():
    # 1. Silent 6-second 16kHz mono WAV (192044 bytes, zero 0x0a bytes)
    silent_pcm = b"\x00\x00" * (16000 * 6)
    silent_wav = build_wav_16k_mono(silent_pcm)
    assert len(silent_wav) == 192044
    info_silent = inspect_wav_pcm(silent_wav)
    assert info_silent["sample_rate"] == 16000
    assert info_silent["channels"] == 1
    assert info_silent["bits_per_sample"] == 16
    assert abs(info_silent["duration_sec"] - 6.0) < 1e-6
    assert info_silent["rms"] == 0.0
    assert info_silent["peak"] == 0
    assert info_silent["nonzero_samples"] == 0
    assert info_silent["total_samples"] == 16000 * 6

    safe_silent = ensure_ha_stt_safe_wav(silent_wav)
    assert len(safe_silent) == len(silent_wav)
    assert safe_silent[:44] == silent_wav[:44]
    # Verify max gap between 0x0a bytes is <= 65536
    pos = 0
    max_gap = 0
    while True:
        idx = safe_silent.find(b"\n", pos)
        if idx == -1:
            max_gap = max(max_gap, len(safe_silent) - pos)
            break
        max_gap = max(max_gap, idx - pos)
        pos = idx + 1
    assert max_gap <= 65536
    # Verify sample deviation is tiny (<= 10)
    orig_samples = struct.unpack(f"<{len(silent_pcm)//2}h", silent_wav[44:])
    safe_samples = struct.unpack(f"<{len(silent_pcm)//2}h", safe_silent[44:])
    assert max(abs(a - b) for a, b in zip(orig_samples, safe_samples)) <= 10
    assert any(b != 0 for b in safe_samples)

    # 2. Sine wave stats
    n = 16000
    sine_pcm = struct.pack(f"<{n}h", *[int(1000 * math.sin(2.0 * math.pi * 440.0 * i / 16000.0)) for i in range(n)])
    sine_wav = build_wav_16k_mono(sine_pcm)
    info_sine = inspect_wav_pcm(sine_wav)
    assert info_sine["sample_rate"] == 16000
    assert abs(info_sine["duration_sec"] - 1.0) < 1e-6
    assert 690.0 < info_sine["rms"] < 720.0
    assert 990 <= info_sine["peak"] <= 1000
    assert info_sine["nonzero_samples"] > 15000

    # 3. Normal noisy 6s WAV stays byte-for-byte identical (zero-copy fast path)
    rng = random.Random(123)
    noisy_pcm = struct.pack(f"<{16000 * 6}h", *[rng.randint(-8000, 8000) for _ in range(16000 * 6)])
    noisy_wav = build_wav_16k_mono(noisy_pcm)
    assert ensure_ha_stt_safe_wav(noisy_wav) is noisy_wav

    # 4. HaVoiceClient.transcribe_stt applies ensure_ha_stt_safe_wav before POST
    captured: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/stt/stt.openai":
            return httpx.Response(200, json={"languages": ["zh", "en"], "formats": ["wav"]})
        if request.method == "POST" and request.url.path == "/api/stt/stt.openai":
            captured.append(request.content)
            return httpx.Response(200, json={"result": "success", "text": "测试"})
        return httpx.Response(404)

    ha_cfg = HaApiConfig(enabled=True, url="http://ha.local:8123", token="tok")
    voice_cfg = HaVoiceConfig(enabled=True, language="zh-CN")
    client = HaVoiceClient(
        ha_cfg,
        voice_cfg,
        client=httpx.Client(base_url="http://ha.local:8123", transport=httpx.MockTransport(handler)),
    )
    res = client.transcribe_stt(silent_wav)
    assert res.ok is True and len(captured) == 1
    sent = captured[0]
    assert len(sent) == len(silent_wav)
    pos = 0
    sent_max_gap = 0
    while True:
        idx = sent.find(b"\n", pos)
        if idx == -1:
            sent_max_gap = max(sent_max_gap, len(sent) - pos)
            break
        sent_max_gap = max(sent_max_gap, idx - pos)
        pos = idx + 1
    assert sent_max_gap <= 65536


def test_is_wav_16k_mono_pcm_and_transcode_to_wav_16k_mono(tmp_path):
    n = 16000
    sine_pcm = struct.pack(f"<{n}h", *[int(1200 * math.sin(2.0 * math.pi * 440.0 * i / 16000.0)) for i in range(n)])
    wav_16k = build_wav_16k_mono(sine_pcm, sample_rate=16000)
    wav_24k = build_wav_16k_mono(sine_pcm, sample_rate=24000)

    assert is_wav_16k_mono_pcm(wav_16k) is True
    assert is_wav_16k_mono_pcm(wav_24k) is False
    assert is_wav_16k_mono_pcm(b"not-a-wav") is False
    assert transcode_to_wav_16k_mono(wav_16k, content_type="audio/wav") is wav_16k

    ffmpeg_bin = find_ffmpeg_bin()
    if ffmpeg_bin:
        in_wav = tmp_path / "src.wav"
        out_mp4 = tmp_path / "src.mp4"
        in_wav.write_bytes(wav_16k)
        conv = subprocess.run(
            [ffmpeg_bin, "-y", "-loglevel", "error", "-i", str(in_wav), "-c:a", "aac", "-b:a", "64k", str(out_mp4)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert conv.returncode == 0, conv.stderr
        mp4_bytes = out_mp4.read_bytes()
        assert is_wav_16k_mono_pcm(mp4_bytes) is False

        decoded = transcode_to_wav_16k_mono(mp4_bytes, content_type="audio/mp4", ffmpeg_bin=ffmpeg_bin)
        assert is_wav_16k_mono_pcm(decoded) is True
        info = inspect_wav_pcm(decoded)
        assert info["rms"] > 100.0
        assert 0.8 <= info["duration_sec"] <= 1.2


def test_voice_service_stop_playback_preserves_replay(tmp_path):
    runtime = _make_runtime(tmp_path)
    mock_client = MagicMock()
    mock_player = MagicMock()
    mock_player.is_playing.return_value = True
    svc = HaVoiceService(
        runtime.config.ha_api,
        runtime.config.ha_voice,
        client=mock_client,
        player=mock_player,
    )

    with svc._lock:
        svc._state = "playing"
        svc._reply = "客厅温度 23 度"
        svc._clip_id = "clip_test_1"
        svc._clip_url = "/api/desk/tts/clip_test_1"
        before_seq = svc._seq

    res = svc.stop_playback()
    assert res["ok"] is True and res["stopped"] is True
    mock_player.stop.assert_called_once()
    snap = svc.get_status()["session"]
    assert snap["state"] == "done"
    assert snap["reply"] == "客厅温度 23 度"
    assert snap["clip_id"] == "clip_test_1"
    assert snap["clip_url"] == "/api/desk/tts/clip_test_1"
    assert svc.get_seq() == before_seq + 1


def test_ha_voice_xiaoai_output_barge_in_and_sd_routes(tmp_path):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        """ha_api:
  enabled: true
  url: "http://127.0.0.1:8123"
  token: "secret-token"

ha_voice:
  enabled: true
  output_mode: "xiaoai"
  auto_overlay: true
  reply_duration_sec: 12.0

desk_console:
  enabled: true
  xiaoai_enabled: true
  xiaoai_label: "小爱Pro"
  xiaoai_play_notify_entity_id: "notify.test_lx06_play"
  xiaoai_stop_notify_entity_id: "notify.test_lx06_stop"
  xiaoai_media_player_entity_id: "media_player.test_lx06_play"
  xiaoai_use_tts_entity_id: "input_boolean.test_use_tts"

pages:
  - id: desk_home
    title: Home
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
    x_cfg = runtime._build_ha_voice_xiaoai_cfg()
    assert x_cfg.is_configured() is True and x_cfg.display_label() == "小爱Pro"
    assert x_cfg.play_notify_entity_id == "notify.test_lx06_play"

    use_tts_state = {"state": "off"}
    svc_calls: list[tuple[str, str, dict]] = []
    overlays: list[dict] = []

    mock_client = MagicMock()
    mock_client.is_configured.return_value = True
    mock_client.ask_assist.return_value = MagicMock(
        ok=True,
        reply="**书房**\n- 温度 23 度",
        response_type="query_answer",
        agent_id="conversation.qw38",
        error="",
    )
    mock_client.get_entity_state.side_effect = lambda eid, timeout=5.0: (
        dict(use_tts_state),
        "",
    )
    mock_client.call_service.side_effect = lambda dom, svc_name, payload, timeout=10.0: (
        svc_calls.append((dom, svc_name, dict(payload))) or (True, "")
    )
    mock_player = MagicMock()
    mock_player.is_playing.return_value = False
    mock_rec = MagicMock()
    mock_rec.is_recording.return_value = False
    mock_rec.start.return_value = True

    svc = HaVoiceService(
        cfg.ha_api,
        cfg.ha_voice,
        client=mock_client,
        player=mock_player,
        recorder=mock_rec,
        xiaoai_cfg=x_cfg,
        on_overlay_update=lambda title, body, **kw: overlays.append({"title": title, "body": body, **kw}),
    )
    runtime._ha_voice_service = svc

    # 1. Default output_mode="xiaoai" + native voice (input_boolean=off)
    res_n = svc.ask_text("书房几度")
    assert res_n["ok"] is True and res_n["output_mode"] == "xiaoai" and res_n["audio_played"] is True
    assert res_n["tts"]["xiaoai_mode"] == "native" and res_n["tts"]["clip_url"] == ""
    mock_client.synthesize_tts.assert_not_called()
    mock_player.play.assert_not_called()
    assert len(svc_calls) == 1 and svc_calls[0][0:2] == ("notify", "send_message")
    msg_arr = json.loads(svc_calls[0][2]["message"])
    assert "**" not in msg_arr[0] and "书房" in msg_arr[0] and "23 度" in msg_arr[0]
    ok_cards = [o for o in overlays if o["level"] == "ok"]
    assert len(ok_cards) == 1 and "小爱Pro" in ok_cards[0]["meta_text"]
    assert svc.get_status()["xiaoai_playing"] is True and svc.get_status()["playing"] is True

    # 2. Barge-in: pressing toggle while XiaoAi is playing stops XiaoAi AND immediately starts mic
    svc_calls.clear()
    t_barge = svc.toggle_mic()
    assert t_barge["ok"] is True and t_barge["action"] == "recording_started"
    assert t_barge["interrupted_playback"] is True and t_barge["xiaoai_stopped"] is True
    assert [(d, s) for d, s, _ in svc_calls] == [
        ("notify", "send_message"),
        ("media_player", "media_pause"),
    ]
    mock_rec.start.assert_called_once()
    assert svc.get_status()["xiaoai_playing"] is False
    assert svc.get_status()["session"]["state"] == "recording"
    svc.cancel()

    # Explicit stop_mic while XiaoAi is playing still stops playback without starting mic
    res_n2 = svc.ask_text("再问一次")
    assert res_n2["ok"] is True and svc.get_status()["xiaoai_playing"] is True
    svc_calls.clear()
    mock_rec.reset_mock()
    t_stop = svc.stop_mic()
    assert t_stop["action"] == "playback_stopped" and t_stop["xiaoai_stopped"] is True
    mock_rec.start.assert_not_called()
    assert svc.get_status()["xiaoai_playing"] is False

    # 3. Custom voice (input_boolean=on) calls tts.speak without `language` or volume calls
    use_tts_state["state"] = "on"
    svc_calls.clear()
    res_t = svc.speak_text("测试自定义声线")
    assert res_t["ok"] is True and res_t["tts"]["xiaoai_mode"] == "ha_tts"
    assert len(svc_calls) == 1 and svc_calls[0][0:2] == ("tts", "speak")
    assert "language" not in svc_calls[0][2]
    assert svc_calls[0][2]["media_player_entity_id"] == "media_player.test_lx06_play"

    # 4. output_mode="off" skips TTS completely
    svc_calls.clear()
    res_off = svc.ask_text("静音问答", output_mode="off")
    assert res_off["ok"] is True and res_off["output_mode"] == "off" and res_off["audio_played"] is False
    assert svc_calls == []
    mock_client.synthesize_tts.assert_not_called()

    # 5. Stream Deck ?output= override & /api/sd/voice/output/cycle
    app = create_app(runtime, manage_lifecycle=False)
    lb = TestClient(app, client=("127.0.0.1", 50000))
    mock_toggle_svc = MagicMock()
    mock_toggle_svc.get_status.return_value = {
        "enabled": True,
        "output_mode": "xiaoai",
        "xiaoai_configured": True,
        "xiaoai_label": "小爱Pro",
        "session": {"state": "idle"},
    }
    mock_toggle_svc.toggle_mic.return_value = {"ok": True, "action": "recording_started"}
    runtime._ha_voice_service = mock_toggle_svc

    assert lb.get("/api/sd/voice/toggle?output=mac").status_code == 200
    mock_toggle_svc.toggle_mic.assert_called_with(output_mode="mac")
    assert lb.get("/api/sd/voice/toggle?output=xiaoai").status_code == 200
    mock_toggle_svc.toggle_mic.assert_called_with(output_mode="xiaoai")

    c1 = lb.get("/api/sd/voice/output/cycle")
    assert c1.status_code == 200 and c1.json()["output_mode"] == "mac"
    assert load_config(cfg_path).ha_voice.output_mode == "mac"
    assert load_config(cfg_path).ha_voice.mac_play is True

    mock_toggle_svc.get_status.return_value["output_mode"] = "mac"
    c2 = lb.get("/api/sd/voice/output/cycle")
    assert c2.status_code == 200 and c2.json()["output_mode"] == "xiaoai"
    assert load_config(cfg_path).ha_voice.output_mode == "xiaoai"
    assert load_config(cfg_path).ha_voice.mac_play is False

    # 400 when XiaoAi is unconfigured
    mock_toggle_svc.get_status.return_value["xiaoai_configured"] = False
    assert lb.get("/api/sd/voice/output/cycle").status_code == 400
    assert "opt-ha_voice_output_mode" in lb.get("/settings").text


def test_voice_barge_in_mac_xiaoai_and_race_safety(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        """ha_api:
  enabled: true
  url: "http://127.0.0.1:8123"
  token: "secret-token"

ha_voice:
  enabled: true
  output_mode: "mac"
  auto_overlay: true
  reply_duration_sec: 12.0

desk_console:
  enabled: true
  xiaoai_enabled: true
  xiaoai_label: "小爱Pro"
  xiaoai_play_notify_entity_id: "notify.test_lx06_play"
  xiaoai_stop_notify_entity_id: "notify.test_lx06_stop"
  xiaoai_media_player_entity_id: "media_player.test_lx06_play"
  xiaoai_use_tts_entity_id: "input_boolean.test_use_tts"

pages:
  - id: desk_home
    title: Home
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

    # Fake afplay process for real MacAudioPlayer
    created_procs: list[object] = []

    class _FakeAfplay:
        def __init__(self, args, **_kwargs):
            self.path = args[1]
            self.returncode = None
            self.terminated = False
            self._done = threading.Event()
            created_procs.append(self)

        def poll(self):
            return self.returncode

        def terminate(self):
            self.terminated = True
            self.returncode = -15
            self._done.set()

        def kill(self):
            self.terminated = True
            self.returncode = -9
            self._done.set()

        def wait(self, timeout=None):
            self._done.wait(timeout=timeout or 2.0)
            if self.returncode is None:
                self.returncode = 0
            return self.returncode

    monkeypatch.setattr("turing_screen.voice.audio.find_afplay_bin", lambda: "/usr/bin/afplay")
    monkeypatch.setattr("turing_screen.voice.audio.subprocess.Popen", _FakeAfplay)

    # Wrap MacAudioPlayer.play to also capture on_finished so we can simulate a late callback race
    real_player = MacAudioPlayer()
    captured_on_finished: list[object] = []
    orig_play = real_player.play

    def _spy_play(audio_bytes, ext=".mp3", *, on_finished=None):
        if on_finished is not None:
            captured_on_finished.append(on_finished)
        return orig_play(audio_bytes, ext, on_finished=on_finished)

    real_player.play = _spy_play  # type: ignore[method-assign]

    mic_runs: list[threading.Event] = []

    def _mic_runner(stop_ev, on_chunk):
        done_ev = threading.Event()
        mic_runs.append(done_ev)
        on_chunk(_make_pcm(1600, 300))
        stop_ev.wait(timeout=2.0)
        done_ev.set()

    recorder = MacMicRecorder(pcm_runner=_mic_runner)
    svc_calls: list[tuple[str, str, dict]] = []
    mock_client = MagicMock()
    mock_client.is_configured.return_value = True
    mock_client.transcribe_stt.return_value = MagicMock(
        ok=True, text="第二句提问", engine_id="stt.openai", language="zh", error=""
    )
    mock_client.ask_assist.side_effect = [
        MagicMock(ok=True, reply="第一条回复很长", response_type="query_answer", agent_id="", error=""),
        MagicMock(ok=True, reply="第二条回复", response_type="query_answer", agent_id="", error=""),
        MagicMock(ok=True, reply="小爱播报回复", response_type="query_answer", agent_id="", error=""),
    ]
    mock_client.synthesize_tts.return_value = MagicMock(
        ok=True, audio_bytes=b"ID3testaudio", content_type="audio/mpeg", ext=".mp3", engine_id="tts.openai", error=""
    )
    mock_client.get_entity_state.return_value = ({"state": "off"}, "")
    mock_client.call_service.side_effect = lambda dom, name, payload, timeout=10.0: (
        svc_calls.append((dom, name, dict(payload))) or (True, "")
    )

    svc = HaVoiceService(
        cfg.ha_api,
        cfg.ha_voice,
        client=mock_client,
        player=real_player,
        recorder=recorder,
        xiaoai_cfg=runtime._build_ha_voice_xiaoai_cfg(),
        on_overlay_update=runtime.show_voice_notice,
        on_overlay_clear=runtime.clear_voice_notice,
    )
    runtime._ha_voice_service = svc

    app = create_app(runtime, manage_lifecycle=False)
    lb = TestClient(app, client=("127.0.0.1", 50000))

    # 1. Mac playback active -> single GET /api/sd/voice/toggle stops afplay AND starts new recording
    r1 = svc.ask_text("第一句")
    assert r1["ok"] is True and r1["audio_played"] is True
    sid1 = r1["session_id"]
    assert svc.get_status()["session"]["state"] == "playing"
    assert real_player.is_playing() is True
    assert len(created_procs) == 1 and len(captured_on_finished) == 1

    barge_resp = lb.get("/api/sd/voice/toggle")
    assert barge_resp.status_code == 200
    barge = barge_resp.json()
    assert barge["ok"] is True
    assert barge["action"] == "recording_started"
    assert barge["interrupted_playback"] is True
    assert barge["xiaoai_stopped"] is False
    sid2 = barge["session_id"]
    assert sid2 != sid1
    assert created_procs[0].terminated is True
    assert real_player.is_playing() is False
    assert recorder.is_recording() is True
    assert svc.get_status()["session"]["state"] == "recording"

    # Race check: delayed on_finished from aborted sid1 MUST NOT reset sid2 to done/idle/error
    captured_on_finished[0]()
    snap_after_late_cb = svc.get_status()["session"]
    assert snap_after_late_cb["session_id"] == sid2
    assert snap_after_late_cb["state"] == "recording"
    assert snap_after_late_cb["error"] == ""
    assert recorder.is_recording() is True

    # Press toggle again -> stops recording & submits new voice query to playing
    stop_resp = lb.get("/api/sd/voice/toggle")
    assert stop_resp.status_code == 200
    assert stop_resp.json()["action"] == "recording_stopping"
    assert mic_runs[0].wait(timeout=2.0)
    deadline = time.time() + 2.0
    while time.time() < deadline and svc.get_status()["session"]["state"] != "playing":
        time.sleep(0.02)
    sess2 = svc.get_status()["session"]
    assert sess2["session_id"] == sid2
    assert sess2["state"] == "playing"
    assert sess2["reply"] == "第二条回复"
    real_player.stop()

    # 2. XiaoAi playback active -> single GET /api/sd/voice/toggle?output=mac stops XiaoAi AND starts recording
    svc_calls.clear()
    rx = svc.ask_text("小爱测试", output_mode="xiaoai")
    assert rx["ok"] is True and rx["output_mode"] == "xiaoai" and rx["audio_played"] is True
    assert svc.get_status()["xiaoai_playing"] is True
    assert svc.get_status()["session"]["state"] == "done"

    svc_calls.clear()
    xbarge = lb.get("/api/sd/voice/toggle?output=mac").json()
    assert xbarge["ok"] is True
    assert xbarge["action"] == "recording_started"
    assert xbarge["interrupted_playback"] is True
    assert xbarge["xiaoai_stopped"] is True
    assert xbarge["session"]["output_mode"] == "mac"
    assert [(d, s) for d, s, _ in svc_calls] == [
        ("notify", "send_message"),
        ("media_player", "media_pause"),
    ]
    assert svc.get_status()["xiaoai_playing"] is False
    assert recorder.is_recording() is True
    svc.cancel()
    assert mic_runs[-1].wait(timeout=2.0)

    # 3. Processing states (transcribing / thinking / synthesizing) return busy without aborting
    for busy_state in ("transcribing", "thinking", "synthesizing"):
        with svc._lock:
            svc._state = busy_state
        res_busy = svc.toggle_mic()
        assert res_busy["ok"] is True and res_busy["action"] == "busy"
        assert svc.get_status()["session"]["state"] == busy_state
    with svc._lock:
        svc._state = "idle"

    # 4. Race check: cancel() arriving while start_mic() is stopping XiaoAi must NOT start recorder
    svc._set_xiaoai_active(15.0)
    entered_stop = threading.Event()
    release_stop = threading.Event()

    def _slow_call_service(dom, name, payload, timeout=10.0):
        entered_stop.set()
        release_stop.wait(timeout=2.0)
        return True, ""

    mock_client.call_service.side_effect = _slow_call_service
    start_result: dict[str, object] = {}

    def _bg_toggle():
        start_result.update(svc.toggle_mic())

    t = threading.Thread(target=_bg_toggle, daemon=True)
    t.start()
    assert entered_stop.wait(timeout=2.0)
    svc.cancel()
    release_stop.set()
    t.join(timeout=2.0)
    assert start_result.get("ok") is False and start_result.get("action") == "cancelled"
    assert recorder.is_recording() is False
    assert svc.get_status()["session"]["state"] == "idle"

    # 5. Race check: stale ask_text finishing TTS after session was superseded must NOT touch new recording
    mock_client.call_service.side_effect = lambda dom, name, payload, timeout=10.0: (True, "")
    mock_client.ask_assist.side_effect = None
    mock_client.ask_assist.return_value = MagicMock(
        ok=True, reply="旧回复", response_type="query_answer", agent_id="", error=""
    )
    entered_tts = threading.Event()
    release_tts = threading.Event()

    def _slow_tts(reply_text, language=None):
        entered_tts.set()
        release_tts.wait(timeout=2.0)
        return MagicMock(
            ok=True, audio_bytes=b"ID3stale", content_type="audio/mpeg", ext=".mp3", engine_id="tts.openai", error=""
        )

    mock_client.synthesize_tts.side_effect = _slow_tts
    stale_out: dict[str, object] = {}

    def _bg_ask():
        stale_out.update(svc.ask_text("旧问题", output_mode="mac"))

    t_ask = threading.Thread(target=_bg_ask, daemon=True)
    t_ask.start()
    assert entered_tts.wait(timeout=2.0)
    svc.cancel()
    new_rec = svc.toggle_mic()
    assert new_rec["ok"] is True and new_rec["action"] == "recording_started"
    release_tts.set()
    t_ask.join(timeout=2.0)
    assert stale_out.get("cancelled") is True
    assert svc.get_status()["session"]["session_id"] == new_rec["session_id"]
    assert svc.get_status()["session"]["state"] == "recording"
    assert real_player.is_playing() is False
    svc.cancel()
    assert mic_runs[-1].wait(timeout=2.0)
    svc.shutdown()

