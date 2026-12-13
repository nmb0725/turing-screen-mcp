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
    draw_top_bar,
    parse_color,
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
            return self._render_chart_overlay(overlay, width, height)

        page = self._pages_by_id.get(state.active_page_id) or self.config.pages[0]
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

    def _render_chart_overlay(self, overlay: ChartOverlay, width: int, height: int) -> Image.Image:
        theme = self.config.theme
        img = Image.new("RGB", (width, height), parse_color(theme.bg))
        draw = ImageDraw.Draw(img)

        rem_txt = (
            f"{max(0, int(round(overlay.expires_at - time.time())))}s"
            if overlay.expires_at is not None
            else "CHART"
        )
        draw_top_bar(
            draw,
            width,
            overlay.title,
            rem_txt,
            theme,
            badge_text="HA",
            badge_color=parse_color(theme.ok),
        )

        visible_series = overlay.series[:2]
        if visible_series:
            font_lbl = get_font(11, bold=False)
            font_val = get_font(22, bold=True)
            font_unit = get_font(12, bold=False)
            font_stat = get_font(11, bold=False)
            muted = parse_color(theme.text_muted)
            primary = parse_color(theme.text_primary)

            if len(visible_series) == 1:
                boxes = [(12, 34, width - 12, 84)]
            else:
                mid_gap = 12
                half_w = (width - 24 - mid_gap) // 2
                boxes = [
                    (12, 34, 12 + half_w, 84),
                    (12 + half_w + mid_gap, 34, width - 12, 84),
                ]

            for s, (x0, y0, x1, y1) in zip(visible_series, boxes):
                scol = parse_color(s.color)
                draw_card(draw, (x0, y0, x1, y1), theme, accent_color=scol)
                draw.text((x0 + 14, y0 + 6), s.label[:14], font=font_lbl, fill=muted)

                if s.points:
                    vals = [v for _, v in s.points]
                    cur_v = vals[-1]
                    hi_v = max(vals)
                    lo_v = min(vals)
                    fmt = (lambda v, d=s.decimals: f"{round(v):.0f}" if d <= 0 else f"{v:.{d}f}")
                    cur_str = fmt(cur_v)
                    hi_str = f"高 {fmt(hi_v)}{s.unit}"
                    lo_str = f"低 {fmt(lo_v)}{s.unit}"
                else:
                    cur_str = "--"
                    hi_str = "高 --"
                    lo_str = "低 --"

                draw.text((x0 + 14, y0 + 20), cur_str, font=font_val, fill=primary)
                if s.unit:
                    vw, _ = text_size(draw, cur_str, font_val)
                    draw.text((x0 + 17 + vw, y0 + 27), s.unit, font=font_unit, fill=scol)

                hw, _ = text_size(draw, hi_str, font_stat)
                lw, _ = text_size(draw, lo_str, font_stat)
                draw.text((x1 - 10 - hw, y0 + 10), hi_str, font=font_stat, fill=muted)
                draw.text((x1 - 10 - lw, y0 + 28), lo_str, font=font_stat, fill=muted)

        chart_top = 90 if visible_series else 36
        draw_card(draw, (12, chart_top, width - 12, 294), theme)
        draw_dual_axis_time_chart(
            draw,
            (18, chart_top + 6, width - 18, 290),
            visible_series,
            overlay.start_ts,
            overlay.end_ts,
            theme,
        )

        if overlay.footer:
            draw.text((14, 298), overlay.footer[:62], font=get_font(12, bold=False), fill=parse_color(theme.text_muted))

        return img
