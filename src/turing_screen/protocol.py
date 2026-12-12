"""Low-level serial protocol encoding for Turing 3.5" Smart Screen (Rev A / V2)."""

from __future__ import annotations

from enum import IntEnum
from PIL import Image

NATIVE_WIDTH = 320
NATIVE_HEIGHT = 480
DEFAULT_BAUDRATE = 115200


class Command(IntEnum):
    """Verified Turing 3.5-inch serial opcodes."""

    RESET = 101
    CLEAR = 102
    TO_BLACK = 103
    SCREEN_OFF = 108
    SCREEN_ON = 109
    SET_BRIGHTNESS = 110
    SET_ORIENTATION = 121
    SET_MIRROR = 122
    INVERT_ON = 130
    INVERT_OFF = 131
    DISPLAY_BITMAP = 197
    DISPLAY_BITMAP_FAST = 198
    PROBE = 255


class Orientation(IntEnum):
    """Supported screen orientations."""

    PORTRAIT = 0
    REVERSE_PORTRAIT = 1
    LANDSCAPE = 2
    REVERSE_LANDSCAPE = 3

    @property
    def dimensions(self) -> tuple[int, int]:
        if self in (Orientation.PORTRAIT, Orientation.REVERSE_PORTRAIT):
            return (NATIVE_WIDTH, NATIVE_HEIGHT)
        return (NATIVE_HEIGHT, NATIVE_WIDTH)


def encode_header(
    cmd: Command | int,
    x: int = 0,
    y: int = 0,
    ex: int = 0,
    ey: int = 0,
) -> bytes:
    """Pack command and 10-bit coordinates (x, y, ex, ey) into a 6-byte frame header."""
    for name, val in (("x", x), ("y", y), ("ex", ex), ("ey", ey)):
        if not (0 <= val <= 1023):
            raise ValueError(f"Coordinate {name}={val} out of 10-bit range 0..1023")

    cmd_byte = int(cmd) & 0xFF
    return bytes(
        (
            (x >> 2) & 0xFF,
            (((x & 3) << 6) | (y >> 4)) & 0xFF,
            (((y & 15) << 4) | (ex >> 6)) & 0xFF,
            (((ex & 63) << 2) | (ey >> 8)) & 0xFF,
            ey & 0xFF,
            cmd_byte,
        )
    )


def encode_command(cmd: Command | int) -> bytes:
    """Encode a parameterless 6-byte command."""
    return encode_header(cmd, 0, 0, 0, 0)


def brightness_percent_to_raw(percent: int) -> int:
    """Convert user-facing brightness (0=darkest/off, 100=max) to inverted hardware byte (0..255)."""
    clamped = max(0, min(100, int(percent)))
    return round((100 - clamped) * 255 / 100)


def encode_brightness(percent: int) -> bytes:
    """Encode SET_BRIGHTNESS (110) frame."""
    raw_level = brightness_percent_to_raw(percent)
    return encode_header(Command.SET_BRIGHTNESS, raw_level, 0, 0, 0)


def encode_orientation(orientation: Orientation) -> bytes:
    """Encode 16-byte extended SET_ORIENTATION (121) frame."""
    orient = Orientation(orientation)
    width, height = orient.dimensions
    buf = bytearray(16)
    buf[0:6] = encode_header(Command.SET_ORIENTATION, 0, 0, 0, 0)
    buf[6] = (int(orient) + 100) & 0xFF
    buf[7] = (width >> 8) & 0xFF
    buf[8] = width & 0xFF
    buf[9] = (height >> 8) & 0xFF
    buf[10] = height & 0xFF
    return bytes(buf)


def encode_mirror(enabled: bool) -> bytes:
    """Encode 16-byte extended SET_MIRROR (122) frame."""
    buf = bytearray(16)
    buf[0:6] = encode_header(Command.SET_MIRROR, 0, 0, 0, 0)
    buf[6] = 1 if enabled else 0
    return bytes(buf)


def encode_bitmap_header(
    x: int,
    y: int,
    width: int,
    height: int,
    fast: bool = False,
) -> bytes:
    """Encode 6-byte DISPLAY_BITMAP (197) or DISPLAY_BITMAP_FAST (198) header."""
    if width <= 0 or height <= 0:
        raise ValueError(f"Bitmap dimensions must be positive, got {width}x{height}")
    if x < 0 or y < 0:
        raise ValueError(f"Bitmap origin must be non-negative, got ({x}, {y})")

    ex = x + width - 1
    ey = y + height - 1
    if ex > NATIVE_HEIGHT - 1 or ey > NATIVE_HEIGHT - 1:
        raise ValueError(f"Bitmap end coordinates ({ex}, {ey}) exceed panel bounds")

    cmd = Command.DISPLAY_BITMAP_FAST if fast else Command.DISPLAY_BITMAP
    return encode_header(cmd, x, y, ex, ey)


def image_to_rgb565_le(img: Image.Image) -> bytes:
    """Convert a Pillow Image to row-major little-endian RGB565 bytes."""
    rgb = img if img.mode == "RGB" else img.convert("RGB")
    raw = rgb.tobytes()
    r = raw[0::3]
    g = raw[1::3]
    b = raw[2::3]
    out = bytearray(len(r) * 2)
    out[0::2] = bytes((((gg & 0x1C) << 3) | (bb >> 3)) for gg, bb in zip(g, b))
    out[1::2] = bytes(((rr & 0xF8) | (gg >> 5)) for rr, gg in zip(r, g))
    return bytes(out)
