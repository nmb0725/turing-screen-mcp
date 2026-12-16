"""Run the Turing 3.5" Smart Screen MCP Server (proxy to daemon HTTP API or standalone)."""

from __future__ import annotations

import argparse

from turing_screen.app import DisplayRuntime
from turing_screen.mcp_server import HttpApiBackend, LocalRuntimeBackend, create_mcp_server
from turing_screen.renderer.config import load_config


def main() -> int:
    parser = argparse.ArgumentParser(description="Turing 3.5\" MCP Server")
    parser.add_argument(
        "--api-url",
        default="http://127.0.0.1:8765",
        help="Running daemon HTTP API URL (default: http://127.0.0.1:8765)",
    )
    parser.add_argument(
        "--standalone",
        action="store_true",
        help="Run DisplayRuntime in-process instead of proxying to --api-url",
    )
    parser.add_argument("--config", default=None, help="YAML config path in --standalone mode")
    parser.add_argument("--no-hardware", action="store_true", help="Disable serial port in --standalone mode")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http", "sse"],
        default="stdio",
        help="MCP transport protocol (default: stdio)",
    )
    args = parser.parse_args()

    runtime: DisplayRuntime | None = None
    if args.standalone:
        cfg = load_config(args.config, prefer_local=True)
        runtime = DisplayRuntime(config=cfg, enable_hardware=not args.no_hardware)
        runtime.start()
        backend = LocalRuntimeBackend(runtime)
    else:
        backend = HttpApiBackend(base_url=args.api_url)

    server = create_mcp_server(backend)
    try:
        server.run(transport=args.transport)
    finally:
        if hasattr(backend, "close"):
            backend.close()
        if runtime is not None:
            runtime.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
