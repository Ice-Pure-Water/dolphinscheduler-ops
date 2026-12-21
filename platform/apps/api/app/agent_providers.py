"""Safe, read-only discovery of supported local Agent CLIs."""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass

from fastapi import APIRouter
from app.agent_chat import router as chat_router


@dataclass(frozen=True)
class Provider:
    id: str
    name: str
    executable: str
    protocol: str


PROVIDERS = (
    Provider("pi", "Pi CLI", "pi", "rpc-jsonl"),
    Provider("codex", "Codex CLI", "codex", "app-server-json-rpc"),
    Provider("claude", "Claude CLI", "claude", "headless-stream-json"),
)

router = APIRouter(prefix="/api/v1/agents", tags=["agents"])
router.include_router(chat_router)


def _version(executable: str, path: str) -> str | None:
    """Probe only the version flag with a reduced environment and bounded wait."""
    safe_env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL", "NO_COLOR") if key in os.environ}
    try:
        result = subprocess.run(
            [path, "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2,
            check=False,
            shell=False,
            env=safe_env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    line = next((part.strip() for part in result.stdout.splitlines() if part.strip()), "")
    return line[:120] or None


@router.get("/providers")
def list_agent_providers():
    providers = []
    for provider in PROVIDERS:
        path = shutil.which(provider.executable)
        version = _version(provider.executable, path) if path else None
        installed = path is not None
        providers.append(
            {
                "id": provider.id,
                "name": provider.name,
                "installed": installed,
                "version": version,
                "status": "installed_unverified" if installed else "not_installed",
                "authentication": "not_checked",
                # Only Pi currently has a bounded, tool-disabled RPC adapter.
                "canChat": installed and provider.id == "pi",
                "protocol": provider.protocol,
            }
        )
    return {"items": providers}
