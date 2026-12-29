"""Cross-platform driver for Turing 3.5-inch Smart Screen."""

from .discovery import TURING_PID, TURING_VID, DetectedDevice, discover_devices, find_device
from .driver import PresentStats, TuringScreen, UsbDeviceBusyError, recover_usb_display
from .framebuffer import DirtyRect, DirtyRectTracker
from .protocol import NATIVE_HEIGHT, NATIVE_WIDTH, Command, Orientation

__all__ = [
    "Command",
    "DetectedDevice",
    "DirtyRect",
    "DirtyRectTracker",
    "NATIVE_HEIGHT",
    "NATIVE_WIDTH",
    "Orientation",
    "PresentStats",
    "TURING_PID",
    "TURING_VID",
    "TuringScreen",
    "UsbDeviceBusyError",
    "discover_devices",
    "find_device",
    "recover_usb_display",
]
