"""
Uvicorn entry point with Windows event loop fix.

This module sets the Windows ProactorEventLoop policy BEFORE uvicorn
creates its event loop, which is required for asyncio.create_subprocess_exec().

Usage:
    python -m planalign_api.run [--host HOST] [--port PORT] [--reload]
"""

import argparse
import asyncio
import os
import platform

# Windows requires ProactorEventLoop for asyncio subprocess support
# MUST be set before uvicorn imports/creates its event loop
if platform.system() == "Windows":
    asyncio.set_event_loop_policy(
        asyncio.WindowsProactorEventLoopPolicy()  # type: ignore[attr-defined]
    )

import uvicorn

from planalign_api.websocket_limits import MAX_CLIENT_FRAME_BYTES
from planalign_core.process_security import restrict_file_permissions


def main():
    """Run the API server."""
    restrict_file_permissions()
    parser = argparse.ArgumentParser(description="Run PlanAlign API server")
    parser.add_argument("--host", default="127.0.0.1", help="Host to bind to")
    parser.add_argument("--port", type=int, default=8000, help="Port to bind to")
    parser.add_argument("--reload", action="store_true", help="Enable auto-reload")
    parser.add_argument(
        "--reload-dir",
        action="append",
        default=None,
        help="Directory to watch for reload (can be repeated)",
    )
    args = parser.parse_args()
    # Settings read the bind host from the environment; the Host allowlist
    # trusts a specific bind address, so pass --host through.
    os.environ["PLANALIGN_API_HOST"] = args.host

    uvicorn.run(
        "planalign_api.main:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        reload_dirs=args.reload_dir,
        ws_max_size=MAX_CLIENT_FRAME_BYTES,
        # The API decides which proxies to trust (PLANALIGN_API_TRUSTED_PROXIES).
        proxy_headers=False,
    )


if __name__ == "__main__":
    main()
