#!/usr/bin/env python3
"""Run a supported DS 3.2.0 helper with a token read from macOS Keychain."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

from ds_transport import validate_endpoint
from skill_feedback import record

SERVICE = "com.codex.dolphinscheduler-ops"
SCRIPTS = Path(__file__).resolve().parent
KEYCHAIN_HELPER = SCRIPTS / "store_ds_token.swift"
CONFIG_FILE = (
    Path.home()
    / "Library"
    / "Application Support"
    / "dolphinscheduler-ops"
    / "environment.json"
)
ENVIRONMENT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", choices=("ds-ops", "check-workflow"), help="允许执行的 DS 脚本"
    )
    parser.add_argument("args", nargs=argparse.REMAINDER, help="传给 DS 脚本的参数")
    args = parser.parse_args()

    try:
        config = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        base = config["DS_URL"]
        environment = config["DS_ENVIRONMENT"]
        upload_dir = config["DS_DEFAULT_UPLOAD_DIR"]
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        print(
            "Local DS environment is missing or invalid; run scripts/init_ds_token.py in a terminal first",
            file=sys.stderr,
        )
        return 2
    if not isinstance(environment, str) or not ENVIRONMENT_RE.fullmatch(environment):
        print("Local DS environment label is invalid", file=sys.stderr)
        return 2
    if upload_dir is not None:
        if not isinstance(upload_dir, str):
            print("Local DS resource directory is invalid", file=sys.stderr)
            return 2
        parsed_upload = urlsplit(upload_dir)
        valid_upload = (
            upload_dir.startswith("/") and ".." not in upload_dir.split("/")
        ) or (
            parsed_upload.scheme in ("hdfs", "s3a", "file")
            and bool(parsed_upload.netloc)
            and ".." not in parsed_upload.path.split("/")
        )
        if not valid_upload:
            print("Local DS resource directory is invalid", file=sys.stderr)
            return 2
    if args.command == "check-workflow" and (
        len(args.args) % 2
        or any(
            arg not in ("--project-code", "--workflow-code") for arg in args.args[::2]
        )
        or any(not arg.isascii() or not arg.isdigit() for arg in args.args[1::2])
    ):
        print(
            "预检只接受 --project-code 和 --workflow-code；地址取自本机配置",
            file=sys.stderr,
        )
        return 2
    try:
        validate_endpoint(base)
    except (TypeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2

    read = subprocess.run(
        ["swift", str(KEYCHAIN_HELPER), "read", SERVICE, environment],
        check=False,
        capture_output=True,
    )
    if read.returncode != 0 or not read.stdout:
        print("无法从本机 Keychain 读取该环境的 DS Access Token", file=sys.stderr)
        return 2

    token = read.stdout.rstrip(b"\r\n")
    if not token:
        print("本机 Keychain 中的 DS Access Token 为空", file=sys.stderr)
        return 2

    if args.command == "ds-ops":
        command = ["node", str(SCRIPTS / "ds_ops.mjs"), *args.args]
    else:
        command = [
            sys.executable,
            str(SCRIPTS / "check_workflow.py"),
            "--url",
            base,
            *args.args,
        ]

    child_env = os.environ.copy()
    child_env["DS_URL"] = base
    if upload_dir is None:
        child_env.pop("DS_DEFAULT_UPLOAD_DIR", None)
    else:
        child_env["DS_DEFAULT_UPLOAD_DIR"] = upload_dir
    child_env["DS_TOKEN"] = token.decode("utf-8")
    result = subprocess.run(command, env=child_env, check=False)
    operation = args.args[0] if args.command == "ds-ops" and args.args else args.command
    try:
        record(operation, result.returncode)
    except OSError:
        print("本机使用记录写入失败", file=sys.stderr)
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
