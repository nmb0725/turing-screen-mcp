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
        self.flushes = 0

    def write(self, data) -> int:
        raw = bytes(data)
        self.writes.append(raw)
        return len(raw)

    def flush(self) -> None:
        self.flushes += 1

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
            write_chunk_size=65536,
            flush_each_chunk=False,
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


def test_chunked_write_flushes_each_chunk_for_macos_cdc():
    fake_dev = DetectedDevice(
        port="/dev/cu.usbmodemUSB35INCHIPSV21",
        vid=0x1A86,
        pid=0x5722,
        serial_number="USB35INCHIPSV2",
        description="UsbMonitor",
        hwid="USB VID:PID=1A86:5722 SER=USB35INCHIPSV2",
        is_v2=True,
    )
    fake_serial = _FakeSerial()

    with (
        patch("turing_screen.driver.find_device", return_value=fake_dev),
        patch("turing_screen.driver.serial.Serial", return_value=fake_serial),
    ):
        screen = TuringScreen(
            port="/dev/cu.usbmodemUSB35INCHIPSV21",
            orientation=Orientation.REVERSE_LANDSCAPE,
            header_delay=0.0,
            post_bitmap_delay=0.0,
            write_chunk_size=512,
            flush_each_chunk=True,
        )
        screen.connect()
        patch_img = Image.new("RGB", (32, 32), (0, 255, 0))
        written = screen.blit_region(patch_img, 0, 0)

    assert written == 6 + 2048
    assert [len(w) for w in fake_serial.writes] == [6, 512, 512, 512, 512]
    assert fake_serial.writes[0][5] == Command.DISPLAY_BITMAP
    assert fake_serial.flushes == 5


class _FakeUsbEndpoint:
    def __init__(self, addr: int) -> None:
        self.bEndpointAddress = addr


class _FakeUsbDevice:
    def __init__(self) -> None:
        self.iSerialNumber = 1
        self.writes: list[tuple[int, bytes, int]] = []

    def is_kernel_driver_active(self, intf: int) -> bool:
        return True

    def detach_kernel_driver(self, intf: int) -> None:
        raise NotImplementedError("macOS denies non-root detach")

    def attach_kernel_driver(self, intf: int) -> None:
        pass

    def get_active_configuration(self):
        return {(1, 0): [_FakeUsbEndpoint(0x03)]}

    def write(self, ep: int, data: bytes, timeout: int = 0) -> int:
        raw = bytes(data)
        self.writes.append((ep, raw, timeout))
        return len(raw)


def test_usb_bulk_transport_isolated_header_and_4096_chunks():
    fake_usb = _FakeUsbDevice()

    with (
        patch("turing_screen.driver._get_libusb_backend", return_value=object()),
        patch("usb.core.find", return_value=fake_usb),
        patch("usb.util.claim_interface") as mock_claim,
        patch("usb.util.release_interface") as mock_release,
        patch("usb.util.dispose_resources"),
        patch("usb.util.get_string", return_value="USB35INCHIPSV2"),
        patch("usb.util.find_descriptor", return_value=_FakeUsbEndpoint(0x03)),
    ):
        screen = TuringScreen(
            port="auto",
            orientation=Orientation.REVERSE_LANDSCAPE,
            transport="usb",
            header_delay=0.0,
            post_bitmap_delay=0.0,
        )
        dev = screen.connect()
        assert dev.port == "usb:1A86:5722"
        assert screen.is_connected is True
        mock_claim.assert_called_once_with(fake_usb, 1)

        patch_img = Image.new("RGB", (64, 64), (0, 128, 255))
        written = screen.blit_region(patch_img, 0, 0)
        screen.close()

    assert written == 6 + 8192
    assert [len(call[1]) for call in fake_usb.writes] == [6, 4096, 4096]
    assert all(call[0] == 0x03 for call in fake_usb.writes)
    assert fake_usb.writes[0][1][5] == Command.DISPLAY_BITMAP
    assert all(len(call[1]) % 64 == 0 for call in fake_usb.writes[1:])
    mock_release.assert_called_once_with(fake_usb, 1)
    assert screen.is_connected is False


def test_macos_auto_transport_prefers_usb_bulk():
    fake_usb = _FakeUsbDevice()

    with (
        patch("turing_screen.driver.sys.platform", "darwin"),
        patch("turing_screen.driver._get_libusb_backend", return_value=object()),
        patch("usb.core.find", return_value=fake_usb),
        patch("usb.util.claim_interface"),
        patch("usb.util.release_interface"),
        patch("usb.util.dispose_resources"),
        patch("usb.util.get_string", return_value="USB35INCHIPSV2"),
        patch("usb.util.find_descriptor", return_value=_FakeUsbEndpoint(0x03)),
    ):
        screen = TuringScreen(port="auto", transport="auto")
        dev = screen.connect()
        assert dev.port == "usb:1A86:5722"
        assert screen._active_transport == "usb"
        screen.close()


def test_non_macos_auto_transport_uses_serial():
    fake_dev = DetectedDevice(
        port="/dev/ttyACM0",
        vid=0x1A86,
        pid=0x5722,
        serial_number="USB35INCHIPSV2",
        description="UsbMonitor",
        hwid="USB VID:PID=1A86:5722 SER=USB35INCHIPSV2",
        is_v2=True,
    )
    fake_serial = _FakeSerial()

    with (
        patch("turing_screen.driver.sys.platform", "linux"),
        patch("turing_screen.driver.find_device", return_value=fake_dev),
        patch("turing_screen.driver.serial.Serial", return_value=fake_serial),
    ):
        screen = TuringScreen(port="auto", transport="auto")
        dev = screen.connect()
        assert dev.port == "/dev/ttyACM0"
        assert screen._active_transport == "serial"
        screen.close()


def test_to_black_blits_full_landscape_black_frame():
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
            write_chunk_size=65536,
            flush_each_chunk=False,
        )
        screen.connect()
        screen.to_black()
        assert len(fake_serial.writes[0]) == 6
        assert fake_serial.writes[0][5] == Command.DISPLAY_BITMAP
        assert b"".join(fake_serial.writes[1:]) == b"\x00" * (480 * 320 * 2)

        # Dirty-rect tracker must be reset so the next frame does a full blit.
        fake_serial.writes.clear()
        stats = screen.present(Image.new("RGB", (480, 320), (0, 0, 0)))
        assert stats.full_frame is True
        assert stats.bytes_sent == 6 + 480 * 320 * 2
