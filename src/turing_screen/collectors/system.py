"""Cross-platform host system collector (macOS / Windows / Linux) via psutil."""

from __future__ import annotations

import os
import platform
import re
import socket
import subprocess
import time
from typing import Any

import psutil

from ..state import SystemMetrics


_VM_STAT_PAGE_SIZE_RE = re.compile(r"page size of (\d+) bytes", re.IGNORECASE)
_VM_STAT_LINE_RE = re.compile(r'^"?([^":]+)"?\s*:\s*(\d+)\.$')


def parse_macos_vm_stat(vm_stat_text: str, total_bytes: int) -> tuple[float, float] | None:
    """Parse macOS `vm_stat` output using Activity Monitor's Memory Used formula."""
    if not vm_stat_text or total_bytes <= 0:
        return None

    m_ps = _VM_STAT_PAGE_SIZE_RE.search(vm_stat_text)
    page_size = int(m_ps.group(1)) if m_ps else 4096
    if page_size <= 0:
        return None

    pages: dict[str, int] = {}
    for line in vm_stat_text.splitlines():
        m = _VM_STAT_LINE_RE.match(line.strip())
        if m:
            pages[m.group(1).strip()] = int(m.group(2))

    if "Anonymous pages" not in pages or "Pages wired down" not in pages:
        return None

    anon_pages = pages["Anonymous pages"]
    purgeable_pages = pages.get("Pages purgeable", 0)
    wired_pages = pages["Pages wired down"]
    compressed_pages = pages.get("Pages occupied by compressor", 0)

    app_bytes = max(0, (anon_pages - purgeable_pages) * page_size)
    wired_bytes = max(0, wired_pages) * page_size
    compressed_bytes = max(0, compressed_pages) * page_size
    used_bytes = min(total_bytes, app_bytes + wired_bytes + compressed_bytes)

    mem_percent = max(0.0, min(100.0, used_bytes * 100.0 / total_bytes))
    mem_used_gb = used_bytes / (1024 ** 3)
    return (mem_percent, mem_used_gb)


def _read_macos_vm_stat(timeout: float = 1.5) -> str | None:
    try:
        proc = subprocess.run(
            ["vm_stat"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            return proc.stdout
    except Exception:
        pass
    return None


def sample_platform_memory(
    system_name: str | None = None,
    vm: Any | None = None,
    vm_stat_text: str | None = None,
) -> tuple[float, float, float]:
    """Return `(mem_percent, mem_used_gb, mem_total_gb)` adapted to OS memory semantics."""
    sys_name = (system_name or platform.system()).strip()
    if vm is None:
        vm = psutil.virtual_memory()

    total_bytes = max(1, int(getattr(vm, "total", 0) or 0))
    total_gb = total_bytes / (1024 ** 3)

    if sys_name == "Darwin":
        raw = vm_stat_text if vm_stat_text is not None else _read_macos_vm_stat()
        if raw:
            parsed = parse_macos_vm_stat(raw, total_bytes)
            if parsed is not None:
                return (parsed[0], parsed[1], total_gb)
        avail = getattr(vm, "available", None)
        used_bytes = max(0, total_bytes - int(avail)) if avail is not None else max(0, int(getattr(vm, "used", 0) or 0))
        return (float(getattr(vm, "percent", 0.0)), used_bytes / (1024 ** 3), total_gb)

    if sys_name == "Windows":
        avail = getattr(vm, "available", None)
        used_bytes = max(0, total_bytes - int(avail)) if avail is not None else max(0, int(getattr(vm, "used", 0) or 0))
        return (float(getattr(vm, "percent", 0.0)), used_bytes / (1024 ** 3), total_gb)

    # Linux / Raspberry Pi / other POSIX: use MemAvailable (excludes reclaimable page cache/buffers)
    avail = getattr(vm, "available", None)
    if avail is not None:
        used_bytes = max(0, total_bytes - int(avail))
    else:
        free_b = int(getattr(vm, "free", 0) or 0)
        buf_b = int(getattr(vm, "buffers", 0) or 0)
        cache_b = int(getattr(vm, "cached", 0) or 0)
        used_bytes = max(0, total_bytes - free_b - buf_b - cache_b)
    mem_percent = max(0.0, min(100.0, used_bytes * 100.0 / total_bytes))
    return (mem_percent, used_bytes / (1024 ** 3), total_gb)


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
        mem_percent, mem_used_gb, mem_total_gb = sample_platform_memory()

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
            mem_percent=mem_percent,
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
