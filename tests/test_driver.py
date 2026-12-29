"""Unit tests for TuringScreen serial packet framing (regression tests)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
import usb.core
from PIL import Image

from turing_screen.discovery import DetectedDevice
from turing_screen.driver import TuringScreen, UsbDeviceBusyError, recover_usb_display
from turing_screen.protocol import Command, Orientation, encode_bitmap_header, encode_command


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
        )
        screen.connect()
        f1 = Image.new("RGB", (480, 320), (0, 0, 0))
        screen.present(f1)
        fake_serial.writes.clear()

        # Scenario A: 14 scattered small tiles merge down to <=4 rects with total area < 85% -> partial update
        f2 = f1.copy()
        draw = ImageDraw.Draw(f2)
        for idx in range(14):
            x = (idx * 32) % 448
            y = ((idx * 32) // 448) * 32 + (idx % 2) * 16
            draw.rectangle((x, y, x + 15, y + 15), fill=(20, 40, 80))
        stats_a = screen.present(f2)

        assert 1 <= stats_a.rects <= 4
        assert stats_a.full_frame is False
        assert stats_a.bytes_sent < 6 + 480 * 320 * 2

        # Scenario B: >= 85% merged dirty area collapses into 1 full-frame blit (2 serial writes)
        fake_serial.writes.clear()
        f3 = f1.copy()
        draw3 = ImageDraw.Draw(f3)
        draw3.rectangle((0, 0, 479, 143), fill=(30, 60, 90))
        draw3.rectangle((0, 160, 479, 319), fill=(30, 60, 90))
        stats_b = screen.present(f3)

    assert stats_b.rects == 1
    assert stats_b.full_frame is True
    assert stats_b.bytes_sent == 6 + 480 * 320 * 2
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
        self.cleared_halts: list[int] = []

    def clear_halt(self, ep: int) -> None:
        self.cleared_halts.append(ep)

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
        assert fake_usb.cleared_halts == [0x03]

        patch_img = Image.new("RGB", (256, 256), (0, 128, 255))
        written = screen.blit_region(patch_img, 0, 0)
        screen.close()

    assert written == 6 + 131072
    assert [len(call[1]) for call in fake_usb.writes] == [6] + [4096] * 32
    assert all(call[0] == 0x03 for call in fake_usb.writes)
    assert fake_usb.writes[0][1][5] == Command.DISPLAY_BITMAP
    assert all(len(call[1]) % 64 == 0 for call in fake_usb.writes[1:])
    mock_release.assert_called_once_with(fake_usb, 1)
    assert screen.is_connected is False


def test_usb_vs_serial_default_bitmap_delays():
    fake_usb = _FakeUsbDevice()
    usb_sleeps: list[float] = []
    with (
        patch("turing_screen.driver._get_libusb_backend", return_value=object()),
        patch("usb.core.find", return_value=fake_usb),
        patch("usb.util.claim_interface"),
        patch("usb.util.release_interface"),
        patch("usb.util.dispose_resources"),
        patch("usb.util.get_string", return_value="USB35INCHIPSV2"),
        patch("usb.util.find_descriptor", return_value=_FakeUsbEndpoint(0x03)),
        patch("turing_screen.driver.time.sleep", side_effect=usb_sleeps.append),
    ):
        usb_screen = TuringScreen(port="auto", orientation=Orientation.REVERSE_LANDSCAPE, transport="usb")
        usb_screen.connect()
        assert usb_screen._resolve_bitmap_delays() == (0.01, 0.01)
        usb_screen.blit_region(Image.new("RGB", (16, 16), (1, 2, 3)), 0, 0)
        usb_screen.close()
    assert usb_sleeps == [0.01, 0.01]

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
    serial_sleeps: list[float] = []
    with (
        patch("turing_screen.driver.find_device", return_value=fake_dev),
        patch("turing_screen.driver.serial.Serial", return_value=fake_serial),
        patch("turing_screen.driver.time.sleep", side_effect=serial_sleeps.append),
    ):
        serial_screen = TuringScreen(
            port="COM4",
            orientation=Orientation.REVERSE_LANDSCAPE,
            transport="serial",
            write_chunk_size=65536,
            flush_each_chunk=False,
        )
        serial_screen.connect()
        assert serial_screen._resolve_bitmap_delays() == (0.01, 0.01)
        serial_screen.blit_region(Image.new("RGB", (16, 16), (1, 2, 3)), 0, 0)
        serial_screen.close()
    assert serial_sleeps == [0.01, 0.01]

    fake_usb2 = _FakeUsbDevice()
    with (
        patch("turing_screen.driver._get_libusb_backend", return_value=object()),
        patch("usb.core.find", return_value=fake_usb2),
        patch("usb.util.claim_interface"),
        patch("usb.util.release_interface"),
        patch("usb.util.dispose_resources"),
        patch("usb.util.get_string", return_value="USB35INCHIPSV2"),
        patch("usb.util.find_descriptor", return_value=_FakeUsbEndpoint(0x03)),
    ):
        override_screen = TuringScreen(
            port="auto",
            orientation=Orientation.REVERSE_LANDSCAPE,
            transport="usb",
            header_delay=0.005,
            post_bitmap_delay=0.0,
        )
        override_screen.connect()
        assert override_screen._resolve_bitmap_delays() == (0.005, 0.0)
        override_screen.close()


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
        patch("turing_screen.driver.time.sleep"),
    ):
        screen = TuringScreen(
            port="COM4",
            orientation=Orientation.REVERSE_LANDSCAPE,
            header_delay=0.0,
            post_bitmap_delay=0.0,
            write_chunk_size=65536,
            flush_each_chunk=False,
            to_black_patch=False,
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


def test_to_black_patch_mode_uses_hardware_command_and_strip():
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
        assert fake_serial.writes[0] == encode_command(Command.TO_BLACK)
        assert fake_serial.writes[1] == encode_bitmap_header(320, 0, 160, 320, fast=False)
        assert b"".join(fake_serial.writes[2:]) == b"\x00" * (160 * 320 * 2)

        fake_serial.writes.clear()
        screen.set_to_black_patch(False)
        screen.to_black()
        assert len(fake_serial.writes[0]) == 6
        assert fake_serial.writes[0][5] == Command.DISPLAY_BITMAP
        assert b"".join(fake_serial.writes[1:]) == b"\x00" * (480 * 320 * 2)


def test_macos_auto_transport_refuses_serial_fallback_when_usb_busy():
    fake_usb = _FakeUsbDevice()
    busy_err = usb.core.USBError("Access denied", errno=13)

    with (
        patch("turing_screen.driver.sys.platform", "darwin"),
        patch("turing_screen.driver._get_libusb_backend", return_value=object()),
        patch("usb.core.find", return_value=fake_usb),
        patch("usb.util.claim_interface", side_effect=busy_err),
        patch("usb.util.release_interface") as mock_release,
        patch("usb.util.dispose_resources") as mock_dispose,
        patch.object(fake_usb, "attach_kernel_driver") as mock_attach,
        patch("turing_screen.driver.serial.Serial") as mock_serial,
    ):
        screen = TuringScreen(port="auto", transport="auto")
        with pytest.raises(UsbDeviceBusyError) as exc_info:
            screen.connect()

    assert isinstance(exc_info.value, RuntimeError)
    assert "http://127.0.0.1:8765" in str(exc_info.value)
    mock_serial.assert_not_called()
    mock_release.assert_not_called()
    mock_attach.assert_not_called()
    mock_dispose.assert_called_once_with(fake_usb)


def test_macos_auto_transport_falls_back_to_serial_when_pyusb_unavailable():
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
        patch("turing_screen.driver.sys.platform", "darwin"),
        patch("turing_screen.driver._get_libusb_backend", side_effect=RuntimeError("no libusb")),
        patch("turing_screen.driver.find_device", return_value=fake_dev),
        patch("turing_screen.driver.serial.Serial", return_value=fake_serial),
    ):
        screen = TuringScreen(port="auto", transport="auto")
        dev = screen.connect()
        assert dev.port == "/dev/cu.usbmodemUSB35INCHIPSV21"
        assert screen._active_transport == "serial"
        screen.close()


def test_initialize_explicitly_sends_invert_off_and_invert_on():
    fake_dev = DetectedDevice(
        port="COM4",
        vid=0x1A86,
        pid=0x5722,
        serial_number="USB35INCHIPSV2",
        description="USB Serial Device",
        hwid="USB\\VID_1A86&PID_5722\\USB35INCHIPSV2",
        is_v2=True,
    )
    for invert, expected_cmd in ((False, Command.INVERT_OFF), (True, Command.INVERT_ON)):
        fake_serial = _FakeSerial()
        with (
            patch("turing_screen.driver.find_device", return_value=fake_dev),
            patch("turing_screen.driver.serial.Serial", return_value=fake_serial),
            patch("turing_screen.driver.time.sleep"),
        ):
            screen = TuringScreen(port="COM4", orientation=Orientation.REVERSE_LANDSCAPE)
            screen.initialize(orientation=Orientation.REVERSE_LANDSCAPE, brightness=25, invert=invert)
            screen.close()
        assert encode_command(expected_cmd) in fake_serial.writes


def test_initialize_power_on_false_skips_screen_on_and_max_brightness_flash():
    from turing_screen.protocol import encode_brightness, encode_mirror, encode_orientation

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
        patch("turing_screen.driver.time.sleep"),
    ):
        screen = TuringScreen(port="COM4", orientation=Orientation.REVERSE_LANDSCAPE)
        screen.initialize(
            orientation=Orientation.REVERSE_LANDSCAPE,
            brightness=25,
            invert=False,
            power_on=False,
        )
        screen.close()

    writes = fake_serial.writes
    probe_cmd = encode_command(Command.PROBE)
    zero_brightness = encode_brightness(0)
    mirror_cmd = encode_mirror(False)
    invert_off_cmd = encode_command(Command.INVERT_OFF)
    orient_cmd = encode_orientation(Orientation.REVERSE_LANDSCAPE)

    assert probe_cmd in writes
    assert zero_brightness in writes
    assert mirror_cmd in writes
    assert invert_off_cmd in writes
    assert orient_cmd in writes

    assert writes.index(probe_cmd) < writes.index(zero_brightness) < writes.index(mirror_cmd)
    assert writes.index(mirror_cmd) < writes.index(invert_off_cmd) < writes.index(orient_cmd)
    assert writes[-1] == zero_brightness
    assert encode_command(Command.SCREEN_ON) not in writes
    assert encode_brightness(100) not in writes
    assert encode_brightness(25) not in writes


def test_recover_usb_display_resets_drains_and_clears():
    events: list[tuple[str, object]] = []
    fake_usb = MagicMock()
    fake_usb.reset.side_effect = lambda: events.append(("bus_reset", None))

    expected_info = DetectedDevice(
        port="usb:1A86:5722",
        vid=0x1A86,
        pid=0x5722,
        serial_number="USB35INCHIPSV2",
        description="UsbMonitor (USB Bulk)",
        hwid="USB VID:PID=1A86:5722 EP=0x03",
        is_v2=True,
    )

    instances: list[MagicMock] = []

    def _make_screen(**kwargs):
        assert kwargs.get("transport") == "usb"
        assert kwargs.get("to_black_patch") is False
        inst = MagicMock()
        idx = len(instances)
        if idx == 0:
            inst.connect.side_effect = lambda: (events.append(("connect_drain", None)), expected_info)[1]
            inst._write_all.side_effect = lambda data: events.append(("drain_bytes", len(data)))
            inst.reset.side_effect = lambda: events.append(("mcu_reset", Command.RESET))
            inst.close.side_effect = lambda: events.append(("close_drain", None))
        else:
            inst.initialize.side_effect = lambda **ikw: (events.append(("initialize", ikw)), expected_info)[1]
            inst.to_black.side_effect = lambda: events.append(("to_black", None))
            inst.close.side_effect = lambda: events.append(("close_init", None))
        instances.append(inst)
        return inst

    with (
        patch("turing_screen.driver._get_libusb_backend", return_value=object()),
        patch("usb.core.find", return_value=fake_usb),
        patch("usb.util.dispose_resources") as mock_dispose,
        patch("turing_screen.driver.TuringScreen", side_effect=_make_screen),
        patch("turing_screen.driver.time.sleep"),
    ):
        info = recover_usb_display(
            orientation=Orientation.REVERSE_LANDSCAPE,
            brightness=25,
            invert=False,
        )

    assert info == expected_info
    assert events == [
        ("bus_reset", None),
        ("connect_drain", None),
        ("drain_bytes", 480 * 320 * 2),
        ("mcu_reset", Command.RESET),
        ("close_drain", None),
        (
            "initialize",
            {
                "orientation": Orientation.REVERSE_LANDSCAPE,
                "brightness": 25,
                "mirror": False,
                "invert": False,
            },
        ),
        ("to_black", None),
        ("close_init", None),
    ]
    assert mock_dispose.call_count >= 1

    busy_usb = MagicMock()
    busy_usb.reset.side_effect = usb.core.USBError("Access denied", errno=13)
    with (
        patch("turing_screen.driver._get_libusb_backend", return_value=object()),
        patch("usb.core.find", return_value=busy_usb),
        patch("usb.util.dispose_resources") as mock_dispose_busy,
    ):
        with pytest.raises(UsbDeviceBusyError):
            recover_usb_display()
    mock_dispose_busy.assert_called_once_with(busy_usb)
