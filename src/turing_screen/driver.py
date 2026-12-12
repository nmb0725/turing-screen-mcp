"""Thread-safe cross-platform serial driver for Turing 3.5" Smart Screen."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

import serial
from PIL import Image

from .discovery import DetectedDevice, find_device
from .framebuffer import DirtyRectTracker
from .protocol import (
    DEFAULT_BAUDRATE,
    Command,
    Orientation,
    encode_bitmap_header,
    encode_brightness,
    encode_command,
    encode_mirror,
    encode_orientation,
    image_to_rgb565_le,
)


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
        header_delay: float = 0.01,
        post_bitmap_delay: float = 0.01,
        full_frame_area_threshold: float = 0.60,
        full_frame_rect_threshold: int = 12,
    ) -> None:
        self._preferred_port = port
        self._orientation = orientation
        self._baudrate = baudrate
        self._read_timeout = read_timeout
        self._write_timeout = write_timeout
        self._header_delay = header_delay
        self._post_bitmap_delay = post_bitmap_delay
        self._full_frame_area_threshold = full_frame_area_threshold
        self._full_frame_rect_threshold = full_frame_rect_threshold

        self._lock = threading.RLock()
        self._serial: serial.Serial | None = None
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
            return self._serial is not None and self._serial.is_open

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

    def connect(self) -> DetectedDevice:
        """Open serial connection to the screen and initialize orientation."""
        with self._lock:
            if self._serial is not None and self._serial.is_open and self._device is not None:
                return self._device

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
            self._serial = ser
            self._device = dev
            self._tracker.reset()
            return dev

    def close(self) -> None:
        """Close the serial port cleanly."""
        with self._lock:
            if self._serial is not None:
                try:
                    if self._serial.is_open:
                        self._serial.close()
                finally:
                    self._serial = None
            self._tracker.reset()

    def reconnect(self) -> DetectedDevice:
        """Close any existing connection and open a fresh one."""
        with self._lock:
            self.close()
            return self.connect()

    def _require_serial(self) -> tuple[serial.Serial, DetectedDevice]:
        if self._serial is None or not self._serial.is_open or self._device is None:
            raise RuntimeError("TuringScreen is not connected; call connect() first")
        return self._serial, self._device

    def _write_all(self, data: bytes) -> None:
        ser, _ = self._require_serial()
        total = len(data)
        sent = 0
        # Chunk writes at 64 KiB for predictable USB CDC buffer behavior across OSes.
        chunk_size = 65536
        view = memoryview(data)
        while sent < total:
            n = ser.write(view[sent : sent + chunk_size])
            if not n:
                raise serial.SerialTimeoutException("Serial write returned 0 bytes")
            sent += n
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
    ) -> DetectedDevice:
        """Run the official 255 cold-boot wakeup and configuration sequence."""
        with self._lock:
            dev = self.connect()
            target_orientation = self._orientation if orientation is None else Orientation(orientation)
            time.sleep(0.10)
            self.probe()
            time.sleep(0.10)
            # Wake with max brightness (raw 0 -> 100%) and SCREEN_ON
            self._write_all(encode_brightness(100))
            self._write_all(encode_command(Command.SCREEN_ON))
            time.sleep(0.10)
            self._write_all(encode_mirror(mirror))
            time.sleep(0.01)
            if invert:
                self._write_all(encode_command(Command.INVERT_ON))
                time.sleep(0.01)
            self._write_all(encode_orientation(target_orientation))
            self._orientation = target_orientation
            if settle_delay > 0:
                time.sleep(settle_delay)
            self._write_all(encode_brightness(brightness))
            time.sleep(0.01)
            self._tracker.reset()
            return dev

    def reset(self) -> None:
        """Reset display controller."""
        with self._lock:
            self._send_command(Command.RESET, sleep_after=0.05)
            self._tracker.reset()

    def clear_white(self) -> None:
        """Hardware clear screen to white."""
        with self._lock:
            self._send_command(Command.CLEAR, sleep_after=0.01)
            self._tracker.reset()

    def to_black(self) -> None:
        """Hardware clear screen to black."""
        with self._lock:
            self._send_command(Command.TO_BLACK, sleep_after=0.01)
            self._tracker.reset()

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

    def blit_region(self, img: Image.Image, x: int, y: int) -> int:
        """Upload a rectangular image region at (x, y) and return bytes written."""
        with self._lock:
            _, dev = self._require_serial()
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

            # Critical USB CDC boundary: the 6-byte DISPLAY_BITMAP header must be sent
            # as its own serial write followed by a short pause before pixel data;
            # otherwise the MCU discards the trailing 58 bytes (29 pixels) of the first
            # 64-byte USB bulk packet.
            self._write_all(header)
            if self._header_delay > 0:
                time.sleep(self._header_delay)
            self._write_all(payload)
            if self._post_bitmap_delay > 0:
                time.sleep(self._post_bitmap_delay)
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
                dirty_area = sum(r.area for r in rects)
                total_area = expected_size[0] * expected_size[1]
                if (
                    len(rects) > self._full_frame_rect_threshold
                    or (total_area > 0 and dirty_area / total_area >= self._full_frame_area_threshold)
                ):
                    from .framebuffer import DirtyRect

                    rects = [DirtyRect(0, 0, expected_size[0], expected_size[1])]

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
