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

    assert sdr.maybe_reset_streamdeck_usb(stuck, reset_fn=fake_reset, is_present_fn=lambda: True) is True
    assert len(calls) == 1
    # Cooldown prevents repeated resets
    assert sdr.maybe_reset_streamdeck_usb(stuck, reset_fn=fake_reset, is_present_fn=lambda: True) is False
    assert len(calls) == 1

    healthy = _write_log(tmp_path, ["device status changed: connected"])
    monkeypatch.setattr(sdr, "_last_reset_at", 0.0)
    assert sdr.maybe_reset_streamdeck_usb(healthy, reset_fn=fake_reset, is_present_fn=lambda: True) is False


def test_maybe_reset_restarts_app_after_failed_usb_reset(tmp_path, monkeypatch):
    monkeypatch.setattr(sdr, "_last_reset_at", 0.0)
    monkeypatch.setattr(sdr, "_stale_reset_attempts", 1)
    stuck = _write_log(tmp_path, ["device purged @(1)[4057/108/CL37K1A05606]"])
    restarts: list[bool] = []

    def fake_restart() -> bool:
        restarts.append(True)
        return True

    assert sdr.maybe_reset_streamdeck_usb(stuck, restart_app_fn=fake_restart, is_present_fn=lambda: True) is True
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
            log,
            reset_fn=fake_reset,
            restart_app_fn=fake_restart,
            is_present_fn=lambda: True,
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


def test_analyze_log_handles_session_lifecycle_transitions(tmp_path):
    suspended = _write_log(
        tmp_path,
        [
            "HIDManager  err  monitor terminated; err=-102",
            "device purged @(1)[4057/108/CL37K1A05606]",
            "ESDBootstrap_UserSession  Session -> suspend",
        ],
    )
    assert sdr._analyze_log(suspended.read_text(encoding="utf-8")) == ("suspended", False)
    assert sdr.streamdeck_log_needs_reset(suspended) is False

    resuming = _write_log(
        tmp_path,
        [
            "device purged @(1)[4057/108/CL37K1A05606]",
            "ESDBootstrap_UserSession  Session -> warming up",
        ],
    )
    assert sdr._analyze_log(resuming.read_text(encoding="utf-8")) == ("resuming", False)

    resumed_err = _write_log(
        tmp_path,
        [
            "ESDBootstrap_UserSession  Session -> resume",
            "HIDManager  err  monitor terminated; err=-102",
        ],
    )
    assert sdr._analyze_log(resumed_err.read_text(encoding="utf-8")) == ("resuming", True)
    assert sdr.streamdeck_log_needs_reset(resumed_err) is True

    stopped = _write_log(
        tmp_path,
        [
            "HIDManager  err  monitor terminated; err=-102",
            "Application session ended",
        ],
    )
    assert sdr._analyze_log(stopped.read_text(encoding="utf-8")) == ("stopped", False)
    assert sdr.streamdeck_log_needs_reset(stopped) is False


def test_maybe_reset_skips_when_usb_absent_without_consuming_cooldown(tmp_path, monkeypatch):
    monkeypatch.setattr(sdr, "_last_reset_at", 0.0)
    monkeypatch.setattr(sdr, "_stale_reset_attempts", 0)
    log = _write_log(tmp_path, ["HIDManager  err  monitor terminated; err=-102"])
    present = False
    restarts: list[bool] = []

    def fake_restart() -> bool:
        restarts.append(True)
        return True

    # Absent USB device -> skipped, cooldown and attempt counters untouched
    assert (
        sdr.maybe_reset_streamdeck_usb(
            log,
            restart_app_fn=fake_restart,
            is_present_fn=lambda: present,
        )
        is False
    )
    assert restarts == []
    assert sdr._last_reset_at == 0.0
    assert sdr._stale_reset_attempts == 0

    # Device appears -> recovery executes immediately without cooldown delay
    present = True
    assert (
        sdr.maybe_reset_streamdeck_usb(
            log,
            restart_app_fn=fake_restart,
            is_present_fn=lambda: present,
        )
        is True
    )
    assert restarts == [True]
    assert sdr._stale_reset_attempts == 0


def test_failed_usb_reset_escalates_to_app_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(sdr, "_last_reset_at", 0.0)
    monkeypatch.setattr(sdr, "_stale_reset_attempts", 0)
    stuck = _write_log(tmp_path, ["device purged @(1)[4057/108/CL37K1A05606]"])
    calls: list[str] = []

    def failing_reset() -> bool:
        calls.append("reset")
        return False

    def ok_restart() -> bool:
        calls.append("restart")
        return True

    # First attempt tries USB reset and fails, but still bumps attempts + cooldown
    assert (
        sdr.maybe_reset_streamdeck_usb(
            stuck,
            reset_fn=failing_reset,
            restart_app_fn=ok_restart,
            is_present_fn=lambda: True,
        )
        is False
    )
    assert calls == ["reset"]
    assert sdr._stale_reset_attempts == 1
    assert sdr._last_reset_at > 0.0

    # Cooldown elapsed -> second attempt escalates straight to app restart
    monkeypatch.setattr(sdr, "_last_reset_at", 0.0)
    assert (
        sdr.maybe_reset_streamdeck_usb(
            stuck,
            reset_fn=failing_reset,
            restart_app_fn=ok_restart,
            is_present_fn=lambda: True,
        )
        is True
    )
    assert calls == ["reset", "restart"]
    assert sdr._stale_reset_attempts == 0


def test_restart_streamdeck_app_retries_launch_and_resets_usb_while_stopped(monkeypatch):
    import os
    import subprocess
    import types

    monkeypatch.setattr(sdr.sys, "platform", "darwin")
    events: list[str] = []
    open_rcs = iter([1, 0])
    pgrep_outputs = iter(["12345\n", ""])

    def fake_run(cmd, **kwargs):
        if cmd[0] == "pgrep":
            events.append("pgrep")
            return types.SimpleNamespace(returncode=0, stdout=next(pgrep_outputs), stderr="")
        if cmd[0] == "open":
            rc = next(open_rcs)
            events.append(f"open:{rc}")
            return types.SimpleNamespace(
                returncode=rc,
                stdout="",
                stderr=("_LSOpenURLsWithCompletionHandler failed -600" if rc else ""),
            )
        raise AssertionError(f"unexpected cmd: {cmd}")

    def fake_kill(pid, sig):
        events.append(f"kill:{pid}:{int(sig)}")

    def fake_reset() -> bool:
        events.append("usb_reset")
        return True

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(os, "kill", fake_kill)
    monkeypatch.setattr(sdr.time, "sleep", lambda sec: events.append(f"sleep:{sec}"))

    assert sdr._restart_streamdeck_app(reset_usb=True, reset_fn=fake_reset) is True
    assert events.index("usb_reset") > events.index("pgrep")
    assert events.index("open:1") > events.index("usb_reset")
    assert events.index("open:0") > events.index("open:1")

    # All open attempts failing returns False
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kwargs: (
            types.SimpleNamespace(returncode=0, stdout="", stderr="")
            if cmd[0] == "pgrep"
            else types.SimpleNamespace(returncode=1, stdout="", stderr="error -600")
        ),
    )
    assert sdr._restart_streamdeck_app() is False


def test_force_recover_streamdeck_paths(tmp_path, monkeypatch):
    healthy_dir = tmp_path / "healthy"
    hid_err_dir = tmp_path / "hid_err"
    healthy_dir.mkdir()
    hid_err_dir.mkdir()
    healthy = _write_log(healthy_dir, ["device status changed: connected"])
    hid_err = _write_log(hid_err_dir, ["HIDManager  err  monitor terminated; err=-102"])

    # Absent device -> skip without running reset or restart
    calls: list[str] = []
    assert (
        sdr.force_recover_streamdeck(
            healthy,
            reset_fn=lambda: (calls.append("reset") or True),
            restart_app_fn=lambda: (calls.append("restart") or True),
            is_present_fn=lambda: False,
        )
        is False
    )
    assert calls == []

    # HID stuck -> restart directly
    assert (
        sdr.force_recover_streamdeck(
            hid_err,
            reset_fn=lambda: (calls.append("reset") or True),
            restart_app_fn=lambda: (calls.append("restart") or True),
            is_present_fn=lambda: True,
        )
        is True
    )
    assert calls == ["restart"]

    # Healthy log -> try USB reset first
    calls.clear()
    assert (
        sdr.force_recover_streamdeck(
            healthy,
            reset_fn=lambda: (calls.append("reset") or True),
            restart_app_fn=lambda: (calls.append("restart") or True),
            is_present_fn=lambda: True,
        )
        is True
    )
    assert calls == ["reset"]

    # Healthy log + USB reset fails -> fall back to restart
    calls.clear()
    assert (
        sdr.force_recover_streamdeck(
            healthy,
            reset_fn=lambda: (calls.append("reset") or False),
            restart_app_fn=lambda: (calls.append("restart") or True),
            is_present_fn=lambda: True,
        )
        is True
    )
    assert calls == ["reset", "restart"]


def test_hid_stuck_auto_restart_always_passes_reset_usb_true(tmp_path, monkeypatch):
    monkeypatch.setattr(sdr, "_last_reset_at", 0.0)
    monkeypatch.setattr(sdr, "_stale_reset_attempts", 0)
    hid_only = _write_log(tmp_path, ["HIDManager  err  monitor terminated; err=-102"])
    captured: list[dict] = []

    def fake_restart_app(*, reset_usb=False, reset_fn=None):
        captured.append({"reset_usb": reset_usb, "reset_fn": reset_fn})
        return True

    def fake_reset():
        return True

    monkeypatch.setattr(sdr, "_restart_streamdeck_app", fake_restart_app)
    assert (
        sdr.maybe_reset_streamdeck_usb(
            hid_only,
            reset_fn=fake_reset,
            is_present_fn=lambda: True,
        )
        is True
    )
    assert len(captured) == 1
    assert captured[0]["reset_usb"] is True
    assert captured[0]["reset_fn"] is fake_reset
    assert sdr._stale_reset_attempts == 0
