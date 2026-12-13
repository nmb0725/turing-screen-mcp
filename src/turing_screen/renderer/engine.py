"""Multi-page PIL frame renderer supporting dashboards and temporary overlays."""

from __future__ import annotations

from datetime import datetime
import time

from PIL import Image, ImageDraw, ImageOps

from ..state import AppState, CardOverlay, ChartOverlay, ImageOverlay, NoticeOverlay
from .config import AppConfig, PageConfig, SensorSlotConfig
from .fonts import get_font
from .widgets import (
    draw_card,
    draw_centered_text,
    draw_dual_axis_time_chart,
    draw_progress_bar,
    draw_ring_gauge,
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

        page = self._pages_by_id.get(state.active_page_id) or self.config.pages[0]
        if page.type == "desk_home":
            if state.media_auto_active and self.config.media.auto_switch:
                return self._render_now_playing_page(page, state, dt, width, height, auto_mode=True)
            return self._render_desk_home_page(page, state, dt, width, height)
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
        draw.text((258, 152), "PC1 · NMB-HOME-PC1", font=get_font(12, bold=True), fill=parse_color(theme.text_muted))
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
            ("弱电箱", f"{state.get_sensor_str('rack_temp', '--')}°C", amber),
            ("儿童房", f"{state.get_sensor_str('kids_temp', '--')}°C", green),
            ("洗衣机", washer_val, amber if washer_active else parse_color(theme.text_muted)),
        ]
        card_w = 144
        gap = 12
        for idx, (lbl, val_txt, col) in enumerate(bottom_cards):
            x0 = 12 + idx * (card_w + gap)
            draw_card(draw, (x0, 250, x0 + card_w, 310), theme, accent_color=col)
            draw.text((x0 + 14, 257), lbl, font=get_font(12, bold=False), fill=parse_color(theme.text_muted))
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
        draw.text((24, 261), f"博世洗衣机：{washer_txt}", font=get_font(14, bold=True), fill=parse_color(theme.text_primary))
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
        # Ultra-low-glare pure black night clock
        img = Image.new("RGB", (width, height), (0, 0, 0))
        draw = ImageDraw.Draw(img)

        hhmm = dt.strftime("%H:%M")
        draw_centered_text(draw, width / 2, 118, hhmm, get_font(88, bold=True), (165, 180, 200))

        weekday = _WEEKDAYS_ZH[dt.weekday()]
        date_txt = f"{dt.month}月{dt.day}日  {weekday}"
        draw_centered_text(draw, width / 2, 198, date_txt, get_font(18, bold=False), (95, 110, 130))

        if page.slots:
            parts = []
            for slot in page.slots[:3]:
                val = state.get_sensor_str(slot.key, "--")
                parts.append(f"{slot.label} {val}{slot.unit}")
            summary = "   ·   ".join(parts)
            draw_centered_text(draw, width / 2, 266, summary, get_font(15, bold=False), (85, 120, 135))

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
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        level = (overlay.level or "info").lower()
        if level in ("alert", "error", "danger"):
            accent = parse_color(theme.danger)
            tag = "告警通知"
        elif level in ("warn", "warning"):
            accent = parse_color(theme.warn)
            tag = "提醒"
        else:
            accent = parse_color(theme.accent)
            tag = "远程通知"

        card = (22, 24, width - 22, height - 24)
        draw.rounded_rectangle(card, radius=14, fill=parse_color(theme.card_bg), outline=accent, width=2)
        # Header banner inside card
        draw.rounded_rectangle((24, 26, width - 24, 68), radius=12, fill=accent)
        draw.rectangle((24, 52, width - 24, 68), fill=accent)

        font_tag = get_font(16, bold=True)
        draw.text((40, 36), tag, font=font_tag, fill=(11, 16, 32))

        if overlay.expires_at is not None:
            rem = max(0, int(round(overlay.expires_at - time.time())))
            rem_txt = f"{rem}s 后恢复"
            rw, _ = text_size(draw, rem_txt, get_font(13, bold=True))
            draw.text((width - 40 - rw, 38), rem_txt, font=get_font(13, bold=True), fill=(11, 16, 32))

        font_title = get_font(24, bold=True)
        font_body = get_font(18, bold=False)

        title_lines = wrap_text(draw, overlay.title, font_title, width - 84, max_lines=2)
        ty = 86
        for line in title_lines:
            draw.text((40, ty), line, font=font_title, fill=parse_color(theme.text_primary))
            ty += 32

        draw.line((40, ty + 6, width - 40, ty + 6), fill=parse_color(theme.card_border), width=1)

        body_lines = wrap_text(draw, overlay.body, font_body, width - 84, max_lines=5)
        by = ty + 20
        for line in body_lines:
            draw.text((40, by), line, font=font_body, fill=parse_color(theme.text_muted))
            by += 26

        return img

    def _render_image_overlay(self, overlay: ImageOverlay, width: int, height: int) -> Image.Image:
        theme = self.config.theme
        canvas = Image.new("RGB", (width, height), (0, 0, 0))
        has_bar = bool(overlay.caption or overlay.expires_at is not None)
        bar_h = 30 if has_bar else 0
        avail_h = max(1, height - bar_h)
        fitted = ImageOps.contain(overlay.image, (width, avail_h), method=Image.Resampling.LANCZOS)
        ox = (width - fitted.width) // 2
        oy = (avail_h - fitted.height) // 2
        canvas.paste(fitted, (ox, oy))

        if has_bar:
            draw = ImageDraw.Draw(canvas)
            draw.rectangle((0, height - bar_h, width - 1, height - 1), fill=parse_color(theme.top_bar_bg))
            font_sm = get_font(13, bold=False)
            if overlay.caption:
                draw.text((12, height - 23), overlay.caption[:44], font=font_sm, fill=parse_color(theme.text_primary))
            if overlay.expires_at is not None:
                rem = max(0, int(round(overlay.expires_at - time.time())))
                rem_txt = f"{rem}s"
                rw, _ = text_size(draw, rem_txt, font_sm)
                draw.text((width - rw - 12, height - 23), rem_txt, font=font_sm, fill=parse_color(theme.accent))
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
            alerts.append((f"洗衣机 · 剩 {washer}", "info", theme.accent))

        for key, title in (
            ("rack_fan", "弱电风扇 · 开启中"),
            ("soup_cooker", "煲汤插座 · 开启中"),
        ):
            if state.get_sensor_str(key, "").strip().lower() == "on":
                alerts.append((title, "warn", theme.warn))

        b_main = state.get_sensor_str("blanket_main", "").strip().lower()
        b_plug = state.get_sensor_str("blanket_plug", "").strip().lower()
        if b_main == "on" or b_plug == "on":
            alerts.append(("电热毯 · 开启中", "warn", theme.warn))

        if state.get_sensor_str("door_plug", "").strip().lower() == "on":
            alerts.append(("门外插座 · 开启中", "info", theme.accent))

        dry_hum = self._parse_float_safe(state.get_sensor_str("drybox_hum", ""))
        if dry_hum is not None and dry_hum > 60.0:
            alerts.append((f"干燥箱偏湿 {dry_hum:.0f}%", "warn", theme.warn))

        rack_temp = self._parse_float_safe(state.get_sensor_str("rack_temp", ""))
        if rack_temp is not None and rack_temp > 35.0:
            alerts.append((f"弱电箱高温 {rack_temp:.1f}°", "danger", theme.danger))

        r3d_temp = self._parse_float_safe(state.get_sensor_str("r3d_temp", ""))
        if r3d_temp is not None and r3d_temp > 65.0:
            alerts.append((f"R3D 高温 {r3d_temp:.0f}°", "danger", theme.danger))

        pi_temp = self._parse_float_safe(state.get_sensor_str("pi_temp", ""))
        if pi_temp is not None and pi_temp > 70.0:
            alerts.append((f"树莓派高温 {pi_temp:.1f}°", "danger", theme.danger))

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

        interval_s = int(round(self.config.display.refresh_interval_sec))
        badge_text = None if state.ha_connected else "OFFLINE"
        badge_col = None if state.ha_connected else parse_color(theme.warn)
        draw_top_bar(
            draw,
            width,
            page.title or "桌面主屏",
            f"{interval_s}s 静默  {self._page_indicator(page)}",
            theme,
            badge_text=badge_text,
            badge_color=badge_col,
        )

        # Upper left: large HH:MM clock + date + outdoor pill
        left_x1 = 266
        upper_y1 = 216
        draw_card(draw, (14, 38, left_x1, upper_y1), theme)
        cx_left = (14 + left_x1) / 2
        draw_centered_text(
            draw,
            cx_left,
            104,
            dt.strftime("%H:%M"),
            get_font(74, bold=True),
            parse_color(theme.text_primary),
        )
        weekday_zh = _WEEKDAYS_ZH[dt.weekday()]
        draw_centered_text(
            draw,
            cx_left,
            158,
            f"{dt.month}月{dt.day}日  星期{weekday_zh[-1]}",
            get_font(16, bold=False),
            parse_color("#CBD5E1"),
        )

        w_temp, w_desc, _, _ = self._weather_summary_lines(state, page)
        w_hum = state.get_sensor_str("weather_hum", "--")
        pill_text = f"{w_desc} · 室外 {w_temp}° · 湿度 {w_hum}%"
        f_pill = get_font(12, bold=False)
        pw_txt, _ = text_size(draw, pill_text, f_pill)
        pill_w = min(left_x1 - 24, pw_txt + 20)
        px0 = int(cx_left - pill_w / 2)
        draw.rounded_rectangle(
            (px0, 178, px0 + pill_w, 202),
            radius=6,
            fill=parse_color("#1A2338"),
            outline=parse_color("#2C3B5E"),
            width=1,
        )
        draw_centered_text(draw, cx_left, 190, pill_text, f_pill, parse_color(theme.accent))

        # Upper right: current weather + 3-day HA forecast
        right_x0 = 276
        draw_card(draw, (right_x0, 38, width - 14, upper_y1), theme, top_accent_color=parse_color(theme.accent))
        temp_label = f"{w_temp}°" if w_temp != "--" else "--"
        draw_text_exact(
            draw,
            right_x0 + 14,
            54,
            temp_label,
            get_font(32, bold=True),
            parse_color(theme.text_primary),
            anchor="lt",
        )
        draw_text_exact(
            draw,
            right_x0 + 112,
            58,
            w_desc,
            get_font(16, bold=True),
            parse_color(theme.accent),
            anchor="lt",
        )
        days = state.get_weather_forecast()
        today_rng = (
            f"{days[0].temp_low:.0f}° ~ {days[0].temp_high:.0f}°"
            if days and days[0].temp_low is not None and days[0].temp_high is not None
            else f"湿度 {w_hum}%"
        )
        draw_text_exact(
            draw,
            right_x0 + 112,
            78,
            today_rng,
            get_font(11, bold=False),
            parse_color(theme.text_muted),
            anchor="lt",
        )
        draw.line((right_x0 + 14, 102, width - 28, 102), fill=parse_color(theme.card_border), width=1)

        if days:
            fy = 114
            f_day = get_font(14, bold=True)
            f_cond = get_font(14, bold=False)
            f_rng = get_font(13, bold=False)
            for d in days[:3]:
                cond_col = theme.accent if "雨" in d.condition or "雪" in d.condition else "#CBD5E1"
                rng_txt = (
                    f"{d.temp_low:2.0f}° / {d.temp_high:2.0f}°"
                    if d.temp_low is not None and d.temp_high is not None
                    else "--"
                )
                draw_text_exact(draw, right_x0 + 14, fy + 10, d.label, f_day, parse_color(theme.text_primary), anchor="lm")
                draw_text_exact(draw, right_x0 + 62, fy + 10, d.condition[:4], f_cond, parse_color(cond_col), anchor="lm")
                draw_text_exact(draw, width - 28, fy + 10, rng_txt, f_rng, parse_color(theme.text_muted), anchor="rm")
                fy += 32
        else:
            draw_centered_text(
                draw,
                (right_x0 + width - 14) / 2,
                156,
                "等待天气预报同步…",
                get_font(12, bold=False),
                parse_color(theme.text_muted),
            )

        # Bottom smart bar: active alerts override; idle shows drybox + 3-zone wine cabinet metrics
        alerts = self._collect_active_alerts(state)
        bar_accent = parse_color(alerts[0][2]) if alerts else parse_color(theme.accent)
        draw_card(draw, (14, 226, width - 14, height - 12), theme, accent_color=bar_accent)

        header_left = "活跃提醒（需关注）" if alerts else "干燥箱 · 酒柜三层温湿度"
        draw_text_exact(
            draw,
            28,
            235,
            header_left,
            get_font(11, bold=False),
            parse_color(theme.text_muted),
            anchor="lt",
        )
        motion_time = state.get_sensor_str("door_motion_time", "").strip()
        if motion_time and motion_time != "--":
            draw_text_exact(
                draw,
                width - 28,
                235,
                f"上次门前 {motion_time}",
                get_font(11, bold=False),
                parse_color(theme.text_muted),
                anchor="rt",
            )

        if alerts:
            cx = 28
            for text_val, kind, dot_hex in alerts:
                est_font = get_font(13, bold=True)
                tw, _ = text_size(draw, text_val, est_font)
                needed_w = tw + 32
                if cx > 28 and cx + needed_w > width - 24:
                    break
                used_w = self._draw_status_pill(
                    draw, cx, 262, text_val, kind=kind, dot_hex=dot_hex, font_size=13, pad_x=10, height=30
                )
                cx += used_w + 10
        else:
            col_x0 = 24
            col_x1 = width - 20
            col_w = (col_x1 - col_x0) / 4.0
            f_col_lbl = get_font(12, bold=False)
            f_dry_val = get_font(19, bold=True)
            f_wine_t = get_font(17, bold=True)
            f_wine_h = get_font(13, bold=True)

            dry_val = state.get_sensor_str("drybox_hum", "--")
            dry_txt = f"{dry_val}%" if dry_val != "--" else "--"
            zones = [
                ("干燥箱", dry_txt, None),
                ("酒柜上", state.get_sensor_str("wine_top_temp", "--"), state.get_sensor_str("wine_top_hum", "--")),
                ("酒柜中", state.get_sensor_str("wine_mid_temp", "--"), state.get_sensor_str("wine_mid_hum", "--")),
                ("酒柜底", state.get_sensor_str("wine_bot_temp", "--"), state.get_sensor_str("wine_bot_hum", "--")),
            ]
            for idx, (lbl, primary_v, hum_v) in enumerate(zones):
                if idx > 0:
                    dx = int(round(col_x0 + idx * col_w))
                    draw.line((dx, 255, dx, 297), fill=parse_color(theme.card_border), width=1)
                cx_col = col_x0 + (idx + 0.5) * col_w
                draw_centered_text(draw, cx_col, 261, lbl, f_col_lbl, parse_color(theme.text_muted))
                if hum_v is None:
                    draw_centered_text(draw, cx_col, 285, primary_v, f_dry_val, parse_color(theme.accent))
                else:
                    t_str = f"{primary_v}°" if primary_v != "--" else "--"
                    h_str = f"{hum_v}%" if hum_v != "--" else "--"
                    tw_t, _ = text_size(draw, t_str, f_wine_t)
                    tw_h, _ = text_size(draw, h_str, f_wine_h)
                    gap = 4
                    total_w = tw_t + gap + tw_h
                    sx = cx_col - total_w / 2.0
                    draw_text_exact(draw, sx, 292, t_str, f_wine_t, parse_color(theme.text_primary), anchor="lb")
                    draw_text_exact(draw, sx + tw_t + gap, 291, h_str, f_wine_h, parse_color(theme.accent), anchor="lb")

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

        interval_s = int(round(self.config.display.refresh_interval_sec))
        badge_text = None if state.ha_connected else "OFFLINE"
        badge_col = None if state.ha_connected else parse_color(theme.warn)
        draw_top_bar(
            draw,
            width,
            page.title or "近期家居动态",
            f"{interval_s}s 静默  {self._page_indicator(page)}",
            theme,
            badge_text=badge_text,
            badge_color=badge_col,
        )

        # Left column: clock + compact weather + summary pill
        left_x1 = 204
        draw_card(draw, (14, 38, left_x1, height - 12), theme)
        cx_left = (14 + left_x1) / 2
        draw_centered_text(draw, cx_left, 84, dt.strftime("%H:%M"), get_font(56, bold=True), parse_color(theme.text_primary))
        draw_centered_text(
            draw,
            cx_left,
            126,
            f"{dt.month}月{dt.day}日  {_WEEKDAYS_ZH[dt.weekday()]}",
            get_font(14, bold=False),
            parse_color("#CBD5E1"),
        )
        draw.line((28, 148, left_x1 - 14, 148), fill=parse_color(theme.card_border), width=1)

        w_temp, w_desc, today_str, tomorrow_str = self._weather_summary_lines(state, page)
        draw_text_exact(
            draw,
            28,
            162,
            f"{w_temp}°" if w_temp != "--" else "--",
            get_font(28, bold=True),
            parse_color(theme.text_primary),
            anchor="lt",
        )
        draw_text_exact(draw, 114, 168, w_desc, get_font(16, bold=True), parse_color(theme.accent), anchor="lt")
        draw_text_exact(draw, 28, 204, today_str, get_font(12, bold=False), parse_color(theme.text_muted), anchor="lt")
        draw_text_exact(draw, 28, 226, tomorrow_str, get_font(12, bold=False), parse_color("#CBD5E1"), anchor="lt")

        alerts = self._collect_active_alerts(state)
        if alerts:
            self._draw_status_pill(
                draw,
                28,
                266,
                f"{len(alerts)} 项设备运行/提醒",
                kind=alerts[0][1],
                dot_hex=alerts[0][2],
                font_size=12,
                pad_x=9,
                height=26,
            )
        else:
            self._draw_status_pill(
                draw,
                28,
                266,
                "全屋传感器在线正常",
                kind="ok",
                dot_hex=theme.ok,
                font_size=12,
                pad_x=9,
                height=26,
            )

        # Right column: recent event timeline (up to 4 items)
        right_x0 = 214
        draw_card(draw, (right_x0, 38, width - 14, height - 12), theme, top_accent_color=parse_color(theme.accent))
        draw_text_exact(draw, right_x0 + 14, 52, "近期家居动态", get_font(14, bold=True), parse_color(theme.accent), anchor="lt")

        events = state.get_recent_events(limit=4)
        draw_text_exact(
            draw,
            width - 28,
            54,
            f"最近 {len(events)} 条" if events else "等待事件",
            get_font(11, bold=False),
            parse_color(theme.text_muted),
            anchor="rt",
        )

        if events:
            line_x = right_x0 + 26
            if len(events) > 1:
                last_y = 96 + (len(events) - 1) * 48
                draw.line((line_x, 96, line_x, last_y), fill=parse_color("#2B3958"), width=2)
            level_colors = {
                "warn": theme.warn,
                "info": theme.accent,
                "ok": theme.ok,
                "muted": theme.text_muted,
            }
            ey = 90
            f_time = get_font(12, bold=True)
            f_main = get_font(13, bold=True)
            f_sub = get_font(11, bold=False)
            for ev in events:
                col_rgb = parse_color(level_colors.get(ev.level, theme.accent))
                ts_str = datetime.fromtimestamp(ev.timestamp).astimezone().strftime("%H:%M")
                draw.ellipse(
                    (line_x - 5, ey + 2, line_x + 5, ey + 12),
                    fill=col_rgb,
                    outline=parse_color(theme.card_bg),
                    width=1,
                )
                draw_text_exact(draw, right_x0 + 40, ey + 7, ts_str, f_time, col_rgb, anchor="lm")
                draw_text_exact(
                    draw, right_x0 + 80, ey + 7, ev.title[:16], f_main, parse_color(theme.text_primary), anchor="lm"
                )
                sub_line = ev.detail or "状态变更已记录"
                draw_text_exact(
                    draw, right_x0 + 80, ey + 23, sub_line[:22], f_sub, parse_color(theme.text_muted), anchor="lm"
                )
                ey += 48
        else:
            draw_centered_text(
                draw,
                (right_x0 + width - 14) / 2,
                168,
                "暂无近期状态变动",
                get_font(14, bold=True),
                parse_color(theme.text_muted),
            )
            draw_centered_text(
                draw,
                (right_x0 + width - 14) / 2,
                192,
                "门前移动、风扇或洗衣机动作会显示在此",
                get_font(11, bold=False),
                parse_color("#64748B"),
            )

        draw.line((right_x0 + 14, height - 38, width - 28, height - 38), fill=parse_color(theme.card_border), width=1)
        draw_centered_text(
            draw,
            (right_x0 + width - 14) / 2,
            height - 25,
            "按 Stream Deck 随时看曲线 / 门前实时图",
            get_font(11, bold=False),
            parse_color(theme.text_muted),
        )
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
        badge_txt = "PLAY" if media.is_playing else ("PAUSE" if media.title else "IDLE")
        badge_col = parse_color("#EF4444") if media.is_playing else parse_color("#94A3B8")
        top_title = "自动切入 · 正在播放" if auto_mode else (page.title or "正在播放")
        draw_top_bar(
            draw,
            width,
            top_title,
            f"MediaRemote  {self._page_indicator(page)}",
            theme,
            badge_text=badge_txt,
            badge_color=badge_col,
        )

        # Upper compact clock + weather card
        draw_card(draw, (14, 38, width - 14, 140), theme)
        draw_text_exact(
            draw,
            28,
            89,
            dt.strftime("%H:%M"),
            get_font(62, bold=True),
            parse_color(theme.text_primary),
            anchor="lm",
        )
        draw_text_exact(
            draw,
            204,
            74,
            f"{dt.month}月{dt.day}日",
            get_font(15, bold=True),
            parse_color("#CBD5E1"),
            anchor="lm",
        )
        draw_text_exact(
            draw,
            204,
            98,
            _WEEKDAYS_ZH[dt.weekday()],
            get_font(14, bold=False),
            parse_color(theme.text_muted),
            anchor="lm",
        )
        draw.line((282, 52, 282, 126), fill=parse_color(theme.card_border), width=1)

        w_temp, w_desc, today_str, tomorrow_str = self._weather_summary_lines(state, page)
        draw_text_exact(
            draw,
            298,
            56,
            f"{w_temp}°" if w_temp != "--" else "--",
            get_font(26, bold=True),
            parse_color(theme.text_primary),
            anchor="lt",
        )
        draw_text_exact(draw, 378, 62, w_desc, get_font(16, bold=True), parse_color(theme.accent), anchor="lt")
        draw_text_exact(draw, 298, 94, today_str, get_font(12, bold=False), parse_color(theme.text_muted), anchor="lt")
        draw_text_exact(draw, 298, 112, tomorrow_str, get_font(12, bold=False), parse_color("#CBD5E1"), anchor="lt")

        # Lower Now Playing card
        accent_hex = "#EF4444" if media.is_playing else theme.accent
        draw_card(draw, (14, 150, width - 14, height - 12), theme, accent_color=parse_color(accent_hex))

        if media.title:
            art_box = (28, 172, 140, 284)
            if media.artwork is not None:
                cover = ImageOps.fit(media.artwork.convert("RGB"), (112, 112), method=Image.Resampling.LANCZOS)
            else:
                cover = Image.new("RGB", (112, 112), (22, 32, 54))
                cd = ImageDraw.Draw(cover)
                cd.ellipse((14, 14, 98, 98), fill=(15, 23, 42), outline=parse_color(theme.accent), width=3)
                cd.ellipse((45, 45, 67, 67), fill=parse_color("#EF4444"))
            mask = Image.new("L", (112, 112), 0)
            ImageDraw.Draw(mask).rounded_rectangle((0, 0, 111, 111), radius=10, fill=255)
            img.paste(cover, (art_box[0], art_box[1]), mask)
            draw.rounded_rectangle(art_box, radius=10, outline=parse_color("#334155"), width=1)

            dot_col = "#EF4444" if media.is_playing else theme.warn
            tag_text = f"{'正在播放' if media.is_playing else '已暂停'} · {media.source or '网易云音乐'}"
            tag_col = "#FCA5A5" if media.is_playing else "#FDE68A"
            draw.ellipse((156, 174, 163, 181), fill=parse_color(dot_col))
            draw_text_exact(draw, 169, 177, tag_text, get_font(12, bold=True), parse_color(tag_col), anchor="lm")

            f_track = get_font(17, bold=True)
            max_track_w = width - 156 - 24
            lines = wrap_text(draw, media.title, f_track, max_width=max_track_w)[:2]
            if len(lines) == 2 and len("".join(lines).replace(" ", "")) < len(media.title.replace(" ", "")):
                lines[1] = lines[1][:-1].rstrip() + "…"
            ty = 196
            for line in lines:
                draw_text_exact(draw, 156, ty, line, f_track, parse_color(theme.text_primary), anchor="lt")
                ty += 22

            meta_parts = [p for p in (media.artist, media.album) if p]
            meta_txt = " · ".join(meta_parts) or "桌面媒体"
            f_meta = get_font(13, bold=False)
            meta_lines = wrap_text(draw, meta_txt, f_meta, max_width=max_track_w)
            meta_disp = meta_lines[0] if meta_lines else meta_txt
            if len(meta_lines) > 1:
                meta_disp = meta_disp[:-1].rstrip() + "…"
            draw_text_exact(draw, 156, 244, meta_disp, f_meta, parse_color("#CBD5E1"), anchor="lt")

            bar_x0, bar_x1, bar_y0, bar_y1 = 156, width - 30, 272, 278
            draw.rounded_rectangle((bar_x0, bar_y0, bar_x1, bar_y1), radius=3, fill=parse_color(theme.track_bg))
            elapsed = media.current_elapsed_sec()
            if media.duration_sec > 0:
                ratio = max(0.0, min(1.0, elapsed / media.duration_sec))
                fill_x1 = max(bar_x0 + 4, bar_x0 + int((bar_x1 - bar_x0) * ratio))
                draw.rounded_rectangle((bar_x0, bar_y0, fill_x1, bar_y1), radius=3, fill=parse_color(dot_col))

            draw_text_exact(
                draw,
                bar_x0,
                284,
                self._format_mmss(elapsed),
                get_font(11, bold=False),
                parse_color(theme.text_muted),
                anchor="lt",
            )
            hint_txt = "停播 15s 自动退回主页" if auto_mode else "30s 静默同步 · 切歌瞬时更新"
            draw_text_exact(
                draw,
                (bar_x0 + bar_x1) / 2,
                284,
                hint_txt,
                get_font(11, bold=False),
                parse_color("#64748B"),
                anchor="ct",
            )
            dur_txt = self._format_mmss(media.duration_sec) if media.duration_sec > 0 else "--:--"
            draw_text_exact(
                draw,
                bar_x1,
                284,
                dur_txt,
                get_font(11, bold=False),
                parse_color(theme.text_muted),
                anchor="rt",
            )
        else:
            cx_card = width / 2
            draw.ellipse((220, 174, 260, 214), fill=(22, 32, 54), outline=parse_color(theme.accent), width=2)
            draw.ellipse((235, 189, 245, 199), fill=parse_color(theme.accent))
            draw_centered_text(draw, cx_card, 236, "当前未播放音乐", get_font(16, bold=True), parse_color(theme.text_primary))
            draw_centered_text(
                draw,
                cx_card,
                264,
                "打开网易云播放后自动显示封面与曲目",
                get_font(12, bold=False),
                parse_color(theme.text_muted),
            )

        return img
