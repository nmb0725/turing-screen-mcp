# Turing 3.5" Smart Screen Driver

Cross-platform Python driver (`macOS` / `Windows` / `Linux`) for the 320×480 USB CDC 3.5-inch Turing Smart Screen (`VID 0x1A86`, `PID 0x5722`).

> **继续开发 / 迁移 Mac mini 必读**：完整的当前进度、架构设计、已解决的硬件坑与后续（HA/MQTT、远程推图、launchd 自启）开发蓝图请见 **[docs/PROJECT_HANDOFF.md](docs/PROJECT_HANDOFF.md)**。

## Current Status

- **Step 1**: Reverse-engineered serial protocol (`255` cold-boot handshake, `RGB565 LE`, `16×16` dirty-rect updates, CDC 64-byte packet boundary fix, full-frame coalescing, landscape-safe full-frame `to_black()`/`clear_white()` with dirty-rect reset before `screen_off()`) — **Done & verified on hardware**
- **Step 2**: YAML multi-page dashboard renderer (`desk_home` with 4-slot drybox/wine-mid/host-CPU/host-MEM bottom bar & backfill, `event_feed` with cross-minute `(entity_id, title)` deduplication, `now_playing` with smart music toggle cycling, `night_clock` + legacy pages, platform-adaptive host memory via `vm_stat`/`psutil`/`MemAvailable`, dual Y-axis `ChartOverlay` preserving exact caller series colors) + FastAPI browser virtual screen preview — **Done**
- **Step 3**: Home Assistant REST polling (`/api/states`, `/api/history/period`, and `/api/camera_proxy`) + MQTT Discovery (`light.<id>_backlight`, `select.<id>_page`, `button.<id>_clear_overlay` with English entity IDs + `{prefix}/chart`, `{prefix}/camera` & custom sensor topics) — **Done & verified live**
- **Step 4**: Remote Display & Stream Deck HTTP API (`POST /api/notify`, `/api/card`, `/api/chart/ha`, `/api/camera/ha`, `/api/image`, `/api/sensor`, `/api/control` + silent `GET /api/sd/*` endpoints) — **Done & verified live**
- **Step 5**: MCP Server (`scripts/run_mcp.py`, 13 `screen_*` tools including HA charts, camera snapshots & chart theme switching), USB auto-reconnect, Mac mini `launchd` template & `Dockerfile` — **Done**

## Quick Start

### macOS (Mac mini)

> **macOS hardware notes**:
> - Turing 3.5" (`1A86:5722`) USB-C receptacles typically omit the 5.1kΩ CC pull-down resistors, so a direct C-to-C cable will not enumerate; connect via a **USB-A to USB-C data cable** (through a hub or monitor USB-A port).
> - On macOS, `transport: auto` defaults to raw **USB Bulk** (`usb:1A86:5722` via `libusb` + `pyusb`, no `sudo` needed) to bypass `AppleUSBACMData` ZLP image corruption.

```bash
brew install libusb
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
pytest -v

# With screen plugged in (uses USB Bulk automatically on macOS):
python scripts/selftest.py --brightness 20
python scripts/run_preview.py --host 0.0.0.0 --web-port 8765
```

### macOS Manual App Launcher (`/Applications/Turing Screen.app`)

To launch the daemon manually from **Applications / Launchpad / Spotlight** instead of running a terminal command or `launchd` auto-start:

```bash
bash scripts/install_macos_app.sh
```

This builds a native menu-bar app at `/Applications/Turing Screen.app` (`LSUIElement`, single-instance guard, opens preview/logs, one-click log clear, start/stop/restart) and writes logs to `~/Library/Logs/turing-screen.log` with automatic truncation capping the file at **500 KB** (routine HTTP polling/access logs are suppressed unless `--verbose` is passed).

### Windows

```powershell
python -m venv .venv
.\.venv\Scripts\pip install -e ".[dev]"
.\.venv\Scripts\python -m pytest -v

.\.venv\Scripts\python scripts\selftest.py
.\.venv\Scripts\python scripts\run_preview.py
```

### Virtual Preview Only (No Physical Screen Required)

```bash
python scripts/run_preview.py --no-hardware
```

Open `http://127.0.0.1:8765` in your browser.

### MCP Server (AI & Stream Deck HUD)

When `scripts/run_preview.py` is running, the Streamable HTTP MCP endpoint is mounted directly at `/mcp` (same pattern as Stream Deck 8.0 MCP `http://127.0.0.1:29001/mcp`):

```json
{
  "mcpServers": {
    "turing-screen": {
      "url": "http://127.0.0.1:8765/mcp"
    }
  }
}
```

Or run via `stdio` proxy (`scripts/run_mcp.py --api-url http://127.0.0.1:8765`).

### Stream Deck Integration (Silent HTTP GET)

Use Elgato Stream Deck's built-in **Website** action with **GET request in background** (`openInBrowser: false`) for instant, windowless control:

- **Switch page**: `GET http://127.0.0.1:8765/api/sd/page/{desk_home|event_feed|now_playing|night_clock|next|toggle}` (`toggle` swaps between `?a=desk_home&b=event_feed` by default)
- **Power**: `GET http://127.0.0.1:8765/api/sd/power/{on|off|toggle}`
- **Brightness**: `GET http://127.0.0.1:8765/api/sd/brightness/{up|down|0..100}`
- **Overlays**: `GET http://127.0.0.1:8765/api/sd/notify?title=...&body=...&level=warn&duration_sec=15`, `GET http://127.0.0.1:8765/api/sd/card/status`, `GET http://127.0.0.1:8765/api/sd/overlay/clear`
- **History charts**: `POST http://127.0.0.1:8765/api/chart/ha` or `GET http://127.0.0.1:8765/api/sd/chart/ha?entity_id=...&entity_id2=...&hours=24` (or trigger via Home Assistant `mqtt.publish` to `turing_screen/desk/chart` from Stream Deck HA entity buttons for short-press 24h / long-press 72h dual Y-axis charts with repeat-press toggle-off)
- **Camera snapshots**: `POST http://127.0.0.1:8765/api/camera/ha` or `GET http://127.0.0.1:8765/api/sd/camera/ha?entity_id=...` (or trigger via Home Assistant `mqtt.publish` to `turing_screen/desk/camera` with repeat-press toggle-off)

### Pushing Notifications

External scripts, Home Assistant, or AI tools can push a full-screen temporary notice (auto-restores to the previous page after `duration_sec`) via any of these entry points:

- **HTTP JSON**: `POST http://<mac-mini-ip>:8765/api/notify` with `{"title": "...", "body": "...", "level": "info|warn|error", "duration_sec": 10}`
- **Silent HTTP GET**: `GET http://127.0.0.1:8765/api/sd/notify?title=...&body=...&level=warn&duration_sec=15`
- **MQTT**: publish JSON (same fields) or plain text to `turing_screen/desk/notify`
- **MCP Tool**: `screen_show_notice(title=..., body=..., level="info", duration_sec=10)`

### Configuration

Copy [config/config.example.yaml](config/config.example.yaml) to `config.yaml` (gitignored) to enable MQTT/Home Assistant Discovery and customize pages.

## References

- [docs/PROJECT_HANDOFF.md](docs/PROJECT_HANDOFF.md) — Project progress, architecture, hardware lessons, Mac mini migration & deployment guide
- [docs/protocol.md](docs/protocol.md) — Reverse-engineered & cross-verified Turing 3.5" serial protocol
- [config/default_pages.yaml](config/default_pages.yaml) — Default dashboard pages, theme colors, and orientation config
- [deploy/com.turing.screen.plist.example](deploy/com.turing.screen.plist.example) — macOS `launchd` auto-start template
- [deploy/macos/TuringScreenApp.swift](deploy/macos/TuringScreenApp.swift) & [scripts/install_macos_app.sh](scripts/install_macos_app.sh) — macOS manual-launch menu bar app (`/Applications/Turing Screen.app`, 500 KB capped log)
