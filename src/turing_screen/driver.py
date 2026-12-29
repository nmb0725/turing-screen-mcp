"""Thread-safe cross-platform serial driver for Turing 3.5" Smart Screen."""

from __future__ import annotations

from collections.abc import Callable
import ctypes.util
import errno
import logging
import os
import sys
import threading
import time
from dataclasses import dataclass

import serial
from PIL import Image

from .discovery import TURING_PID, TURING_VID, DetectedDevice, find_device
from .framebuffer import DirtyRect, DirtyRectTracker, merge_dirty_rects
from .protocol import (
    DEFAULT_BAUDRATE,
    NATIVE_HEIGHT,
    NATIVE_WIDTH,
    Command,
    Orientation,
    encode_bitmap_header,
    encode_brightness,
    encode_command,
    encode_mirror,
    encode_orientation,
    image_to_rgb565_le,
)


USB_CDC_DATA_INTERFACE = 1
USB_BULK_OUT_ENDPOINT = 0x03
USB_BULK_CHUNK_SIZE = 4096  # exact multiple of 64-byte USB Full-Speed bulk packet
USB_DEFAULT_HEADER_DELAY = 0.01
USB_DEFAULT_POST_BITMAP_DELAY = 0.01
SERIAL_DEFAULT_HEADER_DELAY = 0.01
SERIAL_DEFAULT_POST_BITMAP_DELAY = 0.01

logger = logging.getLogger(__name__)


def _get_libusb_backend():
    """Locate Homebrew/system libusb-1.0 backend for PyUSB."""
    import usb.backend.libusb1

    candidates = (
        "/opt/homebrew/lib/libusb-1.0.dylib",
        "/usr/local/lib/libusb-1.0.dylib",
        "/opt/local/lib/libusb-1.0.dylib",
    )

    def _find_lib(name: str) -> str | None:
        for path in candidates:
            if os.path.exists(path):
                return path
        return ctypes.util.find_library(name)

    return usb.backend.libusb1.get_backend(find_library=_find_lib)


class UsbDeviceBusyError(RuntimeError):
    """Raised when the Turing USB device is present but busy/unclaimable (refuse serial fallback)."""


@dataclass(frozen=True, slots=True)
class PresentStats:
    """Statistics for a single frame presentation."""

    rects: int
    bytes_sent: int
    elapsed_ms: float
    full_frame: bool


class TuringScreen:
    """High-level driver for Turing 3.5-inch USB CDC Smart Screen."""

    def __init__(
        self,
        port: str = "auto",
        orientation: Orientation = Orientation.LANDSCAPE,
        tile_size: int = 16,
        baudrate: int = DEFAULT_BAUDRATE,
        read_timeout: float = 1.0,
        write_timeout: float = 2.0,
        header_delay: float | None = None,
        post_bitmap_delay: float | None = None,
        full_frame_area_threshold: float = 0.85,
        full_frame_rect_threshold: int = 12,
        max_dirty_rects: int = 4,
        write_chunk_size: int | None = None,
        flush_each_chunk: bool | None = None,
        chunk_delay: float = 0.0,
        transport: str = "auto",
        to_black_patch: bool = True,
    ) -> None:
        transport_mode = str(transport or "auto").strip().lower()
        if transport_mode not in ("auto", "usb", "serial"):
            raise ValueError(f"Unsupported transport mode: {transport!r}")
        if max_dirty_rects <= 0:
            raise ValueError("max_dirty_rects must be positive")

        self._preferred_port = port
        self._orientation = orientation
        self._baudrate = baudrate
        self._read_timeout = read_timeout
        self._write_timeout = write_timeout
        self._header_delay = header_delay
        self._post_bitmap_delay = post_bitmap_delay
        self._full_frame_area_threshold = full_frame_area_threshold
        self._full_frame_rect_threshold = full_frame_rect_threshold
        self._max_dirty_rects = max_dirty_rects
        self._transport_mode = transport_mode
        self._to_black_patch = bool(to_black_patch)

        is_darwin = sys.platform == "darwin"
        default_chunk = 512 if is_darwin else 65536
        default_flush_each = is_darwin
        self._write_chunk_size = max(
            64, int(default_chunk if write_chunk_size is None else write_chunk_size)
        )
        self._flush_each_chunk = bool(
            default_flush_each if flush_each_chunk is None else flush_each_chunk
        )
        self._chunk_delay = max(0.0, float(chunk_delay))

        self._lock = threading.RLock()
        self._serial: serial.Serial | None = None
        self._usb_dev = None
        self._usb_out_ep: int = USB_BULK_OUT_ENDPOINT
        self._usb_detached_kernel: bool = False
        self._active_transport: str | None = None
        self._device: DetectedDevice | None = None
        self._tracker = DirtyRectTracker(tile_size=tile_size)

    def __enter__(self) -> TuringScreen:
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    @property
    def is_connected(self) -> bool:
        with self._lock:
            return (self._serial is not None and self._serial.is_open) or (
                self._usb_dev is not None
            )

    @property
    def device(self) -> DetectedDevice | None:
        with self._lock:
            return self._device

    @property
    def orientation(self) -> Orientation:
        with self._lock:
            return self._orientation

    @property
    def dimensions(self) -> tuple[int, int]:
        with self._lock:
            return self._orientation.dimensions

    def _connect_usb_bulk(self) -> DetectedDevice:
        import usb.core
        import usb.util

        backend = _get_libusb_backend()
        dev = usb.core.find(idVendor=TURING_VID, idProduct=TURING_PID, backend=backend)
        if dev is None:
            raise RuntimeError(
                f"No Turing 3.5-inch USB display found ({TURING_VID:04X}:{TURING_PID:04X})"
            )

        busy_msg = (
            f"Turing 3.5-inch USB display ({TURING_VID:04X}:{TURING_PID:04X}) is busy or could not "
            "claim CDC Data Interface 1; refusing fallback to macOS serial (/dev/cu.usbmodem*) to "
            "avoid AppleUSBACMData ZLP corruption and dual-write conflicts. Stop the running "
            "service or use the HTTP/MCP API at http://127.0.0.1:8765."
        )
        claimed = False
        detached_kernel = False
        try:
            try:
                dev.get_active_configuration()
            except usb.core.USBError:
                try:
                    dev.set_configuration()
                except usb.core.USBError as exc:
                    raise UsbDeviceBusyError(busy_msg) from exc

            try:
                if dev.is_kernel_driver_active(USB_CDC_DATA_INTERFACE):
                    dev.detach_kernel_driver(USB_CDC_DATA_INTERFACE)
                    detached_kernel = True
            except (usb.core.USBError, NotImplementedError):
                # macOS denies detaching AppleUSBCDC without root, but claiming interface 1 works anyway.
                pass

            try:
                usb.util.claim_interface(dev, USB_CDC_DATA_INTERFACE)
            except usb.core.USBError as exc:
                raise UsbDeviceBusyError(busy_msg) from exc
            claimed = True

            out_ep = USB_BULK_OUT_ENDPOINT
            try:
                cfg = dev.get_active_configuration()
                intf = cfg[(USB_CDC_DATA_INTERFACE, 0)]
                ep_desc = usb.util.find_descriptor(
                    intf,
                    custom_match=lambda e: (
                        usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_OUT
                    ),
                )
                if ep_desc is not None:
                    out_ep = int(ep_desc.bEndpointAddress)
            except Exception:
                out_ep = USB_BULK_OUT_ENDPOINT

            try:
                dev.clear_halt(out_ep)
            except Exception:
                pass

            serial_no = "USB35INCHIPSV2"
            try:
                if getattr(dev, "iSerialNumber", 0):
                    fetched = usb.util.get_string(dev, dev.iSerialNumber)
                    if fetched:
                        serial_no = fetched
            except Exception:
                pass
        except Exception:
            if claimed:
                try:
                    usb.util.release_interface(dev, USB_CDC_DATA_INTERFACE)
                except Exception:
                    pass
            if detached_kernel:
                try:
                    dev.attach_kernel_driver(USB_CDC_DATA_INTERFACE)
                except Exception:
                    pass
            try:
                usb.util.dispose_resources(dev)
            except Exception:
                pass
            raise

        self._usb_dev = dev
        self._usb_out_ep = out_ep
        self._usb_detached_kernel = detached_kernel
        self._active_transport = "usb"
        self._device = DetectedDevice(
            port=f"usb:{TURING_VID:04X}:{TURING_PID:04X}",
            vid=TURING_VID,
            pid=TURING_PID,
            serial_number=serial_no,
            description="UsbMonitor (USB Bulk)",
            hwid=f"USB VID:PID={TURING_VID:04X}:{TURING_PID:04X} EP=0x{out_ep:02X}",
            is_v2=True,
        )
        self._tracker.reset()
        return self._device

    def _connect_serial(self) -> DetectedDevice:
        dev = find_device(self._preferred_port)
        if dev is None:
            raise RuntimeError(
                f"No Turing 3.5-inch display found (preferred_port={self._preferred_port!r})"
            )

        ser = serial.Serial(
            port=dev.port,
            baudrate=self._baudrate,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            timeout=self._read_timeout,
            write_timeout=self._write_timeout,
        )
        ser.dtr = True
        ser.rts = True
        if hasattr(ser, "reset_input_buffer"):
            ser.reset_input_buffer()
        if hasattr(ser, "reset_output_buffer"):
            ser.reset_output_buffer()
        self._serial = ser
        self._active_transport = "serial"
        self._device = dev
        self._tracker.reset()
        return dev

    def connect(self) -> DetectedDevice:
        """Open transport connection (USB bulk on macOS auto, or serial) to the screen."""
        with self._lock:
            if self.is_connected and self._device is not None:
                return self._device

            if self._transport_mode == "usb":
                return self._connect_usb_bulk()

            if (
                self._transport_mode == "auto"
                and sys.platform == "darwin"
                and self._preferred_port.lower() == "auto"
            ):
                try:
                    return self._connect_usb_bulk()
                except UsbDeviceBusyError:
                    raise
                except Exception as exc:
                    logger.debug(
                        "USB bulk transport unavailable on macOS (%s); falling back to serial",
                        exc,
                    )
                    return self._connect_serial()

            return self._connect_serial()

    def close(self) -> None:
        """Close the active serial or USB bulk connection cleanly."""
        with self._lock:
            if self._serial is not None:
                try:
                    if self._serial.is_open:
                        self._serial.close()
                finally:
                    self._serial = None
            if self._usb_dev is not None:
                try:
                    import usb.util

                    try:
                        usb.util.release_interface(self._usb_dev, USB_CDC_DATA_INTERFACE)
                    except Exception:
                        pass
                    if self._usb_detached_kernel:
                        try:
                            self._usb_dev.attach_kernel_driver(USB_CDC_DATA_INTERFACE)
                        except Exception:
                            pass
                    try:
                        usb.util.dispose_resources(self._usb_dev)
                    except Exception:
                        pass
                finally:
                    self._usb_dev = None
                    self._usb_detached_kernel = False
            self._active_transport = None
            self._tracker.reset()

    def reconnect(self) -> DetectedDevice:
        """Close any existing connection and open a fresh one."""
        with self._lock:
            self.close()
            return self.connect()

    def _require_connection(self) -> DetectedDevice:
        if not self.is_connected or self._device is None:
            raise RuntimeError("TuringScreen is not connected; call connect() first")
        return self._device

    def _require_serial(self) -> tuple[serial.Serial, DetectedDevice]:
        if self._serial is None or not self._serial.is_open or self._device is None:
            raise RuntimeError("TuringScreen serial port is not connected; call connect() first")
        return self._serial, self._device

    def _write_all(self, data: bytes) -> None:
        self._require_connection()
        if self._usb_dev is not None:
            total = len(data)
            sent = 0
            timeout_ms = max(5000, int(self._write_timeout * 1000))
            view = memoryview(data)
            while sent < total:
                chunk = bytes(view[sent : sent + USB_BULK_CHUNK_SIZE])
                n = self._usb_dev.write(self._usb_out_ep, chunk, timeout=timeout_ms)
                if not n:
                    raise RuntimeError("USB bulk write returned 0 bytes")
                sent += n
            return

        ser, _ = self._require_serial()
        total = len(data)
        sent = 0
        # On macOS AppleUSBACMData, writes >1 KiB without per-chunk drain can drop/corrupt TX ring bytes.
        chunk_size = self._write_chunk_size
        view = memoryview(data)
        while sent < total:
            n = ser.write(view[sent : sent + chunk_size])
            if not n:
                raise serial.SerialTimeoutException("Serial write returned 0 bytes")
            sent += n
            if self._flush_each_chunk:
                ser.flush()
                if self._chunk_delay > 0:
                    time.sleep(self._chunk_delay)
        if not self._flush_each_chunk:
            ser.flush()

    def _send_command(self, cmd: Command, sleep_after: float = 0.0) -> None:
        with self._lock:
            self._write_all(encode_command(cmd))
            if sleep_after > 0:
                time.sleep(sleep_after)

    def probe(self) -> None:
        """Send connection probe command (255: 00 00 00 00 00 FF)."""
        self._send_command(Command.PROBE)

    def initialize(
        self,
        orientation: Orientation | None = None,
        brightness: int = 80,
        mirror: bool = False,
        invert: bool = False,
        settle_delay: float = 0.35,
        power_on: bool = True,
    ) -> DetectedDevice:
        """Run the official 255 cold-boot wakeup and configuration sequence."""
        with self._lock:
            dev = self.connect()
            target_orientation = self._orientation if orientation is None else Orientation(orientation)
            time.sleep(0.10)
            self.probe()
            time.sleep(0.10)
            if power_on:
                # Wake with max brightness (raw 0 -> 100%) and SCREEN_ON
                self._write_all(encode_brightness(100))
                time.sleep(0.01)
                self._write_all(encode_command(Command.SCREEN_ON))
                time.sleep(0.10)
            else:
                # Keep backlight dark immediately without flashing max brightness or SCREEN_ON
                self._write_all(encode_brightness(0))
                time.sleep(0.01)
            self._write_all(encode_mirror(mirror))
            time.sleep(0.01)
            self._write_all(
                encode_command(Command.INVERT_ON if invert else Command.INVERT_OFF)
            )
            time.sleep(0.01)
            self._write_all(encode_orientation(target_orientation))
            self._orientation = target_orientation
            if settle_delay > 0:
                time.sleep(settle_delay)
            self._write_all(encode_brightness(brightness if power_on else 0))
            time.sleep(0.01)
            self._tracker.reset()
            return dev

    def reset(self) -> None:
        """Reset display controller."""
        with self._lock:
            self._send_command(Command.RESET, sleep_after=0.05)
            self._tracker.reset()

    def clear_white(self) -> None:
        """Clear the entire screen to white using a full-frame bitmap blit (landscape-safe)."""
        with self._lock:
            img = Image.new("RGB", self.dimensions, (255, 255, 255))
            self.present(img, force_full=True)
            self._tracker.reset()

    def to_black(self) -> None:
        """Clear the screen to black (hardware TO_BLACK + strip fast clear by default; conservative full-frame fallback when disabled)."""
        with self._lock:
            if self._to_black_patch:
                width, height = self.dimensions
                self._send_command(Command.TO_BLACK, sleep_after=0.02)
                if width > NATIVE_WIDTH:
                    strip = Image.new("RGB", (width - NATIVE_WIDTH, height), (0, 0, 0))
                    self.blit_region(strip, x=NATIVE_WIDTH, y=0)
                self._tracker.reset()
                return
            img = Image.new("RGB", self.dimensions, (0, 0, 0))
            self.present(img, force_full=True)
            self._tracker.reset()

    def set_to_black_patch(self, enabled: bool) -> None:
        with self._lock:
            self._to_black_patch = bool(enabled)

    def clear(self, color: tuple[int, int, int] = (0, 0, 0)) -> None:
        """Fill the entire screen with a solid RGB color."""
        with self._lock:
            if color == (0, 0, 0):
                self.to_black()
                return
            if color == (255, 255, 255):
                self.clear_white()
                return
            img = Image.new("RGB", self.dimensions, color)
            self.present(img, force_full=True)

    def screen_on(self) -> None:
        """Turn display backlight on."""
        self._send_command(Command.SCREEN_ON, sleep_after=0.01)

    def screen_off(self) -> None:
        """Turn display backlight off."""
        self._send_command(Command.SCREEN_OFF, sleep_after=0.01)

    def set_brightness(self, percent: int) -> None:
        """Set backlight brightness percentage (0 = darkest/off, 100 = brightest)."""
        with self._lock:
            self._write_all(encode_brightness(percent))
            time.sleep(0.01)

    def set_orientation(self, orientation: Orientation) -> None:
        """Set display orientation (portrait / landscape / reversed)."""
        with self._lock:
            self._write_all(encode_orientation(orientation))
            self._orientation = orientation
            self._tracker.reset()
            time.sleep(0.01)

    def set_mirror(self, enabled: bool) -> None:
        """Enable or disable horizontal display mirroring."""
        with self._lock:
            self._write_all(encode_mirror(enabled))
            time.sleep(0.01)

    def set_invert(self, enabled: bool) -> None:
        """Enable or disable LCD color inversion."""
        cmd = Command.INVERT_ON if enabled else Command.INVERT_OFF
        self._send_command(cmd, sleep_after=0.01)

    def _resolve_bitmap_delays(self) -> tuple[float, float]:
        if self._active_transport == "usb":
            default_h = USB_DEFAULT_HEADER_DELAY
            default_p = USB_DEFAULT_POST_BITMAP_DELAY
        else:
            default_h = SERIAL_DEFAULT_HEADER_DELAY
            default_p = SERIAL_DEFAULT_POST_BITMAP_DELAY
        return (
            default_h if self._header_delay is None else self._header_delay,
            default_p if self._post_bitmap_delay is None else self._post_bitmap_delay,
        )

    def blit_region(self, img: Image.Image, x: int, y: int) -> int:
        """Upload a rectangular image region at (x, y) and return bytes written."""
        with self._lock:
            self._require_connection()
            width, height = img.size
            if width <= 0 or height <= 0:
                return 0

            max_w, max_h = self._orientation.dimensions
            if x < 0 or y < 0 or x + width > max_w or y + height > max_h:
                raise ValueError(
                    f"Region ({x}, {y}, {width}x{height}) exceeds display bounds ({max_w}x{max_h})"
                )

            header = encode_bitmap_header(x, y, width, height, fast=False)
            payload = image_to_rgb565_le(img)
            header_delay, post_bitmap_delay = self._resolve_bitmap_delays()

            # Critical USB CDC boundary: the 6-byte DISPLAY_BITMAP header must be sent
            # as its own serial write followed by a short pause before pixel data;
            # otherwise the MCU discards the trailing 58 bytes (29 pixels) of the first
            # 64-byte USB bulk packet.
            self._write_all(header)
            if header_delay > 0:
                time.sleep(header_delay)
            self._write_all(payload)
            if post_bitmap_delay > 0:
                time.sleep(post_bitmap_delay)
            return len(header) + len(payload)

    def present(self, img: Image.Image, force_full: bool = False) -> PresentStats:
        """Present a full-screen image using dirty-rectangle incremental updates."""
        t0 = time.perf_counter()
        with self._lock:
            expected_size = self._orientation.dimensions
            rgb = img if img.mode == "RGB" else img.convert("RGB")
            if rgb.size != expected_size:
                raise ValueError(
                    f"Image size {rgb.size} does not match active orientation dimensions {expected_size}"
                )

            rects = self._tracker.diff(rgb, force_full=force_full)
            if not rects:
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                return PresentStats(rects=0, bytes_sent=0, elapsed_ms=elapsed_ms, full_frame=False)

            if len(rects) > 1:
                total_area = expected_size[0] * expected_size[1]
                merged = merge_dirty_rects(rects, max_rects=self._max_dirty_rects)
                merged_area = sum(r.area for r in merged)
                if (
                    len(merged) > self._full_frame_rect_threshold
                    or (total_area > 0 and merged_area / total_area >= self._full_frame_area_threshold)
                ):
                    rects = [DirtyRect(0, 0, expected_size[0], expected_size[1])]
                else:
                    rects = merged

            total_bytes = 0
            for rect in rects:
                patch = rgb.crop((rect.x, rect.y, rect.x + rect.width, rect.y + rect.height))
                total_bytes += self.blit_region(patch, rect.x, rect.y)

            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            is_full = len(rects) == 1 and rects[0].width == expected_size[0] and rects[0].height == expected_size[1]
            return PresentStats(
                rects=len(rects),
                bytes_sent=total_bytes,
                elapsed_ms=elapsed_ms,
                full_frame=is_full,
            )


def recover_usb_display(
    *,
    orientation: Orientation = Orientation.REVERSE_LANDSCAPE,
    brightness: int = 25,
    mirror: bool = False,
    invert: bool = False,
    write_timeout: float = 5.0,
    bus_reset_wait_sec: float = 2.5,
    mcu_reset_wait_sec: float = 3.5,
    reenum_timeout_sec: float = 10.0,
    log_fn: Callable[[str], None] | None = None,
) -> DetectedDevice:
    """Deep-recover a wedged Turing 3.5-inch display over raw USB bulk without serial fallback."""
    import usb.core
    import usb.util

    log = log_fn or logger.info
    target_orientation = Orientation(orientation)

    def _find_usb_dev():
        return usb.core.find(
            idVendor=TURING_VID,
            idProduct=TURING_PID,
            backend=_get_libusb_backend(),
        )

    def _wait_for_reenum(timeout_sec: float) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout_sec))
        while True:
            found = _find_usb_dev()
            if found is not None:
                try:
                    usb.util.dispose_resources(found)
                except Exception:
                    pass
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.5)

    # Step 1: USB bus reset
    log(f"[1/3] Resetting USB device {TURING_VID:04X}:{TURING_PID:04X}...")
    dev = _find_usb_dev()
    if dev is None:
        raise RuntimeError(
            f"No Turing 3.5-inch USB display found ({TURING_VID:04X}:{TURING_PID:04X})"
        )
    try:
        try:
            dev.reset()
            log("[1/3] USB bus reset completed.")
        except usb.core.USBError as exc:
            if getattr(exc, "errno", None) in (errno.EACCES, errno.EBUSY):
                raise UsbDeviceBusyError(
                    f"Turing 3.5-inch USB display ({TURING_VID:04X}:{TURING_PID:04X}) is busy; "
                    "stop the running service before running hardware recovery."
                ) from exc
            log(f"[1/3] USB reset triggered expected re-enumeration error: {exc}")
    finally:
        try:
            usb.util.dispose_resources(dev)
        except Exception:
            pass

    if bus_reset_wait_sec > 0:
        time.sleep(bus_reset_wait_sec)
    if not _wait_for_reenum(reenum_timeout_sec):
        raise RuntimeError(
            f"Turing 3.5-inch USB display ({TURING_VID:04X}:{TURING_PID:04X}) did not reappear "
            f"within {reenum_timeout_sec:.1f}s after USB bus reset"
        )

    # Step 2: Drain any partial bitmap receiver state + hardware RESET (101)
    log("[2/3] Draining bitmap state over USB bulk and sending RESET (101)...")
    drain_bytes = NATIVE_WIDTH * NATIVE_HEIGHT * 2
    screen = TuringScreen(
        transport="usb",
        orientation=target_orientation,
        write_timeout=write_timeout,
        to_black_patch=False,
    )
    try:
        screen.connect()
        screen._write_all(b"\x00" * drain_bytes)
        time.sleep(0.05)
        try:
            screen.reset()
            log("[2/3] Command.RESET (101) sent.")
        except usb.core.USBError as exc:
            log(f"[2/3] Command.RESET (101) triggered expected re-enumeration error: {exc}")
    finally:
        screen.close()

    if mcu_reset_wait_sec > 0:
        time.sleep(mcu_reset_wait_sec)
    if not _wait_for_reenum(reenum_timeout_sec):
        raise RuntimeError(
            f"Turing 3.5-inch USB display ({TURING_VID:04X}:{TURING_PID:04X}) did not reappear "
            f"within {reenum_timeout_sec:.1f}s after Command.RESET (101)"
        )

    # Step 3: Clean cold-boot initialize (always sends INVERT_ON/OFF) + full-frame black check
    log("[3/3] Re-initializing display over USB bulk and clearing full black frame...")
    screen = TuringScreen(
        transport="usb",
        orientation=target_orientation,
        write_timeout=write_timeout,
        to_black_patch=False,
    )
    try:
        info = screen.initialize(
            orientation=target_orientation,
            brightness=brightness,
            mirror=mirror,
            invert=invert,
        )
        screen.to_black()
        log(f"[3/3] Recovery verified on {info.port} ({target_orientation.name}, brightness={brightness}%).")
        return info
    finally:
        screen.close()
