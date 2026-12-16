"""Regression tests for runtime hardening fixes (H3/H4, M6/M7/M8, L1/L2)."""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock, patch

from turing_screen.app import DisplayRuntime
from turing_screen.collectors.ha_rest import HaRestCollector
from turing_screen.renderer.config import DEFAULT_CONFIG_PATH, load_config
from turing_screen.renderer import PageRenderer
from turing_screen.renderer.widgets import parse_color
from turing_screen.state import AppState, CardItem, ChartSeries


def _runtime(**kwargs) -> DisplayRuntime:
    cfg = load_config(DEFAULT_CONFIG_PATH)
    base = dict(
        config=cfg,
        enable_hardware=False,
        enable_mqtt=False,
        enable_ha_api=False,
        enable_media=False,
        enable_sleep_sync=False,
    )
    base.update(kwargs)
    return DisplayRuntime(**base)


def test_connect_hardware_is_serialized():
    """Concurrent connect_hardware calls only open one hardware handle."""
    rt = _runtime(enable_hardware=True, port="COM4")
    calls = {"n": 0}
    guard = threading.Lock()
    entered = threading.Event()
    release = threading.Event()

    def fake_initialize(*args, **kwargs):
        with guard:
            calls["n"] += 1
        entered.set()
        release.wait(1.0)
        return MagicMock(port="COM4")

    with patch("turing_screen.app.TuringScreen") as screen_cls:
        screen_cls.return_value.initialize.side_effect = fake_initialize
        results: list[bool] = []
        t1 = threading.Thread(target=lambda: results.append(rt.connect_hardware()))
        t2 = threading.Thread(target=lambda: results.append(rt.connect_hardware()))
        t1.start()
        assert entered.wait(1.0), (calls, rt._hw_connect_lock.locked(), results)
        t2.start()
        time.sleep(0.1)
        release.set()
        t1.join(2.0)
        t2.join(2.0)

    assert results == [True, True]
    assert screen_cls.call_count == 1
    assert calls["n"] == 1


def test_connect_hardware_reuses_existing_screen():
    rt = _runtime(enable_hardware=True, port="COM4")
    existing = MagicMock()
    rt._screen = existing
    rt.state.hardware_connected = True
    rt.state.hardware_port = "COM4"
    with patch("turing_screen.app.TuringScreen") as screen_cls:
        assert rt.connect_hardware() is True
    screen_cls.assert_not_called()


def test_disconnect_hardware_resets_port():
    rt = _runtime()
    screen = MagicMock()
    rt._screen = screen
    rt.state.hardware_connected = True
    rt.state.hardware_port = "COM4"
    rt.disconnect_hardware()
    assert rt._screen is None
    assert rt.state.hardware_connected is False
    assert rt.state.hardware_port is None


def test_stop_mqtt_removes_state_listener_and_clears_connected():
    rt = _runtime()
    bridge = MagicMock()
    rt._mqtt_bridge = bridge
    rt.add_state_listener(bridge.publish_state)
    rt.state.ha_connected = True
    rt.stop_mqtt()
    assert bridge.publish_state not in rt._state_listeners
    assert rt._mqtt_bridge is None
    assert rt.state.ha_connected is False


def test_poll_ha_once_failure_clears_ha_connected():
    rt = _runtime(enable_ha_api=True)
    collector = MagicMock(spec=HaRestCollector)
    collector.fetch_all_with_states.side_effect = RuntimeError("boom")
    rt._ha_collector = collector
    rt.state.ha_connected = True
    assert rt.poll_ha_once() == 0
    assert rt.state.ha_connected is False


def test_parse_color_invalid_falls_back_to_default():
    assert parse_color("#FF0000") == (255, 0, 0)
    assert parse_color("not-a-color") == (56, 189, 248)
    assert parse_color("not-a-color", "#34D399") == (52, 211, 153)
    assert parse_color("") == (56, 189, 248)


def test_render_card_and_chart_with_invalid_colors():
    cfg = load_config(DEFAULT_CONFIG_PATH)
    renderer = PageRenderer(cfg)
    state = AppState(page_ids=["desk_home"], active_page_id="desk_home")
    state.show_card(
        title="bad colors",
        items=[CardItem(label="X", value="1", color="not-a-color")],
        chart_values=[1.0, 2.0],
    )
    img = renderer.render(state)
    assert img.size[0] > 0
    state.clear_overlay()
    state.show_chart(
        title="bad chart",
        series=[
            ChartSeries(
                label="bad",
                color="not-a-color",
                points=[(0.0, 1.0), (1.0, 2.0), (2.0, 3.0)],
            )
        ],
        start_ts=0.0,
        end_ts=2.0,
    )
    img2 = renderer.render(state)
    assert img2.size[0] > 0


def test_chart_drops_stale_async_result():
    rt = _runtime()
    collector = MagicMock()
    collector.fetch_history.side_effect = lambda ids, hours: (time.sleep(0.15) or {ids[0]: [(1.0, 2.0)]})
    rt._ha_collector = collector
    shown: list[str] = []
    with patch.object(rt, "show_chart", side_effect=lambda **kw: shown.append(kw["title"])):
        rt.show_ha_history_chart("old", [{"entity_id": "sensor.a"}], async_fetch=True)
        rt.show_ha_history_chart("new", [{"entity_id": "sensor.b"}], async_fetch=True)
        time.sleep(0.4)
    assert shown == ["new"]


def test_chart_async_fetch_is_bounded():
    rt = _runtime()
    gate = threading.Event()
    collector = MagicMock()
    collector.fetch_history.side_effect = lambda ids, hours: (gate.wait(1.0) or {})
    rt._ha_collector = collector
    results = [
        rt.show_ha_history_chart(f"c{i}", [{"entity_id": f"sensor.{i}"}], async_fetch=True)
        for i in range(4)
    ]
    gate.set()
    time.sleep(0.2)
    actions = [r["action"] for r in results]
    assert actions.count("loading") <= 2
    assert "busy" in actions
