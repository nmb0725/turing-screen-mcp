"""Cross-platform host system collector (macOS / Windows / Linux) via psutil."""

from __future__ import annotations

import os
import platform
import socket
import time

import psutil

from ..state import SystemMetrics


def _format_platform() -> str:
    sys_name = platform.system()
    if sys_name == "Darwin":
        return "macOS"
    if sys_name == "Windows":
        return "Windows"
    return sys_name or "Linux"


def _format_uptime(seconds: float) -> str:
    total_mins = max(0, int(seconds // 60))
    days, rem_mins = divmod(total_mins, 1440)
    hours, mins = divmod(rem_mins, 60)
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {mins}m"
    return f"{mins}m"


def _root_disk_path() -> str:
    if os.name == "nt":
        drive = os.environ.get("SystemDrive", "C:")
        return f"{drive}\\"
    return "/"


class SystemCollector:
    """Samples CPU, memory, disk, network throughput, and uptime."""

    def __init__(self) -> None:
        self._hostname = socket.gethostname()
        self._platform_name = _format_platform()
        self._disk_path = _root_disk_path()
        # Prime cpu_percent delta so subsequent reads reflect real usage.
        psutil.cpu_percent(interval=None)
        net = psutil.net_io_counters()
        self._prev_net = (net.bytes_sent, net.bytes_recv) if net is not None else (0, 0)
        self._prev_ts = time.monotonic()

    def collect(self) -> SystemMetrics:
        now_mono = time.monotonic()
        dt = max(0.05, now_mono - self._prev_ts)

        cpu_pct = float(psutil.cpu_percent(interval=None))
        vm = psutil.virtual_memory()
        mem_used_gb = (vm.total - vm.available) / (1024 ** 3)
        mem_total_gb = vm.total / (1024 ** 3)

        disk = psutil.disk_usage(self._disk_path)
        disk_used_gb = disk.used / (1024 ** 3)
        disk_total_gb = disk.total / (1024 ** 3)

        net = psutil.net_io_counters()
        if net is not None:
            up_kbps = max(0.0, (net.bytes_sent - self._prev_net[0]) / dt / 1024.0)
            down_kbps = max(0.0, (net.bytes_recv - self._prev_net[1]) / dt / 1024.0)
            self._prev_net = (net.bytes_sent, net.bytes_recv)
        else:
            up_kbps = 0.0
            down_kbps = 0.0
        self._prev_ts = now_mono

        uptime_sec = max(0.0, time.time() - psutil.boot_time())

        return SystemMetrics(
            hostname=self._hostname,
            platform_name=self._platform_name,
            cpu_percent=cpu_pct,
            mem_percent=float(vm.percent),
            mem_used_gb=mem_used_gb,
            mem_total_gb=mem_total_gb,
            disk_percent=float(disk.percent),
            disk_used_gb=disk_used_gb,
            disk_total_gb=disk_total_gb,
            net_up_kbps=up_kbps,
            net_down_kbps=down_kbps,
            uptime_text=_format_uptime(uptime_sec),
            sampled_at=time.time(),
        )
