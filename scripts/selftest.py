"""Live hardware self-test for Turing 3.5-inch Smart Screen."""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from turing_screen import Orientation, TuringScreen, discover_devices

_ORIENTATION_MAP = {
    "portrait": Orientation.PORTRAIT,
    "reverse_portrait": Orientation.REVERSE_PORTRAIT,
    "landscape": Orientation.LANDSCAPE,
    "reverse_landscape": Orientation.REVERSE_LANDSCAPE,
}


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/STHeiti Light.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    return ImageFont.load_default()


def _render_base_card(
    port: str,
    serial_no: str,
    is_v2: bool,
    orientation: Orientation,
    progress: float = 0.0,
    frame_idx: int = 0,
    footer: str = "Initializing...",
) -> Image.Image:
    w, h = orientation.dimensions
    img = Image.new("RGB", (w, h), (14, 18, 28))
    draw = ImageDraw.Draw(img)

    # 1px white border to check edge clipping
    draw.rectangle((0, 0, w - 1, h - 1), outline=(240, 240, 240), width=1)

    font_lg = _load_font(22)
    font_md = _load_font(16)
    font_sm = _load_font(13)

    draw.text((18, 14), "Turing 3.5\" Driver Self-Test", fill=(255, 255, 255), font=font_lg)
    draw.text(
        (18, 44),
        f"图灵 3.5寸副屏驱动自检 ({w}x{h} {orientation.name})",
        fill=(120, 200, 255),
        font=font_md,
    )

    v2_label = "V2 (Fast)" if is_v2 else "Legacy"
    draw.text(
        (18, 74),
        f"Port: {port}   Serial: {serial_no or '-'}   Mode: {v2_label}",
        fill=(190, 200, 220),
        font=font_sm,
    )

    # RGB color bars to verify exact RGB565 byte order & color accuracy
    bar_y0, bar_y1 = 104, 168
    margin = 18
    gap = 12
    bar_w = (w - margin * 2 - gap * 2) // 3
    bars = [
        ("RED", (255, 0, 0)),
        ("GREEN", (0, 255, 0)),
        ("BLUE", (0, 0, 255)),
    ]
    for idx, (label, color) in enumerate(bars):
        x0 = margin + idx * (bar_w + gap)
        x1 = x0 + bar_w
        draw.rectangle((x0, bar_y0, x1, bar_y1), fill=color, outline=(220, 220, 220), width=1)
        draw.text((x0 + 10, bar_y0 + 22), label, fill=(255, 255, 255) if label != "GREEN" else (0, 0, 0), font=font_md)

    # Dirty-rect animation area
    draw.text((18, 186), f"Dirty-Rect Progress  Frame #{frame_idx:02d}", fill=(220, 230, 245), font=font_md)
    px0, py0, px1, py1 = 18, 216, w - 18, 246
    draw.rounded_rectangle((px0, py0, px1, py1), radius=6, fill=(32, 40, 58), outline=(90, 110, 145), width=1)
    fill_w = int((px1 - px0 - 4) * max(0.0, min(1.0, progress)))
    if fill_w > 0:
        draw.rounded_rectangle((px0 + 2, py0 + 2, px0 + 2 + fill_w, py1 - 2), radius=4, fill=(56, 189, 248))

    draw.text((18, 272), footer, fill=(165, 225, 175), font=font_sm)
    return img


def main() -> int:
    parser = argparse.ArgumentParser(description="Live hardware self-test for Turing 3.5-inch screen")
    parser.add_argument(
        "--orientation",
        choices=list(_ORIENTATION_MAP.keys()),
        default="reverse_landscape",
        help="Target display orientation (default: reverse_landscape)",
    )
    args = parser.parse_args()
    target_orientation = _ORIENTATION_MAP[args.orientation]

    devices = discover_devices()
    if not devices:
        print("ERROR: No Turing 3.5-inch screen detected!", file=sys.stderr)
        return 1

    print("Discovered candidate device(s):")
    for d in devices:
        vid_s = f"0x{d.vid:04X}" if d.vid is not None else "N/A"
        pid_s = f"0x{d.pid:04X}" if d.pid is not None else "N/A"
        print(f"  - {d.port}: VID={vid_s} PID={pid_s} Serial={d.serial_number!r} V2={d.is_v2} ({d.description})")

    with TuringScreen(port="auto", orientation=target_orientation) as screen:
        dev = screen.initialize(
            orientation=target_orientation,
            brightness=80,
            mirror=False,
            invert=False,
        )
        print(f"\nConnected & initialized {dev.port} (is_v2={dev.is_v2}, orientation={target_orientation.name}).")

        # 1. Full frame render
        card = _render_base_card(
            dev.port,
            dev.serial_number,
            dev.is_v2,
            target_orientation,
            progress=0.0,
            frame_idx=0,
            footer="Full-frame test card uploaded.",
        )
        full_stats = screen.present(card, force_full=True)
        print(
            f"Full frame: {full_stats.bytes_sent:,} bytes in {full_stats.elapsed_ms:.1f} ms "
            f"({full_stats.rects} rect)"
        )
        time.sleep(0.8)

        # 2. Brightness sweep & screen off/on check
        print("Running brightness sweep (100% -> 25% -> 80%) and screen_off/on...")
        for level in (100, 25, 80):
            screen.set_brightness(level)
            time.sleep(0.45)
        screen.screen_off()
        time.sleep(0.8)
        screen.screen_on()
        screen.set_brightness(80)

        # 3. Dirty-rect animation benchmark (12 updates)
        dirty_stats = []
        for idx in range(1, 13):
            progress = idx / 12.0
            frame = _render_base_card(
                dev.port,
                dev.serial_number,
                dev.is_v2,
                target_orientation,
                progress=progress,
                frame_idx=idx,
                footer="Running dirty-rect benchmark...",
            )
            st = screen.present(frame)
            dirty_stats.append(st)
            time.sleep(0.06)

        avg_bytes = sum(s.bytes_sent for s in dirty_stats) / len(dirty_stats)
        avg_ms = sum(s.elapsed_ms for s in dirty_stats) / len(dirty_stats)
        avg_rects = sum(s.rects for s in dirty_stats) / len(dirty_stats)
        saving_pct = (1.0 - avg_bytes / full_stats.bytes_sent) * 100.0
        print(
            f"Dirty-rect avg (12 frames): {avg_bytes:,.0f} bytes in {avg_ms:.1f} ms "
            f"(avg {avg_rects:.1f} rects, {saving_pct:.1f}% bandwidth saved)"
        )

        # 4. Leave clean summary card visible on screen
        summary = _render_base_card(
            dev.port,
            dev.serial_number,
            dev.is_v2,
            target_orientation,
            progress=1.0,
            frame_idx=12,
            footer=(
                f"OK! Full: {full_stats.bytes_sent//1024}KB/{full_stats.elapsed_ms:.0f}ms | "
                f"Dirty avg: {avg_bytes/1024:.1f}KB/{avg_ms:.1f}ms (-{saving_pct:.0f}%)"
            ),
        )
        screen.present(summary)
        print("Self-test completed! Please visually inspect the screen.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
