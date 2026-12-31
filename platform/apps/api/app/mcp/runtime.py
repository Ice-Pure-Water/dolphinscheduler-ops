"""Runtime controller for the authenticated HTTP MCP entry point.

It observes request health and manages runtime configuration. GitHub source
updates use a separate guarded fast-forward operation and never alter DS
credentials or write policy.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any


MIN_REQUEST_BODY_SIZE = 1024
MAX_REQUEST_BODY_SIZE = 16 * 1024 * 1024
UPDATE_DRAIN_SECONDS = 2.0
UPDATE_RETRY_SECONDS = 60.0


UPDATE_FAILURES = {
    "checkout_failed", "git_failed", "origin_rejected", "branch_rejected", "dirty_checkout",
    "checkout_changed", "fetch_failed", "diverged", "snapshot_failed", "dependency_changed",
    "dependency_failed", "entrypoint_failed", "stdio_failed", "tools_missing", "http_failed", "probe_timeout",
}


def _failure_code(value: Any) -> str:
    return value if isinstance(value, str) and value in UPDATE_FAILURES else "update_failed"


def _strict_bool(value: Any, name: str, default: bool) -> bool:
    if value is None:
        return default
    if type(value) is not bool:
        raise ValueError(f"{name} must be a boolean")
    return value


@dataclass(frozen=True)
class RuntimeConfig:
    api_key: str
    max_request_body_size: int = 4 * 1024 * 1024
    auto_reload: bool = True
    optimization_enabled: bool = True


class RuntimeController:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._path = Path(os.getenv("DS_MCP_RUNTIME_CONFIG_FILE", "")).expanduser() if os.getenv("DS_MCP_RUNTIME_CONFIG_FILE") else None
        self._mtime_ns: int | None = None
        self._config = RuntimeConfig(api_key=os.getenv("DS_MCP_HTTP_API_KEY", "").strip())
        self._started_at = time.time()
        self._last_reload_at = self._started_at
        self._total = 0
        self._errors = 0
        self._durations_ms: deque[float] = deque(maxlen=500)
        self._last_error: str | None = None
        self._update_lock = threading.Lock()
        self._update_gate = asyncio.Lock()
        self._last_update_check = 0.0
        self._retry_after = 0.0  # monotonic deadline for the next eligible request
        self._deferred_updates = 0
        self._update_status: dict[str, Any] = {"status": "not_checked"}
        self.loaded_tools: set[str] = set()
        self.loaded_commit: str | None = None
        if failure := os.environ.pop("DS_MCP_STARTUP_FAILURE", None):
            self._last_update_check = self._started_at
            self._update_status = dict(status="check_failed", trigger="startup", reason=_failure_code(failure))
        self._active_requests = 0
        self._restart_pending = False
        self._restart_claimed = False
        self.reload_if_changed(force=True)

    @property
    def config(self) -> RuntimeConfig:
        self.reload_if_changed()
        with self._lock:
            return self._config

    def reload_if_changed(self, *, force: bool = False) -> bool:
        path = self._path
        if path is None:
            return False
        try:
            mtime_ns = path.stat().st_mtime_ns
        except OSError:
            return False
        if not force:
            with self._lock:
                if not self._config.auto_reload or mtime_ns == self._mtime_ns:
                    return False
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("runtime config must be a JSON object")
            api_key = str(raw.get("apiKey", "")).strip() or os.getenv("DS_MCP_HTTP_API_KEY", "").strip()
            if not api_key:
                raise ValueError("apiKey is required")
            raw_max = raw.get("maxRequestBodySize", self._config.max_request_body_size)
            if type(raw_max) is bool:
                raise ValueError("maxRequestBodySize must be an integer")
            try:
                max_body = int(raw_max)
            except (TypeError, ValueError) as exc:
                raise ValueError("maxRequestBodySize must be an integer") from exc
            if not MIN_REQUEST_BODY_SIZE <= max_body <= MAX_REQUEST_BODY_SIZE:
                raise ValueError("maxRequestBodySize is outside the supported range")
            next_config = RuntimeConfig(
                api_key=api_key,
                max_request_body_size=max_body,
                auto_reload=_strict_bool(raw.get("autoReload"), "autoReload", True),
                optimization_enabled=_strict_bool(raw.get("optimizationEnabled"), "optimizationEnabled", True),
            )
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            with self._lock:
                self._last_error = f"runtime config reload failed: {type(exc).__name__}"
            return False
        with self._lock:
            self._config = next_config
            self._mtime_ns = mtime_ns
            self._last_reload_at = time.time()
            self._last_error = None
        return True

    def force_reload(self) -> bool:
        return self.reload_if_changed(force=True)

    @property
    def update_gate(self) -> asyncio.Lock:
        return self._update_gate

    def github_update_due(self) -> bool:
        with self._lock:
            if self._update_status.get("manualRestartRequired"):
                return False
            if self._retry_after:
                return time.monotonic() >= self._retry_after
            return time.time() - self._last_update_check >= 24 * 60 * 60

    async def wait_until_idle(self) -> bool:
        try:
            async with asyncio.timeout(UPDATE_DRAIN_SECONDS):
                while self.active_requests():
                    await asyncio.sleep(0.05)
        except TimeoutError:
            return False
        return True

    async def update_when_idle(self, *, force: bool = False) -> bool:
        """Called under update_gate. A deferred push remains due even after a recent daily check."""
        started = time.monotonic()
        with self._lock:
            if self._update_status.get("manualRestartRequired") or self._retry_after > started:
                return False
            retry = bool(self._retry_after)
            self._update_status = {"status": "draining", "startedAt": time.time(),
                                   "trigger": "webhook" if force else "retry" if retry else "daily"}
        try:
            if not await self.wait_until_idle():
                with self._lock:
                    self._retry_after = time.monotonic() + UPDATE_RETRY_SECONDS
                    self._deferred_updates += 1
                    self._update_status.update(status="deferred", reason="active_requests",
                                               retryAt=time.time() + UPDATE_RETRY_SECONDS)
                return False
            with self._lock:
                self._retry_after = 0.0
                self._update_status["status"] = "checking"
            # Cancelling an HTTP handler cannot stop a subprocess running in a thread.
            # Keep admission closed until that thread finishes touching the checkout.
            worker = asyncio.create_task(asyncio.to_thread(self.check_github_update_daily, force=force or retry))
            try:
                return await asyncio.shield(worker)
            except asyncio.CancelledError:
                await worker
                raise
        finally:
            with self._lock:
                if self._update_status["status"] == "draining":
                    self._update_status.update(status="deferred", reason="cancelled", retryAt=time.time())
                    self._retry_after = time.monotonic()
                    self._deferred_updates += 1
                self._update_status["durationMs"] = round(1000 * (time.monotonic() - started), 2)

    def check_github_update_daily(self, *, force: bool = False) -> bool:
        """Check and fast-forward daily, or immediately for a verified GitHub push."""
        now = time.time()
        with self._update_lock:
            with self._lock:
                if not force and now - self._last_update_check < 24 * 60 * 60:
                    return False
                self._last_update_check = now
            root = Path(__file__).resolve().parents[5]
            updater = root / "scripts" / "update_checkout.py"
            try:
                command = [sys.executable, "-B", str(updater), "--root", str(root), "--mcp"]
                command.extend(f"--loaded-tool={name}" for name in sorted(self.loaded_tools))
                if self.loaded_commit:
                    command.extend(["--loaded-commit", self.loaded_commit])
                result = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    timeout=150,
                    check=False,
                )
                output = result.stderr if result.returncode else result.stdout
                payload = json.loads(output) if output.strip() else {}
                if result.returncode != 0 or not isinstance(payload, dict) or payload.get("ok") is not True:
                    reason = payload.get("code") if isinstance(payload, dict) else None
                    with self._lock:
                        self._update_status.update(status="check_failed", reason=_failure_code(reason))
                    return False
                if type(payload.get("updated")) is not bool or not payload.get("current"):
                    raise ValueError("invalid response")
                changed = payload["updated"]
                commit = payload.get("current")
                if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
                    commit = None
                with self._lock:
                    self._update_status.pop("reason", None)
                    self._update_status.update(status="updated" if changed else "current",
                                               commit=commit)
                    if changed:
                        self._restart_pending = True
                return changed
            except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
                with self._lock:
                    self._update_status.update(status="check_failed", reason=type(exc).__name__)
                return False

    def restart_failed(self) -> None:
        with self._lock:
            self._restart_pending = self._restart_claimed = False
            self._update_status.update(status="restart_failed", reason="exec_failed", manualRestartRequired=True)

    def restart_pending(self) -> bool:
        with self._lock:
            return self._restart_pending

    def claim_restart(self) -> bool:
        with self._lock:
            if not self._restart_pending or self._restart_claimed:
                return False
            self._restart_claimed = True
            return True

    def begin_request(self) -> None:
        with self._lock:
            self._active_requests += 1

    def finish_request(self) -> None:
        with self._lock:
            self._active_requests = max(0, self._active_requests - 1)

    def active_requests(self) -> int:
        with self._lock:
            return self._active_requests

    def record(self, duration_ms: float, status_code: int) -> None:
        with self._lock:
            self._total += 1
            if status_code >= 400:
                self._errors += 1
            self._durations_ms.append(max(0.0, duration_ms))

    def report(self) -> dict[str, Any]:
        with self._lock:
            durations = list(self._durations_ms)
            total = self._total
            errors = self._errors
            last_error = self._last_error
            last_reload_at = self._last_reload_at
            update_status = dict(self._update_status, activeRequests=self._active_requests,
                                 deferredCount=self._deferred_updates, restartPending=self._restart_pending,
                                 lastCheckAt=self._last_update_check or None)
        p95 = 0.0
        if durations:
            ordered = sorted(durations)
            p95 = ordered[min(len(ordered) - 1, max(0, int(len(ordered) * 0.95) - 1))]
        error_rate = errors / total if total else 0.0
        recommendations: list[str] = []
        if error_rate >= 0.2 and total >= 5:
            recommendations.append("错误率较高：检查 DS API 连通性、Access Token、MCP endpoint 和上游 502/401/403。")
        if p95 >= 3000 and total >= 5:
            recommendations.append("请求 p95 较高：检查 DS OpenAPI 响应时间和网络，必要时降低分页 page_size。")
        if not recommendations:
            recommendations.append("当前请求样本未发现需要自动调整的运行参数。")
        return {
            "startedAt": self._started_at,
            "lastReloadAt": last_reload_at,
            "requests": total,
            "errors": errors,
            "errorRate": round(error_rate, 4),
            "sampleSize": len(durations),
            "p95Ms": round(p95, 2),
            "optimizationEnabled": self.config.optimization_enabled,
            "autoReload": self.config.auto_reload,
            "recommendations": recommendations,
            "lastReloadError": last_error,
            "githubUpdate": update_status,
        }
