"""Reusable Pillow UI primitives for 480x320 / 320x480 dashboard pages."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Sequence

from PIL import Image, ImageColor, ImageDraw

from .config import ThemeConfig
from .fonts import FontType, get_font


@dataclass(frozen=True, slots=True)
class ChartPalette:
    """Color palette definition for chart overlays."""

    name: str
    bg: str
    top_bg: str
    card_bg: str
    border: str
    axis_border: str
    guide: str
    title: str
    primary: str
    muted: str
    x_tick: str
    shared_y: str
    pill_bg: str
    pill_fg: str
    fill_alpha_2: int = 34
    fill_alpha_3: int = 14


CLASSIC_PHOSPHOR = ChartPalette(
    name="phosphor",
    bg="#040D0A",
    top_bg="#081712",
    card_bg="#0C2019",
    border="#1F4A3B",
    axis_border="#1F4A3B",
    guide="#16382C",
    title="#ECFDF5",
    primary="#ECFDF5",
    muted="#A7F3D0",
    x_tick="#D1FAE5",
    shared_y="#D1FAE5",
    pill_bg="#4ADE80",
    pill_fg="#05190E",
    fill_alpha_2=34,
    fill_alpha_3=14,
)

CHART_PALETTES: dict[str, ChartPalette] = {
    "phosphor": ChartPalette(
        name="phosphor",
        bg="#08182C",
        top_bg="#102740",
        card_bg="#112A46",
        border="#295071",
        axis_border="#295071",
        guide="#234360",
        title="#ECFDF5",
        primary="#ECFDF5",
        muted="#A7F3D0",
        x_tick="#D1FAE5",
        shared_y="#D1FAE5",
        pill_bg="#79EFCE",
        pill_fg="#05190E",
        fill_alpha_2=34,
        fill_alpha_3=14,
    ),
    "inverted": ChartPalette(
        name="inverted",
        bg="#EEF2F7",
        top_bg="#FFFFFF",
        card_bg="#FFFFFF",
        border="#CBD5E1",
        axis_border="#94A3B8",
        guide="#E2E8F0",
        title="#0F172A",
        primary="#0F172A",
        muted="#475569",
        x_tick="#334155",
        shared_y="#1E293B",
        pill_bg="#059669",
        pill_fg="#FFFFFF",
        fill_alpha_2=34,
        fill_alpha_3=18,
    ),
    "dark": ChartPalette(
        name="dark",
        bg="#060911",
        top_bg="#0B101D",
        card_bg="#101624",
        border="#2A3A5E",
        axis_border="#2A3A5E",
        guide="#22304E",
        title="#FFFFFF",
        primary="#FFFFFF",
        muted="#CBD5E1",
        x_tick="#E2E8F0",
        shared_y="#E2E8F0",
        pill_bg="#34D399",
        pill_fg="#0B1020",
        fill_alpha_2=34,
        fill_alpha_3=14,
    ),
}

_THEME_ALIASES = {
    "": "phosphor",
    "4": "phosphor",
    "phosphor": "phosphor",
    "green": "phosphor",
    "5": "inverted",
    "inverted": "inverted",
    "light": "inverted",
    "white": "inverted",
    "dark": "dark",
    "0": "dark",
}


def normalize_chart_theme_name(name: str | None, *, strict: bool = False) -> str:
    """Normalize chart theme name (supporting phosphor / inverted / dark and aliases)."""
    key = str(name or "").strip().lower()
    if key in _THEME_ALIASES:
        return _THEME_ALIASES[key]
    if strict:
        raise ValueError(f"Unsupported chart theme: {name!r}. Available: phosphor, inverted, dark")
    return "phosphor"


def get_chart_palette(name: str | None = None) -> ChartPalette:
    """Return the resolved ChartPalette, defaulting to phosphor (Scheme 4)."""
    return CHART_PALETTES[normalize_chart_theme_name(name, strict=False)]


DATA_COLORS_DARK: tuple[str, ...] = ("#38BDF8", "#A78BFA", "#2DD4BF", "#7C93C9")
DATA_COLORS_LIGHT: tuple[str, ...] = ("#0369A1", "#6D28D9", "#0F766E", "#435585")


def parse_color(color_str: str, default: tuple[int, int, int] = (56, 189, 248)) -> tuple[int, int, int]:
    """Parse hex or named color string into an RGB tuple, falling back on invalid input."""
    text = str(color_str or "").strip()
    if not text:
        return default
    try:
        rgb = ImageColor.getrgb(text)
        return (rgb[0], rgb[1], rgb[2])
    except ValueError:
        return default


_INVERTED_DATA_COLOR_MAP: dict[tuple[int, int, int], tuple[int, int, int]] = {
    parse_color(d): parse_color(lt) for d, lt in zip(DATA_COLORS_DARK, DATA_COLORS_LIGHT)
}


def boost_chart_color(color_str: str) -> tuple[int, int, int]:
    """Return high-contrast RGB tuple for chart series (brightening amber on dark cards)."""
    rgb = parse_color(color_str)
    if rgb == (251, 191, 36):  # #FBBF24 -> #FCD34D for higher contrast on dark bg
        return (252, 211, 77)
    return rgb


def resolve_chart_series_color(
    color_str: str,
    palette: ChartPalette,
    idx: int = 0,
    series_count: int = 2,
) -> tuple[int, int, int]:
    """Resolve series RGB; adapt dark D1-D4 tokens for light inverted backgrounds (>=4.5:1)."""
    if not str(color_str or "").strip():
        seq = DATA_COLORS_LIGHT if palette.name == "inverted" else DATA_COLORS_DARK
        return parse_color(seq[idx % len(seq)])
    rgb = parse_color(color_str)
    if palette.name == "inverted" and rgb in _INVERTED_DATA_COLOR_MAP:
        return _INVERTED_DATA_COLOR_MAP[rgb]
    return rgb


def text_size(draw: ImageDraw.ImageDraw, text: str, font: FontType) -> tuple[int, int]:
    """Measure rendered text width and height safely across all font types."""
    bbox = draw.textbbox((0, 0), text, font=font)
    return (bbox[2] - bbox[0], bbox[3] - bbox[1])


def draw_text_exact(
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    text: str,
    font: FontType,
    fill: tuple[int, ...] | int,
    anchor: str = "lt",
) -> tuple[int, int]:
    """Draw text aligned by actual inked bounding box (avoids TrueType top-padding drift)."""
    bbox = draw.textbbox((0, 0), text, font=font)
    w = bbox[2] - bbox[0]
    h = bbox[3] - bbox[1]
    bx, by = bbox[0], bbox[1]
    if "r" in anchor:
        px = x - w - bx
    elif "c" in anchor:
        px = x - w / 2 - bx
    else:
        px = x - bx

    if "b" in anchor:
        py = y - h - by
    elif "m" in anchor:
        py = y - h / 2 - by
    else:
        py = y - by

    draw.text((px, py), text, font=font, fill=fill)
    return (w, h)


def draw_dashed_hline(
    draw: ImageDraw.ImageDraw,
    x0: int,
    x1: int,
    y: int,
    fill: tuple[int, ...] | int,
    dash: int = 5,
    gap: int = 5,
) -> None:
    """Draw a crisp horizontal dashed guide line."""
    cx = x0
    while cx < x1:
        nx = min(x1, cx + dash)
        draw.line((cx, y, nx, y), fill=fill, width=1)
        cx += dash + gap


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
        draw_centered_text(draw, bx0 + pill_w / 2, 13.5, badge_text, font_small, (11, 16, 32) if theme.classic else parse_color(theme.bg))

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
    font_sub = get_font(13, bold=False)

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


def _truncate_widget_text(draw: ImageDraw.ImageDraw, text: str, font: FontType, max_w: float) -> str:
    raw = str(text or "")
    if max_w <= 0 or not raw:
        return ""
    if text_size(draw, raw, font)[0] <= max_w:
        return raw
    ell = "…"
    if text_size(draw, ell, font)[0] >= max_w:
        return ell
    lo, hi = 0, len(raw)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = raw[:mid] + ell
        if text_size(draw, cand, font)[0] <= max_w:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    return best or ell


def draw_segmented_bar(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    segments: Sequence[tuple[float, tuple[int, int, int]]],
    total: float,
    track_color: tuple[int, int, int],
    gap: int = 4,
    radius: int = 5,
) -> None:
    """Draw a multi-segment horizontal bar inside a rounded track."""
    x0, y0, x1, y1 = box
    draw.rounded_rectangle((x0, y0, x1, y1), radius=radius, fill=track_color)
    if total <= 0 or not segments:
        return
    inner_x0, inner_y0, inner_x1, inner_y1 = x0 + 2, y0 + 2, x1 - 2, y1 - 2
    inner_w = max(0, inner_x1 - inner_x0)
    active = [(float(v), col) for v, col in segments if v > 0]
    if not active or inner_w <= 0:
        return
    avail_w = max(0, inner_w - gap * max(0, len(active) - 1))
    cur_x = float(inner_x0)
    inner_r = max(2, radius - 2)
    for val, col in active:
        ratio = max(0.0, min(1.0, val / total))
        seg_w = max(5.0, avail_w * ratio)
        sx0 = int(round(cur_x))
        sx1 = int(round(min(float(inner_x1), cur_x + seg_w)))
        if sx1 > sx0 + 2:
            draw.rounded_rectangle((sx0, inner_y0, sx1, inner_y1), radius=inner_r, fill=col)
        cur_x += seg_w + gap
        if cur_x >= inner_x1:
            break


def draw_mini_music_bar(
    draw: ImageDraw.ImageDraw,
    theme: ThemeConfig,
    title: str,
    artist: str = "",
    time_txt: str = "",
    progress_ratio: float = 0.0,
    width: int = 480,
    y0: int = 274,
    y1: int = 310,
    accent_hex: str = "#F472B6",
    badge_bg_hex: str = "",
) -> None:
    """Draw a compact 36px bottom music bar using neutral card base, rose-pink media accent, and high-contrast bars."""
    accent_rgb = parse_color(accent_hex)
    draw_card(draw, (10, y0, width - 10, y1), theme, accent_color=None, radius=10)
    if str(badge_bg_hex or "").strip():
        badge_fill = parse_color(badge_bg_hex)
        icon_fg = accent_rgb
    else:
        badge_fill = accent_rgb
        icon_fg = parse_color(theme.bg)
    draw.rounded_rectangle((22, y0 + 6, 42, y0 + 24), radius=5, fill=badge_fill)
    draw.rectangle((26, y0 + 14, 28, y0 + 21), fill=icon_fg)
    draw.rectangle((31, y0 + 9, 33, y0 + 21), fill=icon_fg)
    draw.rectangle((36, y0 + 12, 38, y0 + 21), fill=icon_fg)

    f_time = get_font(14, bold=True)
    tw = 0
    if time_txt:
        tw, _ = text_size(draw, time_txt, f_time)
        draw_text_exact(draw, width - 20, y0 + 15, time_txt, f_time, parse_color(theme.text_muted), anchor="rm")

    f_song = get_font(15, bold=True)
    f_art = get_font(14, bold=False)
    right_reserve = (tw + 14) if tw > 0 else 12
    max_song_area = float((width - 20) - right_reserve - 50)
    art_suffix = f" · {artist}" if artist else ""
    aw, _ = text_size(draw, art_suffix, f_art) if art_suffix else (0, 0)
    title_max_w = max(60.0, max_song_area - min(aw, max_song_area * 0.45))
    fit_title = _truncate_widget_text(draw, title, f_song, title_max_w)
    draw_text_exact(draw, 50, y0 + 15, fit_title, f_song, parse_color(theme.text_primary), anchor="lm")
    ftw, _ = text_size(draw, fit_title, f_song)
    rem_w = max_song_area - ftw
    if art_suffix and rem_w > 24:
        fit_art = _truncate_widget_text(draw, art_suffix, f_art, rem_w)
        draw_text_exact(draw, 50 + ftw, y0 + 15, fit_art, f_art, parse_color(theme.text_secondary), anchor="lm")

    pb_x0, pb_y0, pb_x1, pb_y1 = 22, y0 + 29, width - 20, y0 + 31
    draw.rounded_rectangle((pb_x0, pb_y0, pb_x1, pb_y1), radius=1, fill=parse_color(theme.track_bg))
    if progress_ratio > 0:
        pb_fill_x1 = int(pb_x0 + (pb_x1 - pb_x0) * max(0.02, min(1.0, progress_ratio)))
        draw.rounded_rectangle((pb_x0, pb_y0, pb_fill_x1, pb_y1), radius=1, fill=accent_rgb)


def draw_sparkline(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    values: list[float],
    color: tuple[int, int, int],
    theme: ThemeConfig,
    max_val: float = 100.0,
    line_width: int = 2,
    *,
    min_val: float = 0.0,
    y_labels: tuple[str, str] | tuple[str, str, str] | None = None,
    markers: list[int] | None = None,
    last_dot_radius: int = 0,
) -> None:
    """Draw a compact line chart inside box with optional 2/3 Y labels, compaction markers, and tip dot."""
    x0, y0, x1, y1 = box
    plot_x0 = x0
    if y_labels is not None and len(y_labels) >= 2:
        f_yl = get_font(11, bold=True)
        lw = max(text_size(draw, lbl, f_yl)[0] for lbl in y_labels)
        if lw + 18 < (x1 - x0):
            draw_text_exact(draw, x0, y0 + 1, y_labels[0], f_yl, parse_color(theme.text_muted), anchor="lt")
            if len(y_labels) >= 3:
                draw_text_exact(draw, x0, (y0 + y1) // 2, y_labels[1], f_yl, parse_color(theme.text_muted), anchor="lm")
                draw_text_exact(draw, x0, y1 - 1, y_labels[2], f_yl, parse_color(theme.text_muted), anchor="lb")
            else:
                draw_text_exact(draw, x0, y1 - 1, y_labels[1], f_yl, parse_color(theme.text_muted), anchor="lb")
            plot_x0 = x0 + lw + 6

    w = max(1, x1 - plot_x0)
    h = max(1, y1 - y0)

    mid_y = y0 + h // 2
    draw.line((plot_x0, mid_y, x1, mid_y), fill=parse_color(theme.track_bg), width=1)
    draw.line((plot_x0, y1, x1, y1), fill=parse_color(theme.track_bg), width=1)

    if not values:
        return
    pts_src = values[-30:]
    if len(pts_src) == 1:
        pts_src = [pts_src[0], pts_src[0]]

    lo = float(min_val)
    hi = max(float(max_val), max(float(v) for v in pts_src), lo + 1e-6)
    span = max(1e-6, hi - lo)
    n = len(pts_src)

    if markers:
        marker_col = parse_color("#7C93C9")
        for m_idx in markers:
            if 0 <= m_idx < n:
                mx = int(round(plot_x0 + (w * m_idx / (n - 1))))
                # Top vector down-arrow (↓) + D4 1px dashed line below it
                ay0 = y0 + 2
                ay1 = min(y1, y0 + 8)
                draw.line((mx, ay0, mx, ay1), fill=marker_col, width=1)
                if ay1 - ay0 >= 3:
                    draw.line((mx - 2, ay1 - 2, mx, ay1), fill=marker_col, width=1)
                    draw.line((mx + 2, ay1 - 2, mx, ay1), fill=marker_col, width=1)
                cy = min(y1, ay1 + 2)
                while cy < y1:
                    ny = min(y1, cy + 3)
                    draw.line((mx, cy, mx, ny), fill=marker_col, width=1)
                    cy += 6

    coords: list[tuple[float, float]] = []
    for idx, val in enumerate(pts_src):
        px = plot_x0 + (w * idx / (n - 1))
        ratio = max(0.0, min(1.0, (float(val) - lo) / span))
        py = y1 - ratio * h
        coords.append((px, py))

    draw.line(coords, fill=color, width=max(1, int(line_width)))
    if last_dot_radius > 0 and coords:
        lx, ly = coords[-1]
        r = int(last_dot_radius)
        draw.ellipse((lx - r, ly - r, lx + r, ly + r), fill=color)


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
    *,
    canvas: Image.Image | None = None,
    palette: ChartPalette | None = None,
    card_bg: tuple[int, int, int] | None = None,
    border_color: tuple[int, int, int] | None = None,
    guide_color: tuple[int, int, int] | None = None,
    x_tick_color: tuple[int, int, int] | None = None,
    line_width: int = 4,
    dot_radius: int = 5,
    fill_alpha: int | None = None,
    y_tick_size: int = 16,
    x_tick_size: int = 15,
) -> None:
    """Draw up to three time-series curves with shared same-unit or dual Y axes and 3-row ticks."""
    x0, y0, x1, y1 = box
    is_rgba = canvas is not None and canvas.mode == "RGBA"
    pal = palette or get_chart_palette("phosphor")

    def _col(rgb: tuple[int, int, int], alpha: int = 255) -> tuple[int, ...]:
        return rgb + (alpha,) if is_rgba else rgb

    card_bg_rgb = card_bg or parse_color(pal.card_bg)
    border_rgb = border_color or parse_color(pal.axis_border)
    guide_rgb = guide_color or parse_color(pal.guide)
    xtick_rgb = x_tick_color or parse_color(pal.x_tick)
    shared_y_rgb = parse_color(pal.shared_y)

    visible = list(series[:3])
    is_three = len(visible) >= 3
    eff_line_width = max(3, line_width - 1) if is_three else line_width
    eff_dot_radius = max(4, dot_radius - 1) if is_three else dot_radius
    base_alpha = fill_alpha if fill_alpha is not None else (pal.fill_alpha_3 if is_three else pal.fill_alpha_2)
    eff_fill_alpha = min(base_alpha, pal.fill_alpha_3) if is_three else base_alpha

    font_ytick = get_font(y_tick_size, bold=True)
    font_xtick = get_font(x_tick_size, bold=True)

    active_items: list[tuple[int, object, list[tuple[float, float]]]] = []
    for idx, s in enumerate(visible):
        raw_pts = list(getattr(s, "points", []) or [])
        if raw_pts:
            active_items.append((idx, s, raw_pts))

    left_axis_meta: dict[str, object] | None = None
    right_axis_meta: dict[str, object] | None = None
    plot_items: list[dict[str, object]] = []
    has_right_axis = False

    if active_items:
        if not is_three:
            for idx, s, raw_pts in active_items:
                vals = [float(v) for _, v in raw_pts]
                lo, hi = _compute_axis_bounds(
                    min(vals),
                    max(vals),
                    unit=str(getattr(s, "unit", "")),
                    min_span=getattr(s, "min_span", None),
                )
                decimals = int(getattr(s, "decimals", 1))
                col_rgb = resolve_chart_series_color(
                    str(getattr(s, "color", theme.accent)), pal, idx, len(visible)
                )
                axis_meta = {
                    "col_rgb": col_rgb,
                    "tick_hi": _format_series_value(hi, decimals),
                    "tick_mid": _format_series_value((hi + lo) / 2.0, decimals),
                    "tick_lo": _format_series_value(lo, decimals),
                }
                if idx == 0:
                    left_axis_meta = axis_meta
                else:
                    right_axis_meta = axis_meta
                plot_items.append({"raw_pts": raw_pts, "lo": lo, "hi": hi, "col_rgb": col_rgb})
            has_right_axis = len(visible) >= 2
        else:
            left_unit = str(getattr(active_items[0][1], "unit", "")).strip().lower()
            left_group = [
                it for it in active_items if str(getattr(it[1], "unit", "")).strip().lower() == left_unit
            ]
            right_group = [
                it for it in active_items if str(getattr(it[1], "unit", "")).strip().lower() != left_unit
            ]

            def _group_bounds(grp: list[tuple[int, object, list[tuple[float, float]]]]) -> tuple[float, float, int]:
                all_vals = [float(v) for _, _, pts in grp for _, v in pts]
                spans = [
                    float(getattr(s, "min_span"))
                    for _, s, _ in grp
                    if getattr(s, "min_span", None) is not None
                ]
                grp_min_span = max(spans) if spans else None
                grp_unit = str(getattr(grp[0][1], "unit", ""))
                lo, hi = _compute_axis_bounds(min(all_vals), max(all_vals), unit=grp_unit, min_span=grp_min_span)
                decs = max(int(getattr(s, "decimals", 1)) for _, s, _ in grp)
                return lo, hi, decs

            l_lo, l_hi, l_dec = _group_bounds(left_group)
            l_axis_col = (
                shared_y_rgb
                if len(left_group) > 1
                else resolve_chart_series_color(
                    str(getattr(left_group[0][1], "color", theme.accent)), pal, left_group[0][0], len(visible)
                )
            )
            left_axis_meta = {
                "col_rgb": l_axis_col,
                "tick_hi": _format_series_value(l_hi, l_dec),
                "tick_mid": _format_series_value((l_hi + l_lo) / 2.0, l_dec),
                "tick_lo": _format_series_value(l_lo, l_dec),
            }
            for idx, s, raw_pts in left_group:
                plot_items.append(
                    {
                        "raw_pts": raw_pts,
                        "lo": l_lo,
                        "hi": l_hi,
                        "col_rgb": resolve_chart_series_color(
                            str(getattr(s, "color", theme.accent)), pal, idx, len(visible)
                        ),
                    }
                )

            if right_group:
                has_right_axis = True
                r_lo, r_hi, r_dec = _group_bounds(right_group)
                r_axis_col = (
                    shared_y_rgb
                    if len(right_group) > 1
                    else resolve_chart_series_color(
                        str(getattr(right_group[0][1], "color", theme.accent)),
                        pal,
                        right_group[0][0],
                        len(visible),
                    )
                )
                right_axis_meta = {
                    "col_rgb": r_axis_col,
                    "tick_hi": _format_series_value(r_hi, r_dec),
                    "tick_mid": _format_series_value((r_hi + r_lo) / 2.0, r_dec),
                    "tick_lo": _format_series_value(r_lo, r_dec),
                }
                for idx, s, raw_pts in right_group:
                    plot_items.append(
                        {
                            "raw_pts": raw_pts,
                            "lo": r_lo,
                            "hi": r_hi,
                            "col_rgb": resolve_chart_series_color(
                                str(getattr(s, "color", theme.accent)), pal, idx, len(visible)
                            ),
                        }
                    )

    left_pad = 12
    if left_axis_meta is not None:
        left_pad = max(
            text_size(draw, str(left_axis_meta[k]), font_ytick)[0]
            for k in ("tick_hi", "tick_mid", "tick_lo")
        ) + 18

    right_pad = 12
    if right_axis_meta is not None:
        right_pad = max(
            text_size(draw, str(right_axis_meta[k]), font_ytick)[0]
            for k in ("tick_hi", "tick_mid", "tick_lo")
        ) + 18

    px0 = x0 + left_pad
    px1 = max(px0 + 40, x1 - right_pad)
    py0 = y0 + 16
    py1 = max(py0 + 20, y1 - 28)
    pw = max(1, px1 - px0)
    ph = max(1, py1 - py0)
    mid_y = (py0 + py1) // 2
    mid_x = (px0 + px1) // 2

    draw.line((px0, py0, px1, py0), fill=_col(guide_rgb), width=1)
    draw_dashed_hline(draw, px0, px1, mid_y, _col(guide_rgb), dash=5, gap=5)
    draw.line((px0, py1, px1, py1), fill=_col(guide_rgb), width=1)
    draw.line((mid_x, py0, mid_x, py1), fill=_col(guide_rgb), width=1)
    draw.line((px0, py0, px0, py1), fill=_col(border_rgb), width=2)
    if has_right_axis:
        draw.line((px1, py0, px1, py1), fill=_col(border_rgb), width=2)

    if not plot_items:
        draw_centered_text(
            draw,
            (px0 + px1) / 2,
            (py0 + py1) / 2,
            "暂无历史数据",
            get_font(16, weight="medium"),
            _col(xtick_rgb),
        )
        return

    t_span = max(1.0, float(end_ts) - float(start_ts))

    for item in plot_items:
        raw_pts: list[tuple[float, float]] = item["raw_pts"]  # type: ignore[assignment]
        lo = float(item["lo"])
        hi = float(item["hi"])
        y_span = max(1e-6, hi - lo)
        col_rgb: tuple[int, int, int] = item["col_rgb"]  # type: ignore[assignment]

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

        if is_rgba and canvas is not None and eff_fill_alpha > 0 and len(coords) >= 2:
            poly_layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
            pdraw = ImageDraw.Draw(poly_layer)
            poly = [(coords[0][0], float(py1))] + coords + [(coords[-1][0], float(py1))]
            pdraw.polygon(poly, fill=col_rgb + (eff_fill_alpha,))
            canvas.alpha_composite(poly_layer)
            draw = ImageDraw.Draw(canvas)

        draw.line(coords, fill=_col(col_rgb), width=eff_line_width, joint="curve")

        ex, ey = coords[-1]
        draw.ellipse(
            (ex - eff_dot_radius, ey - eff_dot_radius, ex + eff_dot_radius, ey + eff_dot_radius),
            fill=_col(col_rgb),
            outline=_col(card_bg_rgb),
            width=2,
        )

    if left_axis_meta is not None:
        lcol: tuple[int, int, int] = left_axis_meta["col_rgb"]  # type: ignore[assignment]
        for lbl, ty in (
            (str(left_axis_meta["tick_hi"]), py0),
            (str(left_axis_meta["tick_mid"]), mid_y),
            (str(left_axis_meta["tick_lo"]), py1),
        ):
            draw_text_exact(draw, px0 - 7, ty, lbl, font_ytick, _col(lcol), anchor="rm")

    if right_axis_meta is not None:
        rcol: tuple[int, int, int] = right_axis_meta["col_rgb"]  # type: ignore[assignment]
        for lbl, ty in (
            (str(right_axis_meta["tick_hi"]), py0),
            (str(right_axis_meta["tick_mid"]), mid_y),
            (str(right_axis_meta["tick_lo"]), py1),
        ):
            draw_text_exact(draw, px1 + 7, ty, lbl, font_ytick, _col(rcol), anchor="lm")

    if t_span <= 24.5 * 3600:
        left_lbl = datetime.fromtimestamp(start_ts).strftime("%H:%M")
        mid_lbl = datetime.fromtimestamp(start_ts + t_span / 2).strftime("%H:%M")
    else:
        left_lbl = datetime.fromtimestamp(start_ts).strftime("%m-%d")
        mid_lbl = datetime.fromtimestamp(start_ts + t_span / 2).strftime("%m-%d")
    right_lbl = "现在"

    draw_text_exact(draw, px0, py1 + 15, left_lbl, font_xtick, _col(xtick_rgb), anchor="lm")
    draw_text_exact(draw, mid_x, py1 + 15, mid_lbl, font_xtick, _col(xtick_rgb), anchor="cm")
    draw_text_exact(draw, px1, py1 + 15, right_lbl, font_xtick, _col(xtick_rgb), anchor="rm")


_NO_LINE_START_PUNCT = frozenset("。，、；：？！）」』】》〉…—·,.!?;:)]}")


def wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: FontType,
    max_width: int,
    max_lines: int = 5,
) -> list[str]:
    """Wrap mixed CJK/Latin text cleanly within max_width pixels without orphan line-start punctuation."""
    lines: list[str] = []
    for raw_para in (text or "").splitlines() or [""]:
        cur = ""
        for ch in raw_para:
            candidate = cur + ch
            cw, _ = text_size(draw, candidate, font)
            if cw <= max_width or not cur:
                cur = candidate
            else:
                if ch == " ":
                    lines.append(cur)
                    cur = ""
                elif ch in _NO_LINE_START_PUNCT and len(cur) > 1:
                    lines.append(cur[:-1])
                    cur = cur[-1] + ch
                else:
                    lines.append(cur)
                    cur = ch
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
        while last and text_size(draw, last + "…", font)[0] > max_width and len(raw_para := text) > 0:
            if sum(len(l) for l in lines) >= len(raw_para.replace("\n", "")):
                break
            last = last[:-1]
    return lines
