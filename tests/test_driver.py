"""Unit tests for TuringScreen serial packet framing (regression tests)."""

from __future__ import annotations

from unittest.mock import patch

from PIL import Image

from turing_screen.discovery import DetectedDevice
from turing_screen.driver import TuringScreen
from turing_screen.protocol import Command, Orientation


class _FakeSerial:
    def __init__(self, *args, **kwargs) -> None:
        self.is_open = True
        self.dtr = False
        self.rts = False
        self.writes: list[bytes] = []

    def write(self, data) -> int:
        raw = bytes(data)
        self.writes.append(raw)
        return len(raw)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.is_open = False


def test_blit_region_never_coalesces_header_and_payload_even_on_v2():
    fake_dev = DetectedDevice(
        port="COM4",
        vid=0x1A86,
        pid=0x5722,
        serial_number="USB35INCHIPSV2",
        description="USB Serial Device",
        hwid="USB\\VID_1A86&PID_5722\\USB35INCHIPSV2",
        is_v2=True,
    )
    fake_serial = _FakeSerial()

    with (
        patch("turing_screen.driver.find_device", return_value=fake_dev),
        patch("turing_screen.driver.serial.Serial", return_value=fake_serial),
    ):
        screen = TuringScreen(
            port="COM4",
            orientation=Orientation.REVERSE_LANDSCAPE,
            header_delay=0.0,
            post_bitmap_delay=0.0,
        )
        screen.connect()
        patch_img = Image.new("RGB", (32, 16), (255, 0, 0))
        written = screen.blit_region(patch_img, 10, 20)

    expected_payload_len = 32 * 16 * 2
    assert written == 6 + expected_payload_len
    # Must be two separate writes: 6-byte header first, then RGB565 pixel payload.
    assert len(fake_serial.writes) == 2
    assert len(fake_serial.writes[0]) == 6
    assert fake_serial.writes[0][5] == Command.DISPLAY_BITMAP
    assert len(fake_serial.writes[1]) == expected_payload_len


def test_present_coalesces_large_dirty_changes_into_single_full_frame():
    from PIL import ImageDraw

    fake_dev = DetectedDevice(
        port="COM4",
        vid=0x1A86,
        pid=0x5722,
        serial_number="USB35INCHIPSV2",
        description="USB Serial Device",
        hwid="USB\\VID_1A86&PID_5722\\USB35INCHIPSV2",
        is_v2=True,
    )
    fake_serial = _FakeSerial()

    with (
        patch("turing_screen.driver.find_device", return_value=fake_dev),
        patch("turing_screen.driver.serial.Serial", return_value=fake_serial),
    ):
        screen = TuringScreen(
            port="COM4",
            orientation=Orientation.REVERSE_LANDSCAPE,
            header_delay=0.0,
            post_bitmap_delay=0.0,
            full_frame_area_threshold=0.60,
            full_frame_rect_threshold=12,
        )
        screen.connect()
        f1 = Image.new("RGB", (480, 320), (0, 0, 0))
        screen.present(f1)
        fake_serial.writes.clear()

        # Modify >12 scattered tiles -> should collapse into 1 full-frame blit (2 serial writes)
        f2 = f1.copy()
        draw = ImageDraw.Draw(f2)
        for idx in range(14):
            x = (idx * 32) % 448
            y = ((idx * 32) // 448) * 32 + (idx % 2) * 16
            draw.rectangle((x, y, x + 15, y + 15), fill=(20, 40, 80))
        stats = screen.present(f2)

    assert stats.rects == 1
    assert stats.full_frame is True
    assert stats.bytes_sent == 6 + 480 * 320 * 2
    assert len(fake_serial.writes[0]) == 6
    assert sum(len(w) for w in fake_serial.writes[1:]) == 480 * 320 * 2
