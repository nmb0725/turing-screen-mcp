"""Reusable Pillow UI primitives for 480x320 / 320x480 dashboard pages."""

from __future__ import annotations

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
