"""Cross-platform USB CDC serial discovery for Turing 3.5" displays."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from serial.tools import list_ports
from serial.tools.list_ports_common import ListPortInfo

TURING_VID = 0x1A86
TURING_PID = 0x5722


@dataclass(frozen=True, slots=True)
class DetectedDevice:
    """Represents a candidate Turing Smart Screen serial device."""

    port: str
    vid: int | None
    pid: int | None
    serial_number: str
    description: str
    hwid: str
    is_v2: bool

    @property
    def is_turing_usb_id(self) -> bool:
        return self.vid == TURING_VID and self.pid == TURING_PID


def _score_port(port_info: ListPortInfo) -> tuple[int, DetectedDevice]:
    vid = port_info.vid
    pid = port_info.pid
    serial_number = port_info.serial_number or ""
    description = port_info.description or ""
    hwid = port_info.hwid or ""
    combined = f"{serial_number} {description} {hwid}".upper()

    is_v2 = "V2" in combined or "USB35INCHIPSV2" in combined
    is_exact_usb = vid == TURING_VID and pid == TURING_PID
    has_turing_marker = "USB35INCHIPS" in combined or "CH340" in combined or "TURING" in combined

    score = 0
    if is_exact_usb:
        score += 100
    if "USB35INCHIPS" in combined:
        score += 50
    if is_v2:
        score += 20
    if has_turing_marker:
        score += 10

    device = DetectedDevice(
        port=port_info.device,
        vid=vid,
        pid=pid,
        serial_number=serial_number,
        description=description,
        hwid=hwid,
        is_v2=is_v2,
    )
    return score, device


def discover_devices(ports: Iterable[ListPortInfo] | None = None) -> list[DetectedDevice]:
    """Discover connected Turing 3.5-inch screen serial ports, highest confidence first."""
    raw_ports = list(list_ports.comports()) if ports is None else list(ports)
    scored: list[tuple[int, DetectedDevice]] = []
    for info in raw_ports:
        score, dev = _score_port(info)
        if score > 0:
            scored.append((score, dev))

    scored.sort(key=lambda item: (-item[0], item[1].port))
    return [dev for _, dev in scored]


def find_device(preferred_port: str | None = None) -> DetectedDevice | None:
    """Find a Turing display by explicit port name or automatic discovery."""
    all_ports = list(list_ports.comports())
    if preferred_port and preferred_port.lower() != "auto":
        target = preferred_port.strip()
        for info in all_ports:
            if info.device.lower() == target.lower():
                _, dev = _score_port(info)
                return dev
        # Allow explicit device paths (e.g. /dev/cu.usbmodem... or COM4) even if metadata is sparse.
        return DetectedDevice(
            port=target,
            vid=None,
            pid=None,
            serial_number="",
            description="Manual serial port",
            hwid="",
            is_v2=True,
        )

    matches = discover_devices(all_ports)
    return matches[0] if matches else None
