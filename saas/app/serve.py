"""Local single-process launcher that works on Windows too:  python -m app.serve [port]

uvicorn's own CLI picks the Proactor loop on Windows in single-process mode, which psycopg's
async driver cannot use. Production (Linux containers) uses the uvicorn CLI in deploy/Dockerfile.
"""
from __future__ import annotations

import asyncio
import argparse

import uvicorn

from app.core.db import use_selector_loop_on_windows


def main() -> None:
    use_selector_loop_on_windows()
    parser = argparse.ArgumentParser(description="Start the ERP API, or the tenant platform with --saas")
    parser.add_argument("port", type=int, nargs="?")
    parser.add_argument("--saas", action="store_true", help="Serve the tenant-aware /v1 API")
    args = parser.parse_args()
    port = args.port or (8000 if args.saas else 8201)
    factory = "app.main:create_app" if args.saas else "app.main:build_app"
    config = uvicorn.Config(factory, factory=True, host="127.0.0.1", port=port, loop="none")
    asyncio.run(uvicorn.Server(config).serve())


if __name__ == "__main__":
    main()
