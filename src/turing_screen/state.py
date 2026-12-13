"""Thread-safe shared application state for renderer, collectors, and preview API."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from PIL import Image

from .driver import PresentStats


@dataclass(slots=True)
class SystemMetrics:
    """Snapshot of host system metrics."""

    hostname: str = "localhost"
    platform_name: str = "Unknown"
    cpu_percent: float = 0.0
    mem_percent: float = 0.0
    mem_used_gb: float = 0.0
    mem_total_gb: float = 0.0
    disk_percent: float = 0.0
    disk_used_gb: float = 0.0
    disk_total_gb: float = 0.0
    net_up_kbps: float = 0.0
    net_down_kbps: float = 0.0
    uptime_text: str = "--"
    sampled_at: float = 0.0


@dataclass(slots=True)
class SensorValue:
    """Key-value sensor state (seeded from demo defaults or updated by HA/MQTT)."""

    key: str
    value: str
    unit: str = ""
    label: str = ""
    updated_at: float = field(default_factory=time.time)


@dataclass(slots=True)
class NoticeOverlay:
    """Temporary full-screen notification card overlay."""

    title: str
    body: str
    level: str = "info"  # info | warn | alert
    expires_at: float | None = None


@dataclass(slots=True)
class ImageOverlay:
    """Temporary full-screen image overlay."""

    image: Image.Image
    caption: str = ""
    expires_at: float | None = None
    overlay_key: str = ""


@dataclass(slots=True)
class CardItem:
    """Single key-value tile inside a dynamic CardOverlay."""

    label: str
    value: str
    unit: str = ""
    color: str = ""


@dataclass(slots=True)
class CardOverlay:
    """Dynamic structured card overlay (usable by AI via MCP or Stream Deck / scripts)."""

    title: str
    items: list[CardItem] = field(default_factory=list)
    chart_values: list[float] = field(default_factory=list)
    footer: str = ""
    expires_at: float | None = None


@dataclass(slots=True)
class ChartSeries:
    """Single historical time-series line inside a ChartOverlay."""

    label: str
    unit: str = ""
    color: str = "#FBBF24"
    points: list[tuple[float, float]] = field(default_factory=list)
    decimals: int = 1
    min_span: float | None = None


@dataclass(slots=True)
class ChartOverlay:
    """Temporary dual-axis time-series chart overlay."""

    title: str
    series: list[ChartSeries] = field(default_factory=list)
    start_ts: float = 0.0
    end_ts: float = 0.0
    hours: float = 24.0
    footer: str = ""
    chart_key: str = ""
    expires_at: float | None = None


class AppState:
    """Thread-safe state container shared between background loops and HTTP/MQTT handlers."""

    def __init__(
        self,
        page_ids: list[str] | None = None,
        active_page_id: str = "system",
        brightness: int = 80,
        screen_on: bool = True,
        auto_rotate: bool = False,
        rotate_interval_sec: float = 15.0,
        demo_sensors: dict[str, str] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.system = SystemMetrics()
        self.cpu_history: list[float] = []
        self.net_down_history: list[float] = []
        self.sensors: dict[str, SensorValue] = {}
        if demo_sensors:
            now = time.time()
            for key, val in demo_sensors.items():
                self.sensors[key] = SensorValue(key=key, value=str(val), updated_at=now)

        self.page_ids = list(page_ids) if page_ids else ["system", "home_clock"]
        self.active_page_id = active_page_id if active_page_id in self.page_ids else self.page_ids[0]
        self.last_page_switch_at = time.monotonic()
        self.auto_rotate = auto_rotate
        self.rotate_interval_sec = rotate_interval_sec

        self.brightness = max(0, min(100, int(brightness)))
        self.screen_on = bool(screen_on)
        self.overlay: NoticeOverlay | ImageOverlay | CardOverlay | ChartOverlay | None = None

        self.last_present_stats: PresentStats | None = None
        self.hardware_connected: bool = False
        self.hardware_port: str | None = None
        self.ha_connected: bool = False

    def update_system(self, metrics: SystemMetrics, max_history: int = 30) -> None:
        with self._lock:
            self.system = metrics
            self.cpu_history.append(metrics.cpu_percent)
            if len(self.cpu_history) > max_history:
                self.cpu_history = self.cpu_history[-max_history:]
            self.net_down_history.append(metrics.net_down_kbps)
            if len(self.net_down_history) > max_history:
                self.net_down_history = self.net_down_history[-max_history:]

    def set_sensor(self, key: str, value: str, unit: str = "", label: str = "") -> None:
        with self._lock:
            self.sensors[key] = SensorValue(
                key=key,
                value=str(value),
                unit=unit,
                label=label,
                updated_at=time.time(),
            )

    def get_sensor_str(self, key: str, default: str = "--") -> str:
        with self._lock:
            item = self.sensors.get(key)
            return item.value if item is not None else default

    def set_page(self, page_id: str) -> str:
        with self._lock:
            if page_id not in self.page_ids:
                raise ValueError(f"Unknown page_id: {page_id!r}")
            self.active_page_id = page_id
            self.last_page_switch_at = time.monotonic()
            return self.active_page_id

    def next_page(self) -> str:
        with self._lock:
            if not self.page_ids:
                return self.active_page_id
            idx = self.page_ids.index(self.active_page_id) if self.active_page_id in self.page_ids else 0
            self.active_page_id = self.page_ids[(idx + 1) % len(self.page_ids)]
            self.last_page_switch_at = time.monotonic()
            return self.active_page_id

    def maybe_auto_rotate(self, now_mono: float | None = None) -> bool:
        with self._lock:
            if not self.auto_rotate or len(self.page_ids) <= 1:
                return False
            if self.get_active_overlay() is not None:
                return False
            now_m = time.monotonic() if now_mono is None else now_mono
            if now_m - self.last_page_switch_at >= self.rotate_interval_sec:
                self.next_page()
                return True
            return False

    def show_notice(
        self,
        title: str,
        body: str,
        level: str = "info",
        duration_sec: float | None = 10.0,
    ) -> None:
        with self._lock:
            exp = None if duration_sec is None or duration_sec <= 0 else time.time() + float(duration_sec)
            self.overlay = NoticeOverlay(title=title, body=body, level=level, expires_at=exp)

    def show_image(
        self,
        image: Image.Image,
        caption: str = "",
        duration_sec: float | None = 15.0,
        overlay_key: str = "",
    ) -> None:
        with self._lock:
            exp = None if duration_sec is None or duration_sec <= 0 else time.time() + float(duration_sec)
            self.overlay = ImageOverlay(
                image=image.convert("RGB"),
                caption=caption,
                expires_at=exp,
                overlay_key=overlay_key,
            )

    def show_card(
        self,
        title: str,
        items: list[CardItem],
        chart_values: list[float] | None = None,
        footer: str = "",
        duration_sec: float | None = 15.0,
    ) -> None:
        with self._lock:
            exp = None if duration_sec is None or duration_sec <= 0 else time.time() + float(duration_sec)
            self.overlay = CardOverlay(
                title=title,
                items=list(items),
                chart_values=list(chart_values or []),
                footer=footer,
                expires_at=exp,
            )

    def show_chart(
        self,
        title: str,
        series: list[ChartSeries],
        start_ts: float,
        end_ts: float,
        hours: float = 24.0,
        footer: str = "",
        chart_key: str = "",
        duration_sec: float | None = 30.0,
    ) -> None:
        with self._lock:
            exp = None if duration_sec is None or duration_sec <= 0 else time.time() + float(duration_sec)
            self.overlay = ChartOverlay(
                title=title,
                series=list(series),
                start_ts=float(start_ts),
                end_ts=float(end_ts),
                hours=float(hours),
                footer=footer,
                chart_key=chart_key,
                expires_at=exp,
            )

    def clear_overlay(self) -> None:
        with self._lock:
            self.overlay = None

    def get_active_overlay(self, now_ts: float | None = None) -> NoticeOverlay | ImageOverlay | CardOverlay | ChartOverlay | None:
        with self._lock:
            if self.overlay is None:
                return None
            now = time.time() if now_ts is None else now_ts
            if self.overlay.expires_at is not None and now >= self.overlay.expires_at:
                self.overlay = None
                return None
            return self.overlay

    def snapshot_status(self) -> dict[str, object]:
        with self._lock:
            overlay = self.get_active_overlay()
            stats = self.last_present_stats
            overlay_type = None
            if isinstance(overlay, NoticeOverlay):
                overlay_type = "notice"
            elif isinstance(overlay, ImageOverlay):
                overlay_type = "image"
            elif isinstance(overlay, CardOverlay):
                overlay_type = "card"
            elif isinstance(overlay, ChartOverlay):
                overlay_type = "chart"
            return {
                "active_page_id": self.active_page_id,
                "page_ids": list(self.page_ids),
                "auto_rotate": self.auto_rotate,
                "brightness": self.brightness,
                "screen_on": self.screen_on,
                "hardware_connected": self.hardware_connected,
                "hardware_port": self.hardware_port,
                "ha_connected": self.ha_connected,
                "overlay_active": overlay is not None,
                "overlay_type": overlay_type,
                "sensors": {k: v.value for k, v in self.sensors.items()},
                "last_present": (
                    {
                        "rects": stats.rects,
                        "bytes_sent": stats.bytes_sent,
                        "elapsed_ms": round(stats.elapsed_ms, 1),
                        "full_frame": stats.full_frame,
                    }
                    if stats is not None
                    else None
                ),
                "system": {
                    "hostname": self.system.hostname,
                    "platform": self.system.platform_name,
                    "cpu_percent": round(self.system.cpu_percent, 1),
                    "mem_percent": round(self.system.mem_percent, 1),
                    "disk_percent": round(self.system.disk_percent, 1),
                    "net_up_kbps": round(self.system.net_up_kbps, 1),
                    "net_down_kbps": round(self.system.net_down_kbps, 1),
                    "uptime": self.system.uptime_text,
                },
            }
