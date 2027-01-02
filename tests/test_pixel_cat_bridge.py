"""Unit tests for the optional MQTT pixel-cat event bridge."""

from __future__ import annotations

from pathlib import Path
import time

from turing_screen.integrations.pixel_cat_bridge import PixelCatBridge
from turing_screen.renderer.config import PixelCatBridgeConfig, load_config
from turing_screen.state import (
    AiActivityItem,
    AiContextState,
    DshContextState,
    DshStepItem,
    MediaPlaybackState,
    SystemMetrics,
)


def _sys(cpu: float = 10.0, down: float = 0.0) -> SystemMetrics:
    return SystemMetrics(cpu_percent=cpu, net_down_kbps=down, sampled_at=time.time())


def _bridge(**overrides) -> tuple[PixelCatBridge, list[tuple[str, str]]]:
    sent: list[tuple[str, str]] = []
    cfg = PixelCatBridgeConfig(enabled=True, **overrides)
    br = PixelCatBridge(cfg, publish_fn=lambda topic, payload: (sent.append((topic, payload)) or True))
    return br, sent


def test_ai_code_think_done_and_idle_non_interference() -> None:
    br, sent = _bridge()
    now_w = time.time()

    # Idle emits nothing so manual Web/HA cat events stay untouched.
    assert br.evaluate(AiContextState(), AiContextState(source="codex"), DshContextState(), _sys(), MediaPlaybackState(), now_mono=1.0, now_wall=now_w) == []
    assert sent == []

    # AGY thinking -> think, then tool -> code, then complete -> done (no trailing clear).
    agy = AiContextState(conversation_id="c1", status="running", phase="thinking")
    assert br.evaluate(agy, None, None, _sys(), None, now_mono=2.0, now_wall=now_w) == ["think"]
    agy_tool = AiContextState(conversation_id="c1", status="running", phase="tool")
    assert br.evaluate(agy_tool, None, None, _sys(), None, now_mono=3.0, now_wall=now_w) == ["code"]
    agy_done = AiContextState(conversation_id="c1", status="complete", phase="")
    assert br.evaluate(agy_done, None, None, _sys(), None, now_mono=4.0, now_wall=now_w) == ["done"]
    assert br.evaluate(agy_done, None, None, _sys(), None, now_mono=5.0, now_wall=now_w) == []
    assert sent == [
        ("pixel_cat/event", "think"),
        ("pixel_cat/event", "code"),
        ("pixel_cat/event", "done"),
    ]


def test_ai_error_on_failed_item_and_retry_spike() -> None:
    br, sent = _bridge()
    now_w = time.time()

    dsh_run = DshContextState(session_id="s1", status="running", phase="tool", retry_count=0)
    assert br.evaluate(None, None, dsh_run, _sys(), None, now_mono=1.0, now_wall=now_w) == ["code"]

    # The firmware ends code on error. Do not erase an unrelated HA scene.
    dsh_retry = DshContextState(session_id="s1", status="running", phase="tool", retry_count=1)
    assert br.evaluate(None, None, dsh_retry, _sys(), None, now_mono=2.0, now_wall=now_w) == ["error"]

    # Finish with failed latest step emits error.
    dsh_fail = DshContextState(
        session_id="s1",
        status="complete",
        recent_steps=[DshStepItem(step=1, status="failed")],
    )
    assert br.evaluate(None, None, dsh_fail, _sys(), None, now_mono=3.0, now_wall=now_w) == ["error"]

    # Bot sessions are ignored completely.
    bot = AiContextState(conversation_id="b1", status="running", phase="tool", is_bot=True)
    assert br.evaluate(bot, None, None, _sys(), None, now_mono=4.0, now_wall=now_w) == []


def test_cpu_download_sustain_hysteresis_and_priority() -> None:
    br, sent = _bridge(cpu_threshold_percent=80.0, cpu_sustain_sec=10.0, download_threshold_kbps=5000.0, download_sustain_sec=8.0)
    now_w = time.time()

    # Brief CPU spike does not trigger.
    assert br.evaluate(None, None, None, _sys(cpu=90.0), None, now_mono=0.0, now_wall=now_w) == []
    assert br.evaluate(None, None, None, _sys(cpu=90.0), None, now_mono=9.0, now_wall=now_w) == []
    assert br.evaluate(None, None, None, _sys(cpu=90.0), None, now_mono=10.0, now_wall=now_w) == ["cpu"]

    # Hysteresis keeps cpu active between 65% and 80%.
    assert br.evaluate(None, None, None, _sys(cpu=72.0), None, now_mono=12.0, now_wall=now_w) == []
    # Download + music appear, but CPU has higher priority than download/music.
    assert br.evaluate(None, None, None, _sys(cpu=72.0, down=8000.0), MediaPlaybackState(is_playing=True), now_mono=21.0, now_wall=now_w) == []

    # Drop CPU below release threshold after download sustained >= 8s -> switches cleanly to download.
    assert br.evaluate(None, None, None, _sys(cpu=40.0, down=8000.0), MediaPlaybackState(is_playing=True), now_mono=29.0, now_wall=now_w) == ["download"]

    # Drop download below release threshold -> falls through to music.
    assert br.evaluate(None, None, None, _sys(cpu=40.0, down=500.0), MediaPlaybackState(is_playing=True), now_mono=32.0, now_wall=now_w) == ["music"]

    # Explicit opt-in retains the old global clear behavior.
    br.options["global_clear"] = True
    assert br.evaluate(None, None, None, _sys(cpu=40.0, down=0.0), MediaPlaybackState(is_playing=False), now_mono=33.0, now_wall=now_w) == ["clear"]


def test_keepalive_refresh_and_host_sleep_lock() -> None:
    br, sent = _bridge(refresh_interval_sec=60.0, min_publish_gap_sec=1.0)
    now_w = time.time()
    playing = MediaPlaybackState(is_playing=True)

    assert br.evaluate(None, None, None, _sys(), playing, now_mono=0.0, now_wall=now_w) == ["music"]
    assert br.evaluate(None, None, None, _sys(), playing, now_mono=59.0, now_wall=now_w) == []
    assert br.evaluate(None, None, None, _sys(), playing, now_mono=60.0, now_wall=now_w) == ["music"]

    assert br.on_host_sleep(now_mono=65.0) is True
    assert sent[-1] == ("pixel_cat/event", "lock")
    assert br.on_host_sleep(now_mono=66.0) is False


def test_config_loads_pixel_cat_bridge(tmp_path: Path) -> None:
    cfg_file = tmp_path / "cfg.yaml"
    cfg_file.write_text(
        "pixel_cat_bridge:\n"
        "  enabled: true\n"
        "  event_topic: \"pixel_cat/event\"\n"
        "  cpu_threshold_percent: 85\n"
        "  download_threshold_kbps: 4096\n",
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    assert cfg.pixel_cat_bridge.enabled is True
    assert cfg.pixel_cat_bridge.event_topic == "pixel_cat/event"
    assert cfg.pixel_cat_bridge.cpu_threshold_percent == 85.0
    assert cfg.pixel_cat_bridge.download_threshold_kbps == 4096.0


def test_ai_codex_fallback_and_activity_failure() -> None:
    br, _ = _bridge()
    now_w = time.time()
    cdx = AiContextState(
        conversation_id="x1",
        source="codex",
        status="running",
        phase="streaming",
    )
    assert br.evaluate(None, cdx, None, _sys(), None, now_mono=1.0, now_wall=now_w) == ["code"]
    cdx_done = AiContextState(
        conversation_id="x1",
        source="codex",
        status="complete",
        recent_activity=[AiActivityItem(label="cmd", status="failed")],
    )
    assert br.evaluate(None, cdx_done, None, _sys(), None, now_mono=2.0, now_wall=now_w) == ["error"]


def test_confirm_preempts_other_sessions_then_restores_music():
    from turing_screen.state import DshWaitingInfo
    br, sent = _bridge(system_enabled=False)
    music = MediaPlaybackState(is_playing=True)
    a = AiContextState(conversation_id="other", status="running", phase="tool")
    d = DshContextState(session_id="orca", status="running", phase="waiting",
                        waiting=DshWaitingInfo(kind="approval", reason="private"))
    assert br.evaluate(a,None,d,None,music,now_mono=1)==["confirm"]
    d.phase, d.waiting = "thinking", None
    assert br.evaluate(None,None,d,None,music,now_mono=2)==["think"]
    d.status = "complete"
    assert br.evaluate(None,None,d,None,music,now_mono=3)==["done"]
    assert br.evaluate(None,None,d,None,music,now_mono=4)==[]
    assert br.evaluate(None,None,d,None,music,now_mono=7)==["music"]
    assert br.evaluate(None,None,d,None,None,now_mono=8)==[]
    assert "private" not in str(sent) and "clear" not in str(sent)


def test_mac_lock_sleep_and_meeting_lease():
    from turing_screen.plugins.pixel_cat_mac import Desktop
    br, sent = _bridge(system_enabled=False)
    br.options["meeting_enabled"] = True
    def tick(t, locked=False, meeting=False, ctx=None):
        return br.evaluate(ctx,None,None,None,None,now_mono=t,desktop=Desktop(locked,0,meeting))
    assert tick(1)==[]
    assert tick(2,True)==["lock"]
    assert tick(3,True)==[]
    assert tick(4)==["unlock"]
    assert tick(8,meeting=True)==["meeting"]
    ai=AiContextState(conversation_id="a",status="running",phase="thinking")
    assert tick(9,meeting=True,ctx=ai)==["think"]
    assert tick(250,meeting=True,ctx=ai)==["meeting","think"]
    assert tick(260,ctx=ai)==[]
    assert tick(266,ctx=ai)==["meeting_end"]
    assert br.on_host_sleep(270)
    assert tick(300)==["unlock"]
    assert ("pixel_cat/event","clear") not in sent


def test_mac_workday():
    from datetime import datetime
    from turing_screen.plugins.pixel_cat_mac import Desktop
    br, _ = _bridge(system_enabled=False)
    br.options["work_enabled"] = True
    wall=datetime(2027,1,1,9).timestamp()
    def tick(t,idle=0):
        return br.evaluate(None,None,None,None,None,now_mono=t,now_wall=wall+t,desktop=Desktop(False,idle))
    assert tick(0)==["online"]
    assert tick(2999)==[]
    assert tick(3000)==["tea"]
    assert tick(4000,700)==[]
    assert tick(5500,1900)==["lock"]
    assert tick(5600)==["unlock"]
    assert tick(32400)==["off_work"]
    assert tick(32401)==[]
