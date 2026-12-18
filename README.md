# Turing 3.5" Smart Screen Driver & MCP Server

[![CI](https://github.com/nmb0725/turing-screen-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/nmb0725/turing-screen-mcp/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/nmb0725/turing-screen-mcp)](https://github.com/nmb0725/turing-screen-mcp/releases/latest)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)
![Author](https://img.shields.io/badge/author-NMB-7c3aed)

English | [简体中文](README.zh-CN.md)

Cross-platform Python driver (`macOS` / `Windows` / `Linux`), Home Assistant smart-home HUD, Stream Deck companion, and Model Context Protocol (**MCP**) server for the 3.5-inch `320×480` USB Turing Smart Screen (`VID 0x1A86`, `PID 0x5722`).

> **No hardware required**: start with `--no-hardware` and open `http://127.0.0.1:8765/ipad` on an iPad or tablet to run the dashboard as a fullscreen kiosk — no physical Turing screen needed.

![UI Gallery](docs/images/gallery.png)

---

## Key Features

- **Zero-`numpy` Cross-Platform Hardware Driver**: Pure Python `RGB565 LE` encoding, `16×16` dirty-rectangle incremental updates (`~100–320 ms` partial refresh vs `~2.0 s` full frame), automatic full-frame coalescing, an asynchronous latest-slot hardware presenter that drops stale frames while the panel is busy, USB disconnect auto-reconnect, and verified fixes for tricky hardware bugs (macOS `AppleUSBACMData` ZLP image corruption, 64-byte CDC packet boundary 29px shift, and landscape `TO_BLACK` 160px residue).
- **4 Companion Dashboard Pages + Browser Virtual Preview**: Built-in `desk_home`, `event_feed`, `now_playing`, and `night_clock` (plus legacy system/homelab layouts) rendered with Pillow and previewable anytime in a browser with `--no-hardware`, including a fullscreen `/ipad` kiosk mode (pure ES5, iOS 9.3.5 Safari compatible) with `frame_seq`/ETag conditional frame caching for low-latency mirroring.
- **Home Assistant Bidirectional Integration**: Direct REST polling (`/api/states`, `/api/history/period`, `/api/camera_proxy`) with automatic `friendly_name` syncing + MQTT Discovery (`light`, `select`, `button` entities + `{prefix}/notify`, `{prefix}/card`, `{prefix}/chart`, `{prefix}/camera`, `{prefix}/image` topics).
- **Interactive Overlays (Charts, Camera Snapshots, Dynamic Cards)**: Up to 3-series dual-Y-axis history charts preserving exact caller colors (`phosphor`, `inverted`, and `dark` palettes), live camera snapshots (with optional event-triggered auto-overlay, `camera.auto_overlay`), AI-rendered KPI cards, and full-screen alerts with repeat-press toggle-off.
- **Native MCP Server (`/mcp` & `stdio`)**: Built-in Streamable HTTP MCP endpoint at `http://127.0.0.1:8765/mcp` exposing **14 `screen_*` tools** (including `screen_get_preview` returning screenshots so multimodal AI agents can visually verify the display, and `screen_show_ai_trends` for AI session health curves).
- **Stream Deck Silent Control (`/api/sd/*`)**: Background HTTP GET endpoints designed for Elgato Stream Deck's native Website action (`openInBrowser: false`) for instant, windowless page toggling, brightness, chart theme switching, and overlays — plus best-effort USB auto-recovery when a power-cycled Stream Deck hangs (manual fallback: `scripts/reset_streamdeck_usb.py`).
- **Web Settings Console (`/settings`)**: Browser UI to adjust brightness, iPad kiosk on/off, Stream Deck auto-wake, fast `TO_BLACK` patch, media & camera auto-overlay, AI HUD auto-switch (with independent AGY / DSH toggles, DSH Bot mode selector `deprioritize` / `ignore` / `include`, and post-task auto-trends toggle/duration), and notice/media durations — changes persist back to `config.yaml` via `/api/settings`.
- **Platform-Adaptive System Metrics**: Consistent cross-platform CPU% (`psutil.cpu_percent`) and OS-aware memory sampling (macOS `vm_stat` matching Activity Monitor, Windows `psutil` matching Task Manager, Linux/Raspberry Pi `MemAvailable` excluding reclaimable cache).
- **Optional macOS Desktop Enhancements**: Display/system sleep sync (full-frame pure-black clear before backlight off), `MediaRemote` system media playback & cover art auto-switch, and a native Swift menu-bar launcher (`/Applications/Turing Screen.app`).

---

## Interface Screenshots

All screenshots below are rendered directly at native `480×320` resolution using the built-in `PageRenderer`:

| Desk Home (`desk_home`) | Event Timeline (`event_feed`) | Now Playing (`now_playing`) |
| :---: | :---: | :---: |
| ![Desk Home](docs/images/desk_home.png) | ![Event Timeline](docs/images/event_feed.png) | ![Now Playing](docs/images/now_playing.png) |
| **Night Clock (`night_clock`)** | **History Chart · Phosphor (`phosphor`)** | **3-Zone Chart · Inverted (`inverted`)** |
| ![Night Clock](docs/images/night_clock.png) | ![Dual-Axis Chart](docs/images/chart_phosphor.png) | ![Three-Series Chart](docs/images/chart_inverted.png) |
| **AI HUD · Context Distribution (A1)** | **AI HUD · Live Steps (A2)** | **AI Session Trends Overlay** |
| ![AI HUD Context](docs/images/ai_hud_context.png) | ![AI HUD Steps](docs/images/ai_hud_steps.png) | ![AI Trends](docs/images/ai_trends.png) |

---

## Verified Hardware Notes & Pitfalls

1. **Use a USB-A to USB-C Data Cable**: Turing 3.5" (`1A86:5722`) USB-C receptacles typically omit the 5.1kΩ CC pull-down resistors, so a direct USB-C to USB-C cable will not enumerate. Connect via a **USB-A to USB-C cable** (through a USB hub or monitor USB-A port).
2. **macOS `AppleUSBACMData` ZLP Bypass**: Writing >1 KiB chunks to `/dev/cu.usbmodem*` on macOS triggers automatic Zero-Length Packets (ZLPs) that corrupt the display vertically. On macOS, `transport: auto` automatically selects direct **USB Bulk OUT** (`usb:1A86:5722` via `libusb` + `pyusb`, no `sudo` required).
3. **CDC 64-Byte Header Isolation**: Sending the 6-byte `DISPLAY_BITMAP` header in the same write as RGB565 pixel bytes causes a 29-pixel horizontal shift on the first 64-byte USB packet. `driver.py` isolates every header write and locks this behavior in [tests/test_driver.py](tests/test_driver.py).
4. **Landscape `TO_BLACK` Partial Clear**: Hardware opcode `103` (`TO_BLACK`) instantly clears the whole native `320×480` panel in portrait, but only the leftmost `320×320` region in `REVERSE_LANDSCAPE (480×320)`. `driver.py` sends `TO_BLACK` followed by a `160×320` black `DISPLAY_BITMAP` strip patch at `x=320` (~3× faster than blitting a full `480×320` black frame) and resets the dirty-rect tracker before `SCREEN_OFF (108)`.

---

## Quick Start

### Virtual Preview Only (No Physical Screen Required)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
pytest -v

python scripts/run_preview.py --no-hardware --host 0.0.0.0 --web-port 8765
```

Open `http://127.0.0.1:8765` in your browser to inspect live frames, switch pages, or test notifications and charts; open `http://127.0.0.1:8765/ipad` for the fullscreen iPad/tablet kiosk mirror (tap the screen to reveal the on-screen control bar).

### macOS (Apple Silicon / Intel)

```bash
brew install libusb
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
pytest -v

# Verify hardware connection (uses USB Bulk automatically on macOS)
python scripts/selftest.py --brightness 20
python scripts/run_preview.py --host 0.0.0.0 --web-port 8765
```

**Optional macOS Menu-Bar App (`/Applications/Turing Screen.app`)**:

```bash
bash scripts/install_macos_app.sh
```

Builds a native `LSUIElement` menu-bar launcher with single-instance protection, start/stop/restart controls, preview shortcut, and automatic `500 KB` log capping at `~/Library/Logs/turing-screen.log`.

### Windows

```powershell
python -m venv .venv
.\.venv\Scripts\pip install -e ".[dev]"
.\.venv\Scripts\python -m pytest -v

.\.venv\Scripts\python scripts\selftest.py
.\.venv\Scripts\python scripts\run_preview.py
```

### Linux / Raspberry Pi / Docker

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
python scripts/run_preview.py --host 0.0.0.0 --web-port 8765
```

Or check [Dockerfile](Dockerfile) and [deploy/com.turing.screen.plist.example](deploy/com.turing.screen.plist.example) for daemon templates.

---

## Configuration (Home Assistant & MQTT)

Copy [config/config.example.yaml](config/config.example.yaml) to `config.yaml` (gitignored) to enable Home Assistant REST polling, MQTT Discovery, and custom entity bindings:

- `ha_api.sync_friendly_names: true` automatically strips common integration suffixes from HA `attributes.friendly_name` and updates dashboard & timeline labels periodically without restarting.
- Optional per-entity `label:` overrides take priority over HA's `friendly_name`.
- Customize page order, weather bindings, and default theme (`phosphor`, `inverted`, `dark`) in `config.yaml` or [config/default_pages.yaml](config/default_pages.yaml).
- **Optional Zero-Token AI HUD (`ai_hud.enabled: true`)**: Monitors local Antigravity session status, context breakdown, and waiting/retry alerts with zero LLM tokens. Requires Node.js (`ai_hud.node_path`, e.g., `"node"` or full binary path on macOS/Windows/Linux) and the `agy-powertools` plugin's `session-parser.mjs` (`ai_hud.powertools_parser_path`).
- **Optional Zero-Token DSH HUD (`dsh_hud.enabled: true`)**: Incrementally decodes `~/.dsh/sessions/*.jsonl.zstd` with zero tokens (`D1–D4` views, Indigo-Teal palette), shares `ai_hud.idle_return_sec` (`20s`) & `10s` post-task auto-trends -> `20s` bar summary lifecycle, and enforces the 6-layer priority hierarchy (`AGY > DSH non-bot > owner/main-task DSH Bot` while hiding cron automations, shared teammate chats, and external bots under default `bot_mode: "deprioritize"`). See [docs/DSH_HUD_DESIGN.md](docs/DSH_HUD_DESIGN.md).

---

## Integrations

### 1. MCP Server (AI Desktop Status HUD)

When `scripts/run_preview.py` is running, a Streamable HTTP MCP server is mounted directly at `/mcp`:

```json
{
  "mcpServers": {
    "turing-screen": {
      "url": "http://127.0.0.1:8765/mcp"
    }
  }
}
```

Or run as a `stdio` proxy (`scripts/run_mcp.py --api-url http://127.0.0.1:8765`).

| Tool | Purpose |
| :--- | :--- |
| `screen_show_notice` | Show a temporary full-screen alert (`info` / `warn` / `alert`) |
| `screen_render_card` | Dynamically render structured KPI cards + sparklines |
| `screen_show_image` | Display any local image path or Base64 PNG/JPEG (`show_bar` caption-bar toggle, `fit` contain/cover) |
| `screen_show_ha_chart` | Plot 1–3 Home Assistant history series + optional switch badges |
| `screen_show_ha_camera` | Fetch and show a live HA camera snapshot (`/api/camera_proxy`) |
| `screen_set_chart_theme` | Switch chart theme (`phosphor` / `inverted` / `dark` / `toggle`) |
| `screen_show_ai_trends` | Display AI session health KPI tiles & context growth sparkline overlay |
| `screen_clear_overlay` | Dismiss the active overlay immediately |
| `screen_set_sensor` | Push custom sensor key-value metrics |
| `screen_switch_page` | Switch active dashboard page |
| `screen_set_brightness` | Adjust backlight brightness (`0..100`) |
| `screen_set_power` | Power screen backlight on or off (with full-frame black clear) |
| `screen_get_status` | Read device connection, active page, sensors, and system metrics |
| `screen_get_preview` | Return current screen frame as Base64 PNG for visual inspection |

### 2. Stream Deck Silent Control (`GET /api/sd/*`)

Bind Elgato Stream Deck's built-in **Website** action with **GET request in background** (`openInBrowser: false`):

- **Switch / Toggle Page**: `GET http://127.0.0.1:8765/api/sd/page/{desk_home|event_feed|now_playing|night_clock|next|prev|toggle}` (`toggle` alternates `?a=desk_home&b=event_feed` by default)
- **Peek & Restore**: `GET .../api/sd/page/peek/{page_id}` peeks into a page; a second press restores the exact prior view (unexpired overlay, music, AI HUD)
- **Power & Brightness**: `GET .../api/sd/power/{on|off|toggle}` and `GET .../api/sd/brightness/{up|down|0..100}`
- **Chart Theme Toggle**: `GET .../api/sd/chart_theme/{toggle|phosphor|inverted|dark}`
- **Charts & Cameras**: `GET .../api/sd/chart/ha?entity_id=...&hours=24`, `GET .../api/sd/camera/ha?entity_id=...`, `GET .../api/sd/camera/door` (one-tap front-door snapshot using `camera.entity_id`, repeat to close)
- **AI & DSH HUD Cycle / Trends**: `GET .../api/sd/ai/cycle`, `GET .../api/sd/ai/trends?duration_sec=30&toggle=true`, `GET .../api/sd/dsh/trends?duration_sec=30&toggle=true`, `GET .../api/dsh/state`
- **Overlays**: `GET .../api/sd/notify?title=...&body=...&level=warn&duration_sec=15`, `GET .../api/sd/card/status`, `GET .../api/sd/overlay/clear`

### 3. HTTP JSON & MQTT Notifications

- **HTTP JSON**: `POST http://<host>:8765/api/notify` (plus `/api/card`, `/api/chart/ha`, `/api/camera/ha`, `/api/image`, `/api/control`)
- **MQTT**: publish JSON or plain text to `turing_screen/desk/notify` (plus `/card`, `/chart`, `/camera`, `/image`)

---

## Documentation & License

- [docs/protocol.md](docs/protocol.md) — Complete reverse-engineered & hardware-verified serial protocol specification
- [docs/PROJECT_HANDOFF.md](docs/PROJECT_HANDOFF.md) — Architecture, design notes, and hardware troubleshooting guide (Chinese)
- [config/default_pages.yaml](config/default_pages.yaml) & [config/config.example.yaml](config/config.example.yaml) — Page layout and HA/MQTT configuration templates

Author: [NMB](https://github.com/nmb0725) · Licensed under the [MIT License](LICENSE).
