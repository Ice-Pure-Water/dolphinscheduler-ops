#!/usr/bin/env python3
"""Install or update a Git-managed Skill checkout from GitHub main."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from update_checkout import EXPECTED_REMOTES, UpdateError, update_checkout


REPOSITORY = "https://github.com/Ice-Pure-Water/dolphinscheduler-ops.git"
DEFAULT_TARGET = Path.home() / ".codex" / "skills" / "dolphinscheduler-ops"


def _run_git(*args: str) -> None:
    result = subprocess.run(["git", *args], check=False, capture_output=True, text=True)
    if result.returncode != 0:
        raise UpdateError("GitHub Skill checkout operation failed")


def install_or_update(target: Path, *, replace_static_copy: bool = False) -> tuple[Path, str | None]:
    target = target.expanduser().absolute()
    if target.is_symlink():
        raise UpdateError("Skill target is a symlink; refusing to replace it")
    if (target / ".git").exists():
        result = update_checkout(target)
        return target, str(result["current"])
    if target.exists() and not replace_static_copy:
        raise UpdateError("target is a static copy; pass --replace-static-copy to preserve it as a backup and install a managed checkout")

    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.with_name(f".{target.name}.installing")
    if staging.exists():
        raise UpdateError("Skill staging path already exists; inspect it before retrying")
    try:
        _run_git("clone", "--depth", "1", "--single-branch", "--branch", "main", REPOSITORY, str(staging))
    except UpdateError:
        if staging.exists():
            shutil.rmtree(staging)
        raise
    remote = subprocess.run(
        ["git", "-C", str(staging), "remote", "get-url", "origin"],
        check=False, capture_output=True, text=True,
    )
    if remote.returncode != 0 or remote.stdout.strip() not in EXPECTED_REMOTES:
        shutil.rmtree(staging)
        raise UpdateError("cloned Skill checkout has an unexpected origin")

    backup: str | None = None
    if target.exists():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup_path = target.with_name(f"{target.name}.backup-{stamp}")
        if backup_path.exists():
            shutil.rmtree(staging)
            raise UpdateError("Skill backup path already exists; inspect it before retrying")
        target.rename(backup_path)
        backup = str(backup_path)
    try:
        staging.rename(target)
    except OSError:
        if backup and not target.exists():
            Path(backup).rename(target)
        raise
    head = subprocess.run(["git", "-C", str(target), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    return target, f"{head}; backup={backup}" if backup else head


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", type=Path, default=DEFAULT_TARGET)
    parser.add_argument("--replace-static-copy", action="store_true")
    args = parser.parse_args()
    try:
        target, detail = install_or_update(args.target, replace_static_copy=args.replace_static_copy)
    except (OSError, UpdateError) as exc:
        print(f"Skill deployment update stopped: {exc}", file=sys.stderr)
        return 2
    print(f"Skill deployed at {target}: {detail}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
