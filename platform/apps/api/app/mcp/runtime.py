"""Small in-process optimizer for the authenticated HTTP MCP entry point.

It observes request health and produces bounded recommendations. It never edits
source code, DS credentials, or write policy automatically.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any


MIN_REQUEST_BODY_SIZE = 1024
MAX_REQUEST_BODY_SIZE = 16 * 1024 * 1024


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
        }
