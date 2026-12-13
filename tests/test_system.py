"""Tests for platform-adaptive host memory and system metrics collection."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from turing_screen.collectors.system import parse_macos_vm_stat, sample_platform_memory


SAMPLE_APPLE_SILICON_VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                                    46279.
Pages active:                                 931655.
Pages inactive:                               928659.
Pages speculative:                              1957.
Pages wired down:                             150892.
Pages purgeable:                               17592.
Anonymous pages:                             1109319.
Pages stored in compressor:                      402.
Pages occupied by compressor:                    196.
"""


def test_parse_macos_vm_stat_activity_monitor_formula():
    total_bytes = 32 * (1024 ** 3)
    res = parse_macos_vm_stat(SAMPLE_APPLE_SILICON_VM_STAT, total_bytes)
    assert res is not None
    pct, used_gb = res
    # App = (1109319 - 17592) * 16384 = 17,886,855,168 bytes (~16.66 GB)
    # Wired = 150892 * 16384 = 2,472,214,528 bytes (~2.30 GB)
    # Compressed = 196 * 16384 = 3,211,264 bytes (~0.003 GB)
    # Sum = 20,362,280,960 bytes (~18.96 GB / 32 GB = 59.26%)
    assert abs(used_gb - 18.9638) < 0.01
    assert abs(pct - 59.26) < 0.1

    assert parse_macos_vm_stat("", total_bytes) is None
    assert parse_macos_vm_stat("Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free: 10.", total_bytes) is None
    assert parse_macos_vm_stat(SAMPLE_APPLE_SILICON_VM_STAT, 0) is None


def test_sample_platform_memory_macos_and_fallback():
    total = 32 * (1024 ** 3)
    vm = SimpleNamespace(total=total, available=16_002_383_872, percent=53.4, used=17_739_513_856)

    pct, used_gb, total_gb = sample_platform_memory(
        system_name="Darwin",
        vm=vm,
        vm_stat_text=SAMPLE_APPLE_SILICON_VM_STAT,
    )
    assert abs(total_gb - 32.0) < 0.001
    assert abs(pct - 59.26) < 0.1
    assert abs(used_gb - 18.9638) < 0.01

    # Fallback to psutil when vm_stat fails or returns empty
    with patch("turing_screen.collectors.system._read_macos_vm_stat", return_value=None):
        pct_fb, used_fb, total_fb = sample_platform_memory(system_name="Darwin", vm=vm)
    assert pct_fb == 53.4
    assert abs(total_fb - 32.0) < 0.001
    assert abs(used_fb - (total - vm.available) / (1024 ** 3)) < 0.001


def test_sample_platform_memory_windows_and_linux_pi():
    total_win = 16 * (1024 ** 3)
    vm_win = SimpleNamespace(total=total_win, available=11 * (1024 ** 3), percent=31.2, used=5 * (1024 ** 3))
    pct_w, used_w, tot_w = sample_platform_memory(system_name="Windows", vm=vm_win)
    assert pct_w == 31.2
    assert abs(used_w - 5.0) < 0.001
    assert abs(tot_w - 16.0) < 0.001

    # Linux / Raspberry Pi: heavy page cache (free=150MB, available=2544MB out of 3795.7MB -> 33.0% used)
    total_pi = int(3795.7 * (1024 ** 2))
    avail_pi = int(2544.5 * (1024 ** 2))
    free_pi = int(150.8 * (1024 ** 2))
    vm_pi = SimpleNamespace(total=total_pi, available=avail_pi, free=free_pi, percent=96.0)
    pct_l, used_l, _ = sample_platform_memory(system_name="Linux", vm=vm_pi)
    assert 32.5 < pct_l < 33.5
    assert abs(used_l - (total_pi - avail_pi) / (1024 ** 3)) < 0.01

    # Linux fallback when `available` is absent (older kernels)
    vm_pi_old = SimpleNamespace(
        total=4 * (1024 ** 3),
        available=None,
        free=1 * (1024 ** 3),
        buffers=int(0.5 * (1024 ** 3)),
        cached=1 * (1024 ** 3),
    )
    pct_old, used_old, _ = sample_platform_memory(system_name="Linux", vm=vm_pi_old)
    assert abs(used_old - 1.5) < 0.001
    assert abs(pct_old - 37.5) < 0.1
