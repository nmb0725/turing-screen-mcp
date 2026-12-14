"""Tests for Stream Deck stale-USB recovery heuristics."""

from __future__ import annotations

from turing_screen.collectors import streamdeck_recovery as sdr


def _write_log(tmp_path, lines: list[str]):
    path = tmp_path / "StreamDeck.log"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def test_log_needs_reset_detects_failed_or_purged_device(tmp_path):
    healthy = _write_log(
        tmp_path,
        [
            "device attached @(1)[4057/108/CL37K1A05606]",
            "device status changed @(1)[4057/108/CL37K1A05606]: connected",
        ],
    )
    assert sdr.streamdeck_log_needs_reset(healthy) is False

    stuck = _write_log(
        tmp_path,
        [
            "device status changed @(1)[4057/108/CL37K1A05606]: connected",
            "[CL37K1A05606]: Preheat  Read FW version: FAILED",
            "device purged @(1)[4057/108/CL37K1A05606]",
        ],
    )
    assert sdr.streamdeck_log_needs_reset(stuck) is True

    recovered = _write_log(
        tmp_path,
        [
            "device purged @(1)[4057/108/CL37K1A05606]",
            "device attached @(1)[4057/108/CL37K1A05606]",
            "device status changed @(1)[4057/108/CL37K1A05606]: connected",
        ],
    )
    assert sdr.streamdeck_log_needs_reset(recovered) is False

    assert sdr.streamdeck_log_needs_reset(tmp_path / "missing.log") is False


def test_maybe_reset_only_runs_when_stale_and_respects_cooldown(tmp_path, monkeypatch):
    monkeypatch.setattr(sdr, "_last_reset_at", 0.0)
    monkeypatch.setattr(sdr, "_stale_reset_attempts", 0)
    stuck = _write_log(tmp_path, ["device purged @(1)[4057/108/CL37K1A05606]"])
    calls: list[bool] = []

    def fake_reset() -> bool:
        calls.append(True)
        return True

    assert sdr.maybe_reset_streamdeck_usb(stuck, reset_fn=fake_reset) is True
    assert len(calls) == 1
    # Cooldown prevents repeated resets
    assert sdr.maybe_reset_streamdeck_usb(stuck, reset_fn=fake_reset) is False
    assert len(calls) == 1

    healthy = _write_log(tmp_path, ["device status changed: connected"])
    monkeypatch.setattr(sdr, "_last_reset_at", 0.0)
    assert sdr.maybe_reset_streamdeck_usb(healthy, reset_fn=fake_reset) is False


def test_maybe_reset_restarts_app_after_failed_usb_reset(tmp_path, monkeypatch):
    monkeypatch.setattr(sdr, "_last_reset_at", 0.0)
    monkeypatch.setattr(sdr, "_stale_reset_attempts", 1)
    stuck = _write_log(tmp_path, ["device purged @(1)[4057/108/CL37K1A05606]"])
    restarts: list[bool] = []

    def fake_restart() -> bool:
        restarts.append(True)
        return True

    assert sdr.maybe_reset_streamdeck_usb(stuck, restart_app_fn=fake_restart) is True
    assert restarts == [True]
    assert sdr._stale_reset_attempts == 0


def test_hid_monitor_error_triggers_app_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(sdr, "_last_reset_at", 0.0)
    monkeypatch.setattr(sdr, "_stale_reset_attempts", 0)
    log = _write_log(
        tmp_path,
        [
            "device status changed @(1)[4057/108/CL37K1A05606]: connected",
            "HIDManager  monitor started",
            "HIDManager  err  monitor terminating; err=-102",
            "HIDManager  err  monitor terminated; err=-102",
            "device purged @(1)[4057/108/CL37K1A05606]",
        ],
    )
    assert sdr.streamdeck_log_needs_reset(log) is True
    restarts: list[bool] = []
    resets: list[bool] = []

    def fake_restart() -> bool:
        restarts.append(True)
        return True

    def fake_reset() -> bool:
        resets.append(True)
        return True

    assert (
        sdr.maybe_reset_streamdeck_usb(
            log, reset_fn=fake_reset, restart_app_fn=fake_restart
        )
        is True
    )
    assert restarts == [True]
    assert resets == []


def test_log_min_offset_filters_pre_sleep_history_and_handles_rotation(tmp_path):
    log = _write_log(
        tmp_path,
        [
            "device purged @(1)[4057/108/CL37K1A05606]",
            "HIDManager  err  monitor terminated; err=-102",
        ],
    )
    offset_before_sleep = sdr.get_log_size(log)
    assert offset_before_sleep > 0
    # Nothing new written since sleep -> historical failure is ignored
    assert sdr.streamdeck_log_needs_reset(log, min_offset=offset_before_sleep) is False

    # Appending healthy reconnect after sleep stays healthy
    with log.open("a", encoding="utf-8") as fh:
        fh.write("\ndevice status changed @(1)[4057/108/CL37K1A05606]: connected\n")
    assert sdr.streamdeck_log_needs_reset(log, min_offset=offset_before_sleep) is False

    # Appending a new failure after sleep triggers reset
    with log.open("a", encoding="utf-8") as fh:
        fh.write("device purged @(1)[4057/108/CL37K1A05606]\n")
    assert sdr.streamdeck_log_needs_reset(log, min_offset=offset_before_sleep) is True

    # Log truncated/rotated smaller than min_offset still detects new failures
    rotated = _write_log(tmp_path, ["device purged"])
    assert sdr.streamdeck_log_needs_reset(rotated, min_offset=999999) is True
