#!/usr/bin/env python3
"""Fast-forward a clean dolphinscheduler-ops checkout to GitHub main."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path


EXPECTED_REMOTES = {
    'https://github.com/Ice-Pure-Water/dolphinscheduler-ops.git',
    'https://github.com/Ice-Pure-Water/dolphinscheduler-ops',
    'git@github.com:Ice-Pure-Water/dolphinscheduler-ops.git',
}
DEFAULT_ROOT = Path(__file__).resolve().parents[1]


class UpdateError(RuntimeError):
    def __init__(self, message: str, code: str = 'checkout_failed', *, fallback: bool = False):
        super().__init__(message)
        self.code = code
        self.fallback = fallback


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            ['git', '-C', str(root), *args], check=False, capture_output=True, text=True,
            timeout=20 if args[0] == 'fetch' else 5, stdin=subprocess.DEVNULL,
            env=dict(os.environ, GIT_TERMINAL_PROMPT='0'),
        )
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        raise UpdateError('git operation failed or timed out', 'git_failed') from None
    if check and result.returncode != 0:
        raise UpdateError(f'git {args[0]} failed', 'git_failed')
    return result


def _clean_head(root: Path) -> str:
    if not (root / '.git').exists():
        raise UpdateError('deployment directory is not a Git checkout')
    if _git(root, 'remote', 'get-url', 'origin').stdout.strip() not in EXPECTED_REMOTES:
        raise UpdateError('origin is not the approved dolphinscheduler-ops GitHub repository', 'origin_rejected')
    if _git(root, 'branch', '--show-current').stdout.strip() != 'main':
        raise UpdateError('automatic deployment updates require the main branch', 'branch_rejected')
    if _git(root, 'status', '--porcelain', '--untracked-files=normal').stdout.strip():
        raise UpdateError('checkout has local changes; update stopped without modifying files', 'dirty_checkout')
    return _git(root, 'rev-parse', 'HEAD').stdout.strip()


def update_checkout(root: Path = DEFAULT_ROOT, *, mcp: bool = False,
                    loaded: set[str] | None = None, loaded_commit: str | None = None) -> dict[str, str | bool]:
    root = root.expanduser().resolve()
    before = _clean_head(root)
    if loaded_commit and loaded_commit != before:
        raise UpdateError('running version differs from checkout', 'checkout_changed')
    try:
        _git(root, 'fetch', '--no-tags', 'origin', '+refs/heads/main:refs/remotes/origin/main')
        target = _git(root, 'rev-parse', 'refs/remotes/origin/main').stdout.strip()
    except UpdateError:
        raise UpdateError('fetch failed', 'fetch_failed', fallback=_clean_head(root) == before) from None
    if _git(root, 'merge-base', '--is-ancestor', before, target, check=False).returncode != 0:
        raise UpdateError('local main is ahead of or diverged from GitHub main; automatic update stopped', 'diverged')
    changed = before != target
    if changed and mcp:
        if __package__:
            from .check_mcp_update import CheckFailed, check_candidate
        else:
            from check_mcp_update import CheckFailed, check_candidate
        python = Path(sys.executable) if loaded is not None else root / 'platform/apps/api/.venv/bin/python'
        try:
            check_candidate(root, target, python, loaded)
        except CheckFailed as exc:
            raise UpdateError('MCP candidate rejected', str(exc), fallback=_clean_head(root) == before) from None
    if _clean_head(root) != before:
        raise UpdateError('checkout changed during update', 'checkout_changed')
    if changed:
        # Never merge a ref that another fetch can move after the check.
        _git(root, '-c', 'merge.autoStash=false', 'merge', '--ff-only', '--no-overwrite-ignore', '--quiet', target)
        if _git(root, 'rev-parse', 'HEAD').stdout.strip() != target:
            raise UpdateError('switch outcome unknown', 'checkout_changed')
    return {'updated': changed, 'before': before, 'current': target}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=DEFAULT_ROOT)
    parser.add_argument('--mcp', action='store_true')
    parser.add_argument('--loaded-tool', action='append')
    parser.add_argument('--loaded-commit')
    args = parser.parse_args()
    try:
        result = update_checkout(args.root, mcp=args.mcp,
                                 loaded=set(args.loaded_tool) if args.loaded_tool else None,
                                 loaded_commit=args.loaded_commit)
    except UpdateError as exc:
        print(json.dumps({'ok': False, 'error': str(exc), 'code': exc.code}), file=sys.stderr)
        return 2
    print(json.dumps({'ok': True, **result}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
