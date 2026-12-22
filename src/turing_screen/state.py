"""Thread-safe shared application state for renderer, collectors, and preview API."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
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
    level: str = "info"  # info | warn | alert | ok
    expires_at: float | None = None
    duration_sec: float | None = None
    source_badge: str = ""
    sub_tag: str = ""
    meta_text: str = ""
    right_value: str = ""
    right_label: str = ""
    bar_ratio: float | None = None
    show_progress_bar: bool = True
    notice_key: str = ""


@dataclass(slots=True)
class ImageOverlay:
    """Temporary full-screen image overlay."""

    image: Image.Image
    caption: str = ""
    expires_at: float | None = None
    overlay_key: str = ""
    show_bar: bool | None = None
    fit: str = "contain"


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
    sub_text: str = ""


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
    status_badge: str = ""
    theme: str = ""
    expires_at: float | None = None


@dataclass(slots=True)
class WeatherForecastDay:
    """Single day entry in Home Assistant daily weather forecast."""

    label: str
    condition: str
    temp_low: float | None = None
    temp_high: float | None = None
    humidity: float | None = None
    precipitation: float | None = None


@dataclass(slots=True)
class HomeEvent:
    """Timestamped home activity event for the recent event timeline."""

    timestamp: float
    title: str
    detail: str = ""
    level: str = "info"  # info | warn | ok | muted
    entity_id: str = ""


@dataclass(slots=True)
class MediaPlaybackState:
    """Current desktop media playback snapshot (via macOS MediaRemote)."""

    is_playing: bool = False
    title: str = ""
    artist: str = ""
    album: str = ""
    source: str = "系统媒体"
    duration_sec: float = 0.0
    elapsed_sec: float = 0.0
    sampled_at: float = 0.0
    artwork_id: str = ""
    artwork: Image.Image | None = None
    stopped_at: float | None = None

    def current_elapsed_sec(self, now_ts: float | None = None) -> float:
        """Compute current playback position in seconds, clamped cleanly to [0, duration_sec]."""
        raw_el = float(self.elapsed_sec)
        base = raw_el if (math.isfinite(raw_el) and raw_el > 0) else 0.0
        if self.is_playing and math.isfinite(self.sampled_at) and self.sampled_at > 0:
            now_val = time.time() if now_ts is None else float(now_ts)
            if math.isfinite(now_val):
                base += max(0.0, now_val - self.sampled_at)
        dur = float(self.duration_sec)
        if math.isfinite(dur) and dur > 0:
            return max(0.0, min(dur, base))
        return max(0.0, base)


@dataclass(slots=True)
class AiContextCategory:
    """Single aggregated context window bucket for A1 HUD view."""

    label: str
    tokens: int
    percent: float
    color: str


@dataclass(slots=True)
class AiTaskItem:
    """Single step item for A2 task checklist view."""

    title: str
    status: str = "pending"  # complete | running | pending | skipped | failed


@dataclass(slots=True)
class AiActivityItem:
    """Recent tool activity entry for A2 fallback activity view."""

    label: str
    detail: str = ""
    status: str = "complete"  # complete | running | recorded
    duration_ms: float | None = None


@dataclass(slots=True)
class AiContextState:
    """Snapshot of the active Antigravity conversation parsed with zero LLM tokens."""

    conversation_id: str = ""
    repo_label: str = ""
    model_badge: str = ""
    used_tokens: int = 0
    max_tokens: int = 0
    used_percent: float | None = None
    categories: list[AiContextCategory] = field(default_factory=list)
    cache_hit_percent: float | None = None
    latest_cache_hit_percent: float | None = None
    latest_tps: float | None = None
    avg_ttft_ms: float | None = None
    thinking_ratio_percent: float | None = None
    request_count: int = 0
    tool_count: int = 0
    turn_count: int = 0
    context_history: list[int] = field(default_factory=list)
    status: str = "idle"
    phase: str = ""
    phase_detail: str = ""
    elapsed_ms: float | None = None
    phase_elapsed_ms: float | None = None
    tasks: list[AiTaskItem] = field(default_factory=list)
    completed: int = 0
    total: int = 0
    percent: float | None = None
    tasks_stale: bool = False
    recent_activity: list[AiActivityItem] = field(default_factory=list)
    retry_count: int = 0
    retry_reason_zh: str = ""
    silent_ms: float | None = None
    active_subagents: int = 0
    task_title: str = ""
    updated_at: float = 0.0
    source: str = "agy"
    is_bot: bool = False
    bot_name: str = ""
    compaction_count: int = 0
    last_event_time_ms: int = 0
    step_count: int = 0
    llm_ms: float = 0.0
    tool_ms: float = 0.0
    total_cache_read_tokens: int = 0
    avg_tps: float | None = None


@dataclass(slots=True)
class DshJobItem:
    """Background or bash job tracked inside a DSH session."""

    job_id: str
    kind: str = "bash"
    label: str = ""
    status: str = "running"  # running | completed | failed | killed
    exit_code: int | None = None
    detail: str = ""
    started_at_ms: int | None = None
    finished_at_ms: int | None = None
    duration_ms: float | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "job_id": self.job_id,
            "kind": self.kind,
            "label": self.label,
            "status": self.status,
            "exit_code": self.exit_code,
            "detail": self.detail,
            "started_at_ms": self.started_at_ms,
            "finished_at_ms": self.finished_at_ms,
            "duration_ms": self.duration_ms,
        }


@dataclass(slots=True)
class DshWaitingInfo:
    """Structured pending human interaction in DSH (approval / question / plan review)."""

    kind: str  # approval | question | plan_review
    tool_name: str = ""
    reason: str = ""
    call_id: str = ""
    since_ms: int | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "tool_name": self.tool_name,
            "reason": self.reason,
            "call_id": self.call_id,
            "since_ms": self.since_ms,
        }


@dataclass(slots=True)
class DshStepItem:
    """Per-step execution summary tracked inside the current DSH turn."""

    step: int
    summary: str = ""
    status: str = "running"  # running | complete | failed | killed
    phase: str = "thinking"  # thinking | tool | background | waiting | retrying | compacting | complete | failed | killed
    duration_ms: float | None = None
    tool_count: int = 0
    failed_tag: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "step": self.step,
            "summary": self.summary,
            "status": self.status,
            "phase": self.phase,
            "duration_ms": self.duration_ms,
            "tool_count": self.tool_count,
            "failed_tag": self.failed_tag,
        }


@dataclass(slots=True)
class DshContextState:
    """Standalone snapshot of an active DeepSeek Harness (DSH) session."""

    # Identity
    session_id: str = ""
    cwd: str = ""
    repo_name: str = ""
    git_branch: str = ""
    repo_label: str = ""
    title: str = ""
    is_bot: bool = False
    bot_name: str = ""
    bot_turn_origin: str = ""
    delegation_depth: int = 0

    # Model & routing
    provider: str = ""
    model: str = ""
    model_badge: str = ""
    reasoning_effort: str = ""
    is_local_model: bool = False

    # Safety & mode
    permission_preset: str = ""
    sandbox_mode: str = ""
    approval_policy: str = ""
    plan_mode_active: bool = False
    goal_active: bool = False
    goal_title: str = ""
    goal_round: int = 0

    # Context & cache
    used_tokens: int = 0
    max_tokens: int = 0
    used_percent: float | None = None
    categories: list[AiContextCategory] = field(default_factory=list)
    cache_hit_percent: float | None = None
    latest_cache_hit_percent: float | None = None
    total_cache_read_tokens: int = 0
    total_uncached_input_tokens: int = 0
    total_output_tokens: int = 0
    context_history: list[int] = field(default_factory=list)
    compaction_count: int = 0
    is_compacting: bool = False

    # Timing & throughput
    turn_count: int = 0
    step_count: int = 0
    current_step: int = 0
    tool_count: int = 0
    llm_ms: float = 0.0
    last_step_llm_ms: float | None = None
    tool_ms: float = 0.0
    ttft_ms_total: float = 0.0
    ttft_steps: int = 0
    avg_ttft_ms: float | None = None
    decode_ms: float = 0.0
    decode_tokens: int = 0
    latest_tps: float | None = None
    avg_tps: float | None = None
    reasoning_ms: float = 0.0
    text_ms: float = 0.0
    thinking_ratio_percent: float | None = None
    elapsed_ms: float | None = None
    phase_elapsed_ms: float | None = None
    silent_ms: float | None = None

    # Execution state
    status: str = "idle"
    phase: str = ""
    phase_detail: str = ""
    waiting: DshWaitingInfo | None = None
    retry_count: int = 0
    retry_reason: str = ""
    tasks: list[AiTaskItem] = field(default_factory=list)
    completed: int = 0
    total: int = 0
    percent: float | None = None
    active_jobs: list[DshJobItem] = field(default_factory=list)
    recent_jobs: list[DshJobItem] = field(default_factory=list)
    recent_activity: list[AiActivityItem] = field(default_factory=list)
    recent_steps: list[DshStepItem] = field(default_factory=list)
    active_subagents: int = 0
    concurrent_running_sessions: int = 0
    concurrent_bot_sessions: int = 0
    last_event_seq: int = -1
    last_event_time_ms: int = 0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "cwd": self.cwd,
            "repo_name": self.repo_name,
            "git_branch": self.git_branch,
            "repo_label": self.repo_label,
            "title": self.title,
            "is_bot": self.is_bot,
            "bot_name": self.bot_name,
            "bot_turn_origin": self.bot_turn_origin,
            "delegation_depth": self.delegation_depth,
            "provider": self.provider,
            "model": self.model,
            "model_badge": self.model_badge,
            "reasoning_effort": self.reasoning_effort,
            "is_local_model": self.is_local_model,
            "permission_preset": self.permission_preset,
            "sandbox_mode": self.sandbox_mode,
            "approval_policy": self.approval_policy,
            "plan_mode_active": self.plan_mode_active,
            "goal_active": self.goal_active,
            "goal_title": self.goal_title,
            "goal_round": self.goal_round,
            "used_tokens": self.used_tokens,
            "max_tokens": self.max_tokens,
            "used_percent": self.used_percent,
            "categories": [
                {
                    "label": c.label,
                    "tokens": c.tokens,
                    "percent": c.percent,
                    "color": c.color,
                }
                for c in self.categories
            ],
            "cache_hit_percent": self.cache_hit_percent,
            "latest_cache_hit_percent": self.latest_cache_hit_percent,
            "total_cache_read_tokens": self.total_cache_read_tokens,
            "total_uncached_input_tokens": self.total_uncached_input_tokens,
            "total_output_tokens": self.total_output_tokens,
            "context_history": list(self.context_history),
            "compaction_count": self.compaction_count,
            "is_compacting": self.is_compacting,
            "turn_count": self.turn_count,
            "step_count": self.step_count,
            "current_step": self.current_step,
            "tool_count": self.tool_count,
            "llm_ms": self.llm_ms,
            "last_step_llm_ms": self.last_step_llm_ms,
            "tool_ms": self.tool_ms,
            "ttft_ms_total": self.ttft_ms_total,
            "ttft_steps": self.ttft_steps,
            "avg_ttft_ms": self.avg_ttft_ms,
            "decode_ms": self.decode_ms,
            "decode_tokens": self.decode_tokens,
            "latest_tps": self.latest_tps,
            "avg_tps": self.avg_tps,
            "reasoning_ms": self.reasoning_ms,
            "text_ms": self.text_ms,
            "thinking_ratio_percent": self.thinking_ratio_percent,
            "elapsed_ms": self.elapsed_ms,
            "phase_elapsed_ms": self.phase_elapsed_ms,
            "silent_ms": self.silent_ms,
            "status": self.status,
            "phase": self.phase,
            "phase_detail": self.phase_detail,
            "waiting": self.waiting.to_dict() if self.waiting is not None else None,
            "retry_count": self.retry_count,
            "retry_reason": self.retry_reason,
            "tasks": [{"title": t.title, "status": t.status} for t in self.tasks],
            "completed": self.completed,
            "total": self.total,
            "percent": self.percent,
            "active_jobs": [j.to_dict() for j in self.active_jobs],
            "recent_jobs": [j.to_dict() for j in self.recent_jobs],
            "recent_activity": [
                {
                    "label": a.label,
                    "detail": a.detail,
                    "status": a.status,
                    "duration_ms": a.duration_ms,
                }
                for a in self.recent_activity
            ],
            "recent_steps": [s.to_dict() for s in self.recent_steps],
            "active_subagents": self.active_subagents,
            "concurrent_running_sessions": self.concurrent_running_sessions,
            "concurrent_bot_sessions": self.concurrent_bot_sessions,
            "last_event_seq": self.last_event_seq,
            "last_event_time_ms": self.last_event_time_ms,
            "updated_at": self.updated_at,
        }


@dataclass(slots=True)
class AiTrendsOverlay:
    """Temporary on-demand session health & context growth curve overlay (Demo 8)."""

    model_badge: str = ""
    request_count: int = 0
    elapsed_text: str = "00:00"
    latest_tps: float | None = None
    avg_ttft_sec: float | None = None
    cache_hit_percent: float | None = None
    thinking_percent: float | None = None
    context_history: list[int] = field(default_factory=list)
    max_tokens: int = 0
    auto_triggered: bool = False
    expires_at: float | None = None
    source: str = "agy"
    compaction_count: int = 0


@dataclass(slots=True)
class DshTrendsOverlay:
    """Temporary on-demand DSH session health, LLM-vs-tool split, and context curve overlay (D4)."""

    repo_label: str = ""
    model_badge: str = ""
    is_local_model: bool = False
    turns_steps_badge: str = ""
    compaction_count: int = 0
    elapsed_text: str = "00:00"
    latest_tps: float | None = None
    avg_ttft_sec: float | None = None
    cache_hit_percent: float | None = None
    thinking_percent: float | None = None
    llm_ms: float = 0.0
    tool_ms: float = 0.0
    context_history: list[int] = field(default_factory=list)
    max_tokens: int = 0
    auto_triggered: bool = False
    expires_at: float | None = None


@dataclass(slots=True)
class PageReturnSnapshot:
    """Saved view state before a temporary peek/toggle so a second press restores it."""

    page_id: str
    media_auto_suppressed: bool = False
    ai_auto_suppressed: bool = False
    codex_auto_suppressed: bool = False
    dsh_auto_suppressed: bool = False
    overlay: NoticeOverlay | ImageOverlay | CardOverlay | ChartOverlay | AiTrendsOverlay | DshTrendsOverlay | None = None
    expires_at_mono: float | None = None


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
        chart_theme: str = "phosphor",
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
        self.chart_theme = str(chart_theme or "phosphor")
        self.overlay: NoticeOverlay | ImageOverlay | CardOverlay | ChartOverlay | AiTrendsOverlay | DshTrendsOverlay | None = None
        self.return_snapshot: PageReturnSnapshot | None = None
        self.return_target_page_id: str | None = None
        self.weather_forecast: list[WeatherForecastDay] = []
        self.recent_events: list[HomeEvent] = []
        self.entity_labels: dict[str, str] = {}
        self.media: MediaPlaybackState = MediaPlaybackState()
        self.media_auto_active: bool = False
        self.media_auto_suppressed: bool = False
        self.ai_context: AiContextState = AiContextState()
        self.ai_auto_active: bool = False
        self.ai_auto_suppressed: bool = False
        self.ai_last_updated_at: float = 0.0
        self.ai_collector_ok: bool = True
        self.ai_last_error: str = ""
        self.codex_context: AiContextState = AiContextState(source="codex")
        self.codex_auto_active: bool = False
        self.codex_auto_suppressed: bool = False
        self.codex_last_updated_at: float = 0.0
        self.codex_collector_ok: bool = True
        self.codex_last_error: str = ""
        self.dsh_context: DshContextState = DshContextState()
        self.dsh_auto_active: bool = False
        self.dsh_auto_suppressed: bool = False
        self.dsh_last_updated_at: float = 0.0
        self.dsh_collector_ok: bool = True
        self.dsh_last_error: str = ""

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

    def set_sensor(self, key: str, value: str, unit: str | None = None, label: str | None = None) -> None:
        with self._lock:
            existing = self.sensors.get(key)
            if label is None:
                resolved_label = existing.label if existing is not None else ""
            else:
                resolved_label = str(label).strip()
            if unit is None:
                resolved_unit = existing.unit if existing is not None else ""
            else:
                resolved_unit = str(unit)
            self.sensors[key] = SensorValue(
                key=key,
                value=str(value),
                unit=resolved_unit,
                label=resolved_label,
                updated_at=time.time(),
            )

    def get_sensor_str(self, key: str, default: str = "--") -> str:
        with self._lock:
            item = self.sensors.get(key)
            return item.value if item is not None else default

    def get_sensor_label(self, key: str, default: str = "") -> str:
        with self._lock:
            item = self.sensors.get(key)
            if item is not None:
                lbl = item.label.strip()
                if lbl:
                    return lbl
            return default

    def set_entity_labels(self, labels: dict[str, str], *, replace: bool = False) -> bool:
        """Update entity display labels; empty values clear entries. Returns True if changed."""
        with self._lock:
            changed = False
            next_non_empty: set[str] = set()
            for eid, lbl in labels.items():
                clean_eid = str(eid).strip()
                if not clean_eid:
                    continue
                clean_lbl = str(lbl or "").strip()
                if not clean_lbl:
                    if clean_eid in self.entity_labels:
                        del self.entity_labels[clean_eid]
                        changed = True
                    continue
                next_non_empty.add(clean_eid)
                if self.entity_labels.get(clean_eid) != clean_lbl:
                    self.entity_labels[clean_eid] = clean_lbl
                    changed = True
            if replace:
                for stale_eid in [k for k in self.entity_labels if k not in next_non_empty]:
                    del self.entity_labels[stale_eid]
                    changed = True
            return changed

    def get_entity_label(self, entity_id: str, default: str = "") -> str:
        with self._lock:
            lbl = self.entity_labels.get(str(entity_id).strip(), "").strip()
            return lbl or default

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
        *,
        source_badge: str = "",
        sub_tag: str = "",
        meta_text: str = "",
        right_value: str = "",
        right_label: str = "",
        bar_ratio: float | None = None,
        show_progress_bar: bool = True,
        notice_key: str = "",
    ) -> None:
        with self._lock:
            self.return_snapshot = None
            self.return_target_page_id = None
            exp = None if duration_sec is None or duration_sec <= 0 else time.time() + float(duration_sec)
            dur = float(duration_sec) if exp is not None else None
            self.overlay = NoticeOverlay(
                title=title,
                body=body,
                level=level,
                expires_at=exp,
                duration_sec=dur,
                source_badge=source_badge,
                sub_tag=sub_tag,
                meta_text=meta_text,
                right_value=right_value,
                right_label=right_label,
                bar_ratio=bar_ratio,
                show_progress_bar=show_progress_bar,
                notice_key=notice_key,
            )

    def show_image(
        self,
        image: Image.Image,
        caption: str = "",
        duration_sec: float | None = 15.0,
        overlay_key: str = "",
        show_bar: bool | None = None,
        fit: str = "contain",
    ) -> None:
        with self._lock:
            self.return_snapshot = None
            self.return_target_page_id = None
            exp = None if duration_sec is None or duration_sec <= 0 else time.time() + float(duration_sec)
            fit_mode = "cover" if str(fit or "").strip().lower() == "cover" else "contain"
            self.overlay = ImageOverlay(
                image=image.convert("RGB"),
                caption=caption,
                expires_at=exp,
                overlay_key=overlay_key,
                show_bar=show_bar,
                fit=fit_mode,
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
            self.return_snapshot = None
            self.return_target_page_id = None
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
        status_badge: str = "",
        theme: str = "",
        duration_sec: float | None = 30.0,
    ) -> None:
        with self._lock:
            self.return_snapshot = None
            self.return_target_page_id = None
            exp = None if duration_sec is None or duration_sec <= 0 else time.time() + float(duration_sec)
            self.overlay = ChartOverlay(
                title=title,
                series=list(series),
                start_ts=float(start_ts),
                end_ts=float(end_ts),
                hours=float(hours),
                footer=footer,
                chart_key=chart_key,
                status_badge=status_badge,
                theme=theme,
                expires_at=exp,
            )

    def clear_overlay(self) -> None:
        with self._lock:
            self.overlay = None

    def clear_return_snapshot(self) -> None:
        with self._lock:
            self.return_snapshot = None
            self.return_target_page_id = None

    def capture_return_snapshot(
        self,
        target_page_id: str,
        *,
        ttl_sec: float | None = None,
        now_mono: float | None = None,
    ) -> None:
        with self._lock:
            exp: float | None = None
            if ttl_sec is not None and ttl_sec > 0:
                now_m = time.monotonic() if now_mono is None else float(now_mono)
                exp = now_m + float(ttl_sec)
            if self.return_snapshot is None:
                self.return_snapshot = PageReturnSnapshot(
                    page_id=self.active_page_id,
                    media_auto_suppressed=self.media_auto_suppressed,
                    ai_auto_suppressed=self.ai_auto_suppressed,
                    codex_auto_suppressed=self.codex_auto_suppressed,
                    dsh_auto_suppressed=self.dsh_auto_suppressed,
                    overlay=self.get_active_overlay(),
                    expires_at_mono=exp,
                )
            else:
                self.return_snapshot.expires_at_mono = exp
            self.return_target_page_id = target_page_id

    def restore_return_snapshot(self, now_ts: float | None = None) -> str | None:
        with self._lock:
            snap = self.return_snapshot
            self.return_snapshot = None
            self.return_target_page_id = None
            if snap is None:
                return None
            if snap.page_id in self.page_ids:
                self.active_page_id = snap.page_id
            elif self.page_ids:
                self.active_page_id = self.page_ids[0]
            self.last_page_switch_at = time.monotonic()
            self.media_auto_suppressed = snap.media_auto_suppressed
            self.ai_auto_suppressed = snap.ai_auto_suppressed
            self.codex_auto_suppressed = snap.codex_auto_suppressed
            self.dsh_auto_suppressed = snap.dsh_auto_suppressed
            ov = snap.overlay
            now = time.time() if now_ts is None else now_ts
            if ov is not None and (ov.expires_at is None or now < ov.expires_at):
                self.overlay = ov
            else:
                self.overlay = None
            return self.active_page_id

    def get_peek_remaining_sec(self, now_mono: float | None = None) -> float | None:
        with self._lock:
            snap = self.return_snapshot
            if snap is None or snap.expires_at_mono is None:
                return None
            now_m = time.monotonic() if now_mono is None else float(now_mono)
            return max(0.0, snap.expires_at_mono - now_m)

    def get_active_overlay(
        self, now_ts: float | None = None
    ) -> NoticeOverlay | ImageOverlay | CardOverlay | ChartOverlay | AiTrendsOverlay | DshTrendsOverlay | None:
        with self._lock:
            if self.overlay is None:
                return None
            now = time.time() if now_ts is None else now_ts
            if self.overlay.expires_at is not None and now >= self.overlay.expires_at:
                self.overlay = None
                return None
            return self.overlay

    def get_overlay_remaining_sec(self, now_ts: float | None = None) -> float | None:
        with self._lock:
            overlay = self.get_active_overlay(now_ts=now_ts)
            if overlay is None or overlay.expires_at is None:
                return None
            now = time.time() if now_ts is None else now_ts
            return max(0.0, float(overlay.expires_at) - now)

    def set_weather_forecast(self, days: list[WeatherForecastDay]) -> None:
        with self._lock:
            self.weather_forecast = list(days)

    def get_weather_forecast(self) -> list[WeatherForecastDay]:
        with self._lock:
            return list(self.weather_forecast)

    @staticmethod
    def _dedupe_sort_events(events: list[HomeEvent], max_items: int) -> list[HomeEvent]:
        seen: set[tuple[str, str]] = set()
        ordered = sorted(events, key=lambda e: e.timestamp, reverse=True)
        out: list[HomeEvent] = []
        for ev in ordered:
            sig = (ev.entity_id, ev.title)
            if sig in seen:
                continue
            seen.add(sig)
            out.append(ev)
            if len(out) >= max_items:
                break
        return out

    def set_recent_events(self, events: list[HomeEvent], max_items: int = 12) -> None:
        with self._lock:
            self.recent_events = self._dedupe_sort_events(list(events), max_items=max_items)

    def push_event(self, event: HomeEvent, max_items: int = 12) -> None:
        with self._lock:
            combined = [event, *self.recent_events]
            self.recent_events = self._dedupe_sort_events(combined, max_items=max_items)

    def get_recent_events(self, limit: int = 4) -> list[HomeEvent]:
        with self._lock:
            return list(self.recent_events[: max(0, int(limit))])

    def set_media(self, media: MediaPlaybackState) -> None:
        with self._lock:
            self.media = media

    def get_media(self) -> MediaPlaybackState:
        with self._lock:
            return self.media

    def set_ai_context(self, ai_context: AiContextState, updated_at: float | None = None) -> None:
        with self._lock:
            self.ai_context = ai_context
            self.ai_last_updated_at = time.monotonic() if updated_at is None else float(updated_at)

    def get_ai_context(self) -> AiContextState:
        with self._lock:
            return self.ai_context

    def clear_ai_context(self) -> None:
        with self._lock:
            self.ai_context = AiContextState()
            self.ai_last_updated_at = 0.0

    def set_codex_context(self, codex_context: AiContextState, updated_at: float | None = None) -> None:
        with self._lock:
            self.codex_context = codex_context
            self.codex_last_updated_at = time.monotonic() if updated_at is None else float(updated_at)

    def get_codex_context(self) -> AiContextState:
        with self._lock:
            return self.codex_context

    def clear_codex_context(self) -> None:
        with self._lock:
            self.codex_context = AiContextState(source="codex")
            self.codex_last_updated_at = 0.0

    def set_dsh_context(self, dsh_context: DshContextState, updated_at: float | None = None) -> None:
        with self._lock:
            self.dsh_context = dsh_context
            self.dsh_last_updated_at = time.monotonic() if updated_at is None else float(updated_at)

    def get_dsh_context(self) -> DshContextState:
        with self._lock:
            return self.dsh_context

    def clear_dsh_context(self) -> None:
        with self._lock:
            self.dsh_context = DshContextState()
            self.dsh_last_updated_at = 0.0

    def show_ai_trends(
        self,
        model_badge: str = "",
        request_count: int = 0,
        elapsed_text: str = "00:00",
        latest_tps: float | None = None,
        avg_ttft_sec: float | None = None,
        cache_hit_percent: float | None = None,
        thinking_percent: float | None = None,
        context_history: list[int] | None = None,
        max_tokens: int = 0,
        auto_triggered: bool = False,
        duration_sec: float | None = 30.0,
        source: str = "agy",
        compaction_count: int = 0,
    ) -> None:
        with self._lock:
            self.return_snapshot = None
            self.return_target_page_id = None
            exp = None if duration_sec is None or duration_sec <= 0 else time.time() + float(duration_sec)
            self.overlay = AiTrendsOverlay(
                model_badge=model_badge,
                request_count=int(request_count),
                elapsed_text=elapsed_text,
                latest_tps=latest_tps,
                avg_ttft_sec=avg_ttft_sec,
                cache_hit_percent=cache_hit_percent,
                thinking_percent=thinking_percent,
                context_history=list(context_history or []),
                max_tokens=int(max_tokens),
                auto_triggered=bool(auto_triggered),
                expires_at=exp,
                source=str(source or "agy"),
                compaction_count=max(0, int(compaction_count)),
            )

    def show_dsh_trends(
        self,
        *,
        repo_label: str = "",
        model_badge: str = "",
        is_local_model: bool = False,
        turns_steps_badge: str = "",
        compaction_count: int = 0,
        elapsed_text: str = "00:00",
        latest_tps: float | None = None,
        avg_ttft_sec: float | None = None,
        cache_hit_percent: float | None = None,
        thinking_percent: float | None = None,
        llm_ms: float = 0.0,
        tool_ms: float = 0.0,
        context_history: list[int] | None = None,
        max_tokens: int = 0,
        auto_triggered: bool = False,
        duration_sec: float | None = 30.0,
    ) -> None:
        with self._lock:
            self.return_snapshot = None
            self.return_target_page_id = None
            exp = None if duration_sec is None or duration_sec <= 0 else time.time() + float(duration_sec)
            self.overlay = DshTrendsOverlay(
                repo_label=repo_label,
                model_badge=model_badge,
                is_local_model=bool(is_local_model),
                turns_steps_badge=turns_steps_badge,
                compaction_count=int(compaction_count),
                elapsed_text=elapsed_text,
                latest_tps=latest_tps,
                avg_ttft_sec=avg_ttft_sec,
                cache_hit_percent=cache_hit_percent,
                thinking_percent=thinking_percent,
                llm_ms=float(llm_ms),
                tool_ms=float(tool_ms),
                context_history=list(context_history or []),
                max_tokens=int(max_tokens),
                auto_triggered=bool(auto_triggered),
                expires_at=exp,
            )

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
            elif isinstance(overlay, AiTrendsOverlay):
                overlay_type = "ai_trends"
            elif isinstance(overlay, DshTrendsOverlay):
                overlay_type = "dsh_trends"
            return {
                "active_page_id": self.active_page_id,
                "page_ids": list(self.page_ids),
                "auto_rotate": self.auto_rotate,
                "brightness": self.brightness,
                "chart_theme": self.chart_theme,
                "screen_on": self.screen_on,
                "hardware_connected": self.hardware_connected,
                "hardware_port": self.hardware_port,
                "ha_connected": self.ha_connected,
                "overlay_active": overlay is not None,
                "overlay_type": overlay_type,
                "media_playing": self.media.is_playing,
                "media_title": self.media.title,
                "media_artist": self.media.artist,
                "media_auto_active": self.media_auto_active,
                "media_auto_suppressed": self.media_auto_suppressed,
                "ai_auto_active": self.ai_auto_active,
                "ai_auto_suppressed": self.ai_auto_suppressed,
                "ai_status": self.ai_context.status,
                "ai_used_percent": round(self.ai_context.used_percent, 1) if self.ai_context.used_percent is not None else None,
                "ai_model": self.ai_context.model_badge,
                "ai_collector_ok": self.ai_collector_ok,
                "ai_last_error": self.ai_last_error,
                "codex_auto_active": self.codex_auto_active,
                "codex_auto_suppressed": self.codex_auto_suppressed,
                "codex_status": self.codex_context.status,
                "codex_phase": self.codex_context.phase,
                "codex_session_id": self.codex_context.conversation_id,
                "codex_repo": self.codex_context.repo_label,
                "codex_model": self.codex_context.model_badge,
                "codex_used_percent": round(self.codex_context.used_percent, 1) if self.codex_context.used_percent is not None else None,
                "codex_collector_ok": self.codex_collector_ok,
                "codex_last_error": self.codex_last_error,
                "dsh_auto_active": self.dsh_auto_active,
                "dsh_auto_suppressed": self.dsh_auto_suppressed,
                "dsh_status": self.dsh_context.status,
                "dsh_phase": self.dsh_context.phase,
                "dsh_session_id": self.dsh_context.session_id,
                "dsh_repo": self.dsh_context.repo_label,
                "dsh_model": self.dsh_context.model_badge,
                "dsh_used_percent": round(self.dsh_context.used_percent, 1) if self.dsh_context.used_percent is not None else None,
                "dsh_collector_ok": self.dsh_collector_ok,
                "dsh_last_error": self.dsh_last_error,
                "recent_events_count": len(self.recent_events),
                "forecast_days": len(self.weather_forecast),
                "sensors": {k: v.value for k, v in self.sensors.items()},
                "sensor_labels": {k: v.label for k, v in self.sensors.items() if v.label},
                "entity_labels": dict(self.entity_labels),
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
