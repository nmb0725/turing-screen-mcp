"""Static desk artwork. No animation timer or per-frame image decoding."""

from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw


@lru_cache(maxsize=12)
def window_scene(index: int, dark: bool = False, night_rain: bool = False) -> Image.Image:
    # Native 2x pixels. The four strips are clear, cloudy, night and rain.
    with Image.open(Path(__file__).with_name("window.png")) as atlas:
        strip = atlas.crop((0, index * 48, 132, (index + 1) * 48))
        if night_rain:
            draw = ImageDraw.Draw(strip)
            for x in range(2, 132, 7):
                y = (x * 13) % 14
                draw.line((x, y, x - 1, y + 3), "#ACC9EA")
        if dark:
            # Tint the landscape once per variant, keeping hard pixel edges.
            strip = Image.blend(strip, Image.new("RGB", strip.size, "#081829"), 0.22)
        return strip.resize((264, 96), Image.Resampling.NEAREST)


def draw_bot(draw: ImageDraw.ImageDraw, x: int, cy: int, light: str) -> None:
    """A tiny workstation in the HUD header, clear of the session labels."""
    y = cy - 11
    for left in (x, x + 27):
        draw.rectangle((left, y + 6, left + 7, y + 16), "#53749B")
        draw.rectangle((left + 1, y + 8, left + 6, y + 14), "#09192C")
        draw.line((left + 2, y + 10, left + 5, y + 10), light)
    draw.rectangle((x + 16, y, x + 18, y + 4), light)
    draw.rounded_rectangle((x + 9, y + 4, x + 25, y + 16), 3, "#DAEEFF")
    draw.rectangle((x + 11, y + 7, x + 23, y + 13), "#09192C")
    for eye in (x + 14, x + 19):
        draw.rectangle((eye, y + 9, eye + 1, y + 11), light)
    draw.rectangle((x + 12, y + 18, x + 22, y + 20), "#92B0D4")
    draw.line((x, y + 21, x + 34, y + 21), "#E8A66E")
