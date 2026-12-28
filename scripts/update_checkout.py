#!/usr/bin/env python3
"""Fast-forward a clean dolphinscheduler-ops checkout to GitHub main."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path


EXPECTED_REMOTES = {
    "https://github.com/Ice-Pure-Water/dolphinscheduler-ops.git",
    "https://github.com/Ice-Pure-Water/dolphinscheduler-ops",
    "git@github.com:Ice-Pure-Water/dolphinscheduler-ops.git",
}
DEFAULT_ROOT = Path(__file__).resolve().parents[1]


class UpdateError(RuntimeError):
    pass


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        check=False,
        capture_output=True,
        text=True,
    )
    if check and result.returncode != 0:
        raise UpdateError(f"git {' '.join(args[:2])} failed")
    return result


def update_checkout(root: Path = DEFAULT_ROOT) -> dict[str, str | bool]:
    root = root.expanduser().resolve()
    if not (root / ".git").exists():
        raise UpdateError("deployment directory is not a Git checkout")
    remote = _git(root, "remote", "get-url", "origin").stdout.strip()
    if remote not in EXPECTED_REMOTES:
        raise UpdateError("origin is not the approved dolphinscheduler-ops GitHub repository")
    branch = _git(root, "branch", "--show-current").stdout.strip()
    if branch != "main":
        raise UpdateError("automatic deployment updates require the main branch")
    if _git(root, "status", "--porcelain").stdout.strip():
        raise UpdateError("checkout has local changes; update stopped without modifying files")

    before = _git(root, "rev-parse", "HEAD").stdout.strip()
    _git(root, "fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main")
    target = _git(root, "rev-parse", "refs/remotes/origin/main").stdout.strip()
    ancestor = _git(root, "merge-base", "--is-ancestor", before, target, check=False)
    if ancestor.returncode != 0:
        raise UpdateError("local main is ahead of or diverged from GitHub main; automatic update stopped")
    changed = before != target
    if changed:
        _git(root, "merge", "--ff-only", "--quiet", "refs/remotes/origin/main")
    return {"updated": changed, "before": before, "current": target}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    args = parser.parse_args()
    try:
        result = update_checkout(args.root)
    except UpdateError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps({"ok": True, **result}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
