"""Run the multi-page display runtime + browser preview + MQTT/HTTP API (or smoke test)."""

from __future__ import annotations

import argparse
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys
import time

import uvicorn

from turing_screen.app import DisplayRuntime
from turing_screen.preview import create_app
from turing_screen.renderer.config import load_config
from turing_screen.state import CardItem


def _run_smoke_test(runtime: DisplayRuntime) -> int:
    ha_count = runtime.poll_ha_once(render=False)
    print(f"HA REST entities updated: {ha_count} (ha_connected={runtime.state.ha_connected})")
    if ha_count > 0:
        print(
            "Sample live sensors: "
            f"weather={runtime.state.get_sensor_str('weather_temp')}°C {runtime.state.get_sensor_str('weather_desc')}, "
            f"PC1={runtime.state.get_sensor_str('pc1_cpu')}%/{runtime.state.get_sensor_str('pc1_gpu')}%, "
            f"Pi={runtime.state.get_sensor_str('pi_temp')}°C, "
            f"Kids={runtime.state.get_sensor_str('kids_temp')}°C"
        )

    mqtt_ok = False
    if runtime.enable_mqtt and runtime.config.mqtt.enabled:
        print(
            f"Connecting to MQTT broker {runtime.config.mqtt.host}:{runtime.config.mqtt.port} "
            f"(discovery={runtime.config.mqtt.discovery_prefix})..."
        )
        mqtt_ok = runtime.start_mqtt(wait_connect_sec=3.0)
        print(f"MQTT connected: {mqtt_ok} (ha_connected={runtime.state.ha_connected})")

    if not runtime.connect_hardware():
        runtime.stop_mqtt()
        print("ERROR: Could not connect to Turing 3.5-inch screen for smoke test.", file=sys.stderr)
        return 1

    try:
        print(f"Initialized hardware on {runtime.state.hardware_port} using 255 cold-boot handshake.")

        # 1. Dual-PC + Home primary overview page
        runtime.set_page("overview")
        time.sleep(0.35)
        for idx in range(2):
            runtime.render_once(push_hardware=True, sample_system=True)
            st = runtime.state.last_present_stats
            if st:
                print(f"[overview #{idx + 1}] {st.rects} rect(s), {st.bytes_sent:,} bytes, {st.elapsed_ms:.1f} ms")
            time.sleep(1.5)

        # 2. Homelab / Router / Cloud Traffic page
        if "homelab" in runtime.state.page_ids:
            runtime.set_page("homelab")
            st = runtime.state.last_present_stats
            if st:
                print(f"[homelab] {st.rects} rect(s), {st.bytes_sent:,} bytes, {st.elapsed_ms:.1f} ms")
            time.sleep(3.5)

        # 3. Home Environment page
        if "home_env" in runtime.state.page_ids:
            runtime.set_page("home_env")
            st = runtime.state.last_present_stats
            if st:
                print(f"[home_env] {st.rects} rect(s), {st.bytes_sent:,} bytes, {st.elapsed_ms:.1f} ms")
            time.sleep(3.5)

        # 4. Return cleanly to primary overview page
        runtime.clear_overlay()
        runtime.set_page("overview")
        st = runtime.state.last_present_stats
        if st:
            print(f"[return overview] {st.rects} rect(s), {st.bytes_sent:,} bytes, {st.elapsed_ms:.1f} ms")
        print("Smoke test completed cleanly!")
        return 0
    finally:
        runtime.stop_mqtt()
        runtime.disconnect_hardware()


def _configure_logging(verbose: bool) -> None:
    """Configure consistent timestamped logs and suppress routine third-party INFO spam."""
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        force=True,
    )
    target_level = logging.INFO if verbose else logging.WARNING
    for logger_name in (
        "httpx",
        "httpcore",
        "mcp",
        "mcp.server",
        "uvicorn.access",
        "uvicorn.error",
    ):
        logging.getLogger(logger_name).setLevel(target_level)


def main() -> int:
    parser = argparse.ArgumentParser(description="Turing 3.5\" multi-page display, HTTP API & MQTT daemon")
    parser.add_argument("--config", default=None, help="Path to YAML config (defaults to config.yaml if present)")
    parser.add_argument("--port", default=None, help="Serial port override (e.g. COM4, /dev/cu.usbmodem..., or auto)")
    parser.add_argument(
        "--transport",
        choices=["auto", "usb", "serial"],
        default=None,
        help="Transport override: auto (USB bulk on macOS, serial elsewhere), usb, or serial",
    )
    parser.add_argument("--no-hardware", action="store_true", help="Run virtual browser preview only without serial port")
    parser.add_argument("--no-mqtt", action="store_true", help="Disable MQTT/HA integration even if enabled in config")
    parser.add_argument("--host", default="127.0.0.1", help="Web/API bind host (default: 127.0.0.1)")
    parser.add_argument("--web-port", type=int, default=8765, help="Web/API port (default: 8765)")
    parser.add_argument("--smoke-test", action="store_true", help="Test MQTT + cycle pages/card on hardware and exit")
    parser.add_argument("--verbose", action="store_true", help="Enable verbose HTTP access and third-party INFO logs")
    args = parser.parse_args()

    _configure_logging(args.verbose)
    if sys.platform == "darwin" and not args.no_hardware:
        # Log only completed theme transitions, never frame contents or session data.
        try:
            path = Path.home() / "Library/Logs/turing-screen-themes.log"
            handler = RotatingFileHandler(path, maxBytes=32768, backupCount=1, encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
            logger = logging.getLogger("turing_screen.appearance")
            logger.addHandler(handler)
            logger.propagate = False
        except OSError:
            logging.warning("Theme log unavailable, using standard logging")

    cfg = load_config(args.config, prefer_local=True)
    runtime = DisplayRuntime(
        config=cfg,
        enable_hardware=not args.no_hardware,
        port=args.port,
        transport=args.transport,
        enable_mqtt=not args.no_mqtt,
    )

    if args.smoke_test:
        return _run_smoke_test(runtime)

    app = create_app(runtime, manage_lifecycle=True)
    logging.getLogger("turing_screen").info(
        "Preview server listening on http://%s:%s", args.host, args.web_port
    )
    uvicorn.run(
        app,
        host=args.host,
        port=args.web_port,
        log_level="info" if args.verbose else "warning",
        access_log=args.verbose,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
