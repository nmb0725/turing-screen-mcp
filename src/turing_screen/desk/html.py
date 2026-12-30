"""Asset loader and Home Screen icon renderer for the /desk LAN touch console."""

from __future__ import annotations

from functools import lru_cache
import io
import json
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from .ha_rooms import DEFAULT_QUICK_QUERIES

_WEB_DIR = Path(__file__).resolve().parent / "web"


@lru_cache(maxsize=1)
def _load_web_assets() -> tuple[str, str, str, str]:
    html_tpl = (_WEB_DIR / "index.html").read_text(encoding="utf-8")
    css = (_WEB_DIR / "style.css").read_text(encoding="utf-8")
    voice_js = (_WEB_DIR / "voice.js").read_text(encoding="utf-8")
    js = (_WEB_DIR / "app.js").read_text(encoding="utf-8")
    return html_tpl, css, voice_js, js


@lru_cache(maxsize=1)
def _load_mic_test_html() -> str:
    return (_WEB_DIR / "mic_test.html").read_text(encoding="utf-8")


@lru_cache(maxsize=1)
def _load_ipad2_assets() -> tuple[str, str, str]:
    html_tpl = (_WEB_DIR / "ipad2.html").read_text(encoding="utf-8")
    css = (_WEB_DIR / "ipad2.css").read_text(encoding="utf-8")
    js = (_WEB_DIR / "ipad2.js").read_text(encoding="utf-8")
    return html_tpl, css, js


def render_desk_ipad2_html(*, orca_enabled: bool = False) -> str:
    """Render the standalone ultra-light /desk/ipad2 page (iOS 9.3.5 / ES5)."""
    html_tpl, css, js = _load_ipad2_assets()
    return (
        html_tpl
        .replace("__ORCA_ENABLED__", "true" if orca_enabled else "false")
        .replace("__IPAD2_CSS__", css)
        .replace("__IPAD2_JS__", js)
    )


def render_desk_mic_test_html() -> str:
    """Render the standalone /desk/mic-test diagnostic page (strict ES5 / iOS 12)."""
    return _load_mic_test_html()


@lru_cache(maxsize=4)
def render_desk_touch_icon_png(size: int = 180) -> bytes:
    """Render an opaque terracotta home+voice PNG icon for iOS Home Screen."""
    clamped = max(64, min(512, int(size)))
    w = clamped * 2
    img = Image.new("RGB", (w, w), "#bd5735")
    draw = ImageDraw.Draw(img)

    draw.ellipse((-w // 3, -w // 3, int(w * 0.9), int(w * 0.9)), fill="#cf6844")

    stroke = max(10, w // 22)
    ivory = "#fffefa"
    peak = (w // 2, int(w * 0.23))
    roof_l = (int(w * 0.20), int(w * 0.49))
    roof_r = (int(w * 0.80), int(w * 0.49))
    draw.line([roof_l, peak, roof_r], fill=ivory, width=stroke, joint="curve")

    wall_l = int(w * 0.28)
    wall_r = int(w * 0.72)
    wall_t = int(w * 0.45)
    wall_b = int(w * 0.77)
    draw.line(
        [(wall_l, wall_t), (wall_l, wall_b), (wall_r, wall_b), (wall_r, wall_t)],
        fill=ivory,
        width=stroke,
        joint="curve",
    )

    bar_w = max(8, w // 28)
    cy = int(w * 0.60)
    for dx, half_h in ((-0.10, 0.05), (0.0, 0.10), (0.10, 0.05)):
        bx = int(w * (0.5 + dx))
        bh = int(w * half_h)
        draw.rounded_rectangle(
            (bx - bar_w // 2, cy - bh, bx + bar_w // 2, cy + bh),
            radius=bar_w // 2,
            fill=ivory,
        )

    out_img = img.resize((clamped, clamped), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    out_img.save(buf, format="PNG")
    return buf.getvalue()


def render_desk_console_html(
    *,
    orca_enabled: bool = False,
    quick_queries: list[dict[str, str]] | None = None,
    xiaoai_enabled: bool = False,
    xiaoai_label: str = "小爱Pro",
) -> str:
    """Render the /desk HTML page tuned for iPad mini 2 (iOS 12.5.8 Safari)."""
    html_tpl, css, voice_js, js = _load_web_assets()
    qq: list[dict[str, Any]] = list(quick_queries) if quick_queries else list(DEFAULT_QUICK_QUERIES)
    qq_json = json.dumps(qq, ensure_ascii=False).replace("</", "<\\/")
    label_json = json.dumps(str(xiaoai_label or "小爱Pro").strip() or "小爱Pro", ensure_ascii=False).replace(
        "</", "<\\/"
    )
    return (
        html_tpl
        .replace("__PAGE_TITLE__", "HA + Orca 中控台" if orca_enabled else "HA 房间中控台")
        .replace("__SEG_CLASS__", "seg" if orca_enabled else "seg single")
        .replace("__ORCA_DISPLAY__", "" if orca_enabled else "display:none;")
        .replace("__ORCA_ENABLED__", "true" if orca_enabled else "false")
        .replace("__XIAOAI_ENABLED__", "true" if xiaoai_enabled else "false")
        .replace("__XIAOAI_LABEL__", label_json)
        .replace("__INITIAL_QUICK_QUERIES__", qq_json)
        .replace("__STYLE_CSS__", css)
        .replace("__VOICE_JS__", voice_js)
        .replace("__APP_JS__", js)
    )
