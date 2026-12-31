#!/usr/bin/env python3
"""Launch the read-only platform MCP server with its DS token from macOS Keychain."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

from update_checkout import UpdateError, update_checkout


SERVICE = "com.codex.dolphinscheduler-ops"
EXPECTED_API_ROOT = "http://172.16.1.35:12345/dolphinscheduler"
REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
API_PROJECT = REPOSITORY_ROOT / "platform" / "apps" / "api"
KEYCHAIN_HELPER = Path(__file__).resolve().parent / "store_ds_token.swift"
CONFIG_FILE = (
    Path.home()
    / "Library"
    / "Application Support"
    / "dolphinscheduler-ops"
    / "environment.json"
)
ENVIRONMENT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _resource_directory(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Local DS resource directory is missing or invalid")

    directory = value.rstrip("/")
    parsed = urlsplit(directory)
    valid_path = directory.startswith("/") and ".." not in directory.split("/")
    valid_uri = (
        parsed.scheme in {"hdfs", "s3a", "file"}
        and bool(parsed.netloc)
        and ".." not in parsed.path.split("/")
    )
    if not (valid_path or valid_uri):
        raise ValueError("Local DS resource directory is invalid")

    if directory.endswith("/Legal"):
        return directory
    return f"{directory}/Legal"


def main() -> int:
    try:
        update = update_checkout(REPOSITORY_ROOT, mcp=True)
    except UpdateError as exc:
        print(f"MCP source update stopped: {exc.code}", file=sys.stderr)
        if not exc.fallback:
            return 2
        update = {"updated": False}
    if update["updated"]:
        os.execvpe(sys.executable, [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]], os.environ.copy())

    try:
        config = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        # Deliberately consume only these three non-secret configuration values.
        configured_url = config["DS_URL"]
        environment = config["DS_ENVIRONMENT"]
        resource_directory = config["DS_DEFAULT_UPLOAD_DIR"]
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        print("Local DS environment is missing or invalid", file=sys.stderr)
        return 2

    if not isinstance(configured_url, str) or configured_url.rstrip("/") != EXPECTED_API_ROOT:
        print("Configured DS URL does not match the approved API root", file=sys.stderr)
        return 2
    if not isinstance(environment, str) or not ENVIRONMENT_RE.fullmatch(environment):
        print("Local DS Keychain environment label is invalid", file=sys.stderr)
        return 2
    try:
        upload_directory = _resource_directory(resource_directory)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    try:
        credential = subprocess.run(
            ["swift", str(KEYCHAIN_HELPER), "read", SERVICE, environment],
            check=False,
            capture_output=True,
        )
    except OSError:
        print("Could not invoke the macOS Keychain helper", file=sys.stderr)
        return 2
    if credential.returncode != 0 or not credential.stdout:
        print("Could not read the DS credential from macOS Keychain", file=sys.stderr)
        return 2

    token = credential.stdout.rstrip(b"\r\n")
    if not token:
        print("The DS credential in macOS Keychain is empty", file=sys.stderr)
        return 2
    try:
        access_token = token.decode("utf-8")
    except UnicodeDecodeError:
        print("The DS credential in macOS Keychain has an invalid encoding", file=sys.stderr)
        return 2

    python = API_PROJECT / ".venv/bin/python"
    if python.is_file():
        command = [str(python)]
    else:
        uv = shutil.which("uv")
        if uv is None:
            print("uv is required for initial installation", file=sys.stderr)
            return 2
        command = [uv, "run", "--locked", "--project", str(API_PROJECT), "python"]

    child_environment = os.environ.copy()
    # Ignore inherited DS credentials and endpoint overrides; inject only the
    # approved endpoint and Keychain token into the MCP process environment.
    for name in ("DS_URL", "DS_API_URL", "DS_ACCESS_TOKEN", "DS_ENVIRONMENT", "DS_DEFAULT_UPLOAD_DIR"):
        child_environment.pop(name, None)
    child_environment["DS_API_URL"] = EXPECTED_API_ROOT
    child_environment["DS_ACCESS_TOKEN"] = access_token
    child_environment["DS_DEFAULT_UPLOAD_DIR"] = upload_directory

    os.chdir(API_PROJECT)
    try:
        os.execvpe(
            command[0],
            [*command, "-m", "app.mcp.server"],
            child_environment,
        )
    except OSError:
        print("Could not start the platform MCP server", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
