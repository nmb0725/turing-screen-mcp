"""Tests for macOS display/system sleep synchronization."""

from __future__ import annotations

from unittest.mock import patch

from turing_screen.app import DisplayRuntime
from turing_screen.collectors.sleep_macos import parse_sleep_event
from turing_screen.renderer import load_config
from turing_screen.renderer.config import DEFAULT_CONFIG_PATH


def test_parse_sleep_event():
    assert parse_sleep_event("sleep\n") == "sleep"
    assert parse_sleep_event("screen_sleep") == "sleep"
    assert parse_sleep_event("system_sleep") == "sleep"
    assert parse_sleep_event("wake") == "wake"
    assert parse_sleep_event("screen_wake\n") == "wake"
    assert parse_sleep_event("system_wake") == "wake"
    assert parse_sleep_event("ready asleep=0") is None
    assert parse_sleep_event("") is None
    assert parse_sleep_event("unknown") is None


def test_load_config_sleep_with_host(tmp_path):
    default_cfg = load_config(DEFAULT_CONFIG_PATH)
    assert default_cfg.display.sleep_with_host is True

    custom = tmp_path / "custom.yaml"
    custom.write_text("display:\n  sleep_with_host: false\n", encoding="utf-8")
    loaded = load_config(custom)
    assert loaded.display.sleep_with_host is False


def test_runtime_host_sleep_and_wake_preserves_manual_power_intent():
    cfg = load_config(DEFAULT_CONFIG_PATH)
    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_sleep_sync=False,
    )

    # 1. Was ON -> sleep turns OFF -> duplicate sleep is no-op -> wake turns back ON
    assert rt.state.screen_on is True
    with patch.object(rt, "set_power", wraps=rt.set_power) as spy_power:
        rt.handle_host_sleep()
        rt.handle_host_sleep()
        assert rt.state.screen_on is False
        rt.handle_host_wake()
        assert rt.state.screen_on is True
        assert spy_power.call_count == 2

    # 2. Manually OFF before sleep -> wake must keep screen OFF
    rt.set_power(False)
    assert rt.state.screen_on is False
    rt.handle_host_sleep()
    assert rt.state.screen_on is False
    rt.handle_host_wake()
    assert rt.state.screen_on is False

    # 3. Was ON -> sleep turns OFF -> manual set_power(False) during sleep -> wake keeps OFF
    rt.set_power(True)
    rt.handle_host_sleep()
    assert rt.state.screen_on is False
    rt.set_power(False)
    rt.handle_host_wake()
    assert rt.state.screen_on is False

    # 4. Was OFF -> sleep -> manual set_power(True) during sleep -> wake keeps ON
    rt.set_power(False)
    rt.handle_host_sleep()
    rt.set_power(True)
    rt.handle_host_wake()
    assert rt.state.screen_on is True


def test_sleep_clears_to_black_before_screen_off():
    from unittest.mock import MagicMock

    cfg = load_config(DEFAULT_CONFIG_PATH)
    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_sleep_sync=False,
    )
    mock_screen = MagicMock()
    rt._screen = mock_screen
    rt.state.hardware_connected = True

    rt.handle_host_sleep()
    sleep_calls = [c[0] for c in mock_screen.mock_calls]
    assert sleep_calls == ["set_brightness", "to_black", "screen_off"]
    mock_screen.set_brightness.assert_called_once_with(0)

    mock_screen.reset_mock()
    rt.handle_host_wake()
    wake_calls = [c[0] for c in mock_screen.mock_calls]
    assert wake_calls == ["screen_on", "set_brightness", "present"]
    assert mock_screen.present.call_args.kwargs.get("force_full") is True


def test_host_wake_refreshes_stale_hardware_connection():
    from unittest.mock import MagicMock, patch

    cfg = load_config(DEFAULT_CONFIG_PATH)
    fake_screen = MagicMock()
    fake_screen.initialize.return_value = MagicMock(port="usb:1A86:5722")
    with patch("turing_screen.app.TuringScreen", return_value=fake_screen) as screen_cls:
        rt = DisplayRuntime(
            config=cfg,
            enable_hardware=True,
            enable_mqtt=False,
            enable_ha_api=False,
            enable_media=False,
            enable_sleep_sync=False,
        )
        rt._screen = fake_screen
        rt.state.hardware_connected = True
        rt.handle_host_sleep()
        rt.handle_host_wake()
    # Wake dropped the old handle and re-initialized the display
    fake_screen.close.assert_called()
    assert screen_cls.call_count == 1
    assert rt.state.hardware_connected is True
    assert rt.state.screen_on is True


def test_connect_hardware_closes_partial_handle_on_failure():
    from unittest.mock import MagicMock, patch

    cfg = load_config(DEFAULT_CONFIG_PATH)
    bad_screen = MagicMock()
    bad_screen.initialize.side_effect = RuntimeError("usb gone")
    with patch("turing_screen.app.TuringScreen", return_value=bad_screen):
        rt = DisplayRuntime(
            config=cfg,
            enable_hardware=True,
            enable_mqtt=False,
            enable_ha_api=False,
            enable_media=False,
            enable_sleep_sync=False,
        )
        assert rt.connect_hardware() is False
    bad_screen.close.assert_called_once()
    assert rt.state.hardware_connected is False


def test_ctypes_sleep_watcher_transitions_without_subprocess():
    import threading
    from turing_screen.collectors.sleep_macos import MacOsSleepWatcher

    events: list[str] = []
    transitioned = threading.Event()
    states = iter([False, False, True, False])

    def _fake_is_asleep() -> bool:
        try:
            return next(states)
        except StopIteration:
            return False

    def _on_sleep():
        events.append("sleep")

    def _on_wake():
        events.append("wake")
        transitioned.set()

    watcher = MacOsSleepWatcher(
        on_sleep=_on_sleep,
        on_wake=_on_wake,
        poll_interval_sec=0.5,
        is_asleep_fn=_fake_is_asleep,
    )
    watcher._poll_interval_sec = 0.02
    assert watcher.start() is True
    assert transitioned.wait(timeout=1.5) is True
    watcher.stop()
    assert events == ["sleep", "wake"]

    unavailable = MacOsSleepWatcher(on_sleep=lambda: None, on_wake=lambda: None, is_asleep_fn=lambda: None)
    assert unavailable.start() is False


def test_set_power_gates_background_polling_event():
    cfg = load_config(DEFAULT_CONFIG_PATH)
    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_sleep_sync=False,
    )
    assert rt._power_on_event.is_set() is True
    rt.set_power(False)
    assert rt._power_on_event.is_set() is False
    rt.set_power(True)
    assert rt._power_on_event.is_set() is True


def test_manual_off_before_sleep_keeps_hardware_off_after_wake():
    from unittest.mock import MagicMock, patch

    cfg = load_config(DEFAULT_CONFIG_PATH)
    fake_screen = MagicMock()
    fake_screen.initialize.return_value = MagicMock(port="usb:1A86:5722")
    with patch("turing_screen.app.TuringScreen", return_value=fake_screen) as screen_cls:
        rt = DisplayRuntime(
            config=cfg,
            enable_hardware=True,
            enable_mqtt=False,
            enable_ha_api=False,
            enable_media=False,
            enable_sleep_sync=False,
        )
        rt._screen = fake_screen
        rt.state.hardware_connected = True
        rt.set_power(False)
        assert rt.state.screen_on is False

        rt.handle_host_sleep()
        fake_screen.reset_mock()
        fake_screen.initialize.return_value = MagicMock(port="usb:1A86:5722")

        rt.handle_host_wake()
        # Wake drops stale handle and silently re-initializes hardware in dark mode (no flash/render)
        fake_screen.close.assert_called_once()
        assert screen_cls.call_count == 1
        assert fake_screen.initialize.call_args.kwargs.get("brightness") == 0
        assert fake_screen.initialize.call_args.kwargs.get("power_on") is False
        fake_screen.to_black.assert_called_once()
        fake_screen.screen_off.assert_called_once()
        fake_screen.screen_on.assert_not_called()
        fake_screen.present.assert_not_called()
        assert rt.state.screen_on is False
        assert rt.state.hardware_connected is True
        assert rt._needs_dark_hardware_sync() is False

        # Manual power-on reuses the already-initialized handle without rebuilding TuringScreen
        fake_screen.reset_mock()
        rt.set_power(True)
        assert rt.state.screen_on is True
        assert screen_cls.call_count == 1
        fake_screen.screen_on.assert_called_once()
        fake_screen.set_brightness.assert_called_once_with(rt.state.brightness)
        fake_screen.present.assert_called_once()
        assert fake_screen.present.call_args.kwargs.get("force_full") is True


def test_manual_off_wake_retries_dark_sync_until_usb_hub_enumerates_and_expires(monkeypatch):
    import time
    from unittest.mock import MagicMock, patch

    cfg = load_config(DEFAULT_CONFIG_PATH)
    absent_screen = MagicMock()
    absent_screen.initialize.side_effect = RuntimeError("No Turing 3.5-inch display found")
    ready_screen = MagicMock()
    ready_screen.initialize.return_value = MagicMock(port="usb:1A86:5722")
    created_screens = iter([absent_screen, ready_screen])

    # 1. Wake before USB hub finishes enumerating -> _run_loop retries and silently blanks without render_once
    with patch("turing_screen.app.TuringScreen", side_effect=lambda **kw: next(created_screens)):
        rt = DisplayRuntime(
            config=cfg,
            enable_hardware=True,
            enable_mqtt=False,
            enable_ha_api=False,
            enable_media=False,
            enable_sleep_sync=False,
        )
        rt.dark_sync_fast_interval_sec = 0.0
        rt.dark_sync_fast_window_sec = 30.0
        rt.dark_sync_timeout_sec = 180.0
        rt.state.screen_on = False
        rt.state.hardware_connected = False
        rt._screen = None

        rt.handle_host_sleep()
        rt.handle_host_wake()
        assert rt.state.screen_on is False
        assert rt.state.hardware_connected is False
        assert rt._needs_dark_hardware_sync() is True
        absent_screen.close.assert_called_once()

        render_calls: list[tuple] = []
        orig_connect = rt.connect_hardware

        def _connect_and_stop() -> bool:
            ok = orig_connect()
            if ok:
                rt._stop_event.set()
            return ok

        monkeypatch.setattr(rt, "connect_hardware", _connect_and_stop)
        monkeypatch.setattr(rt, "render_once", lambda *a, **kw: render_calls.append((a, kw)))
        rt._run_loop()

    assert rt.state.screen_on is False
    assert rt.state.hardware_connected is True
    assert rt._needs_dark_hardware_sync() is False
    assert ready_screen.initialize.call_args.kwargs.get("brightness") == 0
    assert ready_screen.initialize.call_args.kwargs.get("power_on") is False
    ready_screen.to_black.assert_called_once()
    ready_screen.screen_off.assert_called_once()
    ready_screen.screen_on.assert_not_called()
    assert render_calls == []

    # 2. Timeout deadline expires pending dark sync; sleep and set_power(True) also clear it
    rt2 = DisplayRuntime(
        config=cfg,
        enable_hardware=True,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_sleep_sync=False,
    )
    rt2.state.screen_on = False
    rt2.state.hardware_connected = False
    rt2._request_dark_hardware_sync(try_now=False)
    assert rt2._needs_dark_hardware_sync() is True
    expired_at = rt2._dark_sync_deadline + 1.0
    assert rt2._needs_dark_hardware_sync(now_mono=expired_at) is False
    assert rt2._dark_sync_deadline == 0.0

    rt2._request_dark_hardware_sync(try_now=False)
    assert rt2._needs_dark_hardware_sync() is True
    rt2.handle_host_sleep()
    assert rt2._dark_sync_deadline == 0.0

    rt2._host_sleeping = False
    rt2._request_dark_hardware_sync(try_now=False)
    assert rt2._needs_dark_hardware_sync() is True
    rt2.set_power(True)
    assert rt2._dark_sync_deadline == 0.0

    # 3. Daemon started while host display was already asleep (_host_sleeping=False) and screen_on=False
    stale_screen = MagicMock()
    fresh_screen = MagicMock()
    fresh_screen.initialize.return_value = MagicMock(port="usb:1A86:5722")
    with patch("turing_screen.app.TuringScreen", return_value=fresh_screen):
        rt3 = DisplayRuntime(
            config=cfg,
            enable_hardware=True,
            enable_mqtt=False,
            enable_ha_api=False,
            enable_media=False,
            enable_sleep_sync=False,
        )
        rt3._host_sleeping = False
        rt3.state.screen_on = False
        rt3._screen = stale_screen
        rt3.state.hardware_connected = True
        rt3.handle_host_wake()

    stale_screen.close.assert_called_once()
    assert fresh_screen.initialize.call_args.kwargs.get("brightness") == 0
    assert fresh_screen.initialize.call_args.kwargs.get("power_on") is False
    fresh_screen.to_black.assert_called_once()
    fresh_screen.screen_off.assert_called_once()
    fresh_screen.screen_on.assert_not_called()
    assert rt3.state.screen_on is False
    assert rt3.state.hardware_connected is True
    assert rt3._needs_dark_hardware_sync() is False
    assert time.monotonic() > 0


def test_connect_hardware_deduplicates_repeated_failure_warnings(caplog):
    import logging
    from unittest.mock import MagicMock, patch

    cfg = load_config(DEFAULT_CONFIG_PATH)
    bad_screen = MagicMock()
    bad_screen.initialize.side_effect = RuntimeError("No Turing 3.5-inch display found")
    good_screen = MagicMock()
    good_screen.initialize.return_value = MagicMock(port="usb:1A86:5722")

    with caplog.at_level(logging.INFO, logger="turing_screen.app"):
        with patch("turing_screen.app.TuringScreen", return_value=bad_screen):
            rt = DisplayRuntime(
                config=cfg,
                enable_hardware=True,
                enable_mqtt=False,
                enable_ha_api=False,
                enable_media=False,
                enable_sleep_sync=False,
            )
            assert rt.connect_hardware() is False
            assert rt.connect_hardware() is False
            assert rt.connect_hardware() is False
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1

        caplog.clear()
        with patch("turing_screen.app.TuringScreen", return_value=good_screen):
            assert rt.connect_hardware() is True
        infos = [r.message for r in caplog.records if r.levelno == logging.INFO]
        assert any("after 3 failed attempts" in msg for msg in infos)


def test_schedule_streamdeck_recovery_waits_for_usb_and_clears_offset(monkeypatch):
    import sys

    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.display.streamdeck_auto_wake = True
    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_sleep_sync=True,
    )
    monkeypatch.setattr(sys, "platform", "darwin")

    presence = iter([False, False, True])
    seen_offsets: list[int | None] = []

    def fake_needs_reset(*, min_offset=None):
        return True

    def fake_present():
        try:
            return next(presence)
        except StopIteration:
            return True

    def fake_maybe_reset(*, min_offset=None):
        seen_offsets.append(min_offset)
        return True

    monkeypatch.setattr("turing_screen.app.streamdeck_log_needs_reset", fake_needs_reset)
    monkeypatch.setattr("turing_screen.app.is_streamdeck_usb_present", fake_present)
    monkeypatch.setattr("turing_screen.app.maybe_reset_streamdeck_usb", fake_maybe_reset)

    rt._schedule_streamdeck_recovery(
        min_offset=1234,
        initial_delay_sec=0.0,
        wait_for_usb_sec=2.0,
        max_attempts=2,
        usb_poll_sec=0.01,
        usb_grace_sec=0.01,
        retry_delay_sec=0.01,
    )
    thread = rt._sd_recovery_thread
    assert thread is not None
    thread.join(timeout=2.0)
    assert not thread.is_alive()
    # First recovery uses original offset; retry clears offset to survive log rotation
    assert seen_offsets == [1234, None]


def test_run_loop_reconnect_schedules_streamdeck_recovery(monkeypatch):
    import sys

    monkeypatch.setattr(sys, "platform", "darwin")

    # Enabled -> reconnect schedules Stream Deck recovery
    cfg_on = load_config(DEFAULT_CONFIG_PATH)
    cfg_on.display.streamdeck_auto_wake = True
    rt_on = DisplayRuntime(
        config=cfg_on,
        enable_hardware=True,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_sleep_sync=True,
    )
    rt_on.reconnect_interval_sec = 0.0
    scheduled: list[dict] = []

    def fake_connect():
        rt_on.state.hardware_connected = True
        rt_on._stop_event.set()
        return True

    monkeypatch.setattr(rt_on, "connect_hardware", fake_connect)
    monkeypatch.setattr(rt_on, "render_once", lambda **kwargs: None)
    monkeypatch.setattr(
        rt_on,
        "_schedule_streamdeck_recovery",
        lambda **kwargs: scheduled.append(kwargs),
    )
    rt_on._run_loop()
    assert len(scheduled) == 1
    assert scheduled[0]["min_offset"] is None

    # Disabled -> _schedule_streamdeck_recovery does not spawn a thread
    cfg_off = load_config(DEFAULT_CONFIG_PATH)
    cfg_off.display.streamdeck_auto_wake = False
    rt_off = DisplayRuntime(
        config=cfg_off,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_sleep_sync=True,
    )
    rt_off._schedule_streamdeck_recovery(min_offset=None, initial_delay_sec=0.0, wait_for_usb_sec=0.0)
    assert rt_off._sd_recovery_thread is None


def test_start_schedules_streamdeck_recovery_when_enabled(monkeypatch):
    import sys

    monkeypatch.setattr(sys, "platform", "darwin")
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.display.streamdeck_auto_wake = True
    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_ai_hud=False,
        enable_dsh_hud=False,
        enable_sleep_sync=True,
    )
    scheduled: list[dict] = []
    monkeypatch.setattr(rt, "_sleep_watcher", None)
    monkeypatch.setattr(rt, "connect_hardware", lambda: False)
    monkeypatch.setattr(rt, "start_mqtt", lambda: None)
    monkeypatch.setattr(rt, "poll_ha_once", lambda **kwargs: False)
    monkeypatch.setattr(rt, "poll_ha_forecast_once", lambda: False)
    monkeypatch.setattr(rt, "poll_ha_events_once", lambda: False)
    monkeypatch.setattr(rt, "poll_media_once", lambda: False)
    monkeypatch.setattr(rt, "poll_ai_context_once", lambda: False)
    monkeypatch.setattr(rt, "poll_dsh_context_once", lambda: False)
    monkeypatch.setattr(rt, "render_once", lambda **kwargs: None)
    monkeypatch.setattr(rt, "_run_loop", lambda: None)
    monkeypatch.setattr(
        rt,
        "_schedule_streamdeck_recovery",
        lambda **kwargs: scheduled.append(kwargs),
    )
    rt.start()
    rt.stop()
    assert scheduled == [
        {
            "min_offset": None,
            "initial_delay_sec": 3.0,
            "wait_for_usb_sec": 30.0,
        }
    ]


def test_handle_host_wake_schedules_streamdeck_recovery_even_when_started_asleep(monkeypatch):
    import sys

    monkeypatch.setattr(sys, "platform", "darwin")
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.display.streamdeck_auto_wake = True
    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_sleep_sync=True,
    )
    assert rt._host_sleeping is False
    scheduled: list[dict] = []
    power_calls: list[bool] = []
    monkeypatch.setattr(rt, "set_power", lambda on, **kwargs: power_calls.append(on) or on)
    monkeypatch.setattr(
        rt,
        "_schedule_streamdeck_recovery",
        lambda **kwargs: scheduled.append(kwargs),
    )
    rt.handle_host_wake()
    assert power_calls == []
    assert scheduled == [
        {
            "min_offset": None,
            "initial_delay_sec": 8.0,
            "wait_for_usb_sec": 180.0,
        }
    ]


def test_periodic_streamdeck_health_check_recovers_and_backs_off(monkeypatch):
    import sys

    monkeypatch.setattr(sys, "platform", "darwin")
    cfg = load_config(DEFAULT_CONFIG_PATH)
    cfg.display.streamdeck_auto_wake = True
    rt = DisplayRuntime(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_sleep_sync=True,
    )
    needs = False
    present = False
    usb_checks = 0
    scheduled: list[dict] = []

    def fake_present() -> bool:
        nonlocal usb_checks
        usb_checks += 1
        return present

    monkeypatch.setattr("turing_screen.app.streamdeck_log_needs_reset", lambda **kwargs: needs)
    monkeypatch.setattr("turing_screen.app.is_streamdeck_usb_present", fake_present)
    monkeypatch.setattr(
        rt,
        "_schedule_streamdeck_recovery",
        lambda **kwargs: scheduled.append(kwargs),
    )

    # Healthy log -> fast path skips USB probe
    rt._check_streamdeck_health_periodic(100.0)
    assert usb_checks == 0
    assert scheduled == []

    # Stuck log + USB absent -> no recovery, no backoff
    needs = True
    present = False
    rt._check_streamdeck_health_periodic(120.0)
    assert usb_checks == 1
    assert scheduled == []
    assert rt._sd_recovery_backoff_until == 0.0

    # Stuck log + USB present -> schedules recovery and sets backoff
    present = True
    rt._check_streamdeck_health_periodic(140.0, backoff_sec=300.0)
    assert usb_checks == 2
    assert len(scheduled) == 1
    assert scheduled[0]["min_offset"] is None
    assert rt._sd_recovery_backoff_until == 440.0

    # Inside backoff window -> does not reschedule
    rt._check_streamdeck_health_periodic(200.0, backoff_sec=300.0)
    assert len(scheduled) == 1

    # Log becomes healthy -> backoff resets
    needs = False
    rt._check_streamdeck_health_periodic(220.0, backoff_sec=300.0)
    assert rt._sd_recovery_backoff_until == 0.0
