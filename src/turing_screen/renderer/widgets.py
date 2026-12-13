"""Reusable Pillow UI primitives for 480x320 / 320x480 dashboard pages."""

from __future__ import annotations

from datetime import datetime
from typing import Sequence

from PIL import ImageColor, ImageDraw

from .config import ThemeConfig
from .fonts import FontType, get_font


def parse_color(color_str: str) -> tuple[int, int, int]:
    """Parse hex or named color string into an RGB tuple."""
    rgb = ImageColor.getrgb(color_str)
    return (rgb[0], rgb[1], rgb[2])


def text_size(draw: ImageDraw.ImageDraw, text: str, font: FontType) -> tuple[int, int]:
    """Measure rendered text width and height safely across all font types."""
    bbox = draw.textbbox((0, 0), text, font=font)
    return (bbox[2] - bbox[0], bbox[3] - bbox[1])


def draw_centered_text(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    text: str,
    font: FontType,
    fill: tuple[int, int, int],
) -> None:
    """Center text cleanly using bounding box offsets (safe for bitmap and TrueType fonts)."""
    bbox = draw.textbbox((0, 0), text, font=font)
    w = bbox[2] - bbox[0]
    h = bbox[3] - bbox[1]
    x = cx - w / 2 - bbox[0]
    y = cy - h / 2 - bbox[1]
    draw.text((x, y), text, font=font, fill=fill)


def draw_top_bar(
    draw: ImageDraw.ImageDraw,
    width: int,
    title: str,
    right_text: str,
    theme: ThemeConfig,
    badge_text: str | None = None,
    badge_color: tuple[int, int, int] | None = None,
) -> int:
    """Draw a 28px top status header and return its height."""
    bar_h = 28
    draw.rectangle((0, 0, width - 1, bar_h - 1), fill=parse_color(theme.top_bar_bg))
    draw.line((0, bar_h - 1, width - 1, bar_h - 1), fill=parse_color(theme.card_border), width=1)

    font_title = get_font(13, bold=True)
    font_small = get_font(12, bold=False)

    draw.text((12, 6), title, font=font_title, fill=parse_color(theme.text_primary))

    if badge_text:
        tw, _ = text_size(draw, title, font_title)
        bx0 = 12 + tw + 10
        bw, bh = text_size(draw, badge_text, font_small)
        pill_w = bw + 12
        bg_col = badge_color or parse_color(theme.accent)
        draw.rounded_rectangle((bx0, 5, bx0 + pill_w, 22), radius=4, fill=bg_col)
        draw_centered_text(draw, bx0 + pill_w / 2, 13.5, badge_text, font_small, (11, 16, 32))

    rw, _ = text_size(draw, right_text, font_small)
    draw.text((width - rw - 12, 7), right_text, font=font_small, fill=parse_color(theme.text_muted))
    return bar_h


def draw_card(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    theme: ThemeConfig,
    accent_color: tuple[int, int, int] | None = None,
    top_accent_color: tuple[int, int, int] | None = None,
    radius: int = 10,
) -> None:
    """Draw a dark rounded card with subtle border and optional left or top accent stripe."""
    x0, y0, x1, y1 = box
    draw.rounded_rectangle(
        (x0, y0, x1, y1),
        radius=radius,
        fill=parse_color(theme.card_bg),
        outline=parse_color(theme.card_border),
        width=1,
    )
    if accent_color is not None:
        draw.rounded_rectangle(
            (x0 + 2, y0 + 10, x0 + 5, y1 - 10),
            radius=2,
            fill=accent_color,
        )
    if top_accent_color is not None:
        draw.rounded_rectangle(
            (x0 + 10, y0 + 2, x1 - 10, y0 + 5),
            radius=2,
            fill=top_accent_color,
        )


def draw_ring_gauge(
    draw: ImageDraw.ImageDraw,
    center: tuple[int, int],
    radius: int,
    thickness: int,
    percent: float,
    color: tuple[int, int, int],
    value_text: str,
    title: str,
    sub_text: str,
    theme: ThemeConfig,
) -> None:
    """Draw a circular progress ring gauge with title above and subtext below."""
    cx, cy = center
    pct = max(0.0, min(100.0, float(percent)))
    bbox = (cx - radius, cy - radius, cx + radius, cy + radius)

    draw.arc(bbox, start=0, end=360, fill=parse_color(theme.track_bg), width=thickness)
    if pct > 0.5:
        sweep = 360.0 * (pct / 100.0)
        draw.arc(bbox, start=-90, end=-90 + sweep, fill=color, width=thickness)

    font_title = get_font(12, bold=True)
    font_val = get_font(20, bold=True)
    font_sub = get_font(11, bold=False)

    draw_centered_text(draw, cx, cy - radius - 14, title, font_title, parse_color(theme.text_muted))
    draw_centered_text(draw, cx, cy, value_text, font_val, parse_color(theme.text_primary))
    draw_centered_text(draw, cx, cy + radius + 15, sub_text, font_sub, parse_color(theme.text_muted))


def draw_progress_bar(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    percent: float,
    color: tuple[int, int, int],
    theme: ThemeConfig,
    radius: int = 4,
) -> None:
    """Draw a rounded horizontal progress bar."""
    x0, y0, x1, y1 = box
    draw.rounded_rectangle((x0, y0, x1, y1), radius=radius, fill=parse_color(theme.track_bg))
    pct = max(0.0, min(100.0, float(percent)))
    inner_w = max(0, (x1 - x0 - 2))
    fill_w = int(inner_w * pct / 100.0)
    if fill_w >= 4:
        draw.rounded_rectangle((x0 + 1, y0 + 1, x0 + 1 + fill_w, y1 - 1), radius=max(2, radius - 1), fill=color)


def draw_sparkline(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    values: list[float],
    color: tuple[int, int, int],
    theme: ThemeConfig,
    max_val: float = 100.0,
) -> None:
    """Draw a compact line chart inside box with subtle guide lines."""
    x0, y0, x1, y1 = box
    w = max(1, x1 - x0)
    h = max(1, y1 - y0)

    mid_y = y0 + h // 2
    draw.line((x0, mid_y, x1, mid_y), fill=parse_color(theme.track_bg), width=1)
    draw.line((x0, y1, x1, y1), fill=parse_color(theme.track_bg), width=1)

    if not values:
        return
    pts_src = values[-30:]
    if len(pts_src) == 1:
        pts_src = [pts_src[0], pts_src[0]]

    hi = max(max_val, max(pts_src), 1.0)
    coords: list[tuple[float, float]] = []
    n = len(pts_src)
    for idx, val in enumerate(pts_src):
        px = x0 + (w * idx / (n - 1))
        ratio = max(0.0, min(1.0, float(val) / hi))
        py = y1 - ratio * h
        coords.append((px, py))

    draw.line(coords, fill=color, width=2)


def _format_series_value(value: float, decimals: int) -> str:
    if decimals <= 0:
        return f"{round(value):.0f}"
    return f"{value:.{decimals}f}"


def _default_min_span(vmin: float, vmax: float, unit: str) -> float:
    u = unit.strip().lower()
    if "°c" in u or "℃" in u or u == "c":
        return 12.0 if vmax >= 35.0 else 8.0
    if u == "%":
        return 15.0
    if u in ("mb", "m", "mib"):
        return 120.0
    if u in ("gb", "g", "gib"):
        return 1.0
    if u == "w":
        return 20.0
    return 0.0


def _compute_axis_bounds(
    vmin: float,
    vmax: float,
    unit: str = "",
    min_span: float | None = None,
) -> tuple[float, float]:
    span = vmax - vmin
    pad = max(0.5, abs(vmin) * 0.02) if span < 1e-6 else max(0.2, span * 0.15)
    lo = vmin - pad
    hi = vmax + pad

    target_span = (
        float(min_span)
        if (min_span is not None and min_span > 0)
        else _default_min_span(vmin, vmax, unit)
    )
    if target_span > 0 and (hi - lo) < target_span:
        mid = (vmin + vmax) / 2.0
        lo = mid - target_span / 2.0
        hi = mid + target_span / 2.0

    u = unit.strip().lower()
    if u in ("%", "mb", "m", "mib", "gb", "g", "gib", "w") and vmin >= 0.0 and lo < 0.0:
        shift = -lo
        lo = 0.0
        hi += shift
    if u == "%" and vmax <= 100.0 and hi > 100.0:
        shift = hi - 100.0
        hi = 100.0
        lo = max(0.0, lo - shift)
    return (lo, hi)


def draw_dual_axis_time_chart(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    series: Sequence[object],
    start_ts: float,
    end_ts: float,
    theme: ThemeConfig,
) -> None:
    """Draw up to two time-series curves with independent left/right Y axes."""
    x0, y0, x1, y1 = box
    has_two = len(series) >= 2
    left_pad = 40
    right_pad = 38 if has_two else 10
    top_pad = 8
    bottom_pad = 18

    px0 = x0 + left_pad
    px1 = max(px0 + 10, x1 - right_pad)
    py0 = y0 + top_pad
    py1 = max(py0 + 10, y1 - bottom_pad)
    pw = max(1, px1 - px0)
    ph = max(1, py1 - py0)
    mid_y = (py0 + py1) // 2
    mid_x = (px0 + px1) // 2

    guide_col = parse_color(theme.track_bg)
    axis_col = parse_color(theme.card_border)
    draw.line((px0, py0, px1, py0), fill=guide_col, width=1)
    draw.line((px0, mid_y, px1, mid_y), fill=guide_col, width=1)
    draw.line((px0, py1, px1, py1), fill=guide_col, width=1)
    draw.line((mid_x, py0, mid_x, py1), fill=guide_col, width=1)
    draw.line((px0, py0, px0, py1), fill=axis_col, width=1)
    if has_two:
        draw.line((px1, py0, px1, py1), fill=axis_col, width=1)

    has_any = any(getattr(s, "points", None) for s in series[:2])
    if not has_any:
        draw_centered_text(
            draw,
            (px0 + px1) / 2,
            (py0 + py1) / 2,
            "暂无历史数据",
            get_font(14, bold=False),
            parse_color(theme.text_muted),
        )
        return

    t_span = max(1.0, float(end_ts) - float(start_ts))
    font_tick = get_font(10, bold=False)
    card_bg_col = parse_color(theme.card_bg)

    for idx, s in enumerate(series[:2]):
        raw_pts = list(getattr(s, "points", []) or [])
        if not raw_pts:
            continue
        vals = [float(v) for _, v in raw_pts]
        vmin = min(vals)
        vmax = max(vals)
        lo, hi = _compute_axis_bounds(
            vmin,
            vmax,
            unit=str(getattr(s, "unit", "")),
            min_span=getattr(s, "min_span", None),
        )
        y_span = max(1e-6, hi - lo)
        decimals = int(getattr(s, "decimals", 1))
        col = parse_color(str(getattr(s, "color", theme.accent)))

        tick_vals = ((hi, py0 - 5), ((hi + lo) / 2, mid_y - 5), (lo, py1 - 6))
        for tval, ty in tick_vals:
            lbl = _format_series_value(tval, decimals)
            lw, _ = text_size(draw, lbl, font_tick)
            if idx == 0:
                tx = max(x0, px0 - 4 - lw)
            else:
                tx = min(x1 - lw, px1 + 4)
            draw.text((tx, ty), lbl, font=font_tick, fill=col)

        plot_pts = list(raw_pts)
        if len(plot_pts) == 1:
            plot_pts = [(start_ts, plot_pts[0][1]), (end_ts, plot_pts[0][1])]
        elif plot_pts[-1][0] < end_ts:
            plot_pts.append((end_ts, plot_pts[-1][1]))

        def _to_xy(ts: float, val: float) -> tuple[float, float]:
            clamped_t = max(start_ts, min(end_ts, float(ts)))
            tx = px0 + pw * ((clamped_t - start_ts) / t_span)
            ratio = max(0.0, min(1.0, (float(val) - lo) / y_span))
            ty = py1 - ratio * ph
            return (tx, ty)

        coords = [_to_xy(ts, val) for ts, val in plot_pts]
        draw.line(coords, fill=col, width=2, joint="curve")

        if len(raw_pts) <= 40:
            for ts, val in raw_pts[:-1]:
                vx, vy = _to_xy(ts, val)
                draw.ellipse((vx - 2, vy - 2, vx + 2, vy + 2), fill=col)

        ex, ey = coords[-1]
        draw.ellipse((ex - 3, ey - 3, ex + 3, ey + 3), fill=col, outline=card_bg_col, width=1)

    if t_span <= 24.5 * 3600:
        left_lbl = datetime.fromtimestamp(start_ts).strftime("%H:%M")
        mid_lbl = datetime.fromtimestamp(start_ts + t_span / 2).strftime("%H:%M")
    else:
        left_lbl = datetime.fromtimestamp(start_ts).strftime("%m-%d")
        mid_lbl = datetime.fromtimestamp(start_ts + t_span / 2).strftime("%m-%d")
    right_lbl = "现在"

    muted_col = parse_color(theme.text_muted)
    draw.text((px0, py1 + 4), left_lbl, font=font_tick, fill=muted_col)
    mw, _ = text_size(draw, mid_lbl, font_tick)
    draw.text((mid_x - mw / 2, py1 + 4), mid_lbl, font=font_tick, fill=muted_col)
    rw, _ = text_size(draw, right_lbl, font_tick)
    draw.text((px1 - rw, py1 + 4), right_lbl, font=font_tick, fill=muted_col)


def wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: FontType,
    max_width: int,
    max_lines: int = 5,
) -> list[str]:
    """Wrap mixed CJK/Latin text cleanly within max_width pixels."""
    lines: list[str] = []
    for raw_para in (text or "").splitlines() or [""]:
        cur = ""
        for ch in raw_para:
            candidate = cur + ch
            cw, _ = text_size(draw, candidate, font)
            if cw <= max_width or not cur:
                cur = candidate
            else:
                lines.append(cur)
                cur = ch.lstrip() if ch == " " else ch
                if len(lines) >= max_lines:
                    break
        if len(lines) >= max_lines:
            break
        lines.append(cur)
        if len(lines) >= max_lines:
            break

    if len(lines) > max_lines:
        lines = lines[:max_lines]
    if lines and len(lines) == max_lines:
        last = lines[-1]
        while last and text_size(draw, last + "...", font)[0] > max_width and len(raw_para := text) > 0:
            if sum(len(l) for l in lines) >= len(raw_para.replace("\n", "")):
                break
            last = last[:-1]
    return lines
