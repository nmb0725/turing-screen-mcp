"""Multi-page PIL frame renderer supporting dashboards and temporary overlays."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
import math
import time

from PIL import Image, ImageDraw, ImageFont, ImageOps

from ..state import (
    AiContextCategory,
    AiContextState,
    AiTaskItem,
    AiTrendsOverlay,
    AppState,
    CardOverlay,
    ChartOverlay,
    DshContextState,
    DshStepItem,
    DshTrendsOverlay,
    ImageOverlay,
    NoticeOverlay,
)
from .config import AppConfig, PageConfig, SensorSlotConfig
from .fonts import get_font
from .appearance import Appearance, palette
from .illustrations import draw_bot, window_scene
from .widgets import (
    CLASSIC_PHOSPHOR,
    draw_card,
    draw_centered_text,
    draw_dual_axis_time_chart,
    draw_mini_music_bar,
    draw_progress_bar,
    draw_ring_gauge,
    draw_segmented_bar,
    draw_sparkline,
    draw_text_exact,
    draw_top_bar,
    get_chart_palette,
    parse_color,
    resolve_chart_series_color,
    text_size,
    wrap_text,
)

_WEEKDAYS_ZH = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def _draw_clock(draw: ImageDraw.ImageDraw, cx: float, cy: float, dt: datetime, size: int, color: str) -> None:
    """Keep each digit in its own cell so a minute tick cannot shift the hours."""
    font = get_font(size, bold=True)
    rgb = parse_color(color)
    digit = round(size * 0.61)
    gap = round(size * 0.27)
    for offset, char in enumerate(dt.strftime("%H:%M"), start=-2):
        x = cx
        if offset:
            x += math.copysign((abs(offset) - 0.5) * digit + gap / 2, offset)
        draw_centered_text(draw, x, cy, char, font, rgb)


def _format_rate_kbps(kbps: float) -> str:
    if kbps >= 1024.0:
        return f"{kbps / 1024.0:.1f} MB/s"
    if kbps >= 10.0:
        return f"{kbps:.0f} KB/s"
    return f"{kbps:.1f} KB/s"


def _format_power_w(raw: str) -> str | None:
    try:
        watts = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if watts >= 1000.0:
        return f"{watts / 1000.0:.1f}kw"
    return f"{watts:.0f}w"


def _metric_color(percent: float, theme) -> tuple[int, int, int]:
    if percent >= 85.0:
        return parse_color(theme.danger)
    if percent >= 65.0:
        return parse_color(theme.warn)
    return parse_color(theme.accent)


def _fit_wrapped_lines(
    draw: ImageDraw.ImageDraw,
    text: str,
    sizes: tuple[int, ...],
    max_width: float,
    max_lines: int,
    *,
    bold: bool = True,
):
    """Pick the largest font size in `sizes` whose wrapped lines fit without undue truncation."""
    raw = str(text or "")
    compact_len = len(raw.replace(" ", ""))
    for sz in sizes:
        font = get_font(sz, bold=bold)
        lines = wrap_text(draw, raw, font, max_width, max_lines=max_lines)
        full_len = sum(len(line) for line in lines)
        if full_len >= compact_len - 2 or sz == sizes[-1]:
            return font, sz, lines
    font = get_font(sizes[-1], bold=bold)
    return font, sizes[-1], wrap_text(draw, raw, font, max_width, max_lines=max_lines)


def _truncate_text_to_width(draw: ImageDraw.ImageDraw, text: str, font, max_width: float) -> str:
    """Truncate text cleanly with an ellipsis so long HA friendly names fit within fixed slots."""
    raw = str(text or "")
    if max_width <= 0 or not raw:
        return ""
    tw, _ = text_size(draw, raw, font)
    if tw <= max_width:
        return raw
    ell = "…"
    ew, _ = text_size(draw, ell, font)
    if ew >= max_width:
        return ell
    lo, hi = 0, len(raw)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = raw[:mid] + ell
        cw, _ = text_size(draw, cand, font)
        if cw <= max_width:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    return best or ell


def _truncate_middle_to_width(draw: ImageDraw.ImageDraw, text: str, font, max_width: float) -> str:
    """Truncate text cleanly with a middle ellipsis so prefixes and suffixes stay recognizable."""
    raw = str(text or "")
    if max_width <= 0 or not raw:
        return ""
    if text_size(draw, raw, font)[0] <= max_width:
        return raw
    ell = "…"
    if text_size(draw, ell, font)[0] >= max_width:
        return ell
    best = ell
    lo, hi = 1, max(1, len(raw) - 1)
    while lo <= hi:
        keep = (lo + hi) // 2
        left_n = (keep + 1) // 2
        right_n = keep // 2
        cand = raw[:left_n] + ell + (raw[-right_n:] if right_n > 0 else "")
        if text_size(draw, cand, font)[0] <= max_width:
            best = cand
            lo = keep + 1
        else:
            hi = keep - 1
    return best


class PageRenderer:
    """Renders active dashboard pages or temporary overlays into 480x320 / 320x480 RGB images."""

    _DSH_BRAND = "#7C8CFF"
    _CODEX_BRAND = "#E2E8F0"
    _DSH_BRAND_SOFT = "#A5B4FC"
    _DSH_TOOL_TIME = "#A5B4FC"
    _DSH_OK = "#34D399"
    _DSH_WARN = "#FBBF24"
    _DSH_DANGER = "#F87171"
    _DSH_COMPLETE_ICON = "#64748B"
    _DSH_COMPLETE_TEXT = "#94A3B8"
    _DSH_BUCKET_ORDER = ("对话消息", "工具定义", "系统指令", "工具输出")
    _DSH_SHARED_BUCKET_COLORS = {
        "对话消息": "#7DD3FC",
        "工具定义": "#A78BFA",
        "系统指令": "#7C93C9",
        "工具输出": "#C4B5FD",
    }

    @classmethod
    def _order_dsh_categories_by_key(cls, buckets: Sequence[AiContextCategory]) -> list[AiContextCategory]:
        by_label: dict[str, AiContextCategory] = {}
        extras: list[AiContextCategory] = []
        for cat in buckets:
            if cat.label in cls._DSH_SHARED_BUCKET_COLORS and cat.label not in by_label:
                by_label[cat.label] = AiContextCategory(
                    label=cat.label,
                    tokens=cat.tokens,
                    percent=cat.percent,
                    color=cls._DSH_SHARED_BUCKET_COLORS[cat.label],
                )
            else:
                extras.append(cat)
        ordered = [by_label[k] for k in cls._DSH_BUCKET_ORDER if k in by_label]
        ordered.extend(extras)
        return ordered[:4]

    def _ai_brand(self, source: str) -> tuple[str, str, str]:
        if (source or "agy").strip().lower() == "codex":
            return ("CDX", self._CODEX_BRAND, "Codex")
        return ("AGY", self.config.theme.accent if self.appearance == "dark" else self._theme.accent, "Antigravity")

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.chart_override = False
        self._appearance = Appearance()
        self.appearance = "classic"
        self._theme = config.theme
        self._pages_by_id: dict[str, PageConfig] = {p.id: p for p in config.pages}
        self._hud_last_source: str | None = None
        self._hud_source_switched_at: float = 0.0
        self._hud_hold_sec: float = 6.0

    def _resolve_active_hud_source(self, state: AppState) -> str | None:
        """Select active HUD source enforcing AGY > Codex non-bot > DSH non-bot > Bot."""
        if not self.config.ai_hud.auto_switch:
            self._hud_last_source = None
            return None
        agy_ready = bool(self.config.ai_hud.enabled and state.ai_auto_active and not state.ai_auto_suppressed)
        codex_ready = bool(
            self.config.codex_hud.enabled
            and self.config.codex_hud.auto_switch
            and state.codex_auto_active
            and not state.codex_auto_suppressed
        )
        dsh_ready = bool(
            self.config.dsh_hud.enabled
            and self.config.dsh_hud.auto_switch
            and state.dsh_auto_active
            and not state.dsh_auto_suppressed
        )
        candidates: dict[str, tuple[int, float]] = {}
        if agy_ready:
            ai = state.get_ai_context()
            a_st = (ai.status or "").lower()
            a_ph = (ai.phase or "").lower()
            if a_st == "running" and a_ph == "waiting":
                a_tier = 10
            elif a_st == "running":
                a_tier = 9
            else:
                a_tier = 4
            candidates["agy"] = (a_tier, float(state.ai_last_updated_at or 0.0))

        if codex_ready:
            cdx = state.get_codex_context()
            c_bot_mode = str(getattr(self.config.codex_hud, "bot_mode", "deprioritize") or "deprioritize").strip().lower()
            c_demoted_bot = bool(cdx.is_bot and c_bot_mode != "include")
            c_st = (cdx.status or "").lower()
            c_ph = (cdx.phase or "").lower()
            if c_demoted_bot:
                c_tier = 3 if c_st == "running" else 1
            elif c_st == "running" and c_ph == "waiting":
                c_tier = 8
            elif c_st == "running":
                c_tier = 7
            else:
                c_tier = 4
            candidates["codex"] = (c_tier, float(state.codex_last_updated_at or 0.0))

        if dsh_ready:
            dsh = state.get_dsh_context()
            d_bot_mode = str(getattr(self.config.dsh_hud, "bot_mode", "deprioritize") or "deprioritize").strip().lower()
            d_demoted_bot = bool(dsh.is_bot and d_bot_mode != "include")
            d_st = (dsh.status or "").lower()
            d_ph = (dsh.phase or "").lower()
            if d_demoted_bot:
                d_tier = 2 if d_st == "running" else 0
            elif d_st == "running" and d_ph == "waiting":
                d_tier = 6
            elif d_st == "running":
                d_tier = 5
            else:
                d_tier = 4
            candidates["dsh"] = (d_tier, float(state.dsh_last_updated_at or 0.0))

        if not candidates:
            self._hud_last_source = None
            return None

        now_m = time.monotonic()
        if len(candidates) == 1:
            target = next(iter(candidates))
        else:
            best_tier = max(tier for tier, _ in candidates.values())
            tied = [(src, upd) for src, (tier, upd) in candidates.items() if tier == best_tier]
            if len(tied) == 1:
                target = tied[0][0]
            else:
                order = {"agy": 3, "codex": 2, "dsh": 1}
                natural = max(tied, key=lambda item: (item[1], order.get(item[0], 0)))[0]
                tied_names = {src for src, _ in tied}
                if (
                    self._hud_last_source in tied_names
                    and (now_m - self._hud_source_switched_at) < self._hud_hold_sec
                ):
                    target = self._hud_last_source
                else:
                    target = natural

        if target != self._hud_last_source:
            self._hud_last_source = target
            self._hud_source_switched_at = now_m
        return target

    def _other_hud_waiting_label(self, state: AppState, active_source: str) -> str | None:
        """Return a short cue when one or more non-displayed primary HUD sources are waiting."""
        if not self.config.ai_hud.auto_switch:
            return None
        waiting_names: list[str] = []
        if active_source != "agy" and self.config.ai_hud.enabled and state.ai_auto_active and not state.ai_auto_suppressed:
            ai = state.get_ai_context()
            if ai.status == "running" and ai.phase == "waiting":
                waiting_names.append("AGY")
        if (
            active_source != "codex"
            and self.config.codex_hud.enabled
            and self.config.codex_hud.auto_switch
            and state.codex_auto_active
            and not state.codex_auto_suppressed
        ):
            cdx = state.get_codex_context()
            c_bot_mode = str(getattr(self.config.codex_hud, "bot_mode", "deprioritize") or "deprioritize").strip().lower()
            c_demoted_bot = bool(cdx.is_bot and c_bot_mode != "include")
            if not c_demoted_bot and cdx.status == "running" and cdx.phase == "waiting":
                waiting_names.append("CDX")
        if (
            active_source != "dsh"
            and self.config.dsh_hud.enabled
            and self.config.dsh_hud.auto_switch
            and state.dsh_auto_active
            and not state.dsh_auto_suppressed
        ):
            dsh = state.get_dsh_context()
            bot_mode = str(getattr(self.config.dsh_hud, "bot_mode", "deprioritize") or "deprioritize").strip().lower()
            dsh_is_demoted_bot = bool(dsh.is_bot and bot_mode != "include")
            if not dsh_is_demoted_bot and dsh.status == "running" and dsh.phase == "waiting":
                waiting_names.append("DSH")
        if not waiting_names:
            return None
        return f"{'·'.join(waiting_names)} 等待中"

    def resolve_appearance(self, dt: datetime) -> None:
        self.appearance = self._appearance.resolve(self.config.display, dt)
        light = self.appearance == "light"
        self._theme = palette(self.config.theme, self.appearance)
        self._CODEX_BRAND = "#434F66" if light else type(self)._CODEX_BRAND
        self._DSH_BRAND = "#4845A0" if light else type(self)._DSH_BRAND
        self._DSH_BRAND_SOFT = "#554D94" if light else type(self)._DSH_BRAND_SOFT
        self._DSH_TOOL_TIME = self._DSH_BRAND_SOFT
        self._DSH_OK = self._theme.ok
        self._DSH_WARN = self._theme.warn
        self._DSH_DANGER = self._theme.danger
        self._DSH_COMPLETE_TEXT = self._theme.text_muted
        self._DSH_COMPLETE_ICON = self._theme.subdued

    def render(self, state: AppState, now: datetime | None = None) -> Image.Image:
        dt = now or datetime.now()
        self.resolve_appearance(dt)
        width, height = self.config.display.orientation.dimensions

        overlay = state.get_active_overlay()
        if isinstance(overlay, ImageOverlay):
            return self._render_image_overlay(overlay, width, height)
        if isinstance(overlay, NoticeOverlay):
            return self._render_notice_overlay(overlay, width, height)
        if isinstance(overlay, CardOverlay):
            return self._render_card_overlay(overlay, width, height)
        if isinstance(overlay, ChartOverlay):
            return self._render_chart_overlay(
                overlay,
                width,
                height,
                default_theme=state.chart_theme or self._theme.chart_theme,
            )
        if isinstance(overlay, AiTrendsOverlay):
            return self._render_ai_trends_overlay(overlay, width, height)
        if isinstance(overlay, DshTrendsOverlay):
            return self._render_dsh_trends_overlay(overlay, width, height)

        page = self._pages_by_id.get(state.active_page_id) or self.config.pages[0]
        if page.type == "desk_home":
            hud_src = self._resolve_active_hud_source(state)
            if hud_src == "dsh":
                return self._render_dsh_hud_page(page, state, dt, width, height)
            if hud_src == "codex":
                return self._render_ai_hud_page(page, state, dt, width, height, source="codex")
            if hud_src == "agy":
                return self._render_ai_hud_page(page, state, dt, width, height, source="agy")
            if state.media_auto_active and not state.media_auto_suppressed and self.config.media.auto_switch:
                return self._render_now_playing_page(page, state, dt, width, height)
            return self._render_desk_home_page(page, state, dt, width, height)
        if page.type == "ai_hud":
            return self._render_ai_hud_page(page, state, dt, width, height, source="agy")
        if page.type == "codex_hud":
            return self._render_ai_hud_page(page, state, dt, width, height, source="codex")
        if page.type == "dsh_hud":
            return self._render_dsh_hud_page(page, state, dt, width, height)
        if page.type == "event_feed":
            return self._render_event_feed_page(page, state, dt, width, height)
        if page.type == "now_playing":
            return self._render_now_playing_page(page, state, dt, width, height)
        if page.type == "overview":
            return self._render_overview_page(page, state, dt, width, height)
        if page.type == "homelab":
            return self._render_homelab_page(page, state, dt, width, height)
        if page.type == "home_env":
            return self._render_home_env_page(page, state, dt, width, height)
        if page.type == "home_clock":
            return self._render_home_clock_page(page, state, dt, width, height)
        if page.type == "night_clock":
            return self._render_night_clock_page(page, state, dt, width, height)
        if page.type == "custom":
            return self._render_custom_page(page, state, dt, width, height)
        return self._render_system_page(page, state, dt, width, height)

    def _page_indicator(self, page: PageConfig) -> str:
        ids = [p.id for p in self.config.pages]
        idx = ids.index(page.id) + 1 if page.id in ids else 1
        return f"{idx}/{len(ids)}"

    def _render_system_page(
        self,
        page: PageConfig,
        state: AppState,
        dt: datetime,
        width: int,
        height: int,
    ) -> Image.Image:
        theme = self._theme
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        m = state.system
        title = f"{m.hostname} · {m.platform_name}"
        right = f"{dt.strftime('%H:%M:%S')}  {self._page_indicator(page)}"
        draw_top_bar(draw, width, title, right, theme)

        # Left column: CPU & Memory ring gauges + CPU trend sparkline
        draw_card(draw, (12, 38, 129, 194), theme)
        draw_ring_gauge(
            draw,
            center=(70, 114),
            radius=38,
            thickness=8,
            percent=m.cpu_percent,
            color=_metric_color(m.cpu_percent, theme),
            value_text=f"{m.cpu_percent:.0f}%",
            title="CPU",
            sub_text="处理器负载",
            theme=theme,
        )

        draw_card(draw, (139, 38, 256, 194), theme)
        draw_ring_gauge(
            draw,
            center=(197, 114),
            radius=38,
            thickness=8,
            percent=m.mem_percent,
            color=parse_color(theme.ok) if m.mem_percent < 75 else _metric_color(m.mem_percent, theme),
            value_text=f"{m.mem_percent:.0f}%",
            title="内存",
            sub_text=f"{m.mem_used_gb:.1f}/{m.mem_total_gb:.0f}G",
            theme=theme,
        )

        # Bottom-left sparkline card
        draw_card(draw, (12, 204, 256, 308), theme)
        font_sm = get_font(12, bold=True)
        font_xs = get_font(13, bold=False)
        draw.text((22, 212), "CPU 趋势", font=font_sm, fill=parse_color(theme.text_muted))
        cur_txt = f"{m.cpu_percent:.1f}%"
        cw, _ = text_size(draw, cur_txt, font_sm)
        draw.text((246 - cw, 212), cur_txt, font=font_sm, fill=parse_color(theme.accent))
        draw_sparkline(
            draw,
            (22, 234, 246, 296),
            state.cpu_history,
            parse_color(theme.accent),
            theme,
        )

        # Right column: Disk, Network, Uptime/Status
        draw_card(draw, (268, 38, 468, 122), theme)
        draw.text((280, 48), "磁盘空间", font=font_sm, fill=parse_color(theme.text_muted))
        dp_txt = f"{m.disk_percent:.0f}%"
        dpw, _ = text_size(draw, dp_txt, font_sm)
        draw.text((456 - dpw, 48), dp_txt, font=font_sm, fill=parse_color(theme.text_primary))
        draw_progress_bar(draw, (280, 74, 456, 88), m.disk_percent, _metric_color(m.disk_percent, theme), theme)
        draw.text(
            (280, 96),
            f"已用 {m.disk_used_gb:.0f} / {m.disk_total_gb:.0f} GB",
            font=font_xs,
            fill=parse_color(theme.text_muted),
        )

        draw_card(draw, (268, 132, 468, 242), theme)
        draw.text((280, 142), "网络速率", font=font_sm, fill=parse_color(theme.text_muted))
        font_net = get_font(17, bold=True)
        draw.text((280, 168), "↓ 下行", font=font_xs, fill=parse_color(theme.ok))
        down_s = _format_rate_kbps(m.net_down_kbps)
        dw, _ = text_size(draw, down_s, font_net)
        draw.text((456 - dw, 164), down_s, font=font_net, fill=parse_color(theme.text_primary))

        draw.text((280, 204), "↑ 上行", font=font_xs, fill=parse_color(theme.accent))
        up_s = _format_rate_kbps(m.net_up_kbps)
        uw, _ = text_size(draw, up_s, font_net)
        draw.text((456 - uw, 200), up_s, font=font_net, fill=parse_color(theme.text_primary))

        draw_card(draw, (268, 252, 468, 308), theme)
        draw.text((280, 260), "运行时间", font=font_xs, fill=parse_color(theme.text_muted))
        draw.text((280, 279), m.uptime_text, font=get_font(16, bold=True), fill=parse_color(theme.text_primary))
        br_txt = f"亮度 {state.brightness}%"
        bw, _ = text_size(draw, br_txt, font_xs)
        draw.text((456 - bw, 282), br_txt, font=font_xs, fill=parse_color(theme.text_muted))

        return img

    def _render_overview_page(
        self,
        page: PageConfig,
        state: AppState,
        dt: datetime,
        width: int,
        height: int,
    ) -> Image.Image:
        theme = self._theme
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        badge_text = "HA" if state.ha_connected else "DEMO"
        badge_col = parse_color(theme.ok if state.ha_connected else theme.warn)
        draw_top_bar(
            draw,
            width,
            page.title,
            self._page_indicator(page),
            theme,
            badge_text=badge_text,
            badge_color=badge_col,
        )

        # Upper hero: Giant Clock + Date + Live Weather
        draw_card(draw, (12, 34, 468, 134), theme)
        font_hhmm = get_font(54, bold=True)
        font_ss = get_font(22, bold=True)
        hhmm = dt.strftime("%H:%M")
        ss = dt.strftime(":%S")
        draw.text((24, 36), hhmm, font=font_hhmm, fill=parse_color(theme.text_primary))
        hhmm_w, _ = text_size(draw, hhmm, font_hhmm)
        draw.text((30 + hhmm_w, 64), ss, font=font_ss, fill=parse_color(theme.accent))

        weekday = _WEEKDAYS_ZH[dt.weekday()]
        draw.text(
            (26, 102),
            f"{dt.month}月{dt.day}日  {weekday}",
            font=get_font(15, bold=False),
            fill=parse_color(theme.text_muted),
        )

        draw.line((286, 46, 286, 122), fill=parse_color(theme.card_border), width=1)
        city = state.get_sensor_str(page.weather.city_key, "室外天气")
        temp = state.get_sensor_str(page.weather.temp_key, "--")
        desc = state.get_sensor_str(page.weather.desc_key, "--")
        hum = state.get_sensor_str("weather_hum", "--")
        draw.text((302, 42), city, font=get_font(13, bold=True), fill=parse_color(theme.text_muted))
        draw.text((302, 62), f"{temp}°C", font=get_font(30, bold=True), fill=parse_color(theme.text_primary))
        draw.text((302, 104), f"{desc} · 湿度 {hum}%", font=get_font(13, bold=False), fill=parse_color(theme.accent))

        # Middle row: Dual-PC Live Status (Local Host vs Windows PC1)
        m = state.system
        cyan = parse_color(theme.accent)
        purple = (167, 139, 250)
        green = parse_color(theme.ok)
        amber = parse_color(theme.warn)

        draw_card(draw, (12, 142, 234, 242), theme, top_accent_color=cyan)
        draw.text((24, 152), f"{m.hostname} · {m.platform_name}", font=get_font(12, bold=True), fill=parse_color(theme.text_muted))
        draw.text((24, 174), f"CPU {m.cpu_percent:.0f}%", font=get_font(20, bold=True), fill=parse_color(theme.text_primary))
        draw.text((132, 174), f"MEM {m.mem_percent:.0f}%", font=get_font(20, bold=True), fill=green)
        draw.text(
            (24, 212),
            f"↓ {_format_rate_kbps(m.net_down_kbps)}  ↑ {_format_rate_kbps(m.net_up_kbps)}",
            font=get_font(12, bold=False),
            fill=parse_color(theme.text_muted),
        )

        draw_card(draw, (246, 142, 468, 242), theme, top_accent_color=purple)
        draw.text((258, 152), "Remote PC1", font=get_font(12, bold=True), fill=parse_color(theme.text_muted))
        pc1_cpu = state.get_sensor_str("pc1_cpu", "--")
        pc1_gpu = state.get_sensor_str("pc1_gpu", "--")
        pc1_mem = state.get_sensor_str("pc1_mem", "--")
        font_sub = get_font(13, bold=False)
        font_big = get_font(19, bold=True)
        for col_x, lbl, val in ((258, "CPU", pc1_cpu), (328, "GPU", pc1_gpu), (398, "MEM", pc1_mem)):
            draw.text((col_x, 170), lbl, font=font_sub, fill=parse_color(theme.text_muted))
            draw.text((col_x, 187), f"{val}%", font=font_big, fill=parse_color(theme.text_primary))
        pi_temp = state.get_sensor_str("pi_temp", "--")
        pi_disk = state.get_sensor_str("pi_disk", "--")
        draw.text((258, 216), f"树莓派 {pi_temp}°C · 磁盘 {pi_disk}", font=get_font(13, bold=False), fill=parse_color(theme.text_muted))

        # Bottom row: 3 key home/appliance status cards
        washer_raw = state.get_sensor_str("washer_left", "--")
        washer_active = washer_raw not in ("--", "待机", "unavailable", "unknown", "0")
        washer_val = f"{washer_raw}m" if washer_active and washer_raw.isdigit() else ("待机" if washer_raw == "--" else washer_raw)
        bottom_cards = [
            (state.get_sensor_label("rack_temp", "弱电箱"), f"{state.get_sensor_str('rack_temp', '--')}°C", amber),
            (state.get_sensor_label("kids_temp", "儿童房"), f"{state.get_sensor_str('kids_temp', '--')}°C", green),
            (state.get_sensor_label("washer_left", "洗衣机"), washer_val, amber if washer_active else parse_color(theme.text_muted)),
        ]
        card_w = 144
        gap = 12
        for idx, (lbl, val_txt, col) in enumerate(bottom_cards):
            x0 = 12 + idx * (card_w + gap)
            draw_card(draw, (x0, 250, x0 + card_w, 310), theme, accent_color=col)
            lbl_fit = _truncate_text_to_width(draw, lbl, get_font(12, bold=False), card_w - 24)
            draw.text((x0 + 14, 257), lbl_fit, font=get_font(12, bold=False), fill=parse_color(theme.text_muted))
            draw.text((x0 + 14, 276), val_txt, font=get_font(22, bold=True), fill=parse_color(theme.text_primary))

        return img

    def _render_homelab_page(
        self,
        page: PageConfig,
        state: AppState,
        dt: datetime,
        width: int,
        height: int,
    ) -> Image.Image:
        theme = self._theme
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        badge_text = "HA" if state.ha_connected else "DEMO"
        badge_col = parse_color(theme.ok if state.ha_connected else theme.warn)
        draw_top_bar(
            draw,
            width,
            page.title,
            f"{dt.strftime('%H:%M')}  {self._page_indicator(page)}",
            theme,
            badge_text=badge_text,
            badge_color=badge_col,
        )

        cards = [
            ("树莓派 CPU", f"{state.get_sensor_str('pi_temp', '--')}°C", f"系统盘已用 {state.get_sensor_str('pi_disk', '--')}", parse_color(theme.ok)),
            ("R3D NAS 温度", f"{state.get_sensor_str('r3d_temp', '--')}°C", "NAS CPU", parse_color(theme.danger)),
            ("GCP 已用流量", f"{state.get_sensor_str('gcp_used', '--')} GB", f"剩余配额 {state.get_sensor_str('gcp_remain', '--')} GB", parse_color(theme.accent)),
            ("弱电箱温度", f"{state.get_sensor_str('rack_temp', '--')}°C", f"门外插座 {state.get_sensor_str('door_power', '--')} W", parse_color(theme.warn)),
        ]
        card_w, card_h, gap_x, gap_y = 222, 98, 12, 10
        for idx, (title, big_val, sub, col) in enumerate(cards):
            x0 = 12 + (idx % 2) * (card_w + gap_x)
            y0 = 36 + (idx // 2) * (card_h + gap_y)
            draw_card(draw, (x0, y0, x0 + card_w, y0 + card_h), theme, top_accent_color=col)
            draw.text((x0 + 16, y0 + 13), title, font=get_font(13, bold=True), fill=parse_color(theme.text_muted))
            draw.text((x0 + 16, y0 + 36), big_val, font=get_font(30, bold=True), fill=parse_color(theme.text_primary))
            draw.text((x0 + 16, y0 + 74), sub, font=get_font(12, bold=False), fill=col)

        m = state.system
        draw_card(draw, (12, 252, 468, 310), theme)
        pc1_line = (
            f"PC1  CPU {state.get_sensor_str('pc1_cpu', '--')}%  ·  "
            f"GPU {state.get_sensor_str('pc1_gpu', '--')}%  ·  "
            f"内存 {state.get_sensor_str('pc1_mem', '--')}%"
        )
        draw.text((24, 260), pc1_line, font=get_font(14, bold=True), fill=parse_color(theme.text_primary))
        draw.text(
            (24, 284),
            f"本机 ({m.hostname})  CPU {m.cpu_percent:.0f}%  ·  内存 {m.mem_percent:.0f}%  ·  运行 {m.uptime_text}",
            font=get_font(12, bold=False),
            fill=parse_color(theme.text_muted),
        )
        return img

    def _render_home_env_page(
        self,
        page: PageConfig,
        state: AppState,
        dt: datetime,
        width: int,
        height: int,
    ) -> Image.Image:
        theme = self._theme
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        badge_text = "HA" if state.ha_connected else "DEMO"
        badge_col = parse_color(theme.ok if state.ha_connected else theme.warn)
        draw_top_bar(
            draw,
            width,
            page.title,
            f"{dt.strftime('%H:%M')}  {self._page_indicator(page)}",
            theme,
            badge_text=badge_text,
            badge_color=badge_col,
        )

        cards = [
            ("儿童房温度", f"{state.get_sensor_str('kids_temp', '--')}°C", "米家温湿度计 3", parse_color(theme.accent)),
            ("儿童房湿度", f"{state.get_sensor_str('kids_hum', '--')}%", "室内舒适度参考", parse_color(theme.ok)),
            ("干燥箱湿度", f"{state.get_sensor_str('drybox_hum', '--')}%", "防潮监控", parse_color(theme.warn)),
            ("酒柜上层温度", f"{state.get_sensor_str('wine_temp', '--')}°C", "恒温参考", (167, 139, 250)),
        ]
        card_w, card_h, gap_x, gap_y = 222, 98, 12, 10
        for idx, (title, big_val, sub, col) in enumerate(cards):
            x0 = 12 + (idx % 2) * (card_w + gap_x)
            y0 = 36 + (idx // 2) * (card_h + gap_y)
            draw_card(draw, (x0, y0, x0 + card_w, y0 + card_h), theme, top_accent_color=col)
            draw.text((x0 + 16, y0 + 13), title, font=get_font(13, bold=True), fill=parse_color(theme.text_muted))
            draw.text((x0 + 16, y0 + 36), big_val, font=get_font(32, bold=True), fill=parse_color(theme.text_primary))
            draw.text((x0 + 16, y0 + 74), sub, font=get_font(12, bold=False), fill=parse_color(theme.text_muted))

        washer_raw = state.get_sensor_str("washer_left", "--")
        washer_txt = "待机中" if washer_raw in ("--", "待机", "unavailable") else f"剩余 {washer_raw} 分钟"
        weather_txt = (
            f"室外 {state.get_sensor_str('weather_temp', '--')}°C "
            f"{state.get_sensor_str('weather_desc', '--')} · "
            f"湿度 {state.get_sensor_str('weather_hum', '--')}%"
        )
        draw_card(draw, (12, 252, 468, 310), theme)
        washer_name = state.get_sensor_label("washer_left", "博世洗衣机")
        draw.text((24, 261), f"{washer_name}：{washer_txt}", font=get_font(14, bold=True), fill=parse_color(theme.text_primary))
        draw.text((24, 284), weather_txt, font=get_font(13, bold=False), fill=parse_color(theme.accent))
        return img

    def _render_night_clock_page(
        self,
        page: PageConfig,
        state: AppState,
        dt: datetime,
        width: int,
        height: int,
    ) -> Image.Image:
        # Ultra-low-glare pure black night clock (Option 1: extra-large numerals + single-line outdoor weather)
        theme = self._theme
        img = Image.new("RGB", (width, height), (0, 0, 0))
        draw = ImageDraw.Draw(img)

        night_primary_rgb = parse_color(theme.night_primary)
        if theme.classic:
            night_muted_rgb = (100, 116, 139)
            night_sep_rgb = (64, 78, 96)
        else:
            night_muted_rgb = (151, 122, 104)
            night_sep_rgb = (92, 65, 56)

        if theme.classic:
            hhmm = dt.strftime("%H:%M")
            draw_centered_text(draw, width / 2, 92, hhmm, get_font(124, bold=True), night_primary_rgb)
        else:
            _draw_clock(draw, width / 2, 92, dt, 124, theme.night_primary)

        weekday = _WEEKDAYS_ZH[dt.weekday()]
        date_txt = f"{dt.month}月{dt.day}日  {weekday}"
        draw_centered_text(draw, width / 2, 184, date_txt, get_font(20, bold=False), night_muted_rgb)

        w_desc = state.get_sensor_str(page.weather.desc_key, "--")
        w_temp = state.get_sensor_str(page.weather.temp_key, "--")
        w_hum = state.get_sensor_str("weather_hum", "--")
        temp_txt = f"{w_temp}°C" if w_temp != "--" else "--"
        hum_txt = f"湿度 {w_hum}%" if w_hum != "--" else "湿度 --"

        if not theme.classic:
            w_desc = _truncate_text_to_width(draw, w_desc, get_font(18, bold=True), 144)
            temp_txt = _truncate_text_to_width(draw, temp_txt, get_font(18, bold=True), 108)
            hum_txt = _truncate_text_to_width(draw, hum_txt, get_font(18), 128)
        segments = [
            (w_desc, parse_color("#5E87B8" if theme.classic else "#BD7756"), True),
            ("  ·  ", night_sep_rgb, False),
            (temp_txt, night_primary_rgb, True),
            ("  ·  ", night_sep_rgb, False),
            (hum_txt, night_muted_rgb, False),
        ]
        f_sz = 22
        while True:
            f_wx_b = get_font(f_sz, bold=True)
            f_wx_r = get_font(f_sz, bold=False)
            widths = [text_size(draw, txt, f_wx_b if is_b else f_wx_r)[0] for txt, _, is_b in segments]
            total_w = sum(widths)
            if total_w <= width - 28 or f_sz <= 18:
                break
            f_sz = 18

        sx = (width - total_w) / 2.0
        wy = 252
        for (txt, col, is_b), seg_w in zip(segments, widths):
            draw_text_exact(draw, sx, wy, txt, f_wx_b if is_b else f_wx_r, col, anchor="lm")
            sx += seg_w

        return img

    def _render_home_clock_page(
        self,
        page: PageConfig,
        state: AppState,
        dt: datetime,
        width: int,
        height: int,
    ) -> Image.Image:
        theme = self._theme
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        badge_text = "HA" if state.ha_connected else "DEMO"
        badge_col = parse_color(theme.ok if state.ha_connected else theme.warn)
        draw_top_bar(
            draw,
            width,
            page.title,
            self._page_indicator(page),
            theme,
            badge_text=badge_text,
            badge_color=badge_col,
        )

        # Upper hero card: Clock + Date + Weather
        draw_card(draw, (12, 38, 468, 154), theme)
        font_hhmm = get_font(54, bold=True)
        font_ss = get_font(22, bold=True)
        font_date = get_font(16, bold=False)

        hhmm = dt.strftime("%H:%M")
        ss = dt.strftime(":%S")
        draw.text((28, 44), hhmm, font=font_hhmm, fill=parse_color(theme.text_primary))
        hhmm_w, _ = text_size(draw, hhmm, font_hhmm)
        draw.text((34 + hhmm_w, 72), ss, font=font_ss, fill=parse_color(theme.accent))

        weekday = _WEEKDAYS_ZH[dt.weekday()]
        date_str = f"{dt.month}月{dt.day}日  {weekday}"
        draw.text((30, 118), date_str, font=font_date, fill=parse_color(theme.text_muted))

        # Vertical divider
        draw.line((296, 52, 296, 140), fill=parse_color(theme.card_border), width=1)

        city = state.get_sensor_str(page.weather.city_key, "本地")
        temp = state.get_sensor_str(page.weather.temp_key, "--")
        desc = state.get_sensor_str(page.weather.desc_key, "等待接入")
        draw.text((314, 48), city, font=get_font(15, bold=True), fill=parse_color(theme.text_muted))
        draw.text((314, 72), f"{temp}°C", font=get_font(34, bold=True), fill=parse_color(theme.text_primary))
        draw.text((314, 118), desc, font=get_font(15, bold=False), fill=parse_color(theme.accent))

        # Lower 2x2 grid of sensor cards
        slots = list(page.slots[:4])
        while len(slots) < 4:
            slots.append(SensorSlotConfig(key=f"slot_{len(slots)}", label="未绑定", unit="", color=theme.accent))

        card_w = 222
        card_h = 66
        gap_x = 12
        gap_y = 10
        start_x = 12
        start_y = 166
        font_label = get_font(13, bold=False)
        font_val = get_font(26, bold=True)
        font_unit = get_font(14, bold=False)

        for idx, slot in enumerate(slots):
            col = idx % 2
            row = idx // 2
            x0 = start_x + col * (card_w + gap_x)
            y0 = start_y + row * (card_h + gap_y)
            x1 = x0 + card_w
            y1 = y0 + card_h
            accent = parse_color(slot.color)
            draw_card(draw, (x0, y0, x1, y1), theme, accent_color=accent)
            draw.text((x0 + 16, y0 + 10), slot.label, font=font_label, fill=parse_color(theme.text_muted))

            val = state.get_sensor_str(slot.key, "--")
            draw.text((x0 + 16, y0 + 30), val, font=font_val, fill=parse_color(theme.text_primary))
            if slot.unit:
                vw, _ = text_size(draw, val, font_val)
                draw.text((x0 + 20 + vw, y0 + 40), slot.unit, font=font_unit, fill=accent)

        return img

    def _render_custom_page(
        self,
        page: PageConfig,
        state: AppState,
        dt: datetime,
        width: int,
        height: int,
    ) -> Image.Image:
        theme = self._theme
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)
        draw_top_bar(draw, width, page.title, f"{dt.strftime('%H:%M')}  {self._page_indicator(page)}", theme)

        for widget in page.widgets:
            wtype = str(widget.get("type", "text"))
            x = int(widget.get("x", 16))
            y = int(widget.get("y", 40))
            if wtype == "clock":
                fmt = str(widget.get("format", "%H:%M:%S"))
                size = int(widget.get("size", 36))
                color = parse_color(str(widget.get("color", theme.text_primary)))
                draw.text((x, y), dt.strftime(fmt), font=get_font(size, bold=True), fill=color)
            elif wtype == "metric":
                key = str(widget.get("key", ""))
                label = str(widget.get("label", key))
                unit = str(widget.get("unit", ""))
                val = state.get_sensor_str(key, "--")
                draw.text((x, y), f"{label}: {val}{unit}", font=get_font(18, bold=True), fill=parse_color(theme.text_primary))
            else:
                text = str(widget.get("text", ""))
                size = int(widget.get("size", 16))
                color = parse_color(str(widget.get("color", theme.text_primary)))
                draw.text((x, y), text, font=get_font(size, bold=bool(widget.get("bold", False))), fill=color)
        return img

    def _render_notice_overlay(self, overlay: NoticeOverlay, width: int, height: int) -> Image.Image:
        theme = self._theme
        has_enhanced = any(
            [
                bool(overlay.source_badge),
                bool(overlay.sub_tag),
                bool(overlay.meta_text),
                bool(overlay.right_value),
                overlay.bar_ratio is not None,
            ]
        )
        if has_enhanced:
            return self._render_enhanced_notice_overlay(overlay, width, height)

        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        level = (overlay.level or "info").lower()
        if level in ("alert", "error", "danger"):
            accent = parse_color(theme.danger)
            tag = "告警通知"
        elif level in ("warn", "warning"):
            accent = parse_color(theme.warn)
            tag = "提醒"
        elif level in ("ok", "success"):
            accent = parse_color(theme.ok)
            tag = "完成"
        else:
            accent = parse_color(theme.accent)
            tag = "远程通知"

        # Option 1: full-bleed card with 8px left accent bar, 34pt title, 23pt body, and countdown progress strip
        draw_card(draw, (10, 10, width - 10, height - 10), theme, accent_color=accent, radius=12)

        f_tag = get_font(17, bold=True)
        tw_tag, _ = text_size(draw, tag, f_tag)
        pill_x0, pill_y0 = 30, 24
        pill_x1 = pill_x0 + tw_tag + 26
        pill_y1 = pill_y0 + 34
        draw.rounded_rectangle((pill_x0, pill_y0, pill_x1, pill_y1), radius=10, fill=accent)
        draw_centered_text(draw, (pill_x0 + pill_x1) / 2, (pill_y0 + pill_y1) / 2, tag, f_tag, (11, 16, 32) if theme.classic else parse_color(theme.bg))

        now_ts = time.time()
        has_expiry = overlay.expires_at is not None
        if has_expiry:
            rem = max(0, int(round(overlay.expires_at - now_ts)))
            f_rem = get_font(24, bold=True)
            f_rem_sub = get_font(14, bold=True)
            rem_num = f"{rem}s"
            sub_txt = "后恢复"
            sw, _ = text_size(draw, sub_txt, f_rem_sub)
            draw_text_exact(draw, width - 26, 43, sub_txt, f_rem_sub, parse_color(theme.text_muted), anchor="rm")
            draw_text_exact(draw, width - 26 - sw - 6, 42, rem_num, f_rem, accent, anchor="rm")

        draw.line((30, 72, width - 26, 72), fill=parse_color(theme.card_border), width=1)

        max_text_w = float(width - 58)
        f_title, sz_title, title_lines = _fit_wrapped_lines(
            draw, overlay.title, (34, 30, 26), max_text_w, max_lines=2, bold=True
        )
        ty = 86
        line_step_t = sz_title + 8
        for line in title_lines:
            draw_text_exact(draw, 30, ty, line, f_title, parse_color(theme.text_primary), anchor="lt")
            ty += line_step_t

        max_body_lines = 3 if len(title_lines) <= 2 else 2
        f_body, sz_body, body_lines = _fit_wrapped_lines(
            draw, overlay.body, (23, 21, 19), max_text_w, max_lines=max_body_lines, bold=False
        )
        by = ty + 10
        body_bottom_limit = 278 if has_expiry else 298
        line_step_b = sz_body + 10
        for line in body_lines:
            if by + sz_body > body_bottom_limit:
                break
            draw_text_exact(draw, 30, by, line, f_body, parse_color(theme.text_secondary), anchor="lt")
            by += line_step_b

        if has_expiry:
            bar_x0, bar_y0, bar_x1, bar_y1 = 30, 288, width - 26, 296
            draw.rounded_rectangle((bar_x0, bar_y0, bar_x1, bar_y1), radius=4, fill=parse_color(theme.track_bg))
            rem_f = max(0.0, overlay.expires_at - now_ts)
            total_f = overlay.duration_sec if (overlay.duration_sec and overlay.duration_sec > 0) else max(rem_f, 1.0)
            ratio = max(0.0, min(1.0, rem_f / total_f))
            fill_x1 = max(bar_x0 + 8, int(bar_x0 + (bar_x1 - bar_x0) * ratio))
            draw.rounded_rectangle((bar_x0, bar_y0, fill_x1, bar_y1), radius=4, fill=accent)

        return img

    def _render_enhanced_notice_overlay(self, overlay: NoticeOverlay, width: int, height: int) -> Image.Image:
        """Render A3 AI alert / completion feedback overlay matching the reference prototype."""
        theme = self._theme
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        level = (overlay.level or "info").lower()
        if level in ("alert", "error", "danger"):
            accent = parse_color(theme.danger)
            tag_bg = parse_color(theme.danger_bg)
            default_pill = "异常告警"
        elif level in ("warn", "warning"):
            accent = parse_color(theme.warn)
            tag_bg = parse_color(theme.warn_bg)
            default_pill = "等待确认"
        elif level == "plan":
            accent = parse_color(self._DSH_BRAND)
            tag_bg = parse_color(theme.ai_bg)
            default_pill = "计划评审"
        elif level in ("ok", "success"):
            accent = parse_color(theme.ok)
            tag_bg = parse_color(theme.ok_bg)
            default_pill = "任务完成"
        else:
            accent = parse_color(theme.accent)
            tag_bg = parse_color(theme.info_bg)
            default_pill = "Antigravity"

        draw_card(draw, (10, 10, width - 10, height - 10), theme, accent_color=accent, radius=12)

        pill_txt = overlay.source_badge or default_pill
        badge_up = pill_txt.strip().upper()
        if badge_up == "DSH":
            if theme.classic:
                badge_bg = parse_color(self._DSH_BRAND)
                badge_fg = (11, 16, 32)
            else:
                badge_bg = parse_color("#4845A0")
                badge_fg = (255, 255, 255)
        elif badge_up in ("CDX", "CODEX"):
            badge_bg = parse_color(self._CODEX_BRAND)
            badge_fg = (13, 17, 28) if theme.classic else parse_color(theme.bg)
        elif badge_up in ("AGY", "ANTIGRAVITY"):
            badge_bg = parse_color(theme.accent)
            badge_fg = (11, 16, 32) if theme.classic else parse_color(theme.bg)
        elif level in ("alert", "error", "danger"):
            badge_bg = parse_color(theme.danger_solid)
            badge_fg = (255, 255, 255)
        else:
            badge_bg = accent
            badge_fg = (11, 16, 32) if theme.classic else parse_color(theme.bg)
        f_pill = get_font(17, bold=True)
        if not theme.classic:
            pill_txt = _truncate_text_to_width(draw, pill_txt, f_pill, 155)
        pw, _ = text_size(draw, pill_txt, f_pill)
        px0, py0 = 30, 22
        px1 = px0 + pw + 24
        py1 = py0 + 36
        draw.rounded_rectangle((px0, py0, px1, py1), radius=10, fill=badge_bg)
        draw_centered_text(draw, (px0 + px1) / 2, (py0 + py1) / 2, pill_txt, f_pill, badge_fg)

        if overlay.sub_tag:
            f_tag = get_font(15, bold=True)
            tag_txt = _truncate_text_to_width(draw, overlay.sub_tag, f_tag, max(60.0, float(width - px1 - (154 if theme.classic else 208))))
            tw, _ = text_size(draw, tag_txt, f_tag)
            tx0 = px1 + 10
            tx1 = tx0 + tw + 20
            draw.rounded_rectangle(
                (tx0, py0 + 2, tx1, py1 - 2),
                radius=9,
                fill=tag_bg,
                outline=accent,
                width=1,
            )
            draw_centered_text(draw, (tx0 + tx1) / 2, (py0 + py1) / 2, tag_txt, f_tag, accent)

        now_ts = time.time()
        right_num = overlay.right_value
        right_sub = overlay.right_label
        if not right_num and overlay.expires_at is not None:
            rem = max(0, int(round(overlay.expires_at - now_ts)))
            right_num = f"{rem}s"
            if not right_sub:
                right_sub = "后恢复"

        if right_num:
            f_rem = get_font(24, bold=True)
            f_rem_sub = get_font(14, bold=True)
            if not theme.classic:
                right_num = _truncate_text_to_width(draw, right_num, f_rem, 92)
                right_sub = _truncate_text_to_width(draw, right_sub, f_rem_sub, 48)
            rsw, _ = text_size(draw, right_sub, f_rem_sub) if right_sub else (0, 0)
            if right_sub:
                draw_text_exact(draw, width - 26, 41, right_sub, f_rem_sub, parse_color(theme.text_muted), anchor="rm")
                draw_text_exact(draw, width - 26 - rsw - 6, 40, right_num, f_rem, accent, anchor="rm")
            else:
                draw_text_exact(draw, width - 26, 40, right_num, f_rem, accent, anchor="rm")

        draw.line((30, 70, width - 26, 70), fill=parse_color(theme.card_border), width=1)

        max_text_w = float(width - 58)
        f_title, sz_title, title_lines = _fit_wrapped_lines(
            draw, overlay.title, (30, 26, 22), max_text_w, max_lines=2, bold=True
        )
        ty = 84
        for line in title_lines:
            draw_text_exact(draw, 30, ty, line, f_title, parse_color(theme.text_primary), anchor="lt")
            ty += sz_title + 8

        show_bar = bool(getattr(overlay, "show_progress_bar", True))
        ratio = overlay.bar_ratio if show_bar else None
        if show_bar and ratio is None and overlay.expires_at is not None:
            rem_f = max(0.0, overlay.expires_at - now_ts)
            total_f = overlay.duration_sec if (overlay.duration_sec and overlay.duration_sec > 0) else max(rem_f, 1.0)
            ratio = max(0.0, min(1.0, rem_f / total_f))

        body_sz = 19 if ratio is not None else 20
        line_step = 28 if ratio is not None else 30
        body_bottom = (248 if overlay.meta_text else 276) if ratio is not None else (266 if overlay.meta_text else 290)
        f_body = get_font(body_sz, bold=False)
        body_lines = wrap_text(draw, overlay.body, f_body, max_text_w, max_lines=4)
        by = ty + 10
        for line in body_lines:
            if by + body_sz + 3 > body_bottom:
                break
            draw_text_exact(draw, 30, by, line, f_body, parse_color(theme.text_secondary), anchor="lt")
            by += line_step

        if overlay.meta_text:
            f_meta = get_font(15, bold=False)
            fit_meta = _truncate_text_to_width(draw, overlay.meta_text, f_meta, max_text_w)
            meta_y = 262 if ratio is not None else 276
            draw_text_exact(draw, 30, meta_y, fit_meta, f_meta, parse_color(theme.text_muted), anchor="lt")

        if ratio is not None:
            bx0, by0, bx1, by1 = 30, 288, width - 26, 296
            draw.rounded_rectangle((bx0, by0, bx1, by1), radius=4, fill=parse_color(theme.track_bg))
            fill_x1 = max(bx0 + 8, int(bx0 + (bx1 - bx0) * max(0.0, min(1.0, float(ratio)))))
            draw.rounded_rectangle((bx0, by0, fill_x1, by1), radius=4, fill=accent)

        return img

    def _render_image_overlay(self, overlay: ImageOverlay, width: int, height: int) -> Image.Image:
        theme = self.config.theme
        canvas = Image.new("RGB", (width, height), (0, 0, 0))
        is_cam = overlay.overlay_key.startswith("camera:") or any(
            k in overlay.caption for k in ("门前", "摄像", "抓拍", "CAM")
        )
        if overlay.show_bar is not None:
            has_bar = bool(overlay.show_bar)
        else:
            has_bar = bool(overlay.caption or is_cam)
        fit_mode = "cover" if str(overlay.fit or "").strip().lower() == "cover" else "contain"

        def _fit_image(target_w: int, target_h: int) -> Image.Image:
            if fit_mode == "cover":
                return ImageOps.fit(overlay.image, (target_w, target_h), method=Image.Resampling.LANCZOS)
            return ImageOps.contain(overlay.image, (target_w, target_h), method=Image.Resampling.LANCZOS)

        if not has_bar:
            fitted = _fit_image(width, height)
            canvas.paste(fitted, ((width - fitted.width) // 2, (height - fitted.height) // 2))
            return canvas

        # Option 3: 50px bold top bar + 16:9 zero-crop image below
        bar_h = 50
        avail_h = max(1, height - bar_h)
        fitted = _fit_image(width, avail_h)
        ox = (width - fitted.width) // 2
        oy = bar_h + (avail_h - fitted.height) // 2
        canvas.paste(fitted, (ox, oy))

        draw = ImageDraw.Draw(canvas)
        badge = "CAM" if is_cam else "IMG"
        bar_accent = parse_color(theme.warn if is_cam else theme.accent)

        draw.rectangle((0, 0, width - 1, bar_h - 1), fill=parse_color(theme.top_bar_bg))
        draw.line((0, bar_h, width - 1, bar_h), fill=bar_accent, width=2)

        f_badge = get_font(15, bold=True)
        bw, _ = text_size(draw, badge, f_badge)
        bx0, by0, bx1, by1 = 12, 11, 12 + bw + 18, bar_h - 11
        draw.rounded_rectangle((bx0, by0, bx1, by1), radius=8, fill=bar_accent)
        draw_centered_text(draw, (bx0 + bx1) / 2, bar_h / 2, badge, f_badge, (11, 16, 32))

        right_bound = width - 12
        if overlay.expires_at is not None:
            rem = max(0, int(round(overlay.expires_at - time.time())))
            rem_txt = f"{rem}s"
            f_rem = get_font(20, bold=True)
            rw, _ = text_size(draw, rem_txt, f_rem)
            rx1 = width - 12
            rx0 = rx1 - rw - 24
            draw.rounded_rectangle(
                (rx0, 9, rx1, bar_h - 9),
                radius=10,
                fill=parse_color(theme.card_bg),
                outline=parse_color(theme.accent),
                width=1,
            )
            draw_centered_text(draw, (rx0 + rx1) / 2, bar_h / 2, rem_txt, f_rem, parse_color(theme.accent))
            right_bound = rx0 - 10

        if overlay.caption:
            f_cap = get_font(22, bold=True)
            cap_fit = _truncate_text_to_width(draw, overlay.caption, f_cap, max(60.0, float(right_bound - bx1 - 14)))
            draw_text_exact(draw, bx1 + 12, bar_h / 2, cap_fit, f_cap, parse_color(theme.text_primary), anchor="lm")

        return canvas

    def _render_card_overlay(self, overlay: CardOverlay, width: int, height: int) -> Image.Image:
        theme = self._theme
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        accent = parse_color(theme.accent)
        draw_top_bar(
            draw,
            width,
            overlay.title if theme.classic else _truncate_text_to_width(draw, overlay.title, get_font(13, bold=True), width - 126),
            (
                f"{max(0, int(round(overlay.expires_at - time.time())))}s"
                if overlay.expires_at is not None
                else "CARD"
            ),
            theme,
            badge_text="AI",
            badge_color=accent,
        )

        items = overlay.items[:6]
        has_chart = len(overlay.chart_values) > 0
        bottom_limit = height - (32 if overlay.footer else 14)
        chart_h = 74 if has_chart else 0
        grid_top = 38
        grid_bottom = bottom_limit - (chart_h + 10 if has_chart else 0)

        if items:
            cols = 1 if len(items) == 1 else (2 if len(items) <= 4 else 3)
            rows = (len(items) + cols - 1) // cols
            gap_x, gap_y = 10, 10
            card_w = (width - 24 - gap_x * (cols - 1)) // cols
            card_h = max(44, (grid_bottom - grid_top - gap_y * (rows - 1)) // rows)
            font_label = get_font(13, bold=False)
            font_val = get_font(22 if rows <= 2 else 18, bold=True)
            font_unit = get_font(12, bold=False)

            for idx, item in enumerate(items):
                c = idx % cols
                r = idx // cols
                x0 = 12 + c * (card_w + gap_x)
                y0 = grid_top + r * (card_h + gap_y)
                x1 = x0 + card_w
                y1 = min(grid_bottom, y0 + card_h)
                item_accent = parse_color(item.color) if item.color else accent
                draw_card(draw, (x0, y0, x1, y1), theme, accent_color=item_accent)
                if theme.classic:
                    draw.text((x0 + 14, y0 + 10), item.label[:18], font=font_label, fill=parse_color(theme.text_muted))
                    val_y = y0 + (34 if card_h >= 68 else 26)
                    draw.text((x0 + 14, val_y), item.value[:14], font=font_val, fill=parse_color(theme.text_primary))
                    if item.unit:
                        vw, _ = text_size(draw, item.value[:14], font_val)
                        if x0 + 18 + vw < x1 - 12:
                            draw.text(
                                (x0 + 18 + vw, val_y + 6),
                                item.unit,
                                font=font_unit,
                                fill=parse_color(theme.text_secondary),
                            )
                else:
                    available = card_w - 24
                    label = _truncate_text_to_width(draw, item.label, font_label, available)
                    draw_text_exact(draw, x0 + 14, y0 + 12, label, font_label, parse_color(theme.text_muted), anchor="lt")
                    val_y = y0 + (36 if card_h >= 68 else 27)
                    unit = _truncate_text_to_width(draw, item.unit, font_unit, available // 3)
                    unit_w = text_size(draw, unit, font_unit)[0] + 4 if unit else 0
                    value_w = available - unit_w
                    font = font_val if text_size(draw, item.value, font_val)[0] <= value_w else get_font(17, bold=True)
                    value = _truncate_text_to_width(draw, item.value, font, value_w)
                    draw_text_exact(draw, x0 + 14, val_y, value, font, parse_color(theme.text_primary), anchor="lt")
                    if unit:
                        unit_x = x0 + 18 + text_size(draw, value, font)[0]
                        draw_text_exact(draw, unit_x, val_y + 5, unit, font_unit, parse_color(theme.text_secondary), anchor="lt")

        if has_chart:
            cy0 = grid_bottom + 8
            cy1 = bottom_limit
            draw_card(draw, (12, cy0, width - 12, cy1), theme)
            vals = [float(v) for v in overlay.chart_values]
            if self._is_sparkline_insufficient(vals):
                draw_centered_text(
                    draw,
                    width / 2,
                    (cy0 + cy1) / 2,
                    "数据不足",
                    get_font(13, bold=False),
                    parse_color(theme.text_muted),
                )
            else:
                is_flat = self._is_sparkline_flat(vals, flat_threshold=0.2)
                lo, hi = self._compute_sparkline_bounds(
                    vals,
                    flat_threshold=0.2,
                    flat_half_span=0.5,
                )
                mid = (lo + hi) / 2.0
                y_lbls = (
                    self._format_sparkline_tick(hi),
                    self._format_sparkline_tick(mid),
                    self._format_sparkline_tick(lo),
                )
                draw_sparkline(
                    draw,
                    (22, cy0 + 10, width - 22, cy1 - 8),
                    vals,
                    accent,
                    theme,
                    max_val=hi,
                    min_val=lo,
                    line_width=3,
                    y_labels=y_lbls,
                    last_dot_radius=2,
                )
                if is_flat:
                    draw_text_exact(
                        draw,
                        width - 24,
                        cy0 + 11,
                        "无明显变化",
                        get_font(12, bold=False),
                        parse_color(theme.text_muted),
                        anchor="rt",
                    )

        if overlay.footer:
            if theme.classic:
                draw.text((14, height - 24), overlay.footer[:54], font=get_font(13, bold=False), fill=parse_color(theme.text_muted))
            else:
                footer = _truncate_text_to_width(draw, overlay.footer, get_font(13), width - 28)
                draw_text_exact(draw, 14, height - 17, footer, get_font(13), parse_color(theme.text_muted), anchor="lm")

        return img

    @staticmethod
    def _extract_chart_pill(overlay: ChartOverlay) -> str:
        if overlay.status_badge.strip():
            return overlay.status_badge.strip()
        if overlay.footer:
            for part in overlay.footer.split("·"):
                seg = part.strip()
                if ":" in seg or "：" in seg:
                    sep = ":" if ":" in seg else "："
                    k, v = seg.split(sep, 1)
                    if k.strip() and v.strip():
                        return f"{k.strip()}:{v.strip()}"
        if overlay.hours > 0:
            hrs = float(overlay.hours)
            return f"{int(hrs) if hrs.is_integer() else hrs:g}h"
        return "HA"

    @staticmethod
    def _fit_kpi_value_font(
        draw: ImageDraw.ImageDraw,
        val_str: str,
        unit_str: str,
        max_w: int,
        start_size: int = 38,
        min_size: int = 26,
        unit_ratio: float = 0.45,
        gap: int = 3,
    ) -> tuple[object, object, int]:
        for sz in range(start_size, min_size - 1, -2):
            f_val = get_font(sz, bold=True)
            u_sz = max(12, int(round(sz * unit_ratio)))
            f_unit = get_font(u_sz, bold=True)
            vw, _ = text_size(draw, val_str, f_val)
            uw = text_size(draw, unit_str, f_unit)[0] if unit_str else 0
            total = vw + (gap + uw if unit_str else 0)
            if total <= max_w:
                return f_val, f_unit, vw
        f_val = get_font(min_size, bold=True)
        f_unit = get_font(max(12, int(round(min_size * unit_ratio))), bold=True)
        vw, _ = text_size(draw, val_str, f_val)
        return f_val, f_unit, vw

    def _render_chart_overlay(
        self,
        overlay: ChartOverlay,
        width: int,
        height: int,
        default_theme: str = "phosphor",
    ) -> Image.Image:
        theme = self._theme
        pal = get_chart_palette(overlay.theme or default_theme or theme.chart_theme)
        if theme.classic and pal.name == "phosphor":
            pal = CLASSIC_PHOSPHOR
        elif not overlay.theme and pal.name == "phosphor" and not self.chart_override:
            pal = replace(
                get_chart_palette("inverted" if self.appearance == "light" else "phosphor"),
                bg=theme.bg, card_bg=theme.card_bg, top_bg=theme.top_bar_bg, border=theme.card_border,
                axis_border=theme.card_border, guide=theme.track_bg, title=theme.text_primary,
                primary=theme.text_primary, muted=theme.text_muted, x_tick=theme.text_secondary,
                shared_y=theme.text_secondary, pill_bg=theme.accent, pill_fg=theme.bg,
            )
        bg_rgb = parse_color(pal.bg)
        top_bg_rgb = parse_color(pal.top_bg)
        card_bg_rgb = parse_color(pal.card_bg)
        border_rgb = parse_color(pal.border)
        axis_border_rgb = parse_color(pal.axis_border)
        guide_rgb = parse_color(pal.guide)
        title_rgb = parse_color(pal.title)
        primary_rgb = parse_color(pal.primary)
        muted_rgb = parse_color(pal.muted)
        xtick_rgb = parse_color(pal.x_tick)
        pill_bg_rgb = parse_color(pal.pill_bg)
        pill_fg_rgb = parse_color(pal.pill_fg)

        canvas = Image.new("RGBA", (width, height), bg_rgb + (255,))
        draw = ImageDraw.Draw(canvas)

        bar_h = 36
        draw.rectangle((0, 0, width - 1, bar_h - 1), fill=top_bg_rgb + (255,))
        draw.line((0, bar_h - 1, width - 1, bar_h - 1), fill=border_rgb + (255,), width=1)

        rem_txt = (
            f"{max(0, int(round(overlay.expires_at - time.time())))}s"
            if overlay.expires_at is not None
            else "CHART"
        )
        f_right = get_font(15, bold=True)
        rw, _ = text_size(draw, rem_txt, f_right)
        draw_text_exact(draw, width - 12, bar_h / 2, rem_txt, f_right, muted_rgb + (255,), anchor="rm")

        raw_badge = self._extract_chart_pill(overlay)
        pills = [p.strip() for p in raw_badge.split("|") if p.strip()][:2] or ["HA"]
        f_pill = get_font(13, bold=True)
        pill_items: list[tuple[str, int, int]] = []
        pill_h = 22
        for ptxt in pills:
            pw, ph = text_size(draw, ptxt, f_pill)
            pill_items.append((ptxt, pw + 12, max(18, ph + 6)))
            pill_h = max(pill_h, ph + 6)
        pill_gap = 6
        total_pills_w = sum(w for _, w, _ in pill_items) + pill_gap * (len(pill_items) - 1)
        max_title_w = max(60, width - 12 - 10 - total_pills_w - 10 - rw - 12)

        f_title = get_font(14, bold=True)
        title_w = 0
        for sz in (18, 17, 16, 15, 14):
            cand = get_font(sz, bold=True)
            cw, _ = text_size(draw, overlay.title, cand)
            f_title = cand
            title_w = cw
            if cw <= max_title_w:
                break

        draw_text_exact(draw, 12, bar_h / 2, overlay.title, f_title, title_rgb + (255,), anchor="lm")
        bx = min(width - 12 - rw - 10 - total_pills_w, 12 + title_w + 10)
        for ptxt, p_w, p_h in pill_items:
            by0 = (bar_h - p_h) / 2
            is_off_pill = len(pill_items) >= 2 and ptxt.lower().endswith((":关", ":off"))
            if is_off_pill:
                draw.rounded_rectangle(
                    (bx, by0, bx + p_w, by0 + p_h),
                    radius=5,
                    fill=card_bg_rgb + (255,),
                    outline=border_rgb + (255,),
                    width=1,
                )
                draw_text_exact(draw, bx + p_w / 2, bar_h / 2, ptxt, f_pill, muted_rgb + (255,), anchor="cm")
            else:
                draw.rounded_rectangle((bx, by0, bx + p_w, by0 + p_h), radius=5, fill=pill_bg_rgb + (255,))
                draw_text_exact(draw, bx + p_w / 2, bar_h / 2, ptxt, f_pill, pill_fg_rgb + (255,), anchor="cm")
            bx += p_w + pill_gap

        visible_series = overlay.series[:3]
        if visible_series:
            is_three = len(visible_series) == 3
            f_lbl = get_font(15 if is_three else 16, bold=True)
            f_rng = get_font(12 if is_three else 14, weight="medium")
            val_start = 34 if is_three else 38
            val_min = 22 if is_three else 26
            lbl_x_off = 12 if is_three else 14
            val_x_off = 11 if is_three else 13
            rng_right_pad = 8 if is_three else 10

            if len(visible_series) == 1:
                boxes = [(12, 41, width - 12, 125)]
            elif len(visible_series) == 2:
                mid_gap = 12
                half_w = (width - 24 - mid_gap) // 2
                boxes = [
                    (12, 41, 12 + half_w, 125),
                    (12 + half_w + mid_gap, 41, width - 12, 125),
                ]
            else:
                gap = 8
                col_w = (width - 24 - gap * 2) // 3
                boxes = [
                    (12, 41, 12 + col_w, 125),
                    (12 + col_w + gap, 41, 12 + col_w * 2 + gap, 125),
                    (12 + (col_w + gap) * 2, 41, width - 12, 125),
                ]

            for idx, (s, (x0, y0, x1, y1)) in enumerate(zip(visible_series, boxes)):
                scol = resolve_chart_series_color(s.color, pal, idx, len(visible_series))
                draw.rounded_rectangle(
                    (x0, y0, x1, y1),
                    radius=10,
                    fill=card_bg_rgb + (255,),
                    outline=border_rgb + (255,),
                    width=1,
                )
                draw.rounded_rectangle((x0 + 2, y0 + 10, x0 + 6, y1 - 10), radius=2, fill=scol + (255,))
                lbl_text = s.label[:14]
                lbl_w, _ = text_size(draw, lbl_text, f_lbl)
                draw_text_exact(draw, x0 + lbl_x_off, y0 + 18, lbl_text, f_lbl, scol + (255,), anchor="lm")

                if s.points:
                    vals = [v for _, v in s.points]
                    cur_v = vals[-1]
                    hi_v = max(vals)
                    lo_v = min(vals)
                    fmt = (lambda v, d=s.decimals: f"{round(v):.0f}" if d <= 0 else f"{v:.{d}f}")
                    cur_str = fmt(cur_v)
                    rng_txt = f"{fmt(lo_v)}–{fmt(hi_v)}"
                else:
                    cur_str = "--"
                    rng_txt = "--"

                rng_font = f_rng
                rng_w, _ = text_size(draw, rng_txt, rng_font)
                max_rng_w = (x1 - rng_right_pad) - (x0 + lbl_x_off + lbl_w + 6)
                if is_three and rng_w > max_rng_w:
                    rng_font = get_font(11, weight="medium")
                    rng_w, _ = text_size(draw, rng_txt, rng_font)
                if not is_three or rng_w <= max_rng_w:
                    draw_text_exact(
                        draw,
                        x1 - rng_right_pad,
                        y0 + 18,
                        rng_txt,
                        rng_font,
                        muted_rgb + (255,),
                        anchor="rm",
                    )

                avail_w = (x1 - rng_right_pad) - (x0 + val_x_off)
                sub_text = (s.sub_text or "").strip()
                if sub_text:
                    f_sub = get_font(15 if is_three else 18, bold=True)
                    sub_w, _ = text_size(draw, sub_text, f_sub)
                    draw_text_exact(
                        draw,
                        x1 - rng_right_pad,
                        y1 - 13,
                        sub_text,
                        f_sub,
                        muted_rgb + (255,),
                        anchor="rb",
                    )
                    avail_w = max(40, (x1 - rng_right_pad - sub_w - 6) - (x0 + val_x_off))

                f_val, f_unit, vw = self._fit_kpi_value_font(
                    draw, cur_str, s.unit, max_w=avail_w, start_size=val_start, min_size=val_min
                )
                draw_text_exact(draw, x0 + val_x_off, y1 - 11, cur_str, f_val, primary_rgb + (255,), anchor="lb")
                if s.unit:
                    draw_text_exact(
                        draw, x0 + val_x_off + vw + 3, y1 - 14, s.unit, f_unit, scol + (255,), anchor="lb"
                    )

        chart_top = 131 if visible_series else 41
        chart_box = (12, chart_top, width - 12, height - 8)
        draw.rounded_rectangle(
            chart_box,
            radius=10,
            fill=card_bg_rgb + (255,),
            outline=border_rgb + (255,),
            width=1,
        )
        draw_dual_axis_time_chart(
            draw,
            chart_box,
            visible_series,
            overlay.start_ts,
            overlay.end_ts,
            theme,
            canvas=canvas,
            palette=pal,
            card_bg=card_bg_rgb,
            border_color=axis_border_rgb,
            guide_color=guide_rgb,
            x_tick_color=xtick_rgb,
            line_width=4,
            dot_radius=5,
            y_tick_size=16,
            x_tick_size=15,
        )

        return canvas.convert("RGB")

    # ------------------------------------------------------------------
    # Companion default pages: desk_home (A), event_feed (B), now_playing (C)
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_float_safe(raw: str) -> float | None:
        cleaned = str(raw or "").strip().replace("%", "").replace("°C", "").replace("°", "")
        if cleaned in ("", "--", "unavailable", "unknown", "none"):
            return None
        try:
            return float(cleaned)
        except ValueError:
            return None

    def _collect_active_alerts(self, state: AppState) -> list[tuple[str, str, str]]:
        """Collect active appliances and threshold alerts as (label, kind, dot_hex)."""
        theme = self._theme
        alerts: list[tuple[str, str, str]] = []

        washer = state.get_sensor_str("washer_left", "--").strip()
        if washer not in ("--", "", "待机", "0", "0:00", "unavailable", "unknown"):
            alerts.append((f"洗衣{washer}", "info", theme.accent))

        if state.get_sensor_str("rack_fan", "").strip().lower() == "on":
            alerts.append(("弱扇", "ok", theme.ok))
        if state.get_sensor_str("soup_cooker", "").strip().lower() == "on":
            alerts.append(("煲", "warn", theme.warn))

        for b_key, short_name in (("blanket_main", "主毯"), ("blanket_plug", "子毯")):
            if state.get_sensor_str(b_key, "").strip().lower() == "on":
                alerts.append((short_name, "warn", theme.warn))

        if state.get_sensor_str("door_plug", "").strip().lower() == "on":
            power_txt = _format_power_w(state.get_sensor_str("door_power", ""))
            alerts.append((f"门外{power_txt}" if power_txt else "门外", "info", theme.accent))

        dry_hum = self._parse_float_safe(state.get_sensor_str("drybox_hum", ""))
        if dry_hum is not None and dry_hum > 60.0:
            alerts.append(("干燥箱湿", "warn", theme.warn))

        rack_temp = self._parse_float_safe(state.get_sensor_str("rack_temp", ""))
        if rack_temp is not None and rack_temp > 35.0:
            alerts.append(("弱电高温", "danger", theme.danger))

        r3d_temp = self._parse_float_safe(state.get_sensor_str("r3d_temp", ""))
        if r3d_temp is not None and r3d_temp > 65.0:
            alerts.append(("R3D高温", "danger", theme.danger))

        pi_temp = self._parse_float_safe(state.get_sensor_str("pi_temp", ""))
        if pi_temp is not None and pi_temp > 70.0:
            alerts.append(("树莓高温", "danger", theme.danger))

        return alerts

    def _draw_status_pill(
        self,
        draw: ImageDraw.ImageDraw,
        x: int,
        y: int,
        text: str,
        kind: str = "info",
        dot_hex: str | None = None,
        font_size: int = 13,
        pad_x: int = 10,
        height: int = 28,
    ) -> int:
        theme = self._theme
        palette_map = {
            "info": (theme.info_bg, "#E0F2FE", "#0284C7", theme.accent),
            "warn": (theme.warn_bg, "#FEF3C7", "#D97706", theme.warn),
            "danger": (theme.danger_bg, "#FEE2E2", theme.danger_solid, theme.danger),
            "ok": (theme.ok_bg, "#A7F3D0", "#059669", theme.ok),
            "muted": ("#171F30", "#CBD5E1", "#334155", theme.text_muted),
        }
        if not theme.classic:
            palette_map = {
                "info": (theme.info_bg, theme.accent, "#0284C7", theme.accent),
                "warn": (theme.warn_bg, theme.warn, "#D97706", theme.warn),
                "danger": (theme.danger_bg, theme.danger, theme.danger_solid, theme.danger),
                "ok": (theme.ok_bg, theme.ok, "#059669", theme.ok),
                "muted": (theme.card_hi, theme.text_secondary, theme.card_border, theme.text_muted),
            }
        bg_hex, fg_hex, border_hex, default_dot = palette_map.get(kind, palette_map["info"])
        dot_col = dot_hex or default_dot
        font = get_font(font_size, bold=True)
        tw, _ = text_size(draw, text, font)
        dot_space = 12 if dot_col else 0
        pw = tw + pad_x * 2 + dot_space
        draw.rounded_rectangle(
            (x, y, x + pw, y + height),
            radius=6,
            fill=parse_color(bg_hex),
            outline=parse_color(border_hex),
            width=1,
        )
        tx = x + pad_x
        if dot_col:
            cy = y + height // 2
            draw.ellipse((tx, cy - 3, tx + 6, cy + 3), fill=parse_color(dot_col))
            tx += dot_space
        draw_text_exact(draw, tx, y + height / 2, text, font, parse_color(fg_hex), anchor="lm")
        return pw

    @staticmethod
    def _draw_inline_cue_right(
        draw: ImageDraw.ImageDraw,
        right_x: int,
        center_y: float,
        text: str,
        text_hex: str,
        dot_hex: str | None = None,
        font_size: int = 12,
        bold: bool = True,
    ) -> int:
        font = get_font(font_size, bold=bold)
        tw, _ = text_size(draw, text, font)
        draw_text_exact(draw, right_x, center_y, text, font, parse_color(text_hex), anchor="rm")
        if dot_hex is not None:
            dot_cx = right_x - tw - 8.0
            draw.ellipse(
                (dot_cx - 3.0, center_y - 3.0, dot_cx + 3.0, center_y + 3.0),
                fill=parse_color(dot_hex),
            )
            return int(round(tw)) + 11
        return int(round(tw))

    def _resolve_now_playing_right_cue(
        self, page: PageConfig, state: AppState
    ) -> tuple[str, str, str | None] | None:
        theme = self._theme
        agy_auto_mode = bool(self.config.ai_hud.enabled and self.config.ai_hud.auto_switch)
        codex_auto_mode = bool(
            self.config.codex_hud.enabled
            and self.config.ai_hud.auto_switch
            and self.config.codex_hud.auto_switch
        )
        dsh_auto_mode = bool(
            self.config.dsh_hud.enabled
            and self.config.ai_hud.auto_switch
            and self.config.dsh_hud.auto_switch
        )
        any_auto_mode = agy_auto_mode or codex_auto_mode or dsh_auto_mode
        any_running = (
            (agy_auto_mode and state.get_ai_context().status == "running")
            or (codex_auto_mode and state.get_codex_context().status == "running")
            or (dsh_auto_mode and state.get_dsh_context().status == "running")
        )
        if page.type == "now_playing":
            return ("AI", "#94A3B8", theme.ok) if (any_auto_mode and any_running) else None
        return None

    def _resolve_desk_home_status_suffix(
        self, page: PageConfig, state: AppState
    ) -> tuple[str, str | None] | None:
        agy_auto_mode = bool(self.config.ai_hud.enabled and self.config.ai_hud.auto_switch)
        codex_auto_mode = bool(
            self.config.codex_hud.enabled
            and self.config.ai_hud.auto_switch
            and self.config.codex_hud.auto_switch
        )
        dsh_auto_mode = bool(
            self.config.dsh_hud.enabled
            and self.config.ai_hud.auto_switch
            and self.config.dsh_hud.auto_switch
        )
        any_auto_mode = agy_auto_mode or codex_auto_mode or dsh_auto_mode
        any_running = (
            (agy_auto_mode and state.get_ai_context().status == "running")
            or (codex_auto_mode and state.get_codex_context().status == "running")
            or (dsh_auto_mode and state.get_dsh_context().status == "running")
        )
        if state.return_snapshot is not None and state.return_target_page_id == page.id:
            return ("临时查看", self._theme.ok if (any_auto_mode and any_running) else None)
        return None

    @staticmethod
    def _format_mmss(sec: float) -> str:
        if not math.isfinite(sec):
            return "--:--"
        total = max(0, int(round(sec)))
        return f"{total // 60:02d}:{total % 60:02d}"

    def _weather_summary_lines(self, state: AppState, page: PageConfig) -> tuple[str, str, str, str]:
        w_desc = state.get_sensor_str(page.weather.desc_key, "--")
        w_temp = state.get_sensor_str(page.weather.temp_key, "--")
        w_hum = state.get_sensor_str("weather_hum", "--")
        days = state.get_weather_forecast()

        def _rng_str(day) -> str:
            if day.temp_low is not None and day.temp_high is not None:
                return f"{day.temp_low:.0f}°~{day.temp_high:.0f}°"
            if day.temp_high is not None:
                return f"{day.temp_high:.0f}°"
            return "--"

        today_str = f"今日 {_rng_str(days[0])} · 湿度 {w_hum}%" if days else f"室外湿度 {w_hum}%"
        tomorrow_str = (
            f"明天 {days[1].condition} {_rng_str(days[1])}"
            if len(days) > 1
            else f"{w_desc} · 实时 {w_temp}°"
        )
        return w_temp, w_desc, today_str, tomorrow_str

    def _draw_env_zone_columns(
        self,
        draw: ImageDraw.ImageDraw,
        zones: list[tuple[str, str, str | None] | tuple[str, str, str | None, tuple[int, int, int] | None]],
        x0: float,
        x1: float,
        theme,
    ) -> None:
        if not zones or x1 <= x0:
            return
        col_w = (x1 - x0) / len(zones)
        if col_w >= 96:
            f_col_lbl = get_font(16, bold=True)
            f_dry_val = get_font(26, bold=True)
            f_wine_t = get_font(21, bold=True)
            f_wine_h = get_font(15, bold=True)
            gap = 3
        else:
            f_col_lbl = get_font(15, bold=True) if col_w >= 70 else get_font(14, bold=True)
            f_dry_val = get_font(22, bold=True)
            f_wine_t = get_font(22, bold=True)
            f_wine_h = get_font(14, bold=True)
            gap = 2

        for idx, item in enumerate(zones):
            lbl, primary_v, hum_v = item[0], item[1], item[2]
            explicit_col = item[3] if len(item) >= 4 else None
            if idx > 0:
                dx = int(round(x0 + idx * col_w))
                draw.line((dx, 236, dx, 300), fill=parse_color(theme.card_border), width=1)
            cx_col = x0 + (idx + 0.5) * col_w
            lbl_pad = 8 if col_w >= 96 else 6
            lbl_fit = _truncate_text_to_width(draw, lbl, f_col_lbl, max(12.0, col_w - lbl_pad))
            draw_centered_text(draw, cx_col, 246, lbl_fit, f_col_lbl, parse_color(theme.text_muted))
            if hum_v is None:
                if explicit_col is not None:
                    val_col = explicit_col
                else:
                    val_col = parse_color(theme.accent) if primary_v.endswith("%") else parse_color(theme.text_primary)
                val_font = f_dry_val
                if text_size(draw, primary_v, val_font)[0] > col_w - 6:
                    val_font = get_font(20, bold=True)
                    if text_size(draw, primary_v, val_font)[0] > col_w - 6:
                        val_font = get_font(18, bold=True)
                if not theme.classic:
                    primary_v = _truncate_text_to_width(draw, primary_v, val_font, col_w - 6)
                draw_centered_text(draw, cx_col, 282, primary_v, val_font, val_col)
            else:
                t_str = f"{primary_v}°" if primary_v != "--" else "--"
                h_str = f"{hum_v}%" if hum_v != "--" else "--"
                ft, fh, cur_gap = f_wine_t, f_wine_h, gap
                tw_t, _ = text_size(draw, t_str, ft)
                tw_h, _ = text_size(draw, h_str, fh)
                if tw_t + cur_gap + tw_h > col_w - 6:
                    ft = get_font(18, bold=True)
                    fh = get_font(13, bold=True)
                    cur_gap = 2
                    tw_t, _ = text_size(draw, t_str, ft)
                    tw_h, _ = text_size(draw, h_str, fh)
                total_w = tw_t + cur_gap + tw_h
                sx = cx_col - total_w / 2.0
                draw_text_exact(draw, sx, 294, t_str, ft, parse_color(theme.text_primary), anchor="lb")
                draw_text_exact(draw, sx + tw_t + cur_gap, 293, h_str, fh, parse_color(theme.accent), anchor="lb")

    def _render_desk_home_page(
        self,
        page: PageConfig,
        state: AppState,
        dt: datetime,
        width: int,
        height: int,
    ) -> Image.Image:
        theme = self._theme
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        # Keep the sky independent of ticks, alerts and sensor changes.
        left_x1, upper_y1 = 278, 216
        draw_card(draw, (10, 10, left_x1, upper_y1), theme)
        w_temp, w_desc, _, _ = self._weather_summary_lines(state, page)
        if not theme.classic:
            raining = "雨" in w_desc or "rain" in w_desc.lower()
            if dt.hour < 6 or dt.hour >= 19:
                scene = 2
            elif raining:
                scene = 3
            elif "晴" in w_desc or w_desc.lower() in {"sunny", "clear"}:
                scene = 0
            else:
                scene = 1
            img.paste(window_scene(scene, self.appearance == "dark", scene == 2 and raining), (12, 12))
        cx_left = (10 + left_x1) / 2
        if theme.classic:
            hhmm = dt.strftime("%H:%M")
            f_clk = get_font(100, bold=True)
            if text_size(draw, hhmm, f_clk)[0] > (left_x1 - 10) - 16:
                f_clk = get_font(92, bold=True)
            draw_centered_text(draw, cx_left, 88, hhmm, f_clk, parse_color(theme.text_primary))
        else:
            _draw_clock(draw, cx_left, 141, dt, 76, theme.text_primary)
        weekday_zh = _WEEKDAYS_ZH[dt.weekday()]
        draw_centered_text(
            draw,
            cx_left,
            170 if theme.classic else 181,
            f"{dt.month}月{dt.day}日  星期{weekday_zh[-1]}",
            get_font(20 if theme.classic else 17, bold=True),
            parse_color(theme.text_secondary),
        )
        motion_time = state.get_sensor_str("door_motion_time", "").strip()
        motion_txt = f"门前 {motion_time}" if (motion_time and motion_time != "--") else ""
        suffix = self._resolve_desk_home_status_suffix(page, state)
        f_cap = get_font(13, bold=False)
        if not theme.classic:
            motion_txt = _truncate_text_to_width(draw, motion_txt, f_cap, 150 if suffix else 242)
        caption_y = 198 if theme.classic else 201
        if suffix is None:
            if motion_txt:
                draw_centered_text(draw, cx_left, caption_y, motion_txt, f_cap, parse_color(theme.text_muted))
        else:
            tag_label, dot_hex = suffix
            caption = f"{motion_txt} · {tag_label}" if motion_txt else tag_label
            if dot_hex is None:
                draw_centered_text(draw, cx_left, caption_y, caption, f_cap, parse_color(theme.text_muted))
            else:
                cw, _ = text_size(draw, caption, f_cap)
                start_x = cx_left - (cw + 11.0) / 2.0
                draw_text_exact(draw, start_x, caption_y, caption, f_cap, parse_color(theme.text_muted), anchor="lm")
                dot_cx = start_x + cw + 8.0
                draw.ellipse((dot_cx - 3.0, caption_y - 3, dot_cx + 3.0, caption_y + 3), fill=parse_color(dot_hex))
        if not state.ha_connected:
            draw.rounded_rectangle((18, 18, 76, 36), radius=5, fill=parse_color(theme.warn if theme.classic else "#FFC568"))
            draw_centered_text(draw, 47, 27, "OFFLINE", get_font(11, bold=True), (15, 23, 42))

        # Upper right: large current weather + spacious 3-day HA forecast
        right_x0 = 286
        draw_card(draw, (right_x0, 10, width - 10, upper_y1), theme, top_accent_color=parse_color(theme.accent))
        w_hum = state.get_sensor_str("weather_hum", "--")
        temp_label = f"{w_temp}°" if w_temp != "--" else "--"
        if theme.classic:
            f_cur_temp = get_font(38, bold=True)
        else:
            f_cur_temp = get_font(36, bold=True)
            if text_size(draw, temp_label, f_cur_temp)[0] > 104:
                f_cur_temp = get_font(27, bold=True)
            temp_label = _truncate_text_to_width(draw, temp_label, f_cur_temp, 104)
        tw_cur, _ = text_size(draw, temp_label, f_cur_temp)
        draw_text_exact(
            draw,
            right_x0 + 12,
            26,
            temp_label,
            f_cur_temp,
            parse_color(theme.text_primary),
            anchor="lt",
        )
        f_desc = get_font(20 if theme.classic else 17, bold=True)
        max_desc_w = max(36.0, float((width - 20) - (right_x0 + 12 + tw_cur + 6)))
        desc_fit = _truncate_text_to_width(draw, w_desc, f_desc, max_desc_w)
        draw_text_exact(
            draw,
            width - 20,
            28,
            desc_fit,
            f_desc,
            parse_color(theme.accent),
            anchor="rt",
        )
        days = state.get_weather_forecast()
        today_rng = (
            f"{days[0].temp_low:.0f}° ~ {days[0].temp_high:.0f}°"
            if days and days[0].temp_low is not None and days[0].temp_high is not None
            else f"湿度 {w_hum}%"
        )
        draw_text_exact(
            draw,
            width - 20,
            56 if theme.classic else 63,
            today_rng if theme.classic else _truncate_text_to_width(draw, today_rng, get_font(14), 158),
            get_font(14, bold=False),
            parse_color(theme.text_muted),
            anchor="rt",
        )
        draw.line((right_x0 + 12, 84, width - 20, 84), fill=parse_color(theme.card_border), width=1)

        if days:
            fy = 104
            f_day = get_font(16, bold=True)
            f_cond = get_font(16, bold=True)
            f_rng = get_font(15, bold=True)
            for d in days[:3]:
                cond_col = theme.accent if "雨" in d.condition or "雪" in d.condition else theme.text_secondary
                rng_txt = (
                    f"{d.temp_low:.0f}/{d.temp_high:.0f}°"
                    if d.temp_low is not None and d.temp_high is not None
                    else "--"
                )
                if theme.classic:
                    draw_text_exact(draw, right_x0 + 12, fy, d.label, f_day, parse_color(theme.text_primary), anchor="lm")
                    draw_text_exact(draw, right_x0 + 54, fy, d.condition[:3], f_cond, parse_color(cond_col), anchor="lm")
                    draw_text_exact(draw, width - 20, fy, rng_txt, f_rng, parse_color(theme.text_muted), anchor="rm")
                else:
                    label = _truncate_text_to_width(draw, d.label.replace("星期", "周"), f_day, 39)
                    cond = _truncate_text_to_width(draw, d.condition[:3], f_cond, 49)
                    rng = _truncate_text_to_width(draw, rng_txt, f_rng, 68)
                    draw_text_exact(draw, right_x0 + 12, fy, label, f_day, parse_color(theme.text_primary), anchor="lm")
                    draw_text_exact(draw, right_x0 + 54, fy, cond, f_cond, parse_color(cond_col), anchor="lm")
                    draw_text_exact(draw, width - 20, fy, rng, f_rng, parse_color(theme.text_muted), anchor="rm")
                fy += 38
        else:
            draw_centered_text(
                draw,
                (right_x0 + width - 10) / 2,
                148,
                "等待预报同步…",
                get_font(14, bold=False),
                parse_color(theme.text_muted),
            )

        # Bottom smart bar: large alert pills + backfill when active; 4-col drybox hum + wine_mid temp + host CPU + host MEM when idle
        alerts = self._collect_active_alerts(state)
        bar_accent = parse_color(alerts[0][2]) if alerts else parse_color(theme.accent)
        draw_card(draw, (10, 224, width - 10, height - 8), theme, accent_color=bar_accent)

        dry_val = state.get_sensor_str("drybox_hum", "--")
        dry_txt = f"{dry_val}%" if dry_val != "--" else "--"
        wm = state.get_sensor_str("wine_mid_temp", "--")
        wine_txt = f"{wm}°" if wm != "--" else "--"
        wine_lbl = state.get_sensor_label("wine_mid_temp", "酒柜")
        cpu_pct = float(state.system.cpu_percent)
        mem_pct = float(state.system.mem_percent)
        cpu_txt = f"{cpu_pct:.0f}%"
        mem_txt = f"{mem_pct:.0f}%"
        cpu_col = _metric_color(cpu_pct, theme)
        mem_col = _metric_color(mem_pct, theme)

        if alerts:
            cx = 22
            right_limit = width - 18
            min_pill_w = 104
            pill_font_sz = 16
            est_font = get_font(pill_font_sz, bold=True)
            drawn_alerts = 0
            for idx, (text_val, kind, dot_hex) in enumerate(alerts):
                remaining_w = right_limit - cx
                if idx > 0 and remaining_w < min_pill_w:
                    break
                max_pill_text_w = max(44.0, float(remaining_w - 36))
                display_txt = _truncate_text_to_width(draw, text_val, est_font, max_pill_text_w)
                used_w = self._draw_status_pill(
                    draw, cx, 246, display_txt, kind=kind, dot_hex=dot_hex, font_size=pill_font_sz, pad_x=12, height=44
                )
                cx += used_w + 10
                drawn_alerts += 1

            if drawn_alerts == len(alerts):
                col_x1 = width - 14
                backfill_x0 = cx
                rem_w = col_x1 - backfill_x0
                min_zone_w = 62
                dry_num = self._parse_float_safe(dry_val)
                dry_alerting = dry_num is not None and dry_num > 60.0
                compact_dry = f"{dry_num:.0f}%" if dry_num is not None else dry_txt
                candidates: list[tuple[str, str, str, tuple[int, int, int]]] = [
                    ("drybox_hum", state.get_sensor_label("drybox_hum", "干燥箱"), compact_dry, parse_color(theme.accent)),
                    ("wine_mid_temp", wine_lbl, wine_txt, parse_color(theme.accent)),
                    ("host_cpu", "CPU", cpu_txt, cpu_col),
                    ("host_mem", "内存", mem_txt, mem_col),
                ]
                if dry_alerting:
                    candidates = [c for c in candidates if c[0] != "drybox_hum"]
                n_fit = min(len(candidates), int(rem_w // min_zone_w))
                if n_fit > 0:
                    div_x = int(round(backfill_x0 - 4))
                    draw.line((div_x, 236, div_x, 300), fill=parse_color(theme.card_border), width=1)
                    self._draw_env_zone_columns(
                        draw,
                        [(lbl, pv, None, col) for _, lbl, pv, col in candidates[:n_fit]],
                        backfill_x0,
                        col_x1,
                        theme,
                    )
        else:
            zones = [
                (state.get_sensor_label("drybox_hum", "干燥箱"), dry_txt, None, parse_color(theme.accent)),
                (wine_lbl, wine_txt, None, parse_color(theme.accent)),
                ("CPU", cpu_txt, None, cpu_col),
                ("内存", mem_txt, None, mem_col),
            ]
            self._draw_env_zone_columns(draw, zones, 18, width - 14, theme)

        return img

    def _render_event_feed_page(
        self,
        page: PageConfig,
        state: AppState,
        dt: datetime,
        width: int,
        height: int,
    ) -> Image.Image:
        theme = self._theme
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        # Option 4: top-left clock/weather + top-right latest hero event + bottom 3-item timeline
        draw_card(draw, (10, 10, 186, 146), theme)
        if theme.classic:
            draw_centered_text(draw, 98, 52, dt.strftime("%H:%M"), get_font(54, bold=True), parse_color(theme.text_primary))
        else:
            _draw_clock(draw, 98, 57, dt, 51, theme.text_primary)
        draw_centered_text(
            draw,
            98,
            94,
            f"{dt.month}月{dt.day}日  {_WEEKDAYS_ZH[dt.weekday()]}",
            get_font(16, bold=True),
            parse_color(theme.text_secondary),
        )
        w_temp, w_desc, _, _ = self._weather_summary_lines(state, page)
        wx_str = f"{w_temp}°  {w_desc}" if w_temp != "--" else w_desc
        f_wx = get_font(19, bold=True)
        wx_fit = _truncate_text_to_width(draw, wx_str, f_wx, 162.0)
        draw_centered_text(draw, 98, 124, wx_fit, f_wx, parse_color(theme.accent))
        if not state.ha_connected:
            draw.rounded_rectangle((16, 16, 74, 34), radius=5, fill=parse_color(theme.warn if theme.classic else "#FFC568"))
            draw_centered_text(draw, 45, 25, "OFFLINE", get_font(11, bold=True), (15, 23, 42))

        events = state.get_recent_events(limit=4)
        level_colors = {
            "warn": theme.warn,
            **({} if theme.classic else {"danger": theme.danger, "alert": theme.danger, "error": theme.danger}),
            "info": theme.accent,
            "ok": theme.ok,
            "muted": theme.text_muted,
        }

        if events:
            ev0 = events[0]
            col0 = parse_color(level_colors.get(ev0.level, theme.accent))
            ts0 = datetime.fromtimestamp(ev0.timestamp).astimezone().strftime("%H:%M")
            draw_card(draw, (194, 10, width - 10, 146), theme, accent_color=col0)
            draw_text_exact(draw, 212, 24, f"最新动态 · {ts0}", get_font(15, bold=True), col0, anchor="lt")
            max_hero_w = float((width - 24) - 212)
            if " · " in ev0.title:
                head, action = ev0.title.split(" · ", 1)
                f_head = get_font(21, bold=True)
                f_act = get_font(19, bold=True)
                draw_text_exact(
                    draw,
                    212,
                    52,
                    _truncate_text_to_width(draw, head, f_head, max_hero_w),
                    f_head,
                    parse_color(theme.text_primary),
                    anchor="lt",
                )
                draw_text_exact(
                    draw,
                    212,
                    80,
                    _truncate_text_to_width(draw, action, f_act, max_hero_w),
                    f_act,
                    parse_color("#E2E8F0" if theme.classic else theme.text_secondary),
                    anchor="lt",
                )
            else:
                f_hero = get_font(20, bold=True)
                hero_lines = wrap_text(draw, ev0.title, f_hero, max_width=max_hero_w, max_lines=5 if theme.classic else 2)[:2]
                hy = 52
                for ln in hero_lines:
                    draw_text_exact(draw, 212, hy, ln, f_hero, parse_color(theme.text_primary), anchor="lt")
                    hy += 26
            det0 = ev0.detail or "状态变更已记录"
            f_det = get_font(14, bold=False)
            draw_text_exact(
                draw,
                212,
                116,
                _truncate_text_to_width(draw, det0, f_det, max_hero_w),
                f_det,
                parse_color(theme.text_muted),
                anchor="lt",
            )
        else:
            draw_card(draw, (194, 10, width - 10, 146), theme, top_accent_color=parse_color(theme.accent))
            cx_hero = (194 + width - 10) / 2
            draw_centered_text(draw, cx_hero, 66, "暂无近期动态", get_font(18, bold=True), parse_color(theme.text_muted))
            draw_centered_text(draw, cx_hero, 98, "门前/家电动作会显示在此", get_font(13, bold=False), parse_color(theme.subdued))

        draw_card(draw, (10, 154, width - 10, height - 10), theme)
        if len(events) > 1:
            ey = 180
            f_ts = get_font(18, bold=True)
            f_tit = get_font(19, bold=True)
            max_row_w = float((width - 24) - 108)
            for idx, ev in enumerate(events[1:4]):
                col_rgb = parse_color(level_colors.get(ev.level, theme.accent))
                ts_str = datetime.fromtimestamp(ev.timestamp).astimezone().strftime("%H:%M")
                if idx > 0:
                    draw.line((24, ey - 25, width - 24, ey - 25), fill=parse_color(theme.divider), width=1)
                draw.ellipse((24, ey - 5, 34, ey + 5), fill=col_rgb)
                draw_text_exact(draw, 44, ey, ts_str, f_ts, col_rgb, anchor="lm")
                draw_text_exact(
                    draw,
                    108,
                    ey,
                    _truncate_text_to_width(draw, ev.title, f_tit, max_row_w),
                    f_tit,
                    parse_color(theme.text_primary),
                    anchor="lm",
                )
                ey += 50
        else:
            draw_centered_text(draw, width / 2, 232, "更多动态将按时间线排列在此", get_font(15, bold=False), parse_color(theme.subdued))

        return img

    def _render_now_playing_page(
        self,
        page: PageConfig,
        state: AppState,
        dt: datetime,
        width: int,
        height: int,
    ) -> Image.Image:
        theme = self._theme
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        media = state.get_media()

        # Option 1: top large clock + weather bar, bottom 164px cover + large track info
        draw_card(draw, (10, 10, width - 10, 96), theme)
        if theme.classic:
            draw_text_exact(
                draw,
                24,
                53,
                dt.strftime("%H:%M"),
                get_font(64, bold=True),
                parse_color(theme.text_primary),
                anchor="lm",
            )
        else:
            _draw_clock(draw, 106, 53, dt, 62, theme.text_primary)
        draw_text_exact(
            draw,
            206,
            40,
            f"{dt.month}月{dt.day}日",
            get_font(18, bold=True),
            parse_color(theme.text_secondary),
            anchor="lm",
        )
        draw_text_exact(
            draw,
            206,
            66,
            f"星期{_WEEKDAYS_ZH[dt.weekday()][-1]}",
            get_font(15, bold=False),
            parse_color(theme.text_muted),
            anchor="lm",
        )
        draw.line((290, 24, 290, 82), fill=parse_color(theme.card_border), width=1)

        w_temp, w_desc, _, _ = self._weather_summary_lines(state, page)
        w_hum = state.get_sensor_str("weather_hum", "--")
        temp_label = f"{w_temp}°" if w_temp != "--" else "--"
        f_cur_temp = get_font(32, bold=True)
        if not theme.classic:
            if text_size(draw, temp_label, f_cur_temp)[0] > 75:
                f_cur_temp = get_font(24, bold=True)
            temp_label = _truncate_text_to_width(draw, temp_label, f_cur_temp, 82)
        tw_cur, _ = text_size(draw, temp_label, f_cur_temp)
        draw_text_exact(draw, 304, 53, temp_label, f_cur_temp, parse_color(theme.text_primary), anchor="lm")
        f_desc = get_font(18, bold=True)
        max_desc_w = max(36.0, float((width - 24) - (304 + tw_cur + 8)))
        draw_text_exact(
            draw,
            width - 24,
            40,
            _truncate_text_to_width(draw, w_desc, f_desc, max_desc_w),
            f_desc,
            parse_color(theme.accent),
            anchor="rm",
        )
        days = state.get_weather_forecast()
        today_rng = (
            f"{days[0].temp_low:.0f}° ~ {days[0].temp_high:.0f}°"
            if days and days[0].temp_low is not None and days[0].temp_high is not None
            else f"湿度 {w_hum}%"
        )
        draw_text_exact(
            draw,
            width - 24,
            65,
            today_rng if theme.classic else _truncate_text_to_width(draw, today_rng, get_font(14), 148 - tw_cur),
            get_font(14, bold=False),
            parse_color(theme.text_muted),
            anchor="rm",
        )

        # Lower Now Playing card
        accent_hex = "#EF4444" if media.is_playing else theme.accent
        draw_card(draw, (10, 104, width - 10, height - 10), theme, accent_color=parse_color(accent_hex))

        is_pinned = page.type == "now_playing"
        right_cue = self._resolve_now_playing_right_cue(page, state)

        if media.title:
            art_box = (26, 126, 190, 290)
            if media.artwork is not None:
                cover = (
                    media.artwork
                    if (media.artwork.size == (164, 164) and media.artwork.mode == "RGB")
                    else ImageOps.fit(media.artwork.convert("RGB"), (164, 164), method=Image.Resampling.LANCZOS)
                )
            else:
                cover = Image.new("RGB", (164, 164), (22, 32, 54))
                cd = ImageDraw.Draw(cover)
                cd.ellipse((20, 20, 144, 144), fill=(15, 23, 42), outline=parse_color(theme.accent), width=4)
                if theme.classic:
                    cd.ellipse((68, 68, 96, 96), fill=parse_color("#EF4444"))
                else:
                    for radius in range(25, 60, 5):
                        cd.ellipse((82-radius, 82-radius, 82+radius, 82+radius), outline="#514249")
                    cd.ellipse((62, 62, 102, 102), fill="#E27142")
                    cd.ellipse((78, 78, 86, 86), fill="#FFF5E6")
            mask = Image.new("L", (164, 164), 0)
            ImageDraw.Draw(mask).rounded_rectangle((0, 0, 163, 163), radius=12, fill=255)
            img.paste(cover, (art_box[0], art_box[1]), mask)
            draw.rounded_rectangle(art_box, radius=12, outline=parse_color("#334155"), width=1)

            dot_col = "#EF4444" if media.is_playing else theme.warn
            src = media.source or "系统媒体"
            tag_text = f"{'正在播放' if media.is_playing else '已暂停'} · {src}"
            tag_col = ("#FCA5A5" if media.is_playing else "#FDE68A") if theme.classic else (theme.danger if media.is_playing else theme.warn)
            max_right_w = float((width - 26) - 208)
            right_reserve = 0.0
            if right_cue is not None:
                c_text, c_hex, c_dot = right_cue
                cue_w = self._draw_inline_cue_right(
                    draw,
                    width - 26,
                    138,
                    c_text,
                    c_hex,
                    dot_hex=c_dot,
                    font_size=12,
                    bold=True,
                )
                right_reserve = float(cue_w + 8)
            f_tag = get_font(15, bold=True)
            draw.ellipse((208, 134, 217, 143), fill=parse_color(dot_col))
            if is_pinned:
                pin_suffix = " · 固定"
                f_pin = get_font(14, bold=False)
                pin_w, _ = text_size(draw, pin_suffix, f_pin)
                fit_tag = _truncate_text_to_width(
                    draw,
                    tag_text,
                    f_tag,
                    max(40.0, max_right_w - 18.0 - right_reserve - pin_w),
                )
                fit_w, _ = text_size(draw, fit_tag, f_tag)
                draw_text_exact(draw, 224, 138, fit_tag, f_tag, parse_color(tag_col), anchor="lm")
                draw_text_exact(draw, 224 + fit_w, 138, pin_suffix, f_pin, parse_color(theme.text_muted), anchor="lm")
            else:
                draw_text_exact(
                    draw,
                    224,
                    138,
                    _truncate_text_to_width(draw, tag_text, f_tag, max(40.0, max_right_w - 18.0 - right_reserve)),
                    f_tag,
                    parse_color(tag_col),
                    anchor="lm",
                )

            f_track = get_font(24, bold=True)
            lines = wrap_text(draw, media.title, f_track, max_width=max_right_w, max_lines=5 if theme.classic else 2)[:2]
            if len(lines) == 2 and len("".join(lines).replace(" ", "")) < len(media.title.replace(" ", "")):
                if theme.classic:
                    lines[1] = lines[1][:-1].rstrip() + "…"
                else:
                    lines[1] = _truncate_text_to_width(draw, lines[1].rstrip() + "…", f_track, max_right_w)
            if len(lines) <= 1:
                if lines:
                    draw_text_exact(draw, 208, 162, lines[0], f_track, parse_color(theme.text_primary), anchor="lt")
                meta_y = 198
            else:
                draw_text_exact(draw, 208, 156, lines[0], f_track, parse_color(theme.text_primary), anchor="lt")
                draw_text_exact(draw, 208, 184, lines[1], f_track, parse_color(theme.text_primary), anchor="lt")
                meta_y = 216

            meta_parts = [p for p in (media.artist, media.album) if p]
            meta_txt = " · ".join(meta_parts) or "桌面媒体"
            f_meta = get_font(17, bold=False)
            draw_text_exact(
                draw,
                208,
                meta_y,
                _truncate_text_to_width(draw, meta_txt, f_meta, max_right_w),
                f_meta,
                parse_color(theme.text_secondary),
                anchor="lt",
            )

            bar_x0, bar_x1, bar_y0, bar_y1 = 208, width - 26, 250, 258
            draw.rounded_rectangle((bar_x0, bar_y0, bar_x1, bar_y1), radius=4, fill=parse_color(theme.track_bg))
            elapsed = media.current_elapsed_sec()
            if media.duration_sec > 0:
                ratio = max(0.0, min(1.0, elapsed / media.duration_sec))
                fill_x1 = max(bar_x0 + 4, bar_x0 + int((bar_x1 - bar_x0) * ratio))
                draw.rounded_rectangle((bar_x0, bar_y0, fill_x1, bar_y1), radius=4, fill=parse_color(dot_col))

            f_mmss = get_font(15, bold=True)
            draw_text_exact(draw, bar_x0, 268, self._format_mmss(elapsed), f_mmss, parse_color(theme.text_muted), anchor="lt")
            dur_txt = self._format_mmss(media.duration_sec) if media.duration_sec > 0 else "--:--"
            draw_text_exact(draw, bar_x1, 268, dur_txt, f_mmss, parse_color(theme.text_muted), anchor="rt")
        else:
            if is_pinned:
                if right_cue is not None:
                    c_text, c_hex, c_dot = right_cue
                    cue_w = self._draw_inline_cue_right(
                        draw,
                        width - 26,
                        138,
                        c_text,
                        c_hex,
                        dot_hex=c_dot,
                        font_size=12,
                        bold=True,
                    )
                    self._draw_inline_cue_right(
                        draw,
                        width - 26 - cue_w - 10,
                        138,
                        "固定",
                        theme.text_muted,
                        font_size=13,
                        bold=False,
                    )
                else:
                    self._draw_inline_cue_right(
                        draw,
                        width - 26,
                        138,
                        "固定",
                        theme.text_muted,
                        font_size=13,
                        bold=False,
                    )
            cx_card = width / 2
            draw.ellipse((214, 132, 266, 184), fill=(22, 32, 54), outline=parse_color(theme.accent), width=3)
            draw.ellipse((233, 151, 247, 165), fill=parse_color(theme.accent))
            draw_centered_text(draw, cx_card, 218, "当前未播放音乐", get_font(20, bold=True), parse_color(theme.text_primary))
            draw_centered_text(
                draw,
                cx_card,
                252,
                "播放系统媒体后自动显示封面与曲目",
                get_font(14, bold=False),
                parse_color(theme.text_muted),
            )

        return img

    @staticmethod
    def _format_tokens_short(tokens: int) -> str:
        n = max(0, int(tokens))
        if n >= 1_000_000:
            return f"{n / 1_000_000:.1f}M"
        if n >= 100_000:
            return f"{n / 1000.0:.0f}K"
        if n >= 1_000:
            return f"{n / 1000.0:.1f}K"
        return str(n)

    @staticmethod
    def _format_elapsed_mmss(ms: float | None) -> str:
        if ms is None or ms < 0:
            return "00:00"
        sec = int(ms // 1000.0)
        return f"{sec // 60:02d}:{sec % 60:02d}"

    @staticmethod
    def _format_duration_short(ms: float | None) -> str:
        if ms is None or ms < 0:
            return ""
        if ms < 1000.0:
            return f"{int(round(ms))}ms"
        if ms < 60_000.0:
            return f"{ms / 1000.0:.1f}s"
        mins = int(ms // 60_000.0)
        secs = int((ms % 60_000.0) // 1000.0)
        return f"{mins}m {secs}s"

    @staticmethod
    def _draw_step_status_icon(
        draw: ImageDraw.ImageDraw,
        cx: float,
        cy: float,
        status: str,
        theme,
        *,
        running_hex: str | None = None,
    ) -> None:
        """Draw crisp vector checkmark/dot icons (PingFang SC lacks U+2713 glyph)."""
        st = (status or "pending").lower()
        if st in ("complete", "done"):
            col = parse_color(theme.subdued)
            draw.line(
                [(cx - 5, cy), (cx - 1, cy + 4), (cx + 6, cy - 4)],
                fill=col,
                width=2,
            )
        elif st == "running":
            col = parse_color(running_hex or theme.accent)
            draw.ellipse((cx - 5, cy - 5, cx + 5, cy + 5), fill=col)
        elif st == "failed":
            col = parse_color(theme.danger)
            draw.line([(cx - 4, cy - 4), (cx + 4, cy + 4)], fill=col, width=2)
            draw.line([(cx + 4, cy - 4), (cx - 4, cy + 4)], fill=col, width=2)
        else:
            col = parse_color("#475569")
            draw.ellipse((cx - 5, cy - 5, cx + 5, cy + 5), outline=col, width=2)

    @staticmethod
    def _select_visible_tasks(tasks: list[AiTaskItem], limit: int = 5) -> list[AiTaskItem]:
        if len(tasks) <= limit:
            return tasks
        active_idx = next(
            (i for i, t in enumerate(tasks) if t.status == "running"),
            next((i for i, t in enumerate(tasks) if t.status != "complete"), len(tasks) - 1),
        )
        start = max(0, min(active_idx - 2, len(tasks) - limit))
        return tasks[start : start + limit]

    def _draw_optional_mini_music_bar(
        self,
        draw: ImageDraw.ImageDraw,
        state: AppState,
        width: int,
        height: int,
    ) -> bool:
        media = state.get_media()
        if not (media.is_playing and media.title):
            return False
        elapsed = media.current_elapsed_sec()
        dur_txt = self._format_mmss(media.duration_sec) if media.duration_sec > 0 else "--:--"
        time_txt = f"{self._format_mmss(elapsed)} / {dur_txt}"
        ratio = (elapsed / media.duration_sec) if media.duration_sec > 0 else 0.0
        draw_mini_music_bar(
            draw,
            self._theme,
            title=media.title,
            artist=media.artist,
            time_txt=time_txt,
            progress_ratio=ratio,
            width=width,
            y0=height - 46,
            y1=height - 10,
            accent_hex=self._theme.media,
            badge_bg_hex=self._theme.media_bg,
        )
        return True

    @staticmethod
    def _draw_mini_check(draw: ImageDraw.ImageDraw, x0: float, cy: float, rgb: tuple[int, int, int]) -> None:
        """Draw a crisp 9x9 vector checkmark inline with KPI labels."""
        draw.line([(x0 + 1, cy + 0.5), (x0 + 3.5, cy + 3.0), (x0 + 8.0, cy - 2.5)], fill=rgb, width=2)

    @staticmethod
    def _draw_kpi_label_with_marker(
        draw: ImageDraw.ImageDraw,
        kx: float,
        cy: float,
        label: str,
        font,
        marker_hex: str,
        label_rgb: tuple[int, int, int],
        *,
        is_check: bool = False,
    ) -> None:
        col = parse_color(marker_hex)
        if is_check:
            PageRenderer._draw_mini_check(draw, kx, cy, col)
            text_x = kx + 12
        else:
            y0 = int(round(cy - 5))
            draw.rounded_rectangle((kx, y0, kx + 2, y0 + 10), radius=1, fill=col)
            text_x = kx + 7
        PageRenderer._draw_aligned_text(draw, text_x, cy, label, font, label_rgb, anchor="lm")

    @staticmethod
    def _is_sparkline_insufficient(values: list[float]) -> bool:
        """Return True when series has fewer than 3 data points."""
        return len(values) < 3

    @staticmethod
    def _is_sparkline_flat(values: list[float], *, flat_threshold: float) -> bool:
        """Return True when >=3 points exist but their absolute span is below flat_threshold."""
        if len(values) < 3:
            return False
        return (max(values) - min(values)) < flat_threshold

    @staticmethod
    def _compute_sparkline_bounds(
        values: list[float],
        *,
        min_span_floor: float = 0.0,
        flat_threshold: float = 0.0,
        flat_half_span: float = 0.0,
    ) -> tuple[float, float]:
        """Compute v1.1 sparkline Y bounds (merged max(0, min-10% span, min*0.8) floor, max+10%, centered flat)."""
        lo_raw = min(values)
        hi_raw = max(values)
        span = hi_raw - lo_raw
        if span <= 0.0 or (flat_threshold > 0.0 and span < flat_threshold):
            mid = (lo_raw + hi_raw) / 2.0
            half = (
                flat_half_span
                if flat_half_span > 0.0
                else max(abs(mid) * 0.10, (min_span_floor / 2.0) if min_span_floor > 0.0 else 1.0)
            )
            if lo_raw >= 0.0 and mid - half < 0.0:
                return (0.0, max(2.0 * mid, 2.0 * half))
            return (mid - half, mid + half)
        pad = span * 0.10
        lo = lo_raw - pad
        if lo_raw >= 0.0:
            lo = max(0.0, lo, lo_raw * 0.8)
        hi = hi_raw + pad
        if min_span_floor > 0.0:
            hi = max(hi, lo + min_span_floor)
        return (lo, hi)

    @staticmethod
    def _format_sparkline_tick(value: float) -> str:
        av = abs(value)
        if av >= 1000.0:
            return f"{value / 1000.0:.1f}K"
        if av >= 100.0:
            return f"{value:.0f}"
        return f"{value:.1f}"

    @staticmethod
    def _auto_scale_history(hist: list[float]) -> tuple[float, float, list[int]]:
        """Auto-fit sparkline Y bounds tightly to context history and detect compaction drops."""
        chart_min, chart_max = PageRenderer._compute_sparkline_bounds(
            hist,
            min_span_floor=1000.0,
            flat_threshold=1000.0,
            flat_half_span=1000.0,
        )
        markers = [i for i in range(1, len(hist)) if hist[i] < hist[i - 1] * 0.72]
        return chart_min, chart_max, markers

    def _render_ai_hud_page(
        self,
        page: PageConfig,
        state: AppState,
        dt: datetime,
        width: int,
        height: int,
        *,
        source: str = "agy",
    ) -> Image.Image:
        """Render AI HUD A1 (context distribution) or A2 (live execution progress) for AGY or Codex."""
        norm_src = (source or "agy").strip().lower()
        ai = state.get_codex_context() if norm_src == "codex" else state.get_ai_context()
        if ai.status == "running":
            if ai.tasks and not ai.tasks_stale:
                return self._render_ai_a2_steps(ai, state, width, height, source=norm_src)
            return self._render_ai_a2_activity(ai, state, width, height, source=norm_src)
        return self._render_ai_a1_context(ai, state, width, height, source=norm_src)

    @staticmethod
    def _draw_inline_pill(
        draw: ImageDraw.ImageDraw,
        x: float,
        cy: float,
        text: str,
        bg_rgb: tuple[int, int, int],
        *,
        font_size: int = 12,
        pad_x: int = 12,
        height: int = 20,
        fg_rgb: tuple[int, int, int] = (13, 17, 28),
        radius: int = 6,
    ) -> int:
        f_pill = get_font(font_size, bold=True)
        tw, _ = text_size(draw, text, f_pill)
        w = int(tw + pad_x * 2)
        y0 = cy - height / 2
        y1 = cy + height / 2
        draw.rounded_rectangle((x, y0, x + w, y1), radius=radius, fill=bg_rgb)
        draw_centered_text(draw, x + w / 2, cy, text, f_pill, fg_rgb)
        return w

    def _render_ai_a1_context(
        self,
        ai: AiContextState,
        state: AppState,
        width: int,
        height: int,
        *,
        source: str = "agy",
    ) -> Image.Image:
        theme = self._theme
        norm_src = (source or ai.source or "agy").strip().lower()
        badge_txt_src, brand_hex, default_name = self._ai_brand(norm_src)
        collector_ok = state.codex_collector_ok if norm_src == "codex" else state.ai_collector_ok
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        show_music = self._draw_optional_mini_music_bar(draw, state, width, height)
        bottom_y = height - 54 if show_music else height - 10

        if not ai.conversation_id and ai.used_tokens <= 0 and not ai.categories:
            draw_card(draw, (10, 10, width - 10, bottom_y), theme, top_accent_color=parse_color(brand_hex))
            cy_mid = (10 + bottom_y) / 2
            draw_centered_text(
                draw,
                width / 2,
                cy_mid - 16,
                f"等待 {default_name} 活跃会话",
                get_font(22, bold=True),
                parse_color(theme.text_primary),
            )
            draw_centered_text(
                draw,
                width / 2,
                cy_mid + 18,
                "0 Token 本地采集已就绪，发起对话后自动展示",
                get_font(15, bold=False),
                parse_color(theme.text_secondary),
            )
            return img

        ctx_cfg = self.config.codex_hud if norm_src == "codex" else self.config.ai_hud
        ctx_warn_th = float(ctx_cfg.context_warn_threshold)
        cache_warn_th = float(ctx_cfg.cache_warn_threshold)
        narrow = width < 430
        is_ctx_warn = ai.used_percent is not None and ai.used_percent >= ctx_warn_th
        cache_drop = (
            ai.latest_cache_hit_percent is not None
            and ai.latest_cache_hit_percent < cache_warn_th
            and ai.used_tokens > 20_000
            and ai.request_count >= 2
            and ai.cache_hit_percent is not None
            and ai.cache_hit_percent >= cache_warn_th
        )

        # Upper Hero Card (4-KPI cockpit aligned with DSH D2)
        upper_y1 = 170 if narrow else 118
        if not collector_ok or cache_drop:
            hero_accent = parse_color(theme.danger)
        elif is_ctx_warn:
            hero_accent = parse_color(theme.warn)
        else:
            hero_accent = parse_color(brand_hex)
        draw_card(draw, (10, 10, width - 10, upper_y1), theme, top_accent_color=hero_accent)

        used_str = self._format_tokens_short(ai.used_tokens)
        max_str = self._format_tokens_short(ai.max_tokens) if ai.max_tokens > 0 else "--"
        if ai.turn_count > 0 and ai.step_count > 0:
            right_top = f"{ai.turn_count} 轮 · {ai.step_count} 步"
        elif ai.turn_count > 0 and ai.request_count > 0:
            right_top = f"{ai.turn_count} 轮 · {ai.request_count} 请求"
        elif ai.turn_count > 0:
            right_top = f"{ai.turn_count} 轮"
        elif ai.max_tokens > 0:
            right_top = f"{used_str} / {max_str}"
        else:
            right_top = used_str

        status_pill: tuple[str, str] | None = None
        status_pill_solid = False
        status_pill_bg_hex: str | None = None
        if not collector_ok:
            status_pill = ("采集中断", theme.danger_solid)
            status_pill_solid = True
        elif is_ctx_warn:
            status_pill = ("建议压缩", theme.warn)
            status_pill_bg_hex = theme.warn_bg

        other_wait = self._other_hud_waiting_label(state, norm_src)
        self._draw_hud_header_row(
            draw,
            cy=29,
            width=width,
            source_badge=badge_txt_src,
            brand_hex=brand_hex,
            repo_label=ai.repo_label or default_name,
            pill_text=ai.model_badge or "",
            pill_dot_hex=brand_hex,
            status_pill=status_pill,
            extra_warn_pill=other_wait,
            right_text=right_top,
            right_color=parse_color(theme.text_muted),
            right_size=14,
            status_pill_solid=status_pill_solid,
            status_pill_bg_hex=status_pill_bg_hex,
        )

        soft_brand = theme.text_secondary if norm_src == "codex" else ("#7DD3FC" if theme.classic else theme.accent)
        ctx_sub = f"{ai.used_percent:.1f}% / {max_str}" if ai.used_percent is not None else "容量未知"
        ctx_val_col = parse_color(theme.warn if is_ctx_warn else theme.text_primary)

        if cache_drop:
            cache_val = f"骤降 {ai.latest_cache_hit_percent:.0f}%"
            cache_col = parse_color(theme.danger)
        elif ai.cache_hit_percent is not None:
            cache_val = f"{ai.cache_hit_percent:.1f}%"
            cache_col = parse_color(theme.text_primary)
        else:
            cache_val = "--"
            cache_col = parse_color(theme.text_muted)
        if ai.total_cache_read_tokens > 0:
            cache_sub = f"省 {self._format_tokens_short(ai.total_cache_read_tokens)}"
        elif ai.latest_cache_hit_percent is not None:
            cache_sub = f"最新 {ai.latest_cache_hit_percent:.0f}%"
        else:
            cache_sub = "--"

        if norm_src == "codex":
            req_val = f"{ai.request_count}" if ai.request_count > 0 else "--"
            req_sub = f"压缩 {ai.compaction_count} 次" if ai.compaction_count > 0 else f"工具 {ai.tool_count} 次"
            kpi3 = ("请求数", req_val, req_sub, soft_brand, False, parse_color(theme.text_primary))
        else:
            tps = ai.latest_tps if (ai.latest_tps and ai.latest_tps > 0) else ai.avg_tps
            tps_val = f"{tps:.0f}/s" if tps and tps > 0 else "--"
            ttft_sub = f"TTFT {ai.avg_ttft_ms / 1000.0:.1f}s" if ai.avg_ttft_ms is not None else "TTFT --"
            kpi3 = ("输出速度", tps_val, ttft_sub, soft_brand, False, parse_color(theme.text_primary))

        think_val = f"{ai.thinking_ratio_percent:.0f}%" if ai.thinking_ratio_percent is not None else "--"
        total_ms = ai.llm_ms + ai.tool_ms
        if total_ms > 0:
            dur_sub = f"总 {self._format_duration_short(total_ms)}"
        elif ai.elapsed_ms:
            dur_sub = f"总 {self._format_elapsed_mmss(ai.elapsed_ms)}"
        else:
            dur_sub = "--"

        kpis = [
            ("上下文", used_str, ctx_sub, brand_hex, False, ctx_val_col),
            ("缓存命中", cache_val, cache_sub, theme.danger if cache_drop else theme.ok, not cache_drop, cache_col),
            kpi3,
            ("思考占比", think_val, dur_sub, soft_brand, False, parse_color(theme.text_primary)),
        ]

        f_kl = get_font(13, bold=True)
        f_kv = get_font(20 if narrow else 21, bold=True)
        f_ks = get_font(13, bold=True)

        if narrow:
            cw = (width - 44) // 2
            for idx, (kl, kv, ks, dot_hex, is_chk, val_col) in enumerate(kpis):
                ci = idx % 2
                ri = idx // 2
                kx = 22 + ci * (cw + 8)
                ky = 48 + ri * 58
                self._draw_kpi_label_with_marker(
                    draw, kx, ky + 7.5, kl, f_kl, dot_hex, parse_color(theme.text_muted), is_check=is_chk
                )
                draw_text_exact(draw, kx, ky + 27, _truncate_text_to_width(draw, kv, f_kv, float(cw - 4)), f_kv, val_col, anchor="lm")
                draw_text_exact(draw, kx, ky + 47, _truncate_text_to_width(draw, ks, f_ks, float(cw - 4)), f_ks, parse_color(theme.text_secondary), anchor="lm")
        else:
            inner_w = width - 44
            col_w = inner_w // 4
            for idx, (kl, kv, ks, dot_hex, is_chk, val_col) in enumerate(kpis):
                kx = 22 + idx * col_w
                if idx > 0:
                    draw.line((kx - 6, 47, kx - 6, 105), fill=parse_color(theme.divider), width=1)
                self._draw_kpi_label_with_marker(
                    draw, kx, 54, kl, f_kl, dot_hex, parse_color(theme.text_muted), is_check=is_chk
                )
                f_kv_fit = f_kv if text_size(draw, kv, f_kv)[0] <= col_w - 10 else get_font(17, bold=True)
                draw_text_exact(draw, kx, 77, _truncate_text_to_width(draw, kv, f_kv_fit, float(col_w - 8)), f_kv_fit, val_col, anchor="lm")
                sub_col = parse_color(soft_brand if idx == 0 else theme.text_secondary)
                draw_text_exact(draw, kx, 99, _truncate_text_to_width(draw, ks, f_ks, float(col_w - 8)), f_ks, sub_col, anchor="lm")

        buckets = list(ai.categories[:4])

        # Lower Card: Brand-colored LLM vs Tool split bar + 2x2 semantic bucket grid
        lower_y0 = upper_y1 + 8
        draw_card(draw, (10, lower_y0, width - 10, bottom_y), theme)
        pad_top = 13 if (narrow or not show_music) else 10
        y_lbl = lower_y0 + pad_top + 6
        y_split = int(y_lbl + 13)
        split_tool_hex = "#64748B" if norm_src == "codex" else ("#BAE6FD" if self.appearance != "light" else "#AE694C")
        self._draw_dsh_split_time_bar(
            draw,
            22,
            width - 22,
            y_lbl,
            y_split,
            8,
            ai.llm_ms,
            ai.tool_ms,
            theme,
            font_size=13,
            model_hex=brand_hex,
            tool_hex=split_tool_hex,
        )

        div_y = y_split + (18 if (narrow or not show_music) else 14)
        draw.line((22, div_y, width - 22, div_y), fill=parse_color(theme.divider), width=1)

        if not buckets:
            draw_centered_text(
                draw,
                width / 2,
                (div_y + bottom_y) / 2,
                "暂无分类明细",
                get_font(16, bold=True),
                parse_color(theme.text_muted),
            )
            return img

        f_bname = get_font(15, bold=True)
        f_bval = get_font(15, bold=True)
        max_tok = max((cat.tokens for cat in buckets), default=1)
        grid_top = div_y + (12 if (narrow or not show_music) else 9)

        if narrow:
            avail_grid = max(120, bottom_y - grid_top - 10)
            row_h = min(64, max(42, avail_grid // max(1, len(buckets))))
            for idx, cat in enumerate(buckets):
                cy = grid_top + idx * row_h + 13
                col = parse_color(cat.color)
                tok_str = self._format_tokens_short(cat.tokens)
                tw_tok, _ = text_size(draw, tok_str, f_bval)
                draw.ellipse((22, cy - 4.5, 31, cy + 4.5), fill=col)
                max_lbl_w = max(60.0, float(width - 44 - 17 - tw_tok - 6))
                draw_text_exact(
                    draw,
                    39,
                    cy,
                    _truncate_text_to_width(draw, cat.label, f_bname, max_lbl_w),
                    f_bname,
                    parse_color(theme.text_primary),
                    anchor="lm",
                )
                draw_text_exact(draw, width - 22, cy, tok_str, f_bval, parse_color(theme.text_secondary), anchor="rm")
                pct_val = (cat.tokens / max(1.0, float(max_tok))) * 100.0 if cat.tokens > 0 else 0.0
                draw_progress_bar(draw, (22, int(cy + 14), width - 22, int(cy + 20)), pct_val, col, theme, radius=3)
        else:
            gap_x = 18
            cell_w = (width - 44 - gap_x) // 2
            avail_grid = max(68, bottom_y - grid_top - 8)
            row_h = max(36, avail_grid // 2)
            for idx, cat in enumerate(buckets):
                ci = idx % 2
                ri = idx // 2
                cx0 = 22 + ci * (cell_w + gap_x)
                cx1 = cx0 + cell_w
                cy = grid_top + ri * row_h + 11
                col = parse_color(cat.color)
                tok_str = self._format_tokens_short(cat.tokens)
                tw_tok, _ = text_size(draw, tok_str, f_bval)
                draw.ellipse((cx0, cy - 4.5, cx0 + 9, cy + 4.5), fill=col)
                max_lbl_w = max(40.0, float(cell_w - 16 - tw_tok - 6))
                draw_text_exact(
                    draw,
                    cx0 + 16,
                    cy,
                    _truncate_text_to_width(draw, cat.label, f_bname, max_lbl_w),
                    f_bname,
                    parse_color(theme.text_primary),
                    anchor="lm",
                )
                draw_text_exact(draw, cx1, cy, tok_str, f_bval, parse_color(theme.text_secondary), anchor="rm")
                bar_y = int(cy + (14 if show_music else 16))
                pct_val = (cat.tokens / max(1.0, float(max_tok))) * 100.0 if cat.tokens > 0 else 0.0
                draw_progress_bar(draw, (cx0, bar_y, cx1, bar_y + 6), pct_val, col, theme, radius=3)

        return img

    def _render_ai_a2_steps(
        self,
        ai: AiContextState,
        state: AppState,
        width: int,
        height: int,
        *,
        source: str = "agy",
    ) -> Image.Image:
        theme = self._theme
        norm_src = (source or ai.source or "agy").strip().lower()
        badge_txt_src, brand_hex, default_name = self._ai_brand(norm_src)
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        show_music = self._draw_optional_mini_music_bar(draw, state, width, height)
        bottom_y = height - 54 if show_music else height - 10

        elapsed_txt = self._format_elapsed_mmss(ai.elapsed_ms)
        subagent_txt = f"{ai.active_subagents} 子代理" if ai.active_subagents > 0 else None
        badge_txt = ai.model_badge or ("" if subagent_txt else "执行中")
        pill_dot = brand_hex

        repo_only = (ai.repo_label or default_name).split(" · ")[0].strip() or default_name
        other_wait = self._other_hud_waiting_label(state, norm_src)

        # Upper Progress card (10, 10, width - 10, 92)
        draw_card(draw, (10, 10, width - 10, 92), theme, top_accent_color=parse_color(brand_hex))
        self._draw_hud_header_row(
            draw,
            cy=29,
            width=width,
            source_badge=badge_txt_src,
            brand_hex=brand_hex,
            repo_label=repo_only,
            pill_text=badge_txt,
            pill_dot_hex=pill_dot,
            status_pill=None,
            extra_warn_pill=other_wait,
            right_text=elapsed_txt,
            right_color=parse_color(theme.text_primary),
            right_size=15,
            subagent_pill=subagent_txt,
        )

        total = max(len(ai.tasks), ai.total)
        completed = min(total, ai.completed)
        pct = float(ai.percent) if ai.percent is not None else (completed / total * 100.0 if total > 0 else 0.0)
        prog_title = f"总进度 {round(pct):.0f}% · {completed}/{total}"
        f_prog = get_font(17, bold=True)
        draw_text_exact(draw, 22, 54, prog_title, f_prog, parse_color(theme.text_primary), anchor="lm")

        phase_hint = self._format_phase_hint(ai)
        if phase_hint:
            f_hint = get_font(14, bold=True)
            pt_w, _ = text_size(draw, prog_title, f_prog)
            max_hint_w = max(60.0, float((width - 22) - (22 + pt_w + 12)))
            fit_hint = _truncate_text_to_width(draw, phase_hint, f_hint, max_hint_w)
            draw_text_exact(draw, width - 22, 54, fit_hint, f_hint, parse_color(brand_hex), anchor="rm")
        draw_progress_bar(draw, (22, 72, width - 22, 82), pct, parse_color(brand_hex), theme, radius=5)

        # Lower Steps card (10, 100, width - 10, bottom_y)
        draw_card(draw, (10, 100, width - 10, bottom_y), theme)
        visible_tasks = self._select_visible_tasks(ai.tasks, limit=4 if show_music else 5)
        if show_music:
            f_step = get_font(15, bold=False)
            f_step_b = get_font(16, bold=True)
            f_meta = get_font(14, bold=True)
            row_h, sy = 39, 104
        else:
            f_step = get_font(16, bold=False)
            f_step_b = get_font(16, bold=True)
            f_meta = get_font(14, bold=True)
            row_h, sy = 40, 104

        for idx, item in enumerate(visible_tasks):
            y0 = sy + idx * row_h
            y1 = y0 + row_h - 4
            cy = (y0 + y1) / 2
            st = (item.status or "pending").lower()
            if st == "running":
                draw.rounded_rectangle((18, y0, width - 18, y1), radius=8, fill=parse_color("#1E293B" if theme.classic else theme.card_hi))
                draw.rounded_rectangle((20, y0 + 6, 24, y1 - 6), radius=2, fill=parse_color(brand_hex))
                lcol, rcol, lfont, right_txt = (
                    parse_color(theme.text_primary),
                    parse_color(brand_hex),
                    f_step_b,
                    "进行中",
                )
            elif st in ("complete", "done"):
                lcol, rcol, lfont, right_txt = (
                    parse_color(theme.text_muted),
                    parse_color(theme.subdued),
                    f_step,
                    "已完成",
                )
            elif st == "failed":
                lcol, rcol, lfont, right_txt = (
                    parse_color(theme.danger),
                    parse_color(theme.danger),
                    f_step_b,
                    "失败",
                )
            elif st == "skipped":
                lcol, rcol, lfont, right_txt = (
                    parse_color(theme.subdued),
                    parse_color(theme.subdued),
                    f_step,
                    "已跳过",
                )
            else:
                lcol, rcol, lfont, right_txt = (
                    parse_color(theme.subdued),
                    parse_color(theme.subdued),
                    f_step,
                    "待执行",
                )

            self._draw_step_status_icon(draw, 37, cy, st, theme, running_hex=brand_hex)
            fit_lbl = _truncate_text_to_width(draw, item.title, lfont, float(width - 144))
            draw_text_exact(draw, 54, cy, fit_lbl, lfont, lcol, anchor="lm")
            draw_text_exact(draw, width - 26, cy, right_txt, f_meta, rcol, anchor="rm")

        return img

    @staticmethod
    def _format_phase_hint(ai: AiContextState) -> str:
        phase = (ai.phase or "").lower()
        detail = (ai.phase_detail or "").strip()
        if phase == "tool" and detail:
            if detail.startswith(("研读", "修改", "检索", "联网", "执行", "运行", "读取", "调用")):
                return detail
            return f"执行: {detail}"
        if phase == "subagent" and detail:
            return f"子代理: {detail}"
        if phase == "thinking":
            return "等待模型响应" if detail == "waiting-model" else "深度思考中"
        if phase == "streaming":
            return "输出回复中"
        if phase == "background":
            return "后台执行中"
        if phase == "waiting":
            return f"等待确认: {detail}" if detail else "等待确认"
        if phase == "retrying":
            return f"重试 #{ai.retry_count}" if ai.retry_count else "重试中"
        return detail

    @staticmethod
    def _format_ai_phase_title(ai: AiContextState, *, source: str = "agy") -> str:
        ph = (ai.phase or "").lower()
        det = (ai.phase_detail or "").strip()
        if ph == "tool":
            if det.startswith(("研读", "修改", "检索", "联网", "执行", "运行", "读取", "更新", "调用", "协作", "子代理")):
                return det
            return f"执行中 · {det}" if det else "执行工具中"
        if ph == "thinking":
            if det == "waiting-model":
                return "等待模型响应"
            if det and det != "thinking":
                return f"深度思考 · {det}"
            return f"深度思考 · {ai.task_title}" if ai.task_title else "深度思考中"
        if ph == "streaming":
            return f"生成回复 · {ai.task_title}" if ai.task_title else "生成回复中"
        if ph == "subagent":
            if ai.active_subagents > 1:
                return f"子代理协作 ({ai.active_subagents} 个)"
            if det and not det.isdigit():
                return f"子代理 · {det}"
            return "子代理协作中"
        if ph == "background":
            return "后台任务运行中"
        if ph == "waiting":
            return f"等待确认 · {det}" if det else "等待人工确认"
        if ph == "retrying":
            if ai.retry_reason_zh:
                return f"异常重试 · {ai.retry_reason_zh}"
            return f"异常重试 #{ai.retry_count}" if ai.retry_count else "上游异常重试中"
        return ai.task_title or "正在处理当前会话"

    @staticmethod
    def _draw_ai_activity_icon(
        draw: ImageDraw.ImageDraw,
        cx: float,
        cy: float,
        status: str,
        *,
        running_hex: str,
        theme,
    ) -> None:
        st = (status or "pending").lower()
        if st == "running":
            col = parse_color(running_hex)
            draw.ellipse((cx - 7, cy - 7, cx + 7, cy + 7), outline=col, width=2)
            draw.ellipse((cx - 3, cy - 3, cx + 3, cy + 3), fill=col)
        elif st in ("complete", "done"):
            col = parse_color(theme.subdued)
            draw.ellipse((cx - 7, cy - 7, cx + 7, cy + 7), outline=col, width=2)
            draw.line([(cx - 3.5, cy), (cx - 1.0, cy + 2.8), (cx + 4.0, cy - 2.6)], fill=col, width=2)
        elif st in ("failed", "error", "killed"):
            col = parse_color(theme.danger)
            draw.ellipse((cx - 7, cy - 7, cx + 7, cy + 7), fill=parse_color(theme.danger_bg), outline=col, width=2)
            draw.line([(cx - 3, cy - 3), (cx + 3, cy + 3)], fill=col, width=2)
            draw.line([(cx + 3, cy - 3), (cx - 3, cy + 3)], fill=col, width=2)
        else:
            col = parse_color("#475569")
            draw.ellipse((cx - 6.5, cy - 6.5, cx + 6.5, cy + 6.5), outline=col, width=2)

    def _render_ai_a2_activity(
        self,
        ai: AiContextState,
        state: AppState,
        width: int,
        height: int,
        *,
        source: str = "agy",
    ) -> Image.Image:
        theme = self._theme
        norm_src = (source or ai.source or "agy").strip().lower()
        badge_txt_src, brand_hex, default_name = self._ai_brand(norm_src)
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        show_music = self._draw_optional_mini_music_bar(draw, state, width, height)
        bottom_y = height - 54 if show_music else height - 10
        narrow = width < 430

        elapsed_txt = self._format_elapsed_mmss(ai.elapsed_ms)
        subagent_txt = f"{ai.active_subagents} 子代理" if ai.active_subagents > 0 else None
        badge_txt = ai.model_badge or ("" if subagent_txt else "执行中")
        pill_dot = brand_hex

        repo_only = (ai.repo_label or default_name).split(" · ")[0].strip() or default_name
        other_wait = self._other_hud_waiting_label(state, norm_src)

        # Upper Cockpit Hero Card matching DSH D1
        upper_y1 = 120 if narrow else 106
        draw_card(draw, (10, 10, width - 10, upper_y1), theme, top_accent_color=parse_color(brand_hex))
        self._draw_hud_header_row(
            draw,
            cy=29,
            width=width,
            source_badge=badge_txt_src,
            brand_hex=brand_hex,
            repo_label=repo_only,
            pill_text=badge_txt,
            pill_dot_hex=pill_dot,
            status_pill=None,
            extra_warn_pill=other_wait,
            right_text=elapsed_txt,
            right_color=parse_color(theme.text_primary),
            right_size=15,
            subagent_pill=subagent_txt,
        )

        phase_title = self._format_ai_phase_title(ai, source=norm_src)
        right_parts: list[str] = []
        if ai.latest_tps and ai.latest_tps > 0:
            right_parts.append(f"{ai.latest_tps:.0f}/s")
        if ai.phase_elapsed_ms is not None:
            right_parts.append(self._format_duration_short(ai.phase_elapsed_ms))
        phase_right = " · ".join(p for p in right_parts if p)

        f_phase = get_font(17 if narrow else 18, bold=True)
        f_pr = get_font(14, bold=True)
        pr_w = text_size(draw, phase_right, f_pr)[0] if phase_right else 0
        max_ph_w = max(80.0, float((width - 22) - 22 - (pr_w + 10 if pr_w else 0)))
        draw_text_exact(
            draw,
            22,
            58,
            _truncate_text_to_width(draw, phase_title, f_phase, max_ph_w),
            f_phase,
            parse_color(theme.text_primary),
            anchor="lm",
        )
        if phase_right:
            pr_col = parse_color(theme.text_secondary if norm_src == "codex" else ("#7DD3FC" if theme.classic else theme.accent))
            draw_text_exact(draw, width - 22, 58, phase_right, f_pr, pr_col, anchor="rm")

        has_split_bar = (ai.llm_ms + ai.tool_ms) > 0
        meta_y = 83 if has_split_bar else 85
        f_meta = get_font(13, bold=True)

        left_parts: list[str] = []
        if ai.turn_count > 0:
            left_parts.append(f"第 {ai.turn_count} 轮")
        if ai.step_count > 0 and not narrow:
            left_parts.append(f"{ai.step_count} 步")
        if ai.tool_count > 0 or ai.turn_count > 0:
            left_parts.append(f"{ai.tool_count} 工具")
        left_meta = " · ".join(left_parts) if left_parts else (ai.task_title or "会话运行中")

        ctx_cfg = self.config.codex_hud if norm_src == "codex" else self.config.ai_hud
        ctx_warn_th = float(ctx_cfg.context_warn_threshold)
        if ai.used_tokens > 0:
            used_str = self._format_tokens_short(ai.used_tokens)
            pct_str = f"{ai.used_percent:.1f}%" if ai.used_percent is not None else "--"
            right_meta = f"{used_str} ({pct_str})"
            rm_col = parse_color(
                theme.warn if (ai.used_percent is not None and ai.used_percent >= ctx_warn_th) else theme.text_secondary
            )
        elif ai.request_count > 0:
            right_meta = f"{ai.request_count} 请求"
            rm_col = parse_color(theme.text_secondary)
        else:
            right_meta = ""
            rm_col = parse_color(theme.text_secondary)

        rm_w = text_size(draw, right_meta, f_meta)[0] if right_meta else 0
        if right_meta:
            draw_text_exact(draw, width - 22, meta_y, right_meta, f_meta, rm_col, anchor="rm")
        max_lm_w = max(60.0, float(width - 44 - (rm_w + 8 if rm_w else 0)))
        draw_text_exact(
            draw,
            22,
            meta_y,
            _truncate_text_to_width(draw, left_meta, f_meta, max_lm_w),
            f_meta,
            parse_color(theme.text_muted),
            anchor="lm",
        )
        if has_split_bar:
            bar_y0 = upper_y1 - 9
            tool_bar_hex = "#64748B" if norm_src == "codex" else ("#BAE6FD" if self.appearance != "light" else "#AE694C")
            draw_segmented_bar(
                draw,
                (22, bar_y0, width - 22, bar_y0 + 4),
                [
                    (max(0.0, float(ai.llm_ms)), parse_color(brand_hex)),
                    (max(0.0, float(ai.tool_ms)), parse_color(tool_bar_hex)),
                ],
                total=max(1.0, float(ai.llm_ms + ai.tool_ms)),
                track_color=parse_color(theme.track_bg),
                gap=2,
                radius=2,
            )

        # Lower Activity Card matching DSH D1 rhythm
        lower_y0 = upper_y1 + 8
        draw_card(draw, (10, lower_y0, width - 10, bottom_y), theme)
        avail_h = max(80, bottom_y - lower_y0)
        limit = (5 if show_music else 6) if narrow else (3 if show_music else 4)

        acts = list(ai.recent_activity)
        if len(acts) > limit:
            last_run_idx = next(
                (i for i in range(len(acts) - 1, -1, -1) if (acts[i].status or "").lower() == "running"),
                -1,
            )
            if 0 <= last_run_idx < len(acts) - limit:
                start_idx = max(0, min(last_run_idx, len(acts) - limit))
                vis_acts = acts[start_idx : start_idx + limit]
            else:
                vis_acts = acts[-limit:]
        else:
            vis_acts = acts[-limit:]

        has_running_act = any((a.status or "").lower() == "running" for a in vis_acts)
        rows_spec: list[tuple[str, str, str, str, str, bool]] = []
        for act in vis_acts:
            raw_st = (act.status or "complete").lower()
            if raw_st == "running":
                dur_ms = act.duration_ms if act.duration_ms is not None else ai.phase_elapsed_ms
                dur_s = self._format_duration_short(dur_ms)
                meta = f"执行中 {dur_s}" if dur_s else "执行中"
                rows_spec.append((act.label, act.detail, "running", meta, "", True))
            elif raw_st in ("failed", "error", "killed"):
                dur_s = self._format_duration_short(act.duration_ms)
                meta = dur_s or ("已中止" if raw_st == "killed" else "失败")
                rows_spec.append((act.label, act.detail, "failed", meta, "warn", False))
            elif raw_st == "recorded":
                dur_s = self._format_duration_short(act.duration_ms)
                if dur_s:
                    rows_spec.append((act.label, act.detail, "complete", dur_s, "", False))
                else:
                    rows_spec.append((act.label, act.detail, "pending", "排队中", "", False))
            else:
                dur_s = self._format_duration_short(act.duration_ms) or "完成"
                rows_spec.append((act.label, act.detail, "complete", dur_s, "", False))

        if ai.status == "running" and not has_running_act:
            if limit > 1:
                rows_spec = rows_spec[-(limit - 1) :]
            else:
                rows_spec = []
            ph_low = (ai.phase or "").lower()
            det = (ai.phase_detail or "").strip()
            dur_s = self._format_duration_short(ai.phase_elapsed_ms)
            meta_tone = ""
            is_tool_row = False
            if ph_low == "thinking":
                if det == "waiting-model":
                    lbl = "等待模型响应"
                    meta = f"等待中 {dur_s}" if dur_s else "等待中"
                else:
                    lbl = "深度思考中"
                    meta = f"思考中 {dur_s}" if dur_s else "思考中"
                if ai.phase_elapsed_ms is not None and ai.phase_elapsed_ms > 25_000.0:
                    meta_tone = "slow"
            elif ph_low == "streaming":
                lbl = "生成回复中"
                meta = f"输出中 {dur_s}" if dur_s else "输出中"
            elif ph_low == "waiting":
                lbl = f"等待确认 · {det}" if det else "等待人工确认"
                meta = f"等待中 {dur_s}" if dur_s else "等待中"
                meta_tone = "warn"
            elif ph_low == "retrying":
                lbl = ai.retry_reason_zh or "上游请求自动重试中"
                meta = f"重试 #{max(1, ai.retry_count)}"
                meta_tone = "warn"
            elif ph_low == "subagent":
                if ai.active_subagents > 1:
                    lbl = f"子代理协作 ({ai.active_subagents} 个)"
                elif det and not det.isdigit():
                    lbl = f"子代理 · {det}"
                else:
                    lbl = "子代理协作中"
                meta = f"协作中 {dur_s}" if dur_s else "协作中"
                is_tool_row = True
            elif ph_low == "background":
                lbl = "后台任务运行中"
                meta = f"后台 {dur_s}" if dur_s else "后台"
                is_tool_row = True
            elif ph_low == "tool":
                lbl = det or "执行工具中"
                meta = f"执行中 {dur_s}" if dur_s else "执行中"
                is_tool_row = True
            else:
                lbl = ai.task_title or "处理请求中"
                meta = f"处理中 {dur_s}" if dur_s else "处理中"
            rows_spec.append((lbl, "", "running", meta, meta_tone, is_tool_row))

        if not rows_spec:
            draw_centered_text(
                draw,
                width / 2,
                (lower_y0 + bottom_y) / 2,
                "等待执行轨迹…",
                get_font(16, bold=True),
                parse_color(theme.text_muted),
            )
            return img

        f_row = get_font(15, bold=False)
        f_row_b = get_font(15, bold=True)
        f_rmeta = get_font(14, bold=True)
        n_rows = max(1, len(rows_spec))
        row_h = min(50, max(40, (avail_h - 10) // max(n_rows, limit)))
        sy = lower_y0 + max(6, (avail_h - n_rows * row_h) // 2)

        for idx, (lbl, det, st_low, meta, meta_tone, is_tool_row) in enumerate(rows_spec):
            y0 = sy + idx * row_h
            y1 = y0 + row_h - 3
            cy = (y0 + y1) / 2
            if st_low == "running":
                if meta_tone == "warn":
                    run_hex = theme.warn
                    r_hex = theme.warn
                elif is_tool_row:
                    run_hex = brand_hex
                    r_hex = brand_hex
                else:
                    run_hex = brand_hex
                    if meta_tone == "slow":
                        r_hex = brand_hex
                    else:
                        r_hex = theme.text_secondary if norm_src == "codex" else ("#7DD3FC" if theme.classic else theme.accent)
                draw.rounded_rectangle((18, y0, width - 18, y1), radius=8, fill=parse_color(theme.card_hi))
                draw.rounded_rectangle((20, y0 + 6, 24, y1 - 6), radius=2, fill=parse_color(run_hex))
                lcol, rcol, lf = parse_color(theme.text_primary), parse_color(r_hex), f_row_b
            elif st_low == "failed":
                draw.rounded_rectangle((18, y0, width - 18, y1), radius=8, fill=parse_color(theme.danger_bg))
                lcol, rcol, lf = parse_color("#FCA5A5" if theme.classic else theme.danger), parse_color(theme.danger), f_row_b
                run_hex = theme.danger
            elif st_low == "complete":
                if idx > 0 and rows_spec[idx - 1][2] not in ("running", "failed"):
                    draw.line((22, y0 - 1, width - 22, y0 - 1), fill=parse_color(theme.divider), width=1)
                lcol, rcol, lf = parse_color(self._DSH_COMPLETE_TEXT), parse_color(self._DSH_COMPLETE_ICON), f_row
                run_hex = theme.subdued
            else:
                if idx > 0 and rows_spec[idx - 1][2] not in ("running", "failed"):
                    draw.line((22, y0 - 1, width - 22, y0 - 1), fill=parse_color(theme.divider), width=1)
                lcol, rcol, lf = parse_color(theme.subdued), parse_color(theme.subdued), f_row
                run_hex = "#475569"

            self._draw_ai_activity_icon(draw, 37, cy, st_low, running_hex=run_hex, theme=theme)
            rt_w, _ = text_size(draw, meta, f_rmeta)
            avail_lbl_w = max(60.0, float((width - 26 - rt_w - 10) - 54))
            if det:
                prefix = f"{lbl} · "
                pref_w, _ = text_size(draw, prefix, lf)
                rem_det_w = avail_lbl_w - pref_w
                if rem_det_w >= 28.0:
                    fit_lbl = prefix + _truncate_middle_to_width(draw, det, lf, rem_det_w)
                else:
                    fit_lbl = _truncate_text_to_width(draw, f"{lbl} · {det}", lf, avail_lbl_w)
            else:
                fit_lbl = _truncate_text_to_width(draw, lbl, lf, avail_lbl_w)
            draw_text_exact(draw, 54, cy, fit_lbl, lf, lcol, anchor="lm")
            draw_text_exact(draw, width - 26, cy, meta, f_rmeta, rcol, anchor="rm")

        return img

    def _render_ai_trends_overlay(self, overlay: AiTrendsOverlay, width: int, height: int) -> Image.Image:
        """Render Demo 8 session health KPI tiles + context growth sparkline matching Screens 1-3."""
        theme = self._theme
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        tps_val = f"{overlay.latest_tps:.0f}/s" if overlay.latest_tps and overlay.latest_tps > 0 else "--"
        ttft_val = f"{overlay.avg_ttft_sec:.1f}s" if overlay.avg_ttft_sec is not None else "--"
        cache_val = f"{overlay.cache_hit_percent:.1f}%" if overlay.cache_hit_percent is not None else "--"
        think_val = f"{overlay.thinking_percent:.0f}%" if overlay.thinking_percent is not None else "--"

        norm_src = (overlay.source or "agy").strip().lower()
        badge_txt_src, brand_hex, _ = self._ai_brand(norm_src)
        hi_text_hex = ("#E2E8F0" if theme.classic else theme.text_secondary) if norm_src == "codex" else ("#7DD3FC" if theme.classic else theme.accent)
        cache_warn_th = float(
            self.config.codex_hud.cache_warn_threshold
            if norm_src == "codex"
            else self.config.ai_hud.cache_warn_threshold
        )
        narrow = width < 430
        cache_bad = (
            overlay.cache_hit_percent is not None
            and overlay.cache_hit_percent < cache_warn_th
        )
        if norm_src == "codex":
            req_val = f"{overlay.request_count}" if overlay.request_count > 0 else "--"
            comp_val = f"{overlay.compaction_count} 次"
            kpis = [
                ("请求数", req_val, brand_hex, brand_hex, False),
                ("缓存命中", cache_val, theme.danger if cache_bad else brand_hex, theme.ok, True),
                ("压缩次数", comp_val, brand_hex, "#7C93C9", False),
                ("思考占比", think_val, brand_hex, "#A78BFA", False),
            ]
        else:
            kpis = [
                ("最新速度", tps_val, brand_hex, brand_hex, False),
                ("平均 TTFT", ttft_val, brand_hex, brand_hex, False),
                ("缓存命中", cache_val, theme.danger if cache_bad else brand_hex, theme.ok, True),
                ("思考占比", think_val, brand_hex, "#A78BFA", False),
            ]
        gap = 8
        f_kl = get_font(13, bold=True)
        if narrow:
            cw = (width - 20 - gap) // 2
            tile_h = 74
            for idx, (kl, kv, stripe_hex, dot_hex, is_chk) in enumerate(kpis):
                col_i = idx % 2
                row_i = idx // 2
                x0 = 10 + col_i * (cw + gap)
                x1 = x0 + cw
                y0 = 10 + row_i * (tile_h + gap)
                y1 = y0 + tile_h
                draw_card(draw, (x0, y0, x1, y1), theme, top_accent_color=parse_color(stripe_hex))
                self._draw_kpi_label_with_marker(
                    draw, x0 + 11, y0 + 19, kl, f_kl, dot_hex, parse_color(theme.text_muted), is_check=is_chk
                )
                f_kv = get_font(24, bold=True)
                if text_size(draw, kv, f_kv)[0] > cw - 20:
                    f_kv = get_font(20, bold=True)
                draw_text_exact(draw, x0 + 11, y0 + 50, kv, f_kv, parse_color(theme.text_primary), anchor="lm")
            card_y0 = 10 + tile_h * 2 + gap * 2
        else:
            cw = (width - 20 - gap * 3) // 4
            for idx, (kl, kv, stripe_hex, dot_hex, is_chk) in enumerate(kpis):
                x0 = 10 + idx * (cw + gap)
                x1 = x0 + cw
                draw_card(draw, (x0, 10, x1, 96), theme, top_accent_color=parse_color(stripe_hex))
                self._draw_kpi_label_with_marker(
                    draw, x0 + 11, 29, kl, f_kl, dot_hex, parse_color(theme.text_muted), is_check=is_chk
                )
                f_kv = get_font(24, bold=True)
                if text_size(draw, kv, f_kv)[0] > cw - 20:
                    f_kv = get_font(20, bold=True)
                draw_text_exact(draw, x0 + 11, 66, kv, f_kv, parse_color(theme.text_primary), anchor="lm")
            card_y0 = 104

        # Lower Sparkline card
        draw_card(draw, (10, card_y0, width - 10, height - 10), theme)
        hist = [float(v) for v in overlay.context_history if v > 0]
        turn_n = len(hist)
        card_title = f"趋势 ({turn_n} 轮)" if narrow else (f"上下文增长趋势 ({turn_n} 轮)" if turn_n else "上下文增长趋势")
        f_ct = get_font(15, bold=True)
        title_y = card_y0 + 22
        cx = 22
        agy_w = self._draw_solid_badge(draw, cx, title_y, badge_txt_src, parse_color(brand_hex), fg_rgb=parse_color(theme.bg))
        cx += agy_w + 7
        self._draw_aligned_text(draw, cx, title_y, card_title, f_ct, parse_color(theme.text_primary), anchor="lm")
        ct_w, _ = text_size(draw, card_title, f_ct)
        req_badge = f"{overlay.request_count} 请求"

        range_str = ""
        range_w = 0
        if hist:
            first_str = self._format_tokens_short(int(hist[0]))
            last_str = self._format_tokens_short(int(hist[-1]))
            base_range = f"{first_str} → {last_str}" if turn_n > 1 else last_str
            if overlay.max_tokens > 0:
                pct_now = f"{hist[-1] / overlay.max_tokens * 100.0:.0f}%"
                range_str = f"{base_range} · {pct_now}"
            else:
                range_str = base_range
            range_w, _ = text_size(draw, range_str, get_font(14 if narrow else 15, bold=True))

        req_x = cx + ct_w + 8
        max_pill_x = width - 22 - range_w - 8
        req_w_est = text_size(draw, req_badge, get_font(12, bold=True))[0] + 14
        if req_x + req_w_est < max_pill_x:
            rw_p = self._draw_neutral_pill(draw, req_x, title_y, req_badge, font_size=12, pad_x=7, height=22)
            req_x += rw_p + 6
        if overlay.model_badge:
            mb_w = text_size(draw, overlay.model_badge, get_font(12, bold=True))[0] + 24
            if req_x + mb_w < max_pill_x:
                self._draw_dot_pill(draw, req_x, title_y, overlay.model_badge, brand_hex, font_size=12, pad_x=7, height=22)

        if hist:
            self._draw_aligned_text(
                draw, width - 22, title_y, range_str, get_font(14 if narrow else 15, bold=True), parse_color(hi_text_hex), anchor="rm"
            )
            if self._is_sparkline_insufficient(hist):
                draw_centered_text(
                    draw,
                    width / 2,
                    (card_y0 + 40 + height - 10) / 2,
                    "数据不足",
                    get_font(15, bold=True),
                    parse_color(theme.text_muted),
                )
            else:
                is_flat = self._is_sparkline_flat(hist, flat_threshold=1000.0)
                chart_min, chart_max, comp_markers = self._auto_scale_history(hist)
                chart_mid = (chart_min + chart_max) / 2.0
                y_lbls = (
                    self._format_tokens_short(int(round(chart_max))),
                    self._format_tokens_short(int(round(chart_mid))),
                    self._format_tokens_short(int(round(chart_min))),
                )
                draw_sparkline(
                    draw,
                    (22, card_y0 + 46, width - 22, height - 44),
                    hist,
                    parse_color(brand_hex),
                    theme,
                    max_val=chart_max,
                    min_val=chart_min,
                    y_labels=y_lbls,
                    markers=comp_markers,
                    line_width=3,
                    last_dot_radius=2,
                )
                if is_flat:
                    draw_text_exact(
                        draw,
                        width - 24,
                        card_y0 + 50,
                        "无明显变化",
                        get_font(12, bold=False),
                        parse_color(theme.text_muted),
                        anchor="rt",
                    )

                f_ax = get_font(13, bold=True)
                draw_text_exact(draw, 22, height - 26, "T1", f_ax, parse_color(theme.text_muted), anchor="lm")
                if turn_n >= 3:
                    mid_t = f"T{(turn_n + 1) // 2}"
                    draw_text_exact(draw, width / 2, height - 26, mid_t, f_ax, parse_color(theme.text_muted), anchor="cm")
                if turn_n >= 2:
                    draw_text_exact(draw, width - 22, height - 26, f"T{turn_n}", f_ax, parse_color(hi_text_hex), anchor="rm")
        else:
            draw_centered_text(
                draw,
                width / 2,
                (card_y0 + 40 + height - 10) / 2,
                "暂无多轮上下文趋势数据",
                get_font(16, bold=True),
                parse_color(theme.text_muted),
            )

        return img

    # ------------------------------------------------------------------
    # Dedicated DeepSeek Harness (DSH) v2 Indigo-Teal HUD Views (D1-D4)
    # ------------------------------------------------------------------

    @staticmethod
    def _draw_aligned_text(
        draw: ImageDraw.ImageDraw,
        x: float,
        y: float,
        text: str,
        font,
        fill: tuple[int, int, int],
        *,
        anchor: str = "lm",
    ) -> None:
        """Draw optically centered TrueType text (with bitmap-font fallback)."""
        if isinstance(font, ImageFont.FreeTypeFont):
            draw.text((x, y), text, font=font, fill=fill, anchor=anchor)
            return
        if anchor == "mm":
            draw_centered_text(draw, x, y, text, font, fill)
        else:
            draw_text_exact(draw, x, y, text, font, fill, anchor=anchor)

    @classmethod
    def _draw_solid_badge(
        cls,
        draw: ImageDraw.ImageDraw,
        x: float,
        cy: float,
        text: str,
        bg_rgb: tuple[int, int, int],
        *,
        font_size: int = 12,
        pad_x: int = 7,
        height: int = 22,
        fg_rgb: tuple[int, int, int] = (13, 17, 28),
        radius: int = 5,
    ) -> int:
        f_pill = get_font(font_size, bold=True)
        tw, _ = text_size(draw, text, f_pill)
        w = int(tw + pad_x * 2)
        x0 = int(round(x))
        y0 = int(round(cy - height / 2))
        y1 = y0 + height - 1
        mid_y = (y0 + y1) / 2.0
        draw.rounded_rectangle((x0, y0, x0 + w - 1, y1), radius=radius, fill=bg_rgb)
        cls._draw_aligned_text(draw, x0 + (w - 1) / 2.0, mid_y, text, f_pill, fg_rgb, anchor="mm")
        return w

    def _draw_neutral_pill(
        self,
        draw: ImageDraw.ImageDraw,
        x: float,
        cy: float,
        text: str,
        *,
        fg_hex: str | None = None,
        font_size: int = 12,
        pad_x: int = 7,
        height: int = 22,
        radius: int = 5,
    ) -> int:
        f_pill = get_font(font_size, bold=True)
        tw, _ = text_size(draw, text, f_pill)
        w = int(tw + pad_x * 2)
        x0 = int(round(x))
        y0 = int(round(cy - height / 2))
        y1 = y0 + height - 1
        mid_y = (y0 + y1) / 2.0
        draw.rounded_rectangle(
            (x0, y0, x0 + w - 1, y1),
            radius=radius,
            fill=parse_color(self._theme.card_hi),
            outline=parse_color("#334155" if self._theme.classic else self._theme.card_border),
            width=1,
        )
        self._draw_aligned_text(draw, x0 + (w - 1) / 2.0, mid_y, text, f_pill, parse_color(fg_hex or self._theme.text_secondary), anchor="mm")
        return w

    def _draw_dot_pill(
        self,
        draw: ImageDraw.ImageDraw,
        x: float,
        cy: float,
        text: str,
        dot_hex: str,
        *,
        font_size: int = 13,
        pad_x: int = 7,
        height: int = 22,
        radius: int = 5,
    ) -> int:
        f_pill = get_font(font_size, bold=True)
        tw, _ = text_size(draw, text, f_pill)
        dot_r = 3
        dot_gap = 5
        dot_block = (dot_r * 2 + 1) + dot_gap
        w = int(tw + pad_x * 2 + dot_block)
        x0 = int(round(x))
        y0 = int(round(cy - height / 2))
        y1 = y0 + height - 1
        mid_y = (y0 + y1) / 2.0
        draw.rounded_rectangle(
            (x0, y0, x0 + w - 1, y1),
            radius=radius,
            fill=parse_color(self._theme.card_hi),
            outline=parse_color("#334155" if self._theme.classic else self._theme.card_border),
            width=1,
        )
        dot_cx = x0 + pad_x + dot_r
        dot_cy = int(round(mid_y))
        draw.ellipse((dot_cx - dot_r, dot_cy - dot_r, dot_cx + dot_r, dot_cy + dot_r), fill=parse_color(dot_hex))
        self._draw_aligned_text(
            draw,
            x0 + pad_x + dot_block,
            mid_y,
            text,
            f_pill,
            parse_color("#E2E8F0" if self._theme.classic else self._theme.text_primary),
            anchor="lm",
        )
        return w

    @classmethod
    def _draw_danger_pill(
        cls,
        draw: ImageDraw.ImageDraw,
        x: float,
        cy: float,
        text: str,
        *,
        bg_hex: str = "#DC2626",
        font_size: int = 14,
        pad_x: int = 8,
        height: int = 24,
        radius: int = 6,
    ) -> int:
        return cls._draw_solid_badge(
            draw,
            x,
            cy,
            text,
            parse_color(bg_hex),
            font_size=font_size,
            pad_x=pad_x,
            height=height,
            fg_rgb=(255, 255, 255),
            radius=radius,
        )

    @classmethod
    def _draw_dsh_outline_pill(
        cls,
        draw: ImageDraw.ImageDraw,
        x: float,
        cy: float,
        text: str,
        accent_hex: str,
        *,
        bg_hex: str = "#1E293B",
        font_size: int = 13,
        pad_x: int = 7,
        height: int = 22,
        radius: int = 5,
    ) -> int:
        f_pill = get_font(font_size, bold=True)
        tw, _ = text_size(draw, text, f_pill)
        w = int(tw + pad_x * 2)
        x0 = int(round(x))
        y0 = int(round(cy - height / 2))
        y1 = y0 + height - 1
        mid_y = (y0 + y1) / 2.0
        accent_rgb = parse_color(accent_hex)
        draw.rounded_rectangle(
            (x0, y0, x0 + w - 1, y1),
            radius=radius,
            fill=parse_color(bg_hex),
            outline=accent_rgb,
            width=1,
        )
        cls._draw_aligned_text(draw, x0 + (w - 1) / 2.0, mid_y, text, f_pill, accent_rgb, anchor="mm")
        return w

    def _draw_dsh_model_pill(
        self,
        draw: ImageDraw.ImageDraw,
        x: float,
        cy: float,
        text: str,
        is_local: bool,
        *,
        font_size: int = 13,
        pad_x: int = 7,
        height: int = 22,
        radius: int = 5,
    ) -> int:
        dot_hex = self._DSH_OK if is_local else self._DSH_BRAND
        return self._draw_dot_pill(
            draw,
            x,
            cy,
            text,
            dot_hex,
            font_size=font_size,
            pad_x=pad_x,
            height=height,
            radius=radius,
        )

    def _draw_dsh_step_icon(
        self,
        draw: ImageDraw.ImageDraw,
        cx: float,
        cy: float,
        status: str,
        *,
        running_hex: str | None = None,
    ) -> None:
        st = (status or "pending").lower()
        if st == "running":
            col = parse_color(running_hex or self._DSH_BRAND)
            draw.ellipse((cx - 7, cy - 7, cx + 7, cy + 7), outline=col, width=2)
            draw.ellipse((cx - 3, cy - 3, cx + 3, cy + 3), fill=col)
        elif st in ("complete", "done"):
            col = parse_color(self._DSH_COMPLETE_ICON)
            draw.ellipse((cx - 7, cy - 7, cx + 7, cy + 7), outline=col, width=2)
            draw.line([(cx - 3.5, cy), (cx - 1.0, cy + 2.8), (cx + 4.0, cy - 2.6)], fill=col, width=2)
        elif st in ("failed", "killed"):
            col = parse_color(self._DSH_DANGER)
            draw.ellipse((cx - 7, cy - 7, cx + 7, cy + 7), fill=(41, 25, 38) if self._theme.classic else parse_color(self._theme.danger_bg), outline=col, width=2)
            draw.line([(cx - 3, cy - 3), (cx + 3, cy + 3)], fill=col, width=2)
            draw.line([(cx + 3, cy - 3), (cx - 3, cy + 3)], fill=col, width=2)
        else:
            col = parse_color("#475569")
            draw.ellipse((cx - 6.5, cy - 6.5, cx + 6.5, cy + 6.5), outline=col, width=2)

    def _draw_dsh_split_time_bar(
        self,
        draw: ImageDraw.ImageDraw,
        x0: int,
        x1: int,
        y_label: float,
        y_bar: int,
        bar_h: int,
        llm_ms: float,
        tool_ms: float,
        theme,
        *,
        font_size: int = 13,
        model_hex: str | None = None,
        tool_hex: str | None = None,
    ) -> None:
        llm_v = max(0.0, float(llm_ms))
        tool_v = max(0.0, float(tool_ms))
        total = llm_v + tool_v
        if total > 0:
            llm_pct = int(round(llm_v / total * 100.0))
            tool_pct = 100 - llm_pct
            llm_txt = f"模型 {self._format_duration_short(llm_v)} · {llm_pct}%"
            tool_txt = f"工具 {self._format_duration_short(tool_v)} · {tool_pct}%"
        else:
            llm_txt = "模型 --"
            tool_txt = "工具 --"

        f_lbl = get_font(font_size, bold=True)
        model_col = parse_color(model_hex or self._DSH_BRAND)
        tool_col = parse_color(tool_hex or self._DSH_TOOL_TIME)
        text_col = parse_color("#E2E8F0" if theme.classic else theme.text_secondary)

        draw.ellipse((x0, y_label - 3.5, x0 + 7, y_label + 3.5), fill=model_col)
        draw_text_exact(draw, x0 + 12, y_label, llm_txt, f_lbl, text_col, anchor="lm")

        tw_tool, _ = text_size(draw, tool_txt, f_lbl)
        draw.ellipse((x1 - tw_tool - 12, y_label - 3.5, x1 - tw_tool - 5, y_label + 3.5), fill=tool_col)
        draw_text_exact(draw, x1, y_label, tool_txt, f_lbl, text_col, anchor="rm")

        if total > 0:
            draw_segmented_bar(
                draw,
                (x0, y_bar, x1, y_bar + bar_h),
                [(llm_v, model_col), (tool_v, tool_col)],
                total=total,
                track_color=parse_color(theme.track_bg),
                gap=3,
                radius=max(3, bar_h // 2),
            )
        else:
            draw.rounded_rectangle((x0, y_bar, x1, y_bar + bar_h), radius=max(3, bar_h // 2), fill=parse_color(theme.track_bg))

    @staticmethod
    def _select_header_pills(
        avail_w: float,
        *,
        status_w: float,
        warn_w: float,
        model_w: float,
        subagent_w: float,
        status_solid: bool = False,
        max_pills: int = 3,
    ) -> tuple[bool, bool, bool, bool]:
        """Select at most max_pills header pills (source badge excluded).

        Drop order when exceeding max_pills or width: subagent -> model -> warn -> non-solid status.
        Solid danger status (全权限) and the right timer are unconditionally kept.
        """
        candidates: list[tuple[str, float]] = []
        if status_w > 0:
            candidates.append(("status", status_w))
        if warn_w > 0:
            candidates.append(("warn", warn_w))
        if model_w > 0:
            candidates.append(("model", model_w))
        if subagent_w > 0:
            candidates.append(("subagent", subagent_w))

        kept: set[str] = set()
        used = 0.0
        for key, w in candidates:
            if len(kept) >= max_pills and not (key == "status" and status_solid):
                continue
            need = w + 6.0
            if key == "status" and status_solid:
                kept.add(key)
                used += need
            elif used + need <= avail_w:
                kept.add(key)
                used += need
        return (
            "status" in kept,
            "warn" in kept,
            "model" in kept,
            "subagent" in kept,
        )

    def _draw_hud_header_row(
        self,
        draw: ImageDraw.ImageDraw,
        *,
        cy: float,
        width: int,
        source_badge: str,
        brand_hex: str,
        repo_label: str,
        pill_text: str,
        pill_dot_hex: str,
        status_pill: tuple[str, str] | None,
        extra_warn_pill: str | None,
        right_text: str,
        right_color: tuple[int, int, int] = (248, 250, 252),
        right_size: int = 15,
        status_pill_solid: bool = False,
        status_pill_bg_hex: str | None = None,
        subagent_pill: str | None = None,
    ) -> None:
        f_right = get_font(right_size, bold=True)
        rw, _ = text_size(draw, right_text, f_right)
        y0 = int(round(cy - 11))
        y1 = y0 + 21
        mid_y = (y0 + y1) / 2.0
        self._draw_aligned_text(draw, width - 22, mid_y, right_text, f_right, right_color, anchor="rm")
        right_bound = float(width - 22 - rw - 8)

        cx = 22
        cx += self._draw_solid_badge(
            draw, cx, cy, source_badge, parse_color(brand_hex), font_size=12, pad_x=7, height=22,
            fg_rgb=parse_color(self._theme.bg),
        ) + 6

        if status_pill:
            if status_pill_solid:
                status_w = text_size(draw, status_pill[0], get_font(14, bold=True))[0] + 16
            else:
                status_w = text_size(draw, status_pill[0], get_font(13, bold=True))[0] + 14
        else:
            status_w = 0
        warn_w = (text_size(draw, extra_warn_pill, get_font(12, bold=True))[0] + 14) if extra_warn_pill else 0
        pill_w = (text_size(draw, pill_text, get_font(13, bold=True))[0] + 26) if pill_text else 0
        subagent_w = (int(text_size(draw, subagent_pill, get_font(12, bold=True))[0] + 24)) if subagent_pill else 0

        min_repo_reserve = 48.0
        avail_after_repo = max(0.0, right_bound - cx - min_repo_reserve)
        if extra_warn_pill and "·" in extra_warn_pill and width < 400:
            n_src = extra_warn_pill.split(" ", 1)[0].count("·") + 1
            extra_warn_pill = f"{n_src} 源等待"
            warn_w = text_size(draw, extra_warn_pill, get_font(12, bold=True))[0] + 14
        keep_status, keep_warn, keep_model, keep_subagent = self._select_header_pills(
            avail_after_repo,
            status_w=float(status_w),
            warn_w=float(warn_w),
            model_w=float(pill_w),
            subagent_w=float(subagent_w),
            status_solid=status_pill_solid,
            max_pills=3,
        )
        if extra_warn_pill and "·" in extra_warn_pill and not keep_warn:
            n_src = extra_warn_pill.split(" ", 1)[0].count("·") + 1
            compact_warn = f"{n_src} 源等待"
            compact_w = text_size(draw, compact_warn, get_font(12, bold=True))[0] + 14
            k_st, k_w, k_m, k_sa = self._select_header_pills(
                avail_after_repo,
                status_w=float(status_w),
                warn_w=float(compact_w),
                model_w=float(pill_w),
                subagent_w=float(subagent_w),
                status_solid=status_pill_solid,
                max_pills=3,
            )
            if k_w:
                extra_warn_pill = compact_warn
                warn_w = compact_w
                keep_status, keep_warn, keep_model, keep_subagent = k_st, k_w, k_m, k_sa
        used_pills = (
            (status_w + 6.0 if keep_status else 0.0)
            + (warn_w + 6.0 if keep_warn else 0.0)
            + (pill_w + 6.0 if keep_model else 0.0)
            + (subagent_w + 6.0 if keep_subagent else 0.0)
        )

        f_repo = get_font(14, bold=True)
        raw_repo = repo_label or source_badge
        # Decoration only uses genuinely spare space after priority selection.
        if not self._theme.classic and right_bound - cx - used_pills - text_size(draw, raw_repo, f_repo)[0] >= 44:
            draw_bot(draw, int(cx), int(cy), "#FFBC66" if extra_warn_pill else "#79EFCE")
            cx += 42
        if width < 400 and " · " in raw_repo:
            raw_repo = raw_repo.split(" · ")[0].strip() or raw_repo
        max_repo_w = max(24.0, right_bound - cx - used_pills)
        if width < 400:
            repo_fit = _truncate_middle_to_width(draw, raw_repo, f_repo, max_repo_w)
        elif text_size(draw, raw_repo, f_repo)[0] > max_repo_w and " · " in raw_repo:
            repo_part, branch_part = raw_repo.split(" · ", 1)
            prefix = f"{repo_part} · "
            rem_branch_w = max_repo_w - text_size(draw, prefix, f_repo)[0]
            if rem_branch_w >= 36.0:
                repo_fit = prefix + _truncate_middle_to_width(draw, branch_part.strip(), f_repo, rem_branch_w)
            else:
                repo_fit = _truncate_middle_to_width(draw, raw_repo, f_repo, max_repo_w)
        else:
            repo_fit = _truncate_text_to_width(draw, raw_repo, f_repo, max_repo_w)
        self._draw_aligned_text(draw, cx, mid_y, repo_fit, f_repo, parse_color(self._theme.text_secondary), anchor="lm")
        repo_w, _ = text_size(draw, repo_fit, f_repo)
        cx += repo_w + 6

        if keep_model and cx + pill_w <= right_bound:
            cx += self._draw_dot_pill(draw, cx, cy, pill_text, pill_dot_hex, font_size=13, pad_x=7, height=22) + 6

        if keep_subagent and subagent_pill and cx + subagent_w <= right_bound:
            cx += self._draw_dot_pill(draw, cx, cy, subagent_pill, brand_hex, font_size=12, pad_x=6, height=22) + 6

        if keep_status and status_pill is not None and (status_pill_solid or cx + status_w <= right_bound):
            if status_pill_solid:
                cx += self._draw_danger_pill(draw, cx, cy, status_pill[0], bg_hex=status_pill[1]) + 6
            else:
                cx += self._draw_dsh_outline_pill(
                    draw,
                    cx,
                    cy,
                    status_pill[0],
                    status_pill[1],
                    bg_hex=status_pill_bg_hex or self._theme.card_hi,
                    font_size=13,
                    pad_x=7,
                    height=22,
                ) + 6

        if keep_warn and extra_warn_pill and cx + warn_w <= right_bound:
            self._draw_dsh_outline_pill(
                draw,
                cx,
                cy,
                extra_warn_pill,
                self._DSH_WARN,
                bg_hex=self._theme.warn_bg,
                font_size=12,
                pad_x=7,
                height=22,
            )

    def _draw_dsh_header_row(
        self,
        draw: ImageDraw.ImageDraw,
        *,
        cy: float,
        width: int,
        repo_label: str,
        model_badge: str,
        is_local: bool,
        status_pill: tuple[str, str] | None,
        right_text: str,
        right_size: int = 15,
        extra_warn_pill: str | None = None,
        status_pill_solid: bool = False,
        status_pill_bg_hex: str | None = None,
    ) -> None:
        self._draw_hud_header_row(
            draw,
            cy=cy,
            width=width,
            source_badge="DSH",
            brand_hex=self._DSH_BRAND,
            repo_label=repo_label or "DSH",
            pill_text=model_badge or "",
            pill_dot_hex=self._DSH_OK if is_local else self._DSH_BRAND,
            status_pill=status_pill,
            extra_warn_pill=extra_warn_pill,
            right_text=right_text,
            right_color=parse_color(self._theme.text_primary),
            right_size=right_size,
            status_pill_solid=status_pill_solid,
            status_pill_bg_hex=status_pill_bg_hex,
        )

    def _format_dsh_phase_title(self, dsh: DshContextState) -> str:
        if dsh.tasks:
            running_task = next((t for t in dsh.tasks if t.status == "running"), None)
            if running_task is not None:
                return running_task.title
        ph = (dsh.phase or "").lower()
        det = (dsh.phase_detail or "").strip()
        if ph == "tool":
            return f"执行中 · {det}" if det else "执行工具中"
        if ph == "background":
            return f"后台任务 · {det}" if det else "后台任务运行中"
        if ph == "thinking":
            if det.startswith("第 ") or "思考" in det or "推理" in det:
                return det
            return f"深度思考 · {det}" if det else "深度思考中"
        if ph == "compacting":
            return "压缩上下文中"
        if ph == "retrying":
            return f"异常重试 · {det}" if det else "上游异常重试中"
        if ph == "waiting":
            if dsh.waiting is not None:
                if dsh.waiting.kind == "question":
                    return f"等你回答 · {dsh.waiting.reason or dsh.waiting.tool_name}".strip(" ·")
                if dsh.waiting.kind == "plan_review":
                    return "等待评审计划"
                return f"等待审批 · {dsh.waiting.tool_name or dsh.waiting.reason}".strip(" ·")
            return f"等待确认 · {det}" if det else "等待人工确认"
        return det or dsh.title or "正在处理当前会话"

    def _render_dsh_hud_page(
        self,
        page: PageConfig,
        state: AppState,
        dt: datetime,
        width: int,
        height: int,
    ) -> Image.Image:
        """Render DSH D1 (live execution cockpit) or D2 (1M-window efficiency telemetry)."""
        dsh = state.get_dsh_context()
        if dsh.status == "running":
            return self._render_dsh_d1_cockpit(dsh, state, width, height)
        return self._render_dsh_d2_telemetry(dsh, state, width, height)

    def _render_dsh_d1_cockpit(
        self,
        dsh: DshContextState,
        state: AppState,
        width: int,
        height: int,
    ) -> Image.Image:
        theme = self._theme
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        show_music = self._draw_optional_mini_music_bar(draw, state, width, height)
        bottom_y = height - 54 if show_music else height - 10
        narrow = width < 430

        is_yolo = dsh.sandbox_mode == "danger-full-access" and dsh.approval_policy == "never"
        status_pill: tuple[str, str] | None = None
        status_pill_solid = False
        status_pill_bg_hex: str | None = None
        if is_yolo:
            status_pill = ("全权限", theme.danger_solid)
            status_pill_solid = True
        elif dsh.plan_mode_active:
            status_pill = ("PLAN", self._DSH_BRAND_SOFT)
            status_pill_bg_hex = theme.ai_bg

        upper_y1 = 120 if narrow else 106
        top_col = parse_color(self._DSH_DANGER if is_yolo else self._DSH_BRAND)
        draw_card(draw, (10, 10, width - 10, upper_y1), theme, top_accent_color=top_col)

        elapsed_txt = self._format_elapsed_mmss(dsh.elapsed_ms)
        other_wait = self._other_hud_waiting_label(state, "dsh")
        self._draw_dsh_header_row(
            draw,
            cy=29,
            width=width,
            repo_label=dsh.repo_label or "DSH",
            model_badge=dsh.model_badge,
            is_local=dsh.is_local_model,
            status_pill=status_pill,
            right_text=elapsed_txt,
            right_size=15,
            extra_warn_pill=other_wait,
            status_pill_solid=status_pill_solid,
            status_pill_bg_hex=status_pill_bg_hex,
        )

        phase_title = self._format_dsh_phase_title(dsh)
        right_parts: list[str] = []
        if dsh.latest_tps and dsh.latest_tps > 0:
            right_parts.append(f"{dsh.latest_tps:.0f}/s")
        if dsh.phase_elapsed_ms is not None:
            right_parts.append(self._format_duration_short(dsh.phase_elapsed_ms))
        phase_right = " · ".join(p for p in right_parts if p)

        f_phase = get_font(17 if narrow else 18, bold=True)
        f_pr = get_font(14, bold=True)
        pr_w = text_size(draw, phase_right, f_pr)[0] if phase_right else 0
        max_ph_w = max(80.0, float((width - 22) - 22 - (pr_w + 10 if pr_w else 0)))
        draw_text_exact(
            draw,
            22,
            58,
            _truncate_text_to_width(draw, phase_title, f_phase, max_ph_w),
            f_phase,
            parse_color(theme.text_primary),
            anchor="lm",
        )
        if phase_right:
            draw_text_exact(draw, width - 22, 58, phase_right, f_pr, parse_color(self._DSH_BRAND_SOFT), anchor="rm")

        used_str = self._format_tokens_short(dsh.used_tokens)
        pct_str = f"{dsh.used_percent:.1f}%" if dsh.used_percent is not None else "--"
        ctx_mid = f"{used_str} ({pct_str})"
        f_meta = get_font(13, bold=True)

        if dsh.tasks:
            total = max(len(dsh.tasks), dsh.total)
            completed = min(total, dsh.completed)
            pct = float(dsh.percent) if dsh.percent is not None else (completed / total * 100.0 if total > 0 else 0.0)
            left_meta = f"总进度 {round(pct):.0f}% · {completed}/{total}"
            right_meta = (
                f"{ctx_mid} · {dsh.concurrent_running_sessions} 后台"
                if dsh.concurrent_running_sessions > 1
                else ctx_mid
            )
            rm_w = text_size(draw, right_meta, f_meta)[0]
            draw_text_exact(draw, width - 22, 83, right_meta, f_meta, parse_color(theme.text_secondary), anchor="rm")
            draw_text_exact(
                draw,
                22,
                83,
                _truncate_text_to_width(draw, left_meta, f_meta, max(60.0, float(width - 44 - rm_w - 8))),
                f_meta,
                parse_color(theme.text_muted),
                anchor="lm",
            )
            bar_y0 = upper_y1 - 11
            draw_progress_bar(draw, (22, bar_y0, width - 22, bar_y0 + 5), pct, parse_color(self._DSH_BRAND), theme, radius=3)
        else:
            step_n = max(dsh.step_count, dsh.current_step)
            left_meta = f"第 {max(1, dsh.turn_count)} 轮 · {step_n} 步 · {dsh.tool_count} 工具"
            if dsh.last_step_llm_ms and dsh.last_step_llm_ms > 0 and not narrow:
                left_meta += f" · 上步 {self._format_duration_short(dsh.last_step_llm_ms)}"
            extra_bg = max(0, dsh.concurrent_running_sessions - 1)
            bg_pill_txt = f"+{extra_bg} 后台" if extra_bg > 0 else (f"{len(dsh.active_jobs)} 后台任务" if dsh.active_jobs else "")
            bg_pill_w = (text_size(draw, bg_pill_txt, get_font(12, bold=True))[0] + 14) if bg_pill_txt else 0
            cm_w = text_size(draw, ctx_mid, f_meta)[0]
            ctx_x = (width - 22 - bg_pill_w - 6) if bg_pill_txt else (width - 22)
            has_split_bar = (dsh.llm_ms + dsh.tool_ms) > 0
            meta_y = 83 if has_split_bar else 85
            draw_text_exact(draw, ctx_x, meta_y, ctx_mid, f_meta, parse_color(theme.text_secondary), anchor="rm")
            if bg_pill_txt:
                self._draw_neutral_pill(
                    draw,
                    width - 22 - (bg_pill_w - 1),
                    meta_y,
                    bg_pill_txt,
                    fg_hex=theme.text_secondary,
                    font_size=12,
                    pad_x=7,
                    height=20,
                )
            max_lm_w = max(60.0, float(ctx_x - cm_w - 22 - 8))
            draw_text_exact(
                draw,
                22,
                meta_y,
                _truncate_text_to_width(draw, left_meta, f_meta, max_lm_w),
                f_meta,
                parse_color(theme.text_muted),
                anchor="lm",
            )
            if has_split_bar:
                bar_y0 = upper_y1 - 9
                draw_segmented_bar(
                    draw,
                    (22, bar_y0, width - 22, bar_y0 + 4),
                    [
                        (max(0.0, float(dsh.llm_ms)), parse_color(self._DSH_BRAND)),
                        (max(0.0, float(dsh.tool_ms)), parse_color(self._DSH_TOOL_TIME)),
                    ],
                    total=max(1.0, float(dsh.llm_ms + dsh.tool_ms)),
                    track_color=parse_color(theme.track_bg),
                    gap=2,
                    radius=2,
                )

        # Lower Card: Todos sliding window OR live tool & job trajectory
        lower_y0 = upper_y1 + 8
        draw_card(draw, (10, lower_y0, width - 10, bottom_y), theme)
        avail_h = max(80, bottom_y - lower_y0)

        if narrow:
            limit = 5 if show_music else 6
        else:
            limit = 3 if show_music else 4

        f_row = get_font(15, bold=False)
        f_row_b = get_font(15, bold=True)
        f_rmeta = get_font(14, bold=True)

        if dsh.tasks:
            vis_tasks = self._select_visible_tasks(dsh.tasks, limit=limit)
            rows_spec = [
                (
                    t.title,
                    t.status,
                    ("进行中" if t.status == "running" else ("已完成" if t.status in ("complete", "done") else ("失败" if t.status == "failed" else "待执行"))),
                    "",
                    False,
                    False,
                )
                for t in vis_tasks
            ]
        else:
            vis_steps = list(dsh.recent_steps[-limit:])
            if not vis_steps and dsh.status == "running":
                step_n = dsh.current_step if dsh.current_step > 0 else max(1, dsh.step_count + 1)
                ph_low = (dsh.phase or "thinking").lower()
                if ph_low == "compacting":
                    vis_steps = [
                        DshStepItem(
                            step=0,
                            summary="上下文压缩整理中",
                            status="running",
                            phase="compacting",
                            duration_ms=dsh.phase_elapsed_ms,
                        )
                    ]
                elif ph_low == "retrying":
                    vis_steps = [
                        DshStepItem(
                            step=step_n,
                            summary=dsh.retry_reason or "上游请求自动重试中",
                            status="running",
                            phase="retrying",
                            duration_ms=dsh.phase_elapsed_ms,
                        )
                    ]
                elif ph_low == "tool":
                    tool_sum = (dsh.phase_detail or "").strip()
                    if " · " in tool_sum:
                        tool_sum = tool_sum.split(" · ", 1)[1].strip()
                    vis_steps = [
                        DshStepItem(
                            step=step_n,
                            summary=tool_sum or "执行工具中",
                            status="running",
                            phase="tool",
                            duration_ms=dsh.phase_elapsed_ms,
                        )
                    ]
                elif ph_low == "background":
                    vis_steps = [
                        DshStepItem(
                            step=step_n,
                            summary="后台任务运行中",
                            status="running",
                            phase="background",
                            duration_ms=dsh.phase_elapsed_ms,
                        )
                    ]
                elif ph_low == "waiting":
                    vis_steps = [
                        DshStepItem(
                            step=step_n,
                            summary="等待人工确认",
                            status="running",
                            phase="waiting",
                            duration_ms=dsh.phase_elapsed_ms,
                        )
                    ]
                else:
                    vis_steps = [
                        DshStepItem(
                            step=step_n,
                            summary="模型推理决策中",
                            status="running",
                            phase="thinking",
                            duration_ms=dsh.phase_elapsed_ms,
                        )
                    ]

            if not vis_steps:
                draw_centered_text(
                    draw,
                    width / 2,
                    (lower_y0 + bottom_y) / 2,
                    "等待执行步骤…",
                    get_font(16, bold=True),
                    parse_color(theme.text_muted),
                )
                return img

            rows_spec = []
            for st in vis_steps:
                if st.step > 0 and st.summary:
                    lbl = f"第 {st.step} 步 · {st.summary}"
                elif st.step > 0:
                    lbl = f"第 {st.step} 步"
                else:
                    lbl = st.summary or "处理中"
                st_low = (st.status or "complete").lower()
                ph_low = (st.phase or "").lower()
                is_tool_row = st_low == "running" and ph_low in ("tool", "background")
                is_think_row = st_low == "running" and ph_low in ("thinking", "compacting")
                meta_tone = ""
                if st_low == "running":
                    dur_ms = dsh.phase_elapsed_ms if dsh.phase_elapsed_ms is not None else st.duration_ms
                    dur_s = self._format_duration_short(dur_ms)
                    if ph_low == "compacting":
                        meta = f"压缩中 {dur_s}" if dur_s else "压缩中"
                    elif ph_low == "retrying":
                        meta = f"重试 #{max(1, dsh.retry_count)}"
                        meta_tone = "warn"
                    elif ph_low == "waiting":
                        meta = f"等待中 {dur_s}" if dur_s else "等待中"
                        meta_tone = "warn"
                    elif ph_low == "tool":
                        meta = f"执行中 {dur_s}" if dur_s else "执行中"
                    elif ph_low == "background":
                        meta = f"后台 {dur_s}" if dur_s else "后台"
                    else:
                        meta = f"思考中 {dur_s}" if dur_s else "思考中"
                        slow_th = max(20_000.0, float(dsh.last_step_llm_ms or 0.0) * 2.5)
                        if dur_ms is not None and dur_ms > slow_th:
                            meta_tone = "slow"
                elif st_low in ("failed", "killed"):
                    dur_s = self._format_duration_short(st.duration_ms)
                    meta = dur_s or ("killed" if st_low == "killed" else "失败")
                else:
                    meta = self._format_duration_short(st.duration_ms) or "完成"
                rows_spec.append((lbl, st_low, meta, meta_tone, is_tool_row, is_think_row))

        n_rows = max(1, len(rows_spec))
        row_h = min(50, max(40, (avail_h - 10) // max(n_rows, limit)))
        sy = lower_y0 + max(6, (avail_h - n_rows * row_h) // 2)

        for idx, (lbl, st_low, meta, meta_tone, is_tool_row, is_think_row) in enumerate(rows_spec):
            y0 = sy + idx * row_h
            y1 = y0 + row_h - 3
            cy = (y0 + y1) / 2
            is_err = st_low in ("failed", "killed")
            is_run = st_low == "running"
            icon_hex: str | None = None

            if is_run:
                if meta_tone == "warn":
                    run_hex = self._DSH_WARN
                    r_hex = self._DSH_WARN
                    icon_hex = self._DSH_WARN
                elif is_tool_row:
                    run_hex = self._DSH_BRAND
                    r_hex = theme.text_primary
                    icon_hex = self._DSH_BRAND
                elif is_think_row:
                    if meta_tone == "slow":
                        run_hex = self._DSH_BRAND
                        r_hex = self._DSH_BRAND
                        icon_hex = self._DSH_BRAND
                    else:
                        run_hex = self._DSH_BRAND_SOFT
                        r_hex = self._DSH_BRAND_SOFT
                        icon_hex = self._DSH_BRAND_SOFT
                else:
                    run_hex = self._DSH_BRAND
                    r_hex = theme.text_primary
                    icon_hex = self._DSH_BRAND
                draw.rounded_rectangle((18, y0, width - 18, y1), radius=8, fill=parse_color(theme.card_hi))
                draw.rounded_rectangle((20, y0 + 6, 24, y1 - 6), radius=2, fill=parse_color(run_hex))
                lcol = parse_color(theme.text_primary)
                rcol = parse_color(r_hex)
                lf = f_row_b
            elif is_err:
                draw.rounded_rectangle((18, y0, width - 18, y1), radius=8, fill=parse_color(theme.danger_bg))
                lcol, rcol, lf = parse_color("#FCA5A5" if theme.classic else theme.danger), parse_color(self._DSH_DANGER), f_row_b
            elif st_low in ("complete", "done"):
                if idx > 0 and rows_spec[idx - 1][1] not in ("running", "failed", "killed"):
                    draw.line((22, y0 - 1, width - 22, y0 - 1), fill=parse_color(theme.divider), width=1)
                lcol, rcol, lf = parse_color(self._DSH_COMPLETE_TEXT), parse_color(self._DSH_COMPLETE_ICON), f_row
            else:
                if idx > 0 and rows_spec[idx - 1][1] not in ("running", "failed", "killed"):
                    draw.line((22, y0 - 1, width - 22, y0 - 1), fill=parse_color(theme.divider), width=1)
                lcol, rcol, lf = parse_color(theme.subdued), parse_color(theme.subdued), f_row

            self._draw_dsh_step_icon(
                draw,
                37,
                cy,
                st_low,
                running_hex=(icon_hex if is_run else None),
            )
            mw = text_size(draw, meta, f_rmeta)[0]
            draw_text_exact(draw, width - 26, cy, meta, f_rmeta, rcol, anchor="rm")
            max_lbl_w = max(80.0, float(width - 26 - mw - 66))
            draw_text_exact(draw, 54, cy, _truncate_text_to_width(draw, lbl, lf, max_lbl_w), lf, lcol, anchor="lm")

        return img

    def _render_dsh_d2_telemetry(
        self,
        dsh: DshContextState,
        state: AppState,
        width: int,
        height: int,
    ) -> Image.Image:
        theme = self._theme
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        show_music = self._draw_optional_mini_music_bar(draw, state, width, height)
        bottom_y = height - 54 if show_music else height - 10
        narrow = width < 430

        if not dsh.session_id and dsh.used_tokens <= 0 and not dsh.categories:
            draw_card(draw, (10, 10, width - 10, bottom_y), theme, top_accent_color=parse_color(self._DSH_BRAND))
            cy_mid = (10 + bottom_y) / 2
            draw_centered_text(
                draw,
                width / 2,
                cy_mid - 16,
                "等待 DSH 活跃会话",
                get_font(22, bold=True),
                parse_color(theme.text_primary),
            )
            draw_centered_text(
                draw,
                width / 2,
                cy_mid + 18,
                "0 Token 增量采集已就绪，发起会话后自动展示",
                get_font(15, bold=False),
                parse_color(theme.text_secondary),
            )
            return img

        ctx_warn_th = float(self.config.dsh_hud.context_warn_threshold)
        cache_warn_th = float(self.config.dsh_hud.cache_warn_threshold)
        is_ctx_warn = dsh.used_percent is not None and dsh.used_percent >= ctx_warn_th
        cache_drop = (
            dsh.latest_cache_hit_percent is not None
            and dsh.latest_cache_hit_percent < cache_warn_th
            and dsh.used_tokens > 20_000
            and dsh.step_count >= 2
            and dsh.cache_hit_percent is not None
            and dsh.cache_hit_percent >= cache_warn_th
        )
        is_yolo = dsh.sandbox_mode == "danger-full-access" and dsh.approval_policy == "never"

        status_pill: tuple[str, str] | None = None
        status_pill_solid = False
        status_pill_bg_hex: str | None = None
        if dsh.status == "aborted":
            status_pill = ("已中止", self._DSH_DANGER)
            status_pill_bg_hex = theme.danger_bg
        elif is_yolo:
            status_pill = ("全权限", theme.danger_solid)
            status_pill_solid = True
        elif dsh.plan_mode_active:
            status_pill = ("PLAN", self._DSH_BRAND_SOFT)
            status_pill_bg_hex = theme.ai_bg

        upper_y1 = 170 if narrow else 118
        if not state.dsh_collector_ok or dsh.status == "aborted" or is_yolo or cache_drop:
            hero_col = parse_color(self._DSH_DANGER)
        elif is_ctx_warn:
            hero_col = parse_color(self._DSH_WARN)
        else:
            hero_col = parse_color(self._DSH_BRAND)

        draw_card(draw, (10, 10, width - 10, upper_y1), theme, top_accent_color=hero_col)
        turns_steps = f"{dsh.turn_count} 轮 · {dsh.step_count} 步"
        other_wait = self._other_hud_waiting_label(state, "dsh")
        self._draw_dsh_header_row(
            draw,
            cy=29,
            width=width,
            repo_label=dsh.repo_label or "DSH",
            model_badge=dsh.model_badge,
            is_local=dsh.is_local_model,
            status_pill=status_pill,
            right_text=turns_steps,
            right_size=14,
            extra_warn_pill=other_wait,
            status_pill_solid=status_pill_solid,
            status_pill_bg_hex=status_pill_bg_hex,
        )

        used_str = self._format_tokens_short(dsh.used_tokens)
        max_str = self._format_tokens_short(dsh.max_tokens) if dsh.max_tokens > 0 else "--"
        ctx_sub = f"{dsh.used_percent:.1f}% / {max_str}" if dsh.used_percent is not None else "容量未知"

        if cache_drop:
            cache_val = f"骤降 {dsh.latest_cache_hit_percent:.0f}%"
            cache_col = parse_color(self._DSH_DANGER)
        elif dsh.cache_hit_percent is not None:
            cache_val = f"{dsh.cache_hit_percent:.1f}%"
            cache_col = parse_color(theme.text_primary)
        else:
            cache_val = "--"
            cache_col = parse_color(theme.text_muted)
        cache_sub = f"省 {self._format_tokens_short(dsh.total_cache_read_tokens)}" if dsh.total_cache_read_tokens > 0 else "--"

        tps = dsh.latest_tps if (dsh.latest_tps and dsh.latest_tps > 0) else dsh.avg_tps
        tps_val = f"{tps:.0f}/s" if tps and tps > 0 else "--"
        ttft_sub = f"TTFT {dsh.avg_ttft_ms / 1000.0:.1f}s" if dsh.avg_ttft_ms is not None else "TTFT --"

        think_val = f"{dsh.thinking_ratio_percent:.0f}%" if dsh.thinking_ratio_percent is not None else "--"
        total_ms = dsh.llm_ms + dsh.tool_ms
        dur_sub = f"总 {self._format_duration_short(total_ms)}" if total_ms > 0 else (f"总 {self._format_elapsed_mmss(dsh.elapsed_ms)}" if dsh.elapsed_ms else "--")

        ctx_val_col = parse_color(self._DSH_WARN if is_ctx_warn else theme.text_primary)
        kpis = [
            ("上下文", used_str, ctx_sub, self._DSH_BRAND, False, ctx_val_col),
            ("缓存命中", cache_val, cache_sub, self._DSH_DANGER if cache_drop else self._DSH_OK, not cache_drop, cache_col),
            ("输出速度", tps_val, ttft_sub, self._DSH_BRAND_SOFT, False, parse_color(theme.text_primary)),
            ("思考占比", think_val, dur_sub, self._DSH_BRAND_SOFT, False, parse_color(theme.text_primary)),
        ]

        f_kl = get_font(13, bold=True)
        f_kv = get_font(20 if narrow else 21, bold=True)
        f_ks = get_font(13, bold=True)

        if narrow:
            cw = (width - 44) // 2
            for idx, (kl, kv, ks, dot_hex, is_chk, val_col) in enumerate(kpis):
                ci = idx % 2
                ri = idx // 2
                kx = 22 + ci * (cw + 8)
                ky = 48 + ri * 58
                self._draw_kpi_label_with_marker(
                    draw, kx, ky + 7.5, kl, f_kl, dot_hex, parse_color(theme.text_muted), is_check=is_chk
                )
                draw_text_exact(draw, kx, ky + 27, _truncate_text_to_width(draw, kv, f_kv, float(cw - 4)), f_kv, val_col, anchor="lm")
                draw_text_exact(draw, kx, ky + 47, _truncate_text_to_width(draw, ks, f_ks, float(cw - 4)), f_ks, parse_color(theme.text_secondary), anchor="lm")
        else:
            inner_w = width - 44
            col_w = inner_w // 4
            for idx, (kl, kv, ks, dot_hex, is_chk, val_col) in enumerate(kpis):
                kx = 22 + idx * col_w
                if idx > 0:
                    draw.line((kx - 6, 47, kx - 6, 105), fill=parse_color(theme.divider), width=1)
                self._draw_kpi_label_with_marker(
                    draw, kx, 54, kl, f_kl, dot_hex, parse_color(theme.text_muted), is_check=is_chk
                )
                f_kv_fit = f_kv if text_size(draw, kv, f_kv)[0] <= col_w - 10 else get_font(17, bold=True)
                draw_text_exact(draw, kx, 77, _truncate_text_to_width(draw, kv, f_kv_fit, float(col_w - 8)), f_kv_fit, val_col, anchor="lm")
                sub_col = parse_color(self._DSH_BRAND_SOFT if idx == 0 else theme.text_secondary)
                draw_text_exact(draw, kx, 99, _truncate_text_to_width(draw, ks, f_ks, float(col_w - 8)), f_ks, sub_col, anchor="lm")

        buckets = list(dsh.categories[:4])

        # Lower Card: LLM vs Tool split bar + 2x2 bucket grid
        lower_y0 = upper_y1 + 8
        draw_card(draw, (10, lower_y0, width - 10, bottom_y), theme)
        pad_top = 13 if (narrow or not show_music) else 10
        y_lbl = lower_y0 + pad_top + 6
        y_split = int(y_lbl + 13)
        self._draw_dsh_split_time_bar(
            draw,
            22,
            width - 22,
            y_lbl,
            y_split,
            8,
            dsh.llm_ms,
            dsh.tool_ms,
            theme,
            font_size=13,
        )

        div_y = y_split + (18 if (narrow or not show_music) else 14)
        draw.line((22, div_y, width - 22, div_y), fill=parse_color(theme.divider), width=1)

        if not buckets:
            draw_centered_text(
                draw,
                width / 2,
                (div_y + bottom_y) / 2,
                "暂无分类明细",
                get_font(16, bold=True),
                parse_color(theme.text_muted),
            )
            return img

        f_bname = get_font(15, bold=True)
        f_bval = get_font(15, bold=True)
        max_tok = max((cat.tokens for cat in buckets), default=1)
        grid_top = div_y + (12 if (narrow or not show_music) else 9)

        display_buckets = self._order_dsh_categories_by_key(buckets)
        if narrow:
            avail_grid = max(120, bottom_y - grid_top - 10)
            row_h = min(64, max(42, avail_grid // max(1, len(display_buckets))))
            for idx, cat in enumerate(display_buckets):
                cy = grid_top + idx * row_h + 13
                col = parse_color(cat.color)
                draw.ellipse((22, cy - 4.5, 31, cy + 4.5), fill=col)
                draw_text_exact(draw, 39, cy, cat.label, f_bname, parse_color(theme.text_primary), anchor="lm")
                draw_text_exact(draw, width - 22, cy, self._format_tokens_short(cat.tokens), f_bval, parse_color(theme.text_secondary), anchor="rm")
                pct_val = (cat.tokens / max(1.0, float(max_tok))) * 100.0 if cat.tokens > 0 else 0.0
                draw_progress_bar(draw, (22, int(cy + 14), width - 22, int(cy + 20)), pct_val, col, theme, radius=3)
        else:
            gap_x = 18
            cell_w = (width - 44 - gap_x) // 2
            avail_grid = max(68, bottom_y - grid_top - 8)
            row_h = max(36, avail_grid // 2)
            for idx, cat in enumerate(display_buckets):
                ci = idx % 2
                ri = idx // 2
                cx0 = 22 + ci * (cell_w + gap_x)
                cx1 = cx0 + cell_w
                cy = grid_top + ri * row_h + 11
                col = parse_color(cat.color)
                draw.ellipse((cx0, cy - 4.5, cx0 + 9, cy + 4.5), fill=col)
                draw_text_exact(draw, cx0 + 16, cy, cat.label, f_bname, parse_color(theme.text_primary), anchor="lm")
                draw_text_exact(draw, cx1, cy, self._format_tokens_short(cat.tokens), f_bval, parse_color(theme.text_secondary), anchor="rm")
                bar_y = int(cy + (14 if show_music else 16))
                pct_val = (cat.tokens / max(1.0, float(max_tok))) * 100.0 if cat.tokens > 0 else 0.0
                draw_progress_bar(draw, (cx0, bar_y, cx1, bar_y + 6), pct_val, col, theme, radius=3)

        return img

    def _render_dsh_trends_overlay(self, overlay: DshTrendsOverlay, width: int, height: int) -> Image.Image:
        """Render DSH D4 session health KPI tiles + LLM/Tool split bar + context growth curve."""
        theme = self._theme
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        tps_val = f"{overlay.latest_tps:.0f}/s" if overlay.latest_tps and overlay.latest_tps > 0 else "--"
        ttft_val = f"{overlay.avg_ttft_sec:.1f}s" if overlay.avg_ttft_sec is not None else "--"
        cache_val = f"{overlay.cache_hit_percent:.1f}%" if overlay.cache_hit_percent is not None else "--"
        think_val = f"{overlay.thinking_percent:.0f}%" if overlay.thinking_percent is not None else "--"

        narrow = width < 430
        kpis = [
            ("最新速度", tps_val),
            ("平均 TTFT", ttft_val),
            ("缓存命中", cache_val),
            ("思考占比", think_val),
        ]
        gap = 8
        f_kl = get_font(13, bold=True)
        brand_col = parse_color(self._DSH_BRAND)

        if narrow:
            cw = (width - 20 - gap) // 2
            tile_h = 70
            for idx, (kl, kv) in enumerate(kpis):
                ci = idx % 2
                ri = idx // 2
                x0 = 10 + ci * (cw + gap)
                y0 = 10 + ri * (tile_h + gap)
                draw_card(draw, (x0, y0, x0 + cw, y0 + tile_h), theme, top_accent_color=brand_col)
                is_chk = kl == "缓存命中"
                dot_hex = self._DSH_OK if is_chk else (self._DSH_BRAND_SOFT if kl == "思考占比" else self._DSH_BRAND)
                self._draw_kpi_label_with_marker(
                    draw, x0 + 11, y0 + 18, kl, f_kl, dot_hex, parse_color(theme.text_muted), is_check=is_chk
                )
                f_kv = get_font(22, bold=True)
                if text_size(draw, kv, f_kv)[0] > cw - 20:
                    f_kv = get_font(18, bold=True)
                draw_text_exact(draw, x0 + 11, y0 + 47, kv, f_kv, parse_color(theme.text_primary), anchor="lm")
            split_y0 = 10 + tile_h * 2 + gap * 2
        else:
            cw = (width - 20 - gap * 3) // 4
            for idx, (kl, kv) in enumerate(kpis):
                x0 = 10 + idx * (cw + gap)
                draw_card(draw, (x0, 10, x0 + cw, 88), theme, top_accent_color=brand_col)
                is_chk = kl == "缓存命中"
                dot_hex = self._DSH_OK if is_chk else (self._DSH_BRAND_SOFT if kl == "思考占比" else self._DSH_BRAND)
                self._draw_kpi_label_with_marker(
                    draw, x0 + 11, 27, kl, f_kl, dot_hex, parse_color(theme.text_muted), is_check=is_chk
                )
                f_kv = get_font(22, bold=True)
                if text_size(draw, kv, f_kv)[0] > cw - 20:
                    f_kv = get_font(18, bold=True)
                draw_text_exact(draw, x0 + 11, 60, kv, f_kv, parse_color(theme.text_primary), anchor="lm")
            split_y0 = 96

        # Middle LLM vs Tool split bar card
        split_y1 = split_y0 + 40
        draw_card(draw, (10, split_y0, width - 10, split_y1), theme)
        self._draw_dsh_split_time_bar(
            draw,
            22,
            width - 22,
            split_y0 + 12,
            split_y0 + 25,
            6,
            overlay.llm_ms,
            overlay.tool_ms,
            theme,
            font_size=12,
        )

        # Lower sparkline card
        card_y0 = split_y1 + 8
        draw_card(draw, (10, card_y0, width - 10, height - 10), theme)
        hist = [float(v) for v in overlay.context_history if v > 0]
        turn_n = len(hist)
        card_title = f"趋势 ({turn_n} 轮)" if narrow else (f"上下文趋势 ({turn_n} 轮)" if turn_n else "上下文趋势")
        f_ct = get_font(15, bold=True)
        title_y = card_y0 + 21
        px = 22
        px += self._draw_solid_badge(draw, px, title_y, "DSH", brand_col, fg_rgb=parse_color(theme.bg)) + 7
        self._draw_aligned_text(draw, px, title_y, card_title, f_ct, parse_color(theme.text_primary), anchor="lm")
        ct_w = text_size(draw, card_title, f_ct)[0]

        range_str = ""
        range_w = 0
        if hist:
            first_str = self._format_tokens_short(int(hist[0]))
            last_str = self._format_tokens_short(int(hist[-1]))
            range_str = f"{first_str} → {last_str}" if turn_n > 1 else last_str
            range_w = text_size(draw, range_str, get_font(14, bold=True))[0]

        px += ct_w + 8
        max_pill_x = width - 22 - range_w - 8
        if overlay.turns_steps_badge:
            bw = text_size(draw, overlay.turns_steps_badge, get_font(12, bold=True))[0] + 14
            if px + bw < max_pill_x:
                px += self._draw_dsh_outline_pill(draw, px, title_y, overlay.turns_steps_badge, self._DSH_BRAND, bg_hex=theme.card_hi, font_size=12, pad_x=7, height=21) + 6
        if overlay.compaction_count > 0:
            comp_txt = f"压缩 {overlay.compaction_count} 次"
            cw_p = text_size(draw, comp_txt, get_font(12, bold=True))[0] + 14
            if px + cw_p < max_pill_x:
                self._draw_dsh_outline_pill(draw, px, title_y, comp_txt, self._DSH_BRAND_SOFT, bg_hex=theme.card_hi, font_size=12, pad_x=7, height=21)

        if hist:
            self._draw_aligned_text(
                draw,
                width - 22,
                title_y,
                range_str,
                get_font(14, bold=True),
                parse_color(self._DSH_BRAND_SOFT),
                anchor="rm",
            )
            if self._is_sparkline_insufficient(hist):
                draw_centered_text(
                    draw,
                    width / 2,
                    (card_y0 + 38 + height - 10) / 2,
                    "数据不足",
                    get_font(15, bold=True),
                    parse_color(theme.text_muted),
                )
            else:
                is_flat = self._is_sparkline_flat(hist, flat_threshold=1000.0)
                chart_min, chart_max, comp_markers = self._auto_scale_history(hist)
                chart_mid = (chart_min + chart_max) / 2.0
                y_lbls = (
                    self._format_tokens_short(int(round(chart_max))),
                    self._format_tokens_short(int(round(chart_mid))),
                    self._format_tokens_short(int(round(chart_min))),
                )
                draw_sparkline(
                    draw,
                    (22, card_y0 + 44, width - 22, height - 42),
                    hist,
                    brand_col,
                    theme,
                    max_val=chart_max,
                    min_val=chart_min,
                    y_labels=y_lbls,
                    markers=comp_markers,
                    line_width=3,
                    last_dot_radius=2,
                )
                if is_flat:
                    draw_text_exact(
                        draw,
                        width - 24,
                        card_y0 + 48,
                        "无明显变化",
                        get_font(12, bold=False),
                        parse_color(theme.text_muted),
                        anchor="rt",
                    )
                f_ax = get_font(13, bold=True)
                draw_text_exact(draw, 22, height - 24, "T1", f_ax, parse_color(theme.text_muted), anchor="lm")
                if turn_n >= 3:
                    mid_t = f"T{(turn_n + 1) // 2}"
                    draw_text_exact(draw, width / 2, height - 24, mid_t, f_ax, parse_color(theme.text_muted), anchor="cm")
                cur_pct = (
                    f"{hist[-1] / overlay.max_tokens * 100.0:.1f}% / {self._format_tokens_short(overlay.max_tokens)}"
                    if overlay.max_tokens > 0
                    else last_str
                )
                right_ax = f"现在 ({cur_pct}) · {overlay.elapsed_text}"
                draw_text_exact(draw, width - 22, height - 24, right_ax, f_ax, parse_color(self._DSH_BRAND_SOFT), anchor="rm")
        else:
            draw_centered_text(
                draw,
                width / 2,
                (card_y0 + 38 + height - 10) / 2,
                "暂无多轮上下文趋势数据",
                get_font(16, bold=True),
                parse_color(theme.text_muted),
            )

        return img
