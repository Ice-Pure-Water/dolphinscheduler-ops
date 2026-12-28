#!/usr/bin/env python3
"""Update this checkout from main, then launch the HTTP or stdio MCP server."""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

from update_checkout import DEFAULT_ROOT, UpdateError, update_checkout


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("http", "stdio"))
    parser.add_argument("--host", default=os.getenv("DS_MCP_HTTP_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("DS_MCP_HTTP_PORT", "8790")))
    args = parser.parse_args()

    try:
        result = update_checkout(DEFAULT_ROOT)
    except UpdateError as exc:
        print(f"MCP deployment update stopped: {exc}", file=sys.stderr)
        return 2
    if result["updated"]:
        print(f"Updated MCP deployment to main {result['current']}", file=sys.stderr)

    uv = shutil.which("uv")
    if uv is None:
        print("uv is required to launch the MCP deployment", file=sys.stderr)
        return 2
    api_project = DEFAULT_ROOT / "platform" / "apps" / "api"
    environment = os.environ.copy()
    if args.mode == "stdio":
        command = [uv, "run", "--project", str(api_project), "python", "-m", "app.mcp.server"]
    else:
        command = [
            uv, "run", "--project", str(api_project), "uvicorn", "app.mcp.http_server:app",
            "--host", args.host, "--port", str(args.port),
        ]
        environment["DS_MCP_DEPLOY_MODE"] = "http"
        environment["DS_MCP_HTTP_HOST"] = args.host
        environment["DS_MCP_HTTP_PORT"] = str(args.port)
    os.chdir(api_project)
    os.execvpe(uv, command, environment)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
