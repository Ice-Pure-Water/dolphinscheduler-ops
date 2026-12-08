#!/usr/bin/env python3
"""Summarize local DS CLI usage as reviewable maintenance candidates."""

import argparse
import json
import os
import sys
from collections import Counter
from pathlib import Path

EVENTS = (
    Path.home()
    / "Library"
    / "Application Support"
    / "dolphinscheduler-ops"
    / "usage.jsonl"
)
COMMANDS = {
    "projects",
    "workflows",
    "inspect",
    "monitor",
    "inspect-instance",
    "show-sql",
    "check-workflow",
    "release",
    "create-schedule",
    "online-schedule",
    "offline-schedule",
    "update-definition",
    "update-task",
    "update-workflow-info",
    "upload-resource",
    "start",
    "backfill",
    "instance-action",
    "wait-run",
}


def record(command: str, returncode: int) -> None:
    if command not in COMMANDS or os.environ.get("DS_SKILL_FEEDBACK") != "1":
        return
    outcome = (
        "ok"
        if returncode == 0
        else "finding"
        if command == "check-workflow" and returncode == 1
        else "error"
    )
    event = json.dumps({"command": command, "outcome": outcome})
    if EVENTS.exists() and EVENTS.stat().st_size >= 1024 * 1024:
        raise OSError("Usage journal reached its 1 MiB limit")
    fd = os.open(EVENTS, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as output:
        output.write(event + "\n")


def candidates(lines, threshold: int) -> dict:
    counts = Counter()
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        command, outcome = event.get("command"), event.get("outcome")
        if (
            isinstance(command, str)
            and command in COMMANDS
            and outcome in ("ok", "finding", "error")
        ):
            counts[command, outcome] += 1
    return {
        "usage": [
            {"command": command, "outcome": outcome, "count": count}
            for (command, outcome), count in sorted(counts.items())
        ],
        "candidates": [
            {
                "command": command,
                "errors": count,
                "action": "Reproduce with sanitized local fixtures, add regression, propose a reviewed diff",
            }
            for (command, outcome), count in sorted(counts.items())
            if outcome == "error" and count >= threshold
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--threshold", type=int, default=3, help="Minimum repeated failures per command"
    )
    args = parser.parse_args()
    if args.threshold < 1:
        parser.error("--threshold must be positive")
    try:
        with EVENTS.open(encoding="utf-8") as events:
            report = candidates(events, args.threshold)
    except FileNotFoundError:
        report = candidates([], args.threshold)
    except OSError as exc:
        print(f"Cannot read local usage journal: {exc.strerror}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
