#!/usr/bin/env python3
"""Update this checkout from main, then launch the HTTP or stdio MCP server."""

from __future__ import annotations

import argparse
import os
import shutil
import sys

from update_checkout import DEFAULT_ROOT, UpdateError, update_checkout


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("http", "stdio"))
    parser.add_argument("--host", default=os.getenv("DS_MCP_HTTP_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("DS_MCP_HTTP_PORT", "8790")))
    args = parser.parse_args()

    environment = os.environ.copy()
    environment.pop("DS_MCP_STARTUP_FAILURE", None)
    try:
        result = update_checkout(DEFAULT_ROOT, mcp=True)
    except UpdateError as exc:
        print(f"MCP deployment update stopped: {exc.code}", file=sys.stderr)
        if not exc.fallback:
            return 2
        environment["DS_MCP_STARTUP_FAILURE"] = exc.code
    else:
        if result["updated"]:
            print(f"Updated MCP deployment to main {result['current']}", file=sys.stderr)

    api_project = DEFAULT_ROOT / "platform" / "apps" / "api"
    python = api_project / ".venv/bin/python"
    if python.is_file():
        command = [str(python)]
    else:
        uv = shutil.which("uv")
        if uv is None:
            print("uv is required for initial installation", file=sys.stderr)
            return 2
        command = [uv, "run", "--locked", "--project", str(api_project), "python"]
    if args.mode == "stdio":
        command += ["-m", "app.mcp.server"]
    else:
        command += [
            "-m", "uvicorn", "app.mcp.http_server:app",
            "--host", args.host, "--port", str(args.port),
        ]
        environment["DS_MCP_DEPLOY_MODE"] = "http"
        environment["DS_MCP_HTTP_HOST"] = args.host
        environment["DS_MCP_HTTP_PORT"] = str(args.port)
    os.chdir(api_project)
    try:
        os.execvpe(command[0], command, environment)
    except OSError:
        print("MCP launch failed", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
