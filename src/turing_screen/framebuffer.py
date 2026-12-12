"""Tile-based dirty rectangle tracker for minimal serial bandwidth updates."""

from __future__ import annotations

from dataclasses import dataclass

from PIL import Image, ImageChops


@dataclass(frozen=True, slots=True)
class DirtyRect:
    """Screen-space rectangle in pixels."""

    x: int
    y: int
    width: int
    height: int

    @property
    def area(self) -> int:
        return self.width * self.height


class DirtyRectTracker:
    """Computes compact dirty rectangles between consecutive RGB frames."""

    def __init__(self, tile_size: int = 16) -> None:
        if tile_size <= 0:
            raise ValueError("tile_size must be positive")
        self.tile_size = tile_size
        self._prev_frame: Image.Image | None = None
        self._size: tuple[int, int] | None = None

    def reset(self) -> None:
        """Forget the cached previous frame so the next frame triggers a full redraw."""
        self._prev_frame = None
        self._size = None

    def diff(self, new_img: Image.Image, force_full: bool = False) -> list[DirtyRect]:
        """Return compact dirty rectangles covering pixels changed since the last frame."""
        rgb = new_img if new_img.mode == "RGB" else new_img.convert("RGB")
        width, height = rgb.size
        if width <= 0 or height <= 0:
            return []

        if force_full or self._prev_frame is None or self._size != (width, height):
            self._prev_frame = rgb.copy()
            self._size = (width, height)
            return [DirtyRect(0, 0, width, height)]

        diff_img = ImageChops.difference(self._prev_frame, rgb)
        if diff_img.getbbox() is None:
            return []

        tile = self.tile_size
        cols = (width + tile - 1) // tile
        rows = (height + tile - 1) // tile

        # Quick tile scan using cropped getbbox(); keeps logic simple, accurate, and fast on 480x320.
        row_spans: list[list[tuple[int, int]]] = []
        for row in range(rows):
            y0 = row * tile
            y1 = min(y0 + tile, height)
            spans: list[tuple[int, int]] = []
            span_start: int | None = None
            for col in range(cols):
                x0 = col * tile
                x1 = min(x0 + tile, width)
                if diff_img.crop((x0, y0, x1, y1)).getbbox() is not None:
                    if span_start is None:
                        span_start = x0
                else:
                    if span_start is not None:
                        spans.append((span_start, x0))
                        span_start = None
            if span_start is not None:
                spans.append((span_start, width))
            row_spans.append(spans)

        # Merge vertically adjacent rows that share the exact same horizontal spans.
        active: dict[tuple[int, int], int] = {}
        rects: list[DirtyRect] = []
        for row, spans in enumerate(row_spans):
            y0 = row * tile
            y1 = min(y0 + tile, height)
            span_set = set(spans)

            for span in list(active.keys()):
                if span not in span_set:
                    start_y = active.pop(span)
                    rects.append(DirtyRect(span[0], start_y, span[1] - span[0], y0 - start_y))

            for span in spans:
                if span not in active:
                    active[span] = y0

        for span, start_y in active.items():
            rects.append(DirtyRect(span[0], start_y, span[1] - span[0], height - start_y))

        rects.sort(key=lambda r: (r.y, r.x))
        self._prev_frame = rgb.copy()
        return rects
