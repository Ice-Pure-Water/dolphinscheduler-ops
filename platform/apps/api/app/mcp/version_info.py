"""Bounded, local-only version evidence. Never expose messages, identities or remote URLs."""
from __future__ import annotations

import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[5]
STARTED = datetime.now(UTC).isoformat()


def _git(*args: str) -> str:
    if not (ROOT / '.git').exists():
        return ''
    try:
        return subprocess.check_output(['git', '-C', str(ROOT), *args], timeout=2, text=True,
                                       stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return ''


def _head() -> str | None:
    sha = _git('rev-parse', 'HEAD')
    return sha if re.fullmatch('[0-9a-f]{40,64}', sha) else None


LOADED_COMMIT = _head()


def version_info(limit: int) -> dict:
    current = _head()
    entries = []
    for line in _git('reflog', 'show', f'-n{limit}', '--date=unix', '--format=%H %gd', 'HEAD').splitlines():
        match = re.fullmatch(r'([0-9a-f]{40,64}) HEAD@\{(\d+)\}', line)
        if match and (not entries or entries[-1]['commit'] != match[1]):
            entries.append({'commit': match[1], 'changedAtUnix': int(match[2])})
    return dict(loadedAt=STARTED, loadedCommit=LOADED_COMMIT, checkoutCommit=current,
                restartNeeded=(current != LOADED_COMMIT if current and LOADED_COMMIT else None),
                checkoutHistory=entries, historyAvailable=bool(entries))
