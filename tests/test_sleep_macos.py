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
