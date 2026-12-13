"""Cross-platform CJK/Latin font resolution with caching."""

from __future__ import annotations

import glob
import os
from functools import lru_cache

from PIL import ImageFont

FontType = ImageFont.FreeTypeFont | ImageFont.ImageFont

_PINGFANG_PATTERNS = (
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Supplemental/PingFang.ttc",
    "/System/Library/AssetsV2/com_apple_MobileAsset_Font*/*/AssetData/PingFang.ttc",
)

_REGULAR_CANDIDATES: tuple[tuple[str, int], ...] = (
    # Windows
    (r"C:\Windows\Fonts\msyh.ttc", 0),
    (r"C:\Windows\Fonts\simhei.ttf", 0),
    (r"C:\Windows\Fonts\seguisb.ttf", 0),
    # macOS fallback (PingFang SC is resolved dynamically first)
    ("/System/Library/Fonts/Hiragino Sans GB.ttc", 0),
    ("/System/Library/Fonts/STHeiti Light.ttc", 0),
    ("/System/Library/Fonts/Helvetica.ttc", 0),
    # Linux
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 0),
    ("/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc", 0),
    ("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc", 0),
    ("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", 0),
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 0),
)

_MEDIUM_CANDIDATES: tuple[tuple[str, int], ...] = (
    # Windows
    (r"C:\Windows\Fonts\msyh.ttc", 0),
    (r"C:\Windows\Fonts\msyhbd.ttc", 0),
    (r"C:\Windows\Fonts\simhei.ttf", 0),
    # macOS fallback
    ("/System/Library/Fonts/Hiragino Sans GB.ttc", 2),
    ("/System/Library/Fonts/STHeiti Medium.ttc", 1),
) + _REGULAR_CANDIDATES

_BOLD_CANDIDATES: tuple[tuple[str, int], ...] = (
    # Windows
    (r"C:\Windows\Fonts\msyhbd.ttc", 0),
    (r"C:\Windows\Fonts\msyh.ttc", 0),
    (r"C:\Windows\Fonts\simhei.ttf", 0),
    # macOS fallback
    ("/System/Library/Fonts/Hiragino Sans GB.ttc", 2),
    ("/System/Library/Fonts/STHeiti Medium.ttc", 1),
    # Linux
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", 0),
    ("/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc", 0),
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 0),
) + _REGULAR_CANDIDATES


@lru_cache(maxsize=1)
def _resolve_macos_pingfang_indices() -> dict[str, tuple[str, int]]:
    """Locate PingFang.ttc (including macOS AssetsV2) and map SC weight indices."""
    resolved: dict[str, tuple[str, int]] = {}
    pf_path: str | None = None
    for pat in _PINGFANG_PATTERNS:
        matches = sorted(glob.glob(pat))
        if matches and os.path.exists(matches[0]):
            pf_path = matches[0]
            break
    if pf_path is None:
        return resolved

    style_map = {
        "regular": "regular",
        "medium": "medium",
        "semibold": "semibold",
    }
    for idx in range(28):
        try:
            font = ImageFont.truetype(pf_path, size=16, index=idx)
            family, style = font.getname()
        except Exception:
            break
        if "PingFang SC" in (family or ""):
            key = style_map.get((style or "").strip().lower())
            if key and key not in resolved:
                resolved[key] = (pf_path, idx)
    return resolved


@lru_cache(maxsize=128)
def get_font(size: int, bold: bool = False, weight: str | None = None) -> FontType:
    """Return a cached TrueType font (or Pillow default fallback) for the requested size."""
    eff_weight = (weight or ("semibold" if bold else "regular")).strip().lower()
    if eff_weight not in ("regular", "medium", "semibold"):
        eff_weight = "semibold" if bold else "regular"

    pf_map = _resolve_macos_pingfang_indices()
    if eff_weight in pf_map:
        pf_path, pf_idx = pf_map[eff_weight]
        try:
            return ImageFont.truetype(pf_path, size=size, index=pf_idx)
        except OSError:
            pass

    if eff_weight == "semibold":
        candidates = _BOLD_CANDIDATES
    elif eff_weight == "medium":
        candidates = _MEDIUM_CANDIDATES
    else:
        candidates = _REGULAR_CANDIDATES

    for path, idx in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size, index=idx)
            except OSError:
                continue
    return ImageFont.load_default()
