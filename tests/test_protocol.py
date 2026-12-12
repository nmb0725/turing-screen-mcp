"""Tests for Turing 3.5" serial protocol encoding and RGB565 conversion."""

import pytest
from PIL import Image

from turing_screen.protocol import (
    Command,
    Orientation,
    brightness_percent_to_raw,
    encode_bitmap_header,
    encode_brightness,
    encode_header,
    encode_mirror,
    encode_orientation,
    image_to_rgb565_le,
)


def test_encode_header_bit_packing():
    # Full portrait screen: (197, 0, 0, 319, 479)
    # ex=319 = 0b10011_1111 -> ex>>6 = 4, ex&63 = 63
    # ey=479 = 0b1_11011111 -> ey>>8 = 1, ey&255 = 0xDF
    # b0=0, b1=0, b2=4, b3=(63<<2)|1=253=0xFD, b4=0xDF, b5=197=0xC5
    assert encode_header(Command.DISPLAY_BITMAP, 0, 0, 319, 479) == bytes(
        [0x00, 0x00, 0x04, 0xFD, 0xDF, 0xC5]
    )

    # Arbitrary rectangle: (197, 10, 20, 109, 119)
    # x=10: x>>2=2, x&3=2
    # y=20: y>>4=1, y&15=4
    # ex=109: ex>>6=1, ex&63=45
    # ey=119: ey>>8=0, ey&255=119
    # b0=2, b1=(2<<6)|1=129, b2=(4<<4)|1=65, b3=(45<<2)|0=180, b4=119, b5=197
    assert encode_header(Command.DISPLAY_BITMAP, 10, 20, 109, 119) == bytes(
        [2, 129, 65, 180, 119, 197]
    )
    assert encode_header(Command.PROBE, 0, 0, 0, 0) == bytes(
        [0x00, 0x00, 0x00, 0x00, 0x00, 0xFF]
    )


def test_encode_brightness():
    assert brightness_percent_to_raw(100) == 0
    assert brightness_percent_to_raw(0) == 255
    assert brightness_percent_to_raw(150) == 0
    assert brightness_percent_to_raw(-10) == 255

    # level=32 -> x=32: x>>2=8, (x&3)<<6=0
    frame = encode_brightness(round((1 - 32 / 255) * 100))
    assert frame[-1] == Command.SET_BRIGHTNESS
    assert len(frame) == 6
    assert encode_header(Command.SET_BRIGHTNESS, 32, 0, 0, 0) == bytes([8, 0, 0, 0, 0, 110])


def test_encode_orientation_and_mirror():
    portrait = encode_orientation(Orientation.PORTRAIT)
    assert len(portrait) == 16
    assert portrait[0:6] == bytes([0, 0, 0, 0, 0, 121])
    assert portrait[6] == 100
    assert portrait[7:11] == bytes([0x01, 0x40, 0x01, 0xE0])  # 320, 480
    assert portrait[11:] == b"\x00" * 5

    landscape = encode_orientation(Orientation.LANDSCAPE)
    assert len(landscape) == 16
    assert landscape[6] == 102
    assert landscape[7:11] == bytes([0x01, 0xE0, 0x01, 0x40])  # 480, 320

    mirror_on = encode_mirror(True)
    assert len(mirror_on) == 16
    assert mirror_on[0:7] == bytes([0, 0, 0, 0, 0, 122, 1])
    assert mirror_on[7:] == b"\x00" * 9


def test_encode_bitmap_header_validation():
    hdr = encode_bitmap_header(0, 0, 480, 320)
    assert hdr == encode_header(Command.DISPLAY_BITMAP, 0, 0, 479, 319)

    with pytest.raises(ValueError):
        encode_bitmap_header(0, 0, 0, 10)
    with pytest.raises(ValueError):
        encode_bitmap_header(-1, 0, 10, 10)


def test_image_to_rgb565_le_exact_colors():
    img = Image.new("RGB", (6, 1))
    pixels = [
        (255, 0, 0),      # Red:   0xF800 -> 00 F8
        (0, 255, 0),      # Green: 0x07E0 -> E0 07
        (0, 0, 255),      # Blue:  0x001F -> 1F 00
        (255, 255, 255),  # White: 0xFFFF -> FF FF
        (0, 0, 0),        # Black: 0x0000 -> 00 00
        (0x12, 0x34, 0x56),  # ((0x10)<<8)|((0x34)<<3)|(0x56>>3) = 0x1000|0x01A0|0x000A = 0x11AA -> AA 11
    ]
    img.putdata(pixels)
    encoded = image_to_rgb565_le(img)
    expected = bytes([
        0x00, 0xF8,
        0xE0, 0x07,
        0x1F, 0x00,
        0xFF, 0xFF,
        0x00, 0x00,
        0xAA, 0x11,
    ])
    assert encoded == expected
