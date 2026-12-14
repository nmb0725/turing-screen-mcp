"""Multi-page PIL frame renderer supporting dashboards and temporary overlays."""

from __future__ import annotations

from datetime import datetime
import time

from PIL import Image, ImageDraw, ImageOps

from ..state import (
    AiContextState,
    AiTaskItem,
    AiTrendsOverlay,
    AppState,
    CardOverlay,
    ChartOverlay,
    ImageOverlay,
    NoticeOverlay,
)
from .config import AppConfig, PageConfig, SensorSlotConfig
from .fonts import get_font
from .widgets import (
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


def _format_rate_kbps(kbps: float) -> str:
    if kbps >= 1024.0:
        return f"{kbps / 1024.0:.1f} MB/s"
    if kbps >= 10.0:
        return f"{kbps:.0f} KB/s"
    return f"{kbps:.1f} KB/s"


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


class PageRenderer:
    """Renders active dashboard pages or temporary overlays into 480x320 / 320x480 RGB images."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self._pages_by_id: dict[str, PageConfig] = {p.id: p for p in config.pages}

    def render(self, state: AppState, now: datetime | None = None) -> Image.Image:
        dt = now or datetime.now()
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
                default_theme=state.chart_theme or self.config.theme.chart_theme,
            )
        if isinstance(overlay, AiTrendsOverlay):
            return self._render_ai_trends_overlay(overlay, width, height)

        page = self._pages_by_id.get(state.active_page_id) or self.config.pages[0]
        if page.type == "desk_home":
            if (
                self.config.ai_hud.enabled
                and self.config.ai_hud.auto_switch
                and state.ai_auto_active
                and not state.ai_auto_suppressed
            ):
                return self._render_ai_hud_page(page, state, dt, width, height)
            if state.media_auto_active and not state.media_auto_suppressed and self.config.media.auto_switch:
                return self._render_now_playing_page(page, state, dt, width, height, auto_mode=True)
            return self._render_desk_home_page(page, state, dt, width, height)
        if page.type == "ai_hud":
            return self._render_ai_hud_page(page, state, dt, width, height)
        if page.type == "event_feed":
            return self._render_event_feed_page(page, state, dt, width, height)
        if page.type == "now_playing":
            return self._render_now_playing_page(page, state, dt, width, height, auto_mode=False)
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
        theme = self.config.theme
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
        font_xs = get_font(11, bold=False)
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
        theme = self.config.theme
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
        font_sub = get_font(11, bold=False)
        font_big = get_font(19, bold=True)
        for col_x, lbl, val in ((258, "CPU", pc1_cpu), (328, "GPU", pc1_gpu), (398, "MEM", pc1_mem)):
            draw.text((col_x, 172), lbl, font=font_sub, fill=parse_color(theme.text_muted))
            draw.text((col_x, 187), f"{val}%", font=font_big, fill=parse_color(theme.text_primary))
        pi_temp = state.get_sensor_str("pi_temp", "--")
        pi_disk = state.get_sensor_str("pi_disk", "--")
        draw.text((258, 216), f"树莓派 {pi_temp}°C · 磁盘 {pi_disk}", font=get_font(11, bold=False), fill=parse_color(theme.text_muted))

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
        theme = self.config.theme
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
            ("R3D 路由温度", f"{state.get_sensor_str('r3d_temp', '--')}°C", "XiaoQiang CPU", parse_color(theme.danger)),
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
        theme = self.config.theme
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
        img = Image.new("RGB", (width, height), (0, 0, 0))
        draw = ImageDraw.Draw(img)

        hhmm = dt.strftime("%H:%M")
        draw_centered_text(draw, width / 2, 92, hhmm, get_font(124, bold=True), (175, 192, 214))

        weekday = _WEEKDAYS_ZH[dt.weekday()]
        date_txt = f"{dt.month}月{dt.day}日  {weekday}"
        draw_centered_text(draw, width / 2, 184, date_txt, get_font(20, bold=False), (110, 128, 150))

        w_desc = state.get_sensor_str(page.weather.desc_key, "--")
        w_temp = state.get_sensor_str(page.weather.temp_key, "--")
        w_hum = state.get_sensor_str("weather_hum", "--")
        temp_txt = f"{w_temp}°C" if w_temp != "--" else "--"
        hum_txt = f"湿度 {w_hum}%" if w_hum != "--" else "湿度 --"

        segments = [
            (w_desc, parse_color("#60A5FA"), True),
            ("  ·  ", (75, 92, 112), False),
            (temp_txt, (185, 205, 225), True),
            ("  ·  ", (75, 92, 112), False),
            (hum_txt, (115, 145, 175), False),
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
        theme = self.config.theme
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
        theme = self.config.theme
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
        theme = self.config.theme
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
        draw_centered_text(draw, (pill_x0 + pill_x1) / 2, (pill_y0 + pill_y1) / 2, tag, f_tag, (11, 16, 32))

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
            draw_text_exact(draw, 30, by, line, f_body, parse_color("#CBD5E1"), anchor="lt")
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
        theme = self.config.theme
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        level = (overlay.level or "info").lower()
        if level in ("alert", "error", "danger"):
            accent = parse_color(theme.danger)
            default_pill = "异常告警"
        elif level in ("warn", "warning"):
            accent = parse_color(theme.warn)
            default_pill = "等待确认"
        elif level in ("ok", "success"):
            accent = parse_color(theme.ok)
            default_pill = "任务完成"
        else:
            accent = parse_color(theme.accent)
            default_pill = "Antigravity"

        draw_card(draw, (10, 10, width - 10, height - 10), theme, accent_color=accent, radius=12)

        pill_txt = overlay.source_badge or default_pill
        f_pill = get_font(17, bold=True)
        pw, _ = text_size(draw, pill_txt, f_pill)
        px0, py0 = 30, 22
        px1 = px0 + pw + 24
        py1 = py0 + 36
        draw.rounded_rectangle((px0, py0, px1, py1), radius=10, fill=accent)
        draw_centered_text(draw, (px0 + px1) / 2, (py0 + py1) / 2, pill_txt, f_pill, (11, 16, 32))

        if overlay.sub_tag:
            f_tag = get_font(15, bold=True)
            tag_txt = _truncate_text_to_width(draw, overlay.sub_tag, f_tag, max(60.0, float(width - px1 - 154)))
            tw, _ = text_size(draw, tag_txt, f_tag)
            tx0 = px1 + 10
            tx1 = tx0 + tw + 20
            draw.rounded_rectangle(
                (tx0, py0 + 2, tx1, py1 - 2),
                radius=9,
                fill=parse_color("#1E293B"),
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

        f_body = get_font(19, bold=False)
        body_lines = wrap_text(draw, overlay.body, f_body, max_text_w, max_lines=4)
        by = ty + 10
        body_bottom = 248 if overlay.meta_text else 276
        for line in body_lines:
            if by + 23 > body_bottom:
                break
            draw_text_exact(draw, 30, by, line, f_body, parse_color("#CBD5E1"), anchor="lt")
            by += 28

        if overlay.meta_text:
            f_meta = get_font(15, bold=False)
            fit_meta = _truncate_text_to_width(draw, overlay.meta_text, f_meta, max_text_w)
            draw_text_exact(draw, 30, 262, fit_meta, f_meta, parse_color(theme.text_muted), anchor="lt")

        ratio = overlay.bar_ratio
        if ratio is None and overlay.expires_at is not None:
            rem_f = max(0.0, overlay.expires_at - now_ts)
            total_f = overlay.duration_sec if (overlay.duration_sec and overlay.duration_sec > 0) else max(rem_f, 1.0)
            ratio = max(0.0, min(1.0, rem_f / total_f))
        if ratio is not None:
            bx0, by0, bx1, by1 = 30, 288, width - 26, 296
            draw.rounded_rectangle((bx0, by0, bx1, by1), radius=4, fill=parse_color(theme.track_bg))
            fill_x1 = max(bx0 + 8, int(bx0 + (bx1 - bx0) * max(0.0, min(1.0, float(ratio)))))
            draw.rounded_rectangle((bx0, by0, fill_x1, by1), radius=4, fill=accent)

        return img

    def _render_image_overlay(self, overlay: ImageOverlay, width: int, height: int) -> Image.Image:
        theme = self.config.theme
        canvas = Image.new("RGB", (width, height), (0, 0, 0))
        has_bar = bool(overlay.caption or overlay.expires_at is not None)
        if not has_bar:
            fitted = ImageOps.contain(overlay.image, (width, height), method=Image.Resampling.LANCZOS)
            canvas.paste(fitted, ((width - fitted.width) // 2, (height - fitted.height) // 2))
            return canvas

        # Option 3: 50px bold top bar + 16:9 zero-crop image below
        bar_h = 50
        avail_h = max(1, height - bar_h)
        fitted = ImageOps.contain(overlay.image, (width, avail_h), method=Image.Resampling.LANCZOS)
        ox = (width - fitted.width) // 2
        oy = bar_h + (avail_h - fitted.height) // 2
        canvas.paste(fitted, (ox, oy))

        draw = ImageDraw.Draw(canvas)
        is_cam = overlay.overlay_key.startswith("camera:") or any(
            k in overlay.caption for k in ("门前", "摄像", "抓拍", "CAM")
        )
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
        theme = self.config.theme
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        accent = parse_color(theme.accent)
        draw_top_bar(
            draw,
            width,
            overlay.title,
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
        has_chart = len(overlay.chart_values) >= 2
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
            font_label = get_font(12, bold=False)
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
                draw.text((x0 + 14, y0 + 10), item.label[:18], font=font_label, fill=parse_color(theme.text_muted))
                val_y = y0 + (34 if card_h >= 68 else 26)
                draw.text((x0 + 14, val_y), item.value[:14], font=font_val, fill=parse_color(theme.text_primary))
                if item.unit:
                    vw, _ = text_size(draw, item.value[:14], font_val)
                    if x0 + 18 + vw < x1 - 12:
                        draw.text((x0 + 18 + vw, val_y + 6), item.unit, font=font_unit, fill=item_accent)

        if has_chart:
            cy0 = grid_bottom + 8
            cy1 = bottom_limit
            draw_card(draw, (12, cy0, width - 12, cy1), theme)
            max_v = max(max(overlay.chart_values), 1.0)
            draw_sparkline(draw, (22, cy0 + 12, width - 22, cy1 - 10), overlay.chart_values, accent, theme, max_val=max_v)

        if overlay.footer:
            draw.text((14, height - 24), overlay.footer[:54], font=get_font(12, bold=False), fill=parse_color(theme.text_muted))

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
        theme = self.config.theme
        pal = get_chart_palette(overlay.theme or default_theme or theme.chart_theme)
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
        theme = self.config.theme
        alerts: list[tuple[str, str, str]] = []

        washer = state.get_sensor_str("washer_left", "--").strip()
        if washer not in ("--", "", "待机", "0", "0:00", "unavailable", "unknown"):
            washer_name = state.get_sensor_label("washer_left", "洗衣机")
            alerts.append((f"{washer_name} · 剩 {washer}", "info", theme.accent))

        for key, fallback_name in (
            ("rack_fan", "弱电风扇"),
            ("soup_cooker", "煲汤插座"),
        ):
            if state.get_sensor_str(key, "").strip().lower() == "on":
                dev_name = state.get_sensor_label(key, fallback_name)
                alerts.append((f"{dev_name} · 开启中", "warn", theme.warn))

        active_blanket_names: list[str] = []
        for b_key in ("blanket_main", "blanket_plug"):
            if state.get_sensor_str(b_key, "").strip().lower() == "on":
                b_name = state.get_sensor_label(b_key, "电热毯")
                if b_name not in active_blanket_names:
                    active_blanket_names.append(b_name)
        for b_name in active_blanket_names:
            alerts.append((f"{b_name} · 开启中", "warn", theme.warn))

        if state.get_sensor_str("door_plug", "").strip().lower() == "on":
            door_name = state.get_sensor_label("door_plug", "门外插座")
            alerts.append((f"{door_name} · 开启中", "info", theme.accent))

        dry_hum = self._parse_float_safe(state.get_sensor_str("drybox_hum", ""))
        if dry_hum is not None and dry_hum > 60.0:
            dry_name = state.get_sensor_label("drybox_hum", "干燥箱")
            alerts.append((f"{dry_name}偏湿 {dry_hum:.0f}%", "warn", theme.warn))

        rack_temp = self._parse_float_safe(state.get_sensor_str("rack_temp", ""))
        if rack_temp is not None and rack_temp > 35.0:
            rack_name = state.get_sensor_label("rack_temp", "弱电箱")
            alerts.append((f"{rack_name}高温 {rack_temp:.1f}°", "danger", theme.danger))

        r3d_temp = self._parse_float_safe(state.get_sensor_str("r3d_temp", ""))
        if r3d_temp is not None and r3d_temp > 65.0:
            r3d_name = state.get_sensor_label("r3d_temp", "R3D")
            alerts.append((f"{r3d_name} 高温 {r3d_temp:.0f}°", "danger", theme.danger))

        pi_temp = self._parse_float_safe(state.get_sensor_str("pi_temp", ""))
        if pi_temp is not None and pi_temp > 70.0:
            pi_name = state.get_sensor_label("pi_temp", "树莓派")
            alerts.append((f"{pi_name}高温 {pi_temp:.1f}°", "danger", theme.danger))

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
        theme = self.config.theme
        palette_map = {
            "info": ("#132A3E", "#E0F2FE", "#0284C7", theme.accent),
            "warn": ("#2E2412", "#FEF3C7", "#D97706", theme.warn),
            "danger": ("#33151B", "#FEE2E2", "#DC2626", theme.danger),
            "ok": ("#102922", "#A7F3D0", "#059669", theme.ok),
            "muted": ("#171F30", "#CBD5E1", "#334155", theme.text_muted),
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
    def _format_mmss(sec: float) -> str:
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
        theme = self.config.theme
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        # Option C: full-height upper cards without top bar; float compact OFFLINE badge only if disconnected
        left_x1 = 278
        upper_y1 = 216
        draw_card(draw, (10, 10, left_x1, upper_y1), theme)
        cx_left = (10 + left_x1) / 2
        hhmm = dt.strftime("%H:%M")
        f_clk = get_font(100, bold=True)
        if text_size(draw, hhmm, f_clk)[0] > (left_x1 - 10) - 16:
            f_clk = get_font(92, bold=True)
        draw_centered_text(draw, cx_left, 88, hhmm, f_clk, parse_color(theme.text_primary))
        weekday_zh = _WEEKDAYS_ZH[dt.weekday()]
        draw_centered_text(
            draw,
            cx_left,
            170,
            f"{dt.month}月{dt.day}日  星期{weekday_zh[-1]}",
            get_font(20, bold=True),
            parse_color("#CBD5E1"),
        )
        motion_time = state.get_sensor_str("door_motion_time", "").strip()
        if motion_time and motion_time != "--":
            draw_centered_text(
                draw,
                cx_left,
                198,
                f"门前 {motion_time}",
                get_font(13, bold=False),
                parse_color(theme.text_muted),
            )
        if not state.ha_connected:
            draw.rounded_rectangle((18, 18, 76, 36), radius=5, fill=parse_color(theme.warn))
            draw_centered_text(draw, 47, 27, "OFFLINE", get_font(11, bold=True), (15, 23, 42))

        # Upper right: large current weather + spacious 3-day HA forecast
        right_x0 = 286
        draw_card(draw, (right_x0, 10, width - 10, upper_y1), theme, top_accent_color=parse_color(theme.accent))
        w_temp, w_desc, _, _ = self._weather_summary_lines(state, page)
        w_hum = state.get_sensor_str("weather_hum", "--")
        temp_label = f"{w_temp}°" if w_temp != "--" else "--"
        f_cur_temp = get_font(38, bold=True)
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
        f_desc = get_font(20, bold=True)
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
            56,
            today_rng,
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
                cond_col = theme.accent if "雨" in d.condition or "雪" in d.condition else "#CBD5E1"
                rng_txt = (
                    f"{d.temp_low:.0f}/{d.temp_high:.0f}°"
                    if d.temp_low is not None and d.temp_high is not None
                    else "--"
                )
                draw_text_exact(draw, right_x0 + 12, fy, d.label, f_day, parse_color(theme.text_primary), anchor="lm")
                draw_text_exact(draw, right_x0 + 54, fy, d.condition[:3], f_cond, parse_color(cond_col), anchor="lm")
                draw_text_exact(draw, width - 20, fy, rng_txt, f_rng, parse_color(theme.text_muted), anchor="rm")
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
        theme = self.config.theme
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        # Option 4: top-left clock/weather + top-right latest hero event + bottom 3-item timeline
        draw_card(draw, (10, 10, 186, 146), theme)
        draw_centered_text(draw, 98, 52, dt.strftime("%H:%M"), get_font(54, bold=True), parse_color(theme.text_primary))
        draw_centered_text(
            draw,
            98,
            94,
            f"{dt.month}月{dt.day}日  {_WEEKDAYS_ZH[dt.weekday()]}",
            get_font(16, bold=True),
            parse_color("#CBD5E1"),
        )
        w_temp, w_desc, _, _ = self._weather_summary_lines(state, page)
        wx_str = f"{w_temp}°  {w_desc}" if w_temp != "--" else w_desc
        f_wx = get_font(19, bold=True)
        wx_fit = _truncate_text_to_width(draw, wx_str, f_wx, 162.0)
        draw_centered_text(draw, 98, 124, wx_fit, f_wx, parse_color(theme.accent))
        if not state.ha_connected:
            draw.rounded_rectangle((16, 16, 74, 34), radius=5, fill=parse_color(theme.warn))
            draw_centered_text(draw, 45, 25, "OFFLINE", get_font(11, bold=True), (15, 23, 42))

        events = state.get_recent_events(limit=4)
        level_colors = {
            "warn": theme.warn,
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
                    parse_color("#E2E8F0"),
                    anchor="lt",
                )
            else:
                f_hero = get_font(20, bold=True)
                hero_lines = wrap_text(draw, ev0.title, f_hero, max_width=max_hero_w)[:2]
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
            draw_centered_text(draw, cx_hero, 98, "门前/家电动作会显示在此", get_font(13, bold=False), parse_color("#64748B"))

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
                    draw.line((24, ey - 25, width - 24, ey - 25), fill=parse_color("#1D273E"), width=1)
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
            draw_centered_text(draw, width / 2, 232, "更多动态将按时间线排列在此", get_font(15, bold=False), parse_color("#64748B"))

        return img

    def _render_now_playing_page(
        self,
        page: PageConfig,
        state: AppState,
        dt: datetime,
        width: int,
        height: int,
        auto_mode: bool = False,
    ) -> Image.Image:
        theme = self.config.theme
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        media = state.get_media()

        # Option 1: top large clock + weather bar, bottom 164px cover + large track info
        draw_card(draw, (10, 10, width - 10, 96), theme)
        draw_text_exact(
            draw,
            24,
            53,
            dt.strftime("%H:%M"),
            get_font(64, bold=True),
            parse_color(theme.text_primary),
            anchor="lm",
        )
        draw_text_exact(
            draw,
            206,
            40,
            f"{dt.month}月{dt.day}日",
            get_font(18, bold=True),
            parse_color("#CBD5E1"),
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
            today_rng,
            get_font(14, bold=False),
            parse_color(theme.text_muted),
            anchor="rm",
        )

        # Lower Now Playing card
        accent_hex = "#EF4444" if media.is_playing else theme.accent
        draw_card(draw, (10, 104, width - 10, height - 10), theme, accent_color=parse_color(accent_hex))

        if media.title:
            art_box = (26, 126, 190, 290)
            if media.artwork is not None:
                cover = ImageOps.fit(media.artwork.convert("RGB"), (164, 164), method=Image.Resampling.LANCZOS)
            else:
                cover = Image.new("RGB", (164, 164), (22, 32, 54))
                cd = ImageDraw.Draw(cover)
                cd.ellipse((20, 20, 144, 144), fill=(15, 23, 42), outline=parse_color(theme.accent), width=4)
                cd.ellipse((68, 68, 96, 96), fill=parse_color("#EF4444"))
            mask = Image.new("L", (164, 164), 0)
            ImageDraw.Draw(mask).rounded_rectangle((0, 0, 163, 163), radius=12, fill=255)
            img.paste(cover, (art_box[0], art_box[1]), mask)
            draw.rounded_rectangle(art_box, radius=12, outline=parse_color("#334155"), width=1)

            dot_col = "#EF4444" if media.is_playing else theme.warn
            src = media.source or "网易云音乐"
            prefix = "自动切入 · " if auto_mode else ""
            tag_text = f"{prefix}{'正在播放' if media.is_playing else '已暂停'} · {src}"
            tag_col = "#FCA5A5" if media.is_playing else "#FDE68A"
            max_right_w = float((width - 26) - 208)
            f_tag = get_font(15, bold=True)
            draw.ellipse((208, 134, 217, 143), fill=parse_color(dot_col))
            draw_text_exact(
                draw,
                224,
                138,
                _truncate_text_to_width(draw, tag_text, f_tag, max(40.0, max_right_w - 18.0)),
                f_tag,
                parse_color(tag_col),
                anchor="lm",
            )

            f_track = get_font(24, bold=True)
            lines = wrap_text(draw, media.title, f_track, max_width=max_right_w)[:2]
            if len(lines) == 2 and len("".join(lines).replace(" ", "")) < len(media.title.replace(" ", "")):
                lines[1] = lines[1][:-1].rstrip() + "…"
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
                parse_color("#CBD5E1"),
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
            cx_card = width / 2
            draw.ellipse((214, 132, 266, 184), fill=(22, 32, 54), outline=parse_color(theme.accent), width=3)
            draw.ellipse((233, 151, 247, 165), fill=parse_color(theme.accent))
            draw_centered_text(draw, cx_card, 218, "当前未播放音乐", get_font(20, bold=True), parse_color(theme.text_primary))
            draw_centered_text(
                draw,
                cx_card,
                252,
                "打开网易云播放后自动显示封面与曲目",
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
    ) -> None:
        """Draw crisp vector checkmark/dot icons (PingFang SC lacks U+2713 glyph)."""
        st = (status or "pending").lower()
        if st in ("complete", "done"):
            col = parse_color(theme.ok)
            draw.line(
                [(cx - 5, cy), (cx - 1, cy + 4), (cx + 6, cy - 4)],
                fill=col,
                width=2,
            )
        elif st == "running":
            col = parse_color(theme.accent)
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
            self.config.theme,
            title=media.title,
            artist=media.artist,
            time_txt=time_txt,
            progress_ratio=ratio,
            width=width,
            y0=height - 46,
            y1=height - 10,
            accent_hex="#EF4444",
        )
        return True

    def _render_ai_hud_page(
        self,
        page: PageConfig,
        state: AppState,
        dt: datetime,
        width: int,
        height: int,
    ) -> Image.Image:
        """Render AI HUD A1 (context distribution) or A2 (live execution progress)."""
        ai = state.get_ai_context()
        if ai.status == "running":
            if ai.tasks and not ai.tasks_stale:
                return self._render_ai_a2_steps(ai, state, width, height)
            return self._render_ai_a2_activity(ai, state, width, height)
        return self._render_ai_a1_context(ai, state, width, height)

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
        fg_rgb: tuple[int, int, int] = (11, 16, 32),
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
    ) -> Image.Image:
        theme = self.config.theme
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        show_music = self._draw_optional_mini_music_bar(draw, state, width, height)
        bottom_y = height - 54 if show_music else height - 10

        if not ai.conversation_id and ai.used_tokens <= 0 and not ai.categories:
            draw_card(draw, (10, 10, width - 10, bottom_y), theme, top_accent_color=parse_color(theme.accent))
            cy_mid = (10 + bottom_y) / 2
            draw_centered_text(
                draw,
                width / 2,
                cy_mid - 16,
                "等待 Antigravity 活跃会话",
                get_font(22, bold=True),
                parse_color(theme.text_primary),
            )
            draw_centered_text(
                draw,
                width / 2,
                cy_mid + 18,
                "0 Token 本地采集已就绪，发起对话后自动展示",
                get_font(15, bold=False),
                parse_color("#CBD5E1"),
            )
            return img

        ctx_warn_th = float(self.config.ai_hud.context_warn_threshold)
        cache_warn_th = float(self.config.ai_hud.cache_warn_threshold)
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

        # Upper Hero card matching Screens 1-3 card style
        hero_y1 = 142 if narrow else 120
        hero_accent = parse_color(
            theme.danger if not state.ai_collector_ok else (theme.warn if is_ctx_warn else theme.accent)
        )
        draw_card(draw, (10, 10, width - 10, hero_y1), theme, top_accent_color=hero_accent)

        used_str = self._format_tokens_short(ai.used_tokens)
        max_str = self._format_tokens_short(ai.max_tokens) if ai.max_tokens > 0 else "--"
        right_top = f"{used_str} / {max_str}"
        f_top = get_font(14 if narrow else 15, bold=True)
        rt_w, _ = text_size(draw, right_top, f_top)
        draw_text_exact(draw, width - 22, 26, right_top, f_top, parse_color(theme.text_muted), anchor="rm")

        badge = ai.model_badge or ""
        badge_w = (text_size(draw, badge, get_font(12, bold=True))[0] + 16) if badge else 0
        max_repo_w = max(50.0 if narrow else 80.0, float((width - 22) - rt_w - badge_w - (48 if narrow else 58)))
        repo_fit = _truncate_text_to_width(draw, ai.repo_label or "Antigravity", f_top, max_repo_w)
        draw_text_exact(draw, 22, 26, repo_fit, f_top, parse_color("#CBD5E1"), anchor="lm")
        repo_w, _ = text_size(draw, repo_fit, f_top)
        if badge:
            self._draw_inline_pill(
                draw,
                22 + repo_w + 8,
                26,
                badge,
                parse_color(theme.accent),
                font_size=12,
                pad_x=8,
                height=20,
                radius=5,
            )

        # Hero KPI row
        f_big = get_font(36 if narrow else 44, bold=True)
        pct_str = f"{ai.used_percent:.1f}%" if ai.used_percent is not None else "—"
        pct_color = parse_color(
            theme.warn if is_ctx_warn else (theme.text_primary if ai.used_percent is not None else theme.text_muted)
        )
        draw_text_exact(draw, 22, 42 if narrow else 41, pct_str, f_big, pct_color, anchor="lt")
        bw, _ = text_size(draw, pct_str, f_big)

        if not state.ai_collector_ok:
            pill_txt, pill_col, pill_fg = "采集中断", parse_color(theme.danger), (11, 16, 32)
        elif ai.used_percent is None:
            pill_txt, pill_col, pill_fg = "容量未知", parse_color("#475569"), (248, 250, 252)
        elif is_ctx_warn:
            pill_txt, pill_col, pill_fg = "建议压缩", parse_color(theme.warn), (11, 16, 32)
        elif ai.used_percent >= 55.0:
            pill_txt, pill_col, pill_fg = "上下文适中", parse_color(theme.accent), (11, 16, 32)
        else:
            pill_txt, pill_col, pill_fg = "上下文充裕", parse_color(theme.ok), (11, 16, 32)

        f_pill = get_font(13 if narrow else 14, bold=True)
        pw, _ = text_size(draw, pill_txt, f_pill)
        px1 = width - 22
        px0 = px1 - (pw + 22)
        self._draw_inline_pill(
            draw,
            px0,
            64 if narrow else 62,
            pill_txt,
            pill_col,
            font_size=13 if narrow else 14,
            pad_x=11,
            height=28,
            fg_rgb=pill_fg,
            radius=8,
        )

        # Metric lines: stacked beside big % on landscape, dedicated info line below KPI row on portrait
        rem_tok = max(0, ai.max_tokens - ai.used_tokens) if ai.max_tokens > 0 else 0
        rem_str = self._format_tokens_short(rem_tok) if ai.max_tokens > 0 else "--"
        tps_part = f" · {ai.latest_tps:.0f}/s" if ai.latest_tps and ai.latest_tps > 0 else ""
        line1 = f"剩余 {rem_str}{tps_part}"

        if cache_drop:
            line2 = f"缓存骤降 {ai.latest_cache_hit_percent:.1f}%"
            line2_col = parse_color(theme.danger)
        elif ai.cache_hit_percent is not None:
            line2 = f"缓存命中 {ai.cache_hit_percent:.1f}%"
            line2_col = parse_color(theme.ok)
        else:
            line2 = ""
            line2_col = parse_color(theme.text_muted)

        if narrow:
            f_mid = get_font(13, bold=True)
            if line2:
                l2_w, _ = text_size(draw, line2, f_mid)
                max_l2_w = min(float(l2_w), float(width - 44) * 0.55)
                fit_l2 = _truncate_text_to_width(draw, line2, f_mid, max_l2_w)
                fit_l2_w, _ = text_size(draw, fit_l2, f_mid)
                max_l1_w = max(40.0, float(width - 44 - fit_l2_w - 10))
                draw_text_exact(
                    draw, 22, 98, _truncate_text_to_width(draw, line1, f_mid, max_l1_w), f_mid, parse_color("#CBD5E1"), anchor="lm"
                )
                draw_text_exact(draw, width - 22, 98, fit_l2, f_mid, line2_col, anchor="rm")
            else:
                draw_text_exact(
                    draw, 22, 98, _truncate_text_to_width(draw, line1, f_mid, float(width - 44)), f_mid, parse_color("#CBD5E1"), anchor="lm"
                )
            bar_box = (22, 116, width - 22, 130)
        else:
            sx = 22 + bw + 14
            max_mid_w = max(50.0, float(px0 - sx - 10))
            f_mid = get_font(14, bold=True)
            if line2:
                draw_text_exact(draw, sx, 52, _truncate_text_to_width(draw, line1, f_mid, max_mid_w), f_mid, parse_color("#CBD5E1"), anchor="lm")
                draw_text_exact(draw, sx, 72, _truncate_text_to_width(draw, line2, f_mid, max_mid_w), f_mid, line2_col, anchor="lm")
            else:
                draw_text_exact(draw, sx, 62, _truncate_text_to_width(draw, line1, f_mid, max_mid_w), f_mid, parse_color("#CBD5E1"), anchor="lm")
            bar_box = (22, 93, width - 22, 109)

        buckets = list(ai.categories[:4])
        segs = [(float(cat.tokens), parse_color(cat.color)) for cat in buckets]
        bar_total = float(ai.max_tokens if ai.max_tokens > 0 else max(ai.used_tokens, 1))
        draw_segmented_bar(
            draw,
            bar_box,
            segs,
            total=bar_total,
            track_color=parse_color(theme.track_bg),
            gap=4,
            radius=5,
        )

        # Lower Breakdown card
        card_y0 = 150 if narrow else 128
        draw_card(draw, (10, card_y0, width - 10, bottom_y), theme)
        if not buckets:
            draw_centered_text(
                draw,
                width / 2,
                (card_y0 + bottom_y) / 2,
                "暂无分类明细",
                get_font(16, bold=True),
                parse_color(theme.text_muted),
            )
            return img

        max_tok = max((cat.tokens for cat in buckets), default=1)
        show_pct = ai.max_tokens > 0

        if narrow:
            f_lbl = get_font(15, bold=True)
            f_val = get_font(15, bold=True)
            f_pct = get_font(14, bold=True)
            avail_h = max(120, bottom_y - card_y0 - 8)
            row_h = min(74, max(44, avail_h // max(1, len(buckets))))
            start_y = card_y0 + 4
            for idx, cat in enumerate(buckets):
                y0 = start_y + idx * row_h
                if idx > 0:
                    draw.line((22, y0, width - 22, y0), fill=parse_color("#1D273E"), width=1)
                col = parse_color(cat.color)
                cy1 = y0 + row_h * 0.34
                draw.ellipse((22, cy1 - 5, 32, cy1 + 5), fill=col)
                tok_str = self._format_tokens_short(cat.tokens)
                if show_pct:
                    draw_text_exact(draw, width - 78, cy1, tok_str, f_val, parse_color(theme.text_primary), anchor="rm")
                    draw_text_exact(draw, width - 22, cy1, f"{cat.percent:.1f}%", f_pct, parse_color("#CBD5E1"), anchor="rm")
                    max_lbl_w = max(60.0, float(width - 170))
                else:
                    draw_text_exact(draw, width - 22, cy1, tok_str, f_val, parse_color(theme.text_primary), anchor="rm")
                    max_lbl_w = max(80.0, float(width - 115))
                fit_lbl = _truncate_text_to_width(draw, cat.label, f_lbl, max_lbl_w)
                draw_text_exact(draw, 40, cy1, fit_lbl, f_lbl, parse_color(theme.text_primary), anchor="lm")

                y_bar = y0 + row_h * 0.74
                bar_x0, bar_x1 = 22, width - 22
                draw.rounded_rectangle((bar_x0, y_bar - 5, bar_x1, y_bar + 5), radius=5, fill=parse_color(theme.track_bg))
                if cat.tokens > 0:
                    fill_w = max(8, int((bar_x1 - bar_x0 - 2) * (cat.tokens / max(1.0, float(max_tok)))))
                    draw.rounded_rectangle(
                        (bar_x0 + 1, y_bar - 4, min(bar_x1 - 1, bar_x0 + 1 + fill_w), y_bar + 4),
                        radius=4,
                        fill=col,
                    )
            return img

        if show_music:
            f_lbl = get_font(15, bold=True)
            f_val = get_font(15, bold=True)
            f_pct = get_font(14, bold=True)
            row_h, start_y = 33, 131
        else:
            f_lbl = get_font(17, bold=True)
            f_val = get_font(17, bold=True)
            f_pct = get_font(15, bold=True)
            row_h, start_y = 44, 131

        bar_x0 = 166
        bar_x1 = max(214, (width - 158) if show_pct else (width - 96))
        for idx, cat in enumerate(buckets):
            cy = start_y + idx * row_h + row_h / 2
            if idx > 0:
                sep_y = start_y + idx * row_h
                draw.line((22, sep_y, width - 22, sep_y), fill=parse_color("#1D273E"), width=1)
            col = parse_color(cat.color)
            draw.ellipse((22, cy - 5, 32, cy + 5), fill=col)
            draw_text_exact(draw, 42, cy, cat.label, f_lbl, parse_color(theme.text_primary), anchor="lm")

            draw.rounded_rectangle((bar_x0, cy - 5, bar_x1, cy + 5), radius=5, fill=parse_color(theme.track_bg))
            if cat.tokens > 0:
                fill_w = max(8, int((bar_x1 - bar_x0 - 2) * (cat.tokens / max(1.0, float(max_tok)))))
                draw.rounded_rectangle(
                    (bar_x0 + 1, cy - 4, min(bar_x1 - 1, bar_x0 + 1 + fill_w), cy + 4),
                    radius=4,
                    fill=col,
                )

            if show_pct:
                draw_text_exact(
                    draw,
                    width - 88,
                    cy,
                    self._format_tokens_short(cat.tokens),
                    f_val,
                    parse_color(theme.text_primary),
                    anchor="rm",
                )
                draw_text_exact(
                    draw,
                    width - 22,
                    cy,
                    f"{cat.percent:.1f}%",
                    f_pct,
                    parse_color("#CBD5E1"),
                    anchor="rm",
                )
            else:
                draw_text_exact(
                    draw,
                    width - 22,
                    cy,
                    self._format_tokens_short(cat.tokens),
                    f_val,
                    parse_color(theme.text_primary),
                    anchor="rm",
                )

        return img

    def _render_ai_a2_steps(
        self,
        ai: AiContextState,
        state: AppState,
        width: int,
        height: int,
    ) -> Image.Image:
        theme = self.config.theme
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        show_music = self._draw_optional_mini_music_bar(draw, state, width, height)
        bottom_y = height - 54 if show_music else height - 10

        elapsed_txt = self._format_elapsed_mmss(ai.elapsed_ms)
        if ai.active_subagents > 0:
            badge_txt = f"{ai.active_subagents} 子代理"
            badge_col = (167, 139, 250)
        else:
            badge_txt = ai.model_badge or "执行中"
            badge_col = parse_color(theme.accent)

        repo_only = (ai.repo_label or "Antigravity").split(" · ")[0].strip() or "Antigravity"

        # Upper Progress card (10, 10, width - 10, 88)
        draw_card(draw, (10, 10, width - 10, 88), theme, top_accent_color=parse_color(theme.accent))
        f_top = get_font(15, bold=True)
        f_elap = get_font(16, bold=True)
        el_w, _ = text_size(draw, elapsed_txt, f_elap)
        draw_text_exact(draw, width - 22, 26, elapsed_txt, f_elap, parse_color(theme.text_primary), anchor="rm")

        bw = text_size(draw, badge_txt, get_font(12, bold=True))[0] + 16
        max_repo_w = max(80.0, float((width - 22) - el_w - bw - 36))
        repo_fit = _truncate_text_to_width(draw, repo_only, f_top, max_repo_w)
        draw_text_exact(draw, 22, 26, repo_fit, f_top, parse_color("#CBD5E1"), anchor="lm")
        rw, _ = text_size(draw, repo_fit, f_top)
        self._draw_inline_pill(draw, 22 + rw + 8, 26, badge_txt, badge_col, font_size=12, pad_x=8, height=20, radius=5)

        total = max(len(ai.tasks), ai.total)
        completed = min(total, ai.completed)
        pct = float(ai.percent) if ai.percent is not None else (completed / total * 100.0 if total > 0 else 0.0)
        prog_title = f"总进度 {round(pct):.0f}% · {completed}/{total}"
        f_prog = get_font(17, bold=True)
        draw_text_exact(draw, 22, 50, prog_title, f_prog, parse_color(theme.text_primary), anchor="lm")

        phase_hint = self._format_phase_hint(ai)
        if phase_hint:
            f_hint = get_font(14, bold=True)
            pt_w, _ = text_size(draw, prog_title, f_prog)
            max_hint_w = max(60.0, float((width - 22) - (22 + pt_w + 12)))
            fit_hint = _truncate_text_to_width(draw, phase_hint, f_hint, max_hint_w)
            draw_text_exact(draw, width - 22, 50, fit_hint, f_hint, parse_color(theme.accent), anchor="rm")
        draw_progress_bar(draw, (22, 68, width - 22, 78), pct, parse_color(theme.accent), theme, radius=5)

        # Lower Steps card (10, 96, width - 10, bottom_y)
        draw_card(draw, (10, 96, width - 10, bottom_y), theme)
        visible_tasks = self._select_visible_tasks(ai.tasks, limit=4 if show_music else 5)
        if show_music:
            f_step = get_font(15, bold=False)
            f_step_b = get_font(16, bold=True)
            f_meta = get_font(14, bold=True)
            row_h, sy = 40, 101
        else:
            f_step = get_font(16, bold=False)
            f_step_b = get_font(16, bold=True)
            f_meta = get_font(14, bold=True)
            row_h, sy = 41, 100

        for idx, item in enumerate(visible_tasks):
            y0 = sy + idx * row_h
            y1 = y0 + row_h - 4
            cy = (y0 + y1) / 2
            st = (item.status or "pending").lower()
            if st == "running":
                draw.rounded_rectangle((18, y0, width - 18, y1), radius=8, fill=parse_color("#1E293B"))
                draw.rounded_rectangle((20, y0 + 6, 24, y1 - 6), radius=2, fill=parse_color(theme.accent))
                lcol, rcol, lfont, right_txt = (
                    parse_color(theme.text_primary),
                    parse_color(theme.accent),
                    f_step_b,
                    "进行中",
                )
            elif st in ("complete", "done"):
                lcol, rcol, lfont, right_txt = (
                    parse_color(theme.text_muted),
                    parse_color(theme.ok),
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
                    parse_color("#64748B"),
                    parse_color("#64748B"),
                    f_step,
                    "已跳过",
                )
            else:
                lcol, rcol, lfont, right_txt = (
                    parse_color("#64748B"),
                    parse_color("#64748B"),
                    f_step,
                    "待执行",
                )

            self._draw_step_status_icon(draw, 37, cy, st, theme)
            fit_lbl = _truncate_text_to_width(draw, item.title, lfont, float(width - 144))
            draw_text_exact(draw, 54, cy, fit_lbl, lfont, lcol, anchor="lm")
            draw_text_exact(draw, width - 26, cy, right_txt, f_meta, rcol, anchor="rm")

        return img

    @staticmethod
    def _format_phase_hint(ai: AiContextState) -> str:
        phase = (ai.phase or "").lower()
        detail = (ai.phase_detail or "").strip()
        if phase == "tool" and detail:
            return f"跑工具: {detail}"
        if phase == "subagent" and detail:
            return f"子代理: {detail}"
        if phase == "thinking":
            return "深度思考中"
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
    def _format_phase_banner_title(phase: str) -> str:
        labels = {
            "tool": "当前阶段: 执行工具 (tool)",
            "thinking": "当前阶段: 深度思考 (thinking)",
            "streaming": "当前阶段: 生成回复 (streaming)",
            "subagent": "当前阶段: 子代理协作 (subagent)",
            "background": "当前阶段: 后台任务 (background)",
            "waiting": "当前阶段: 等待确认 (waiting)",
            "retrying": "当前阶段: 异常重试 (retrying)",
        }
        return labels.get((phase or "").lower(), f"当前阶段: {phase or 'running'}")

    def _render_ai_a2_activity(
        self,
        ai: AiContextState,
        state: AppState,
        width: int,
        height: int,
    ) -> Image.Image:
        theme = self.config.theme
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        show_music = self._draw_optional_mini_music_bar(draw, state, width, height)
        bottom_y = height - 54 if show_music else height - 10

        elapsed_txt = self._format_elapsed_mmss(ai.elapsed_ms)
        if ai.active_subagents > 0:
            badge_txt = f"{ai.active_subagents} 子代理"
            badge_col = (167, 139, 250)
        else:
            badge_txt = "执行中"
            badge_col = parse_color(theme.accent)

        repo_only = (ai.repo_label or "Antigravity").split(" · ")[0].strip() or "Antigravity"

        # Upper Phase Hero Card (10, 10, width - 10, 94)
        draw_card(draw, (10, 10, width - 10, 94), theme, accent_color=parse_color(theme.accent))
        f_top = get_font(14, bold=True)
        f_elap = get_font(16, bold=True)
        el_w, _ = text_size(draw, elapsed_txt, f_elap)
        draw_text_exact(draw, width - 22, 24, elapsed_txt, f_elap, parse_color(theme.text_primary), anchor="rm")

        bw = text_size(draw, badge_txt, get_font(12, bold=True))[0] + 16
        max_repo_w = max(80.0, float((width - 22) - el_w - bw - 36))
        repo_fit = _truncate_text_to_width(draw, repo_only, f_top, max_repo_w)
        draw_text_exact(draw, 24, 24, repo_fit, f_top, parse_color(theme.text_muted), anchor="lm")
        rw, _ = text_size(draw, repo_fit, f_top)
        self._draw_inline_pill(draw, 24 + rw + 8, 24, badge_txt, badge_col, font_size=12, pad_x=8, height=20, radius=5)

        phase_title = self._format_phase_banner_title(ai.phase)
        f_phase = get_font(19, bold=True)
        draw_text_exact(draw, 24, 50, phase_title, f_phase, parse_color(theme.text_primary), anchor="lm")
        if ai.phase_elapsed_ms is not None:
            pe_txt = f"本阶段 {self._format_duration_short(ai.phase_elapsed_ms)}"
            draw_text_exact(draw, width - 22, 50, pe_txt, get_font(14, bold=True), parse_color(theme.accent), anchor="rm")

        detail_txt = ai.phase_detail or ai.task_title or "正在处理当前会话请求"
        fit_det = _truncate_text_to_width(draw, detail_txt, get_font(14, bold=False), float(width - 48))
        draw_text_exact(draw, 24, 75, fit_det, get_font(14, bold=False), parse_color("#CBD5E1"), anchor="lm")

        # Lower Recent Activity Card (10, 102, width - 10, bottom_y)
        draw_card(draw, (10, 102, width - 10, bottom_y), theme)
        acts = list(ai.recent_activity[-4:])
        if not acts:
            draw_centered_text(
                draw,
                width / 2,
                (102 + bottom_y) / 2,
                "等待工具调用轨迹…",
                get_font(16, bold=True),
                parse_color(theme.text_muted),
            )
            return img

        if show_music:
            f_row = get_font(15, bold=False)
            f_row_b = get_font(15, bold=True)
            f_meta = get_font(14, bold=True)
            row_h, sy = 39, 106
        else:
            f_row = get_font(17, bold=False)
            f_row_b = get_font(17, bold=True)
            f_meta = get_font(15, bold=True)
            row_h, sy = 50, 106

        for idx, act in enumerate(acts):
            y0 = sy + idx * row_h
            y1 = y0 + row_h - 4
            cy = (y0 + y1) / 2
            st = (act.status or "complete").lower()
            if st == "running":
                draw.rounded_rectangle((18, y0, width - 18, y1), radius=8, fill=parse_color("#1E293B"))
                draw.rounded_rectangle((20, y0 + 6, 24, y1 - 6), radius=2, fill=parse_color(theme.accent))
                lcol, rcol, lf = parse_color(theme.text_primary), parse_color(theme.accent), f_row_b
                rt = "运行中"
                icon_st = "running"
            else:
                if idx > 0 and (acts[idx - 1].status or "").lower() != "running":
                    draw.line((24, y0 - 1, width - 24, y0 - 1), fill=parse_color("#1D273E"), width=1)
                lcol, rcol, lf = parse_color("#CBD5E1"), parse_color(theme.ok), f_row
                rt = self._format_duration_short(act.duration_ms) or "完成"
                icon_st = "complete"
            self._draw_step_status_icon(draw, 37, cy, icon_st, theme)
            lbl = f"{act.label} · {act.detail}" if act.detail else act.label
            fit_lbl = _truncate_text_to_width(draw, lbl, lf, float(width - 144))
            draw_text_exact(draw, 54, cy, fit_lbl, lf, lcol, anchor="lm")
            draw_text_exact(draw, width - 26, cy, rt, f_meta, rcol, anchor="rm")

        return img

    def _render_ai_trends_overlay(self, overlay: AiTrendsOverlay, width: int, height: int) -> Image.Image:
        """Render Demo 8 session health KPI tiles + context growth sparkline matching Screens 1-3."""
        theme = self.config.theme
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        tps_val = f"{overlay.latest_tps:.0f}/s" if overlay.latest_tps and overlay.latest_tps > 0 else "--"
        ttft_val = f"{overlay.avg_ttft_sec:.1f}s" if overlay.avg_ttft_sec is not None else "--"
        cache_val = f"{overlay.cache_hit_percent:.1f}%" if overlay.cache_hit_percent is not None else "--"
        think_val = f"{overlay.thinking_percent:.0f}%" if overlay.thinking_percent is not None else "--"

        narrow = width < 430
        kpis = [
            ("最新速度", tps_val, theme.accent),
            ("平均 TTFT", ttft_val, theme.ok),
            ("缓存命中", cache_val, theme.ok),
            ("思考占比", think_val, "#A78BFA"),
        ]
        gap = 8
        f_kl = get_font(14, bold=True)
        if narrow:
            cw = (width - 20 - gap) // 2
            tile_h = 74
            for idx, (kl, kv, col_hex) in enumerate(kpis):
                col_i = idx % 2
                row_i = idx // 2
                x0 = 10 + col_i * (cw + gap)
                x1 = x0 + cw
                y0 = 10 + row_i * (tile_h + gap)
                y1 = y0 + tile_h
                draw_card(draw, (x0, y0, x1, y1), theme, top_accent_color=parse_color(col_hex))
                draw_text_exact(draw, x0 + 11, y0 + 18, kl, f_kl, parse_color(theme.text_muted), anchor="lm")
                f_kv = get_font(24, bold=True)
                if text_size(draw, kv, f_kv)[0] > cw - 20:
                    f_kv = get_font(20, bold=True)
                draw_text_exact(draw, x0 + 11, y0 + 50, kv, f_kv, parse_color(theme.text_primary), anchor="lm")
            card_y0 = 10 + tile_h * 2 + gap * 2
        else:
            cw = (width - 20 - gap * 3) // 4
            for idx, (kl, kv, col_hex) in enumerate(kpis):
                x0 = 10 + idx * (cw + gap)
                x1 = x0 + cw
                draw_card(draw, (x0, 10, x1, 96), theme, top_accent_color=parse_color(col_hex))
                draw_text_exact(draw, x0 + 11, 29, kl, f_kl, parse_color(theme.text_muted), anchor="lm")
                f_kv = get_font(24, bold=True)
                if text_size(draw, kv, f_kv)[0] > cw - 20:
                    f_kv = get_font(20, bold=True)
                draw_text_exact(draw, x0 + 11, 66, kv, f_kv, parse_color(theme.text_primary), anchor="lm")
            card_y0 = 104

        # Lower Sparkline card
        draw_card(draw, (10, card_y0, width - 10, height - 10), theme)
        hist = [float(v) for v in overlay.context_history if v > 0]
        turn_n = len(hist)
        card_title = f"上下文增长趋势 ({turn_n} 轮)" if turn_n else "上下文增长趋势"
        f_ct = get_font(15 if narrow else 16, bold=True)
        title_y = card_y0 + 21
        draw_text_exact(draw, 22, title_y, card_title, f_ct, parse_color(theme.text_primary), anchor="lm")
        ct_w, _ = text_size(draw, card_title, f_ct)
        req_badge = f"{overlay.request_count} 请求"

        range_str = ""
        range_w = 0
        if hist:
            first_str = self._format_tokens_short(int(hist[0]))
            last_str = self._format_tokens_short(int(hist[-1]))
            range_str = f"{first_str} → {last_str}" if turn_n > 1 else last_str
            range_w, _ = text_size(draw, range_str, get_font(15 if narrow else 16, bold=True))

        req_x = 22 + ct_w + 10
        req_w = self._draw_inline_pill(
            draw,
            req_x,
            title_y,
            req_badge,
            parse_color(theme.accent),
            font_size=12,
            pad_x=8,
            height=20,
            radius=5,
        )
        if overlay.model_badge:
            mb_w = text_size(draw, overlay.model_badge, get_font(12, bold=True))[0] + 16
            if req_x + req_w + 6 + mb_w < (width - 22 - range_w - 8):
                self._draw_inline_pill(
                    draw,
                    req_x + req_w + 6,
                    title_y,
                    overlay.model_badge,
                    parse_color("#334155"),
                    font_size=12,
                    pad_x=8,
                    height=20,
                    fg_rgb=(248, 250, 252),
                    radius=5,
                )

        if hist:
            draw_text_exact(
                draw, width - 22, title_y, range_str, get_font(15 if narrow else 16, bold=True), parse_color(theme.accent), anchor="rm"
            )
            max_hist = max(hist)
            chart_max = max(max_hist * 1.15, float(overlay.max_tokens) * 0.35 if overlay.max_tokens > 0 else max_hist, 1000.0)
            draw_sparkline(
                draw,
                (22, card_y0 + 46, width - 22, height - 44),
                hist,
                parse_color(theme.accent),
                theme,
                max_val=chart_max,
                line_width=3,
            )

            f_ax = get_font(13, bold=True)
            draw_text_exact(draw, 22, height - 26, "T1", f_ax, parse_color(theme.text_muted), anchor="lm")
            if turn_n >= 3:
                mid_t = f"T{(turn_n + 1) // 2}"
                draw_text_exact(draw, width / 2, height - 26, mid_t, f_ax, parse_color(theme.text_muted), anchor="cm")
            cur_pct = (
                f"{hist[-1] / overlay.max_tokens * 100.0:.0f}% / {self._format_tokens_short(overlay.max_tokens)}"
                if overlay.max_tokens > 0
                else last_str
            )
            right_ax = f"现在 ({cur_pct}) · {overlay.elapsed_text}"
            draw_text_exact(draw, width - 22, height - 26, right_ax, f_ax, parse_color(theme.accent), anchor="rm")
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
