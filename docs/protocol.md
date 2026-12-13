# Turing 3.5" Smart Screen Serial Protocol (Rev A / V2)

Reverse-engineered from the vendor Windows `UsbMonitor.exe` utility and verified against live hardware (`USB\VID_1A86&PID_5722\USB35INCHIPSV2`).

## 1. Hardware Identification & Transport

The device exposes a standard **USB CDC ACM** virtual serial port (`usbser.sys` on Windows, `AppleUSBCDC` on macOS, `cdc_acm` on Linux). No custom kernel driver is required on macOS or Linux.

| Platform | Typical Device Node | Hardware Identifiers |
| :--- | :--- | :--- |
| Windows | `COMx` (e.g. `COM4`) | `USB\VID_1A86&PID_5722\USB35INCHIPSV2` |
| macOS | `usb:1A86:5722` (USB Bulk, default) or `/dev/cu.usbmodem*` | `VID=0x1A86`, `PID=0x5722`, `Serial=USB35INCHIPSV2` |
| Linux | `/dev/ttyACM*` | `VID=0x1A86`, `PID=0x5722`, `Serial=USB35INCHIPSV2` |

### Serial Port Parameters

- **Baud rate**: `115200` (USB CDC virtual baud; actual throughput runs at USB Full-Speed bulk transfer rate)
- **Data bits**: `8`
- **Parity**: `None`
- **Stop bits**: `1`
- **Flow control**: `DTR = True`, `RTS = True`
- **Timeouts**: `read_timeout = 1.0s`, `write_timeout = 2.0s`
- **Native panel resolution**: `320 × 480` (portrait), `480 × 320` (landscape)

## 2. Frame Header Format (6-Byte Bit-Packed)

All commands begin with a 6-byte header packing four 10-bit coordinates `(x, y, ex, ey)` and an 8-bit command opcode `cmd`:

```text
Byte 0: x[9:2]
Byte 1: x[1:0] << 6 | y[9:4]
Byte 2: y[3:0] << 4 | ex[9:6]
Byte 3: ex[5:0] << 2 | ey[9:8]
Byte 4: ey[7:0]
Byte 5: cmd[7:0]
```

Encoding formula:

```python
buf[0] = (x >> 2) & 0xFF
buf[1] = (((x & 3) << 6) | (y >> 4)) & 0xFF
buf[2] = (((y & 15) << 4) | (ex >> 6)) & 0xFF
buf[3] = (((ex & 63) << 2) | (ey >> 8)) & 0xFF
buf[4] = ey & 0xFF
buf[5] = cmd & 0xFF
```

For simple commands without coordinates, pass `x = y = ex = ey = 0` (leaving `buf[0..4] = 0x00`).

## 3. Command Table

### Runtime Display & Control Commands

| Decimal | Hex | Name | Frame Size | Payload / Parameters | Notes |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `101` | `0x65` | `RESET` | 6 bytes | `(101, 0, 0, 0, 0)` | Reset display controller |
| `102` | `0x66` | `CLEAR` | 6 bytes | `(102, 0, 0, 0, 0)` | Clear screen to white |
| `103` | `0x67` | `TO_BLACK` | 6 bytes | `(103, 0, 0, 0, 0)` | Clear screen to black |
| `108` | `0x6C` | `SCREEN_OFF` | 6 bytes | `(108, 0, 0, 0, 0)` | Turn backlight/display off |
| `109` | `0x6D` | `SCREEN_ON` | 6 bytes | `(109, 0, 0, 0, 0)` | Turn backlight/display on |
| `110` | `0x6E` | `SET_BRIGHTNESS` | 6 bytes | `(110, level, 0, 0, 0)` | `level` in `0..255` **inverted**: `0` = max brightness, `255` = darkest/off |
| `121` | `0x79` | `SET_ORIENTATION` | 16 bytes | Extended frame (see §4) | Sets orientation + logical width/height, then sleep `10ms` |
| `122` | `0x7A` | `SET_MIRROR` | 16 bytes | Extended frame (see §4) | `buf[6] = 1` (mirror on) / `0` (off), then sleep `10ms` |
| `130` | `0x82` | `INVERT_ON` | 6 bytes | `(130, 0, 0, 0, 0)` | Enable LCD color inversion |
| `131` | `0x83` | `INVERT_OFF` | 6 bytes | `(131, 0, 0, 0, 0)` | Disable LCD color inversion |
| `197` | `0xC5` | `DISPLAY_BITMAP` | `6 + 2*w*h` | `(197, x, y, x+w-1, y+h-1)` + pixels | RGB565 LE pixels; V2 devices require no inter-packet sleep |
| `198` | `0xC6` | `DISPLAY_BITMAP_FAST` | `6 + 2*w*h` | `(198, x, y, x+w-1, y+h-1)` + pixels | Same payload without legacy inter-packet sleep |
| `255` | `0xFF` | `PROBE` | 6 bytes | `(255, 0, 0, 0, 0)` | Connection probe (`00 00 00 00 00 FF`) used in cold-boot wakeup |

### Legacy SPI Flash Commands (Reference Only — Do Not Use)

The original Windows software also contains opcodes for writing/drawing pre-baked theme assets in on-board SPI Flash (`162`, `164`, `180`, `194`, `195`, `201`, `212`, `255`). The modern driver **must not** issue Flash erase/write commands during normal operation to avoid Flash wear and hardware dependency.

## 4. Extended 16-Byte Commands

### `SET_ORIENTATION` (`121` / `0x79`)

```text
buf[0..5] = encode_header(121, 0, 0, 0, 0)
buf[6]    = (orientation + 100) & 0xFF
buf[7]    = (width >> 8) & 0xFF
buf[8]    = width & 0xFF
buf[9]    = (height >> 8) & 0xFF
buf[10]   = height & 0xFF
buf[11..15] = 0x00
```

Orientation values:
- `0`: Portrait (`320 × 480`)
- `1`: Reverse Portrait (`320 × 480`)
- `2`: Landscape (`480 × 320`)
- `3`: Reverse Landscape (`480 × 320`)

Follow with a `10ms` delay before sending pixel data.

### `SET_MIRROR` (`122` / `0x7A`)

```text
buf[0..5] = encode_header(122, 0, 0, 0, 0)
buf[6]    = 1 if enabled else 0
buf[7..15] = 0x00
```

Follow with a `10ms` delay.

## 5. Pixel Format (`RGB565` Little-Endian)

Pixels are sent in row-major order (`y` from top to bottom, `x` from left to right), 2 bytes per pixel in **little-endian** RGB565 (`Format16bppRgb565`):

```text
16-bit value = ((R & 0xF8) << 8) | ((G & 0xFC) << 3) | (B >> 3)
wire bytes   = [val & 0xFF, (val >> 8) & 0xFF]
```

Examples:
- Pure Red `(255, 0, 0)` -> `0xF800` -> `00 F8`
- Pure Green `(0, 255, 0)` -> `0x07E0` -> `E0 07`
- Pure Blue `(0, 0, 255)` -> `0x001F` -> `1F 00`
- White `(255, 255, 255)` -> `0xFFFF` -> `FF FF`
- Black `(0, 0, 0)` -> `0x0000` -> `00 00`

## 6. USB CDC Packet Boundary & Dirty-Rectangle Optimization

- **Critical 64-Byte USB CDC Packet Boundary**: Even on `USB35INCHIPSV2` devices, **never** concatenate the 6-byte `DISPLAY_BITMAP (197)` header and pixel payload into a single `write()`. USB Full-Speed CDC bulk packets are 64 bytes: if header + pixels share the first USB packet, the display MCU consumes bytes `0..5` as the command and discards the remaining `64 - 6 = 58` bytes (`29` pixels), shifting the image horizontally and causing wrap-around artifacts. Always write the 6-byte header as a separate serial write, pause `~10ms`, then write the RGB565 pixel payload, followed by `~10ms`.
- **macOS `AppleUSBACMData` ZLP Corruption & Raw USB Bulk Workaround**: On macOS, writing pixel payloads through `/dev/cu.usbmodem*` triggers `AppleUSBACMData` to emit a zero-length packet (ZLP) after 64-byte-aligned writes, which the `1A86:5722` firmware draws as a duplicate packet (causing ~20% vertical stretching and sheared lines). Under `transport="auto"` on macOS, the driver bypasses the serial TTY layer by claiming CDC Data Interface `1` directly via `libusb` + `pyusb` (no root/detach required) and writing `4096 B` (64-byte-aligned) chunks to Bulk OUT endpoint `0x03`.
- **Dirty-Rectangle Refresh**: Full-screen updates transmit `480 × 320 × 2 = 307,200` bytes. By dividing the frame buffer into `16 × 16` tiles, merging dirty regions into compact rectangles, and sending only changed regions via `DISPLAY_BITMAP (197)`, typical dashboard updates drop to a few kilobytes with sub-20ms transfer latency (plus `20ms` per-rect header/post pacing).

## 7. Cold-Boot Initialization Sequence

Verified against `TURZX.WinUsbDisplay` (`docs/serial-protocol.zh-CN.md`), recommended after opening the serial port on cold boot or USB hot-plug:

1. Open serial port (`115200 8N1`, `DTR=True`, `RTS=True`) and sleep `100ms`.
2. Send `PROBE` (`255`: `00 00 00 00 00 FF`) and sleep `100ms`.
3. Wake display with `SET_BRIGHTNESS` max (`110`, raw `0`: `00 00 00 00 00 6E`) and `SCREEN_ON` (`109`: `00 00 00 00 00 6D`), then sleep `100ms`.
4. Send `SET_MIRROR` (`122`) and `SET_ORIENTATION` (`121`).
5. Sleep `350–500ms` for panel settle, then write target brightness via `SET_BRIGHTNESS` (`110`).

