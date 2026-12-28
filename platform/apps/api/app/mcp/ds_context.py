"""Per-request DS connection and write-policy overrides for HTTP MCP."""

from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Mapping
from urllib.parse import unquote

from starlette.requests import Request


@dataclass(frozen=True)
class RequestDsConfig:
    api_url: str | None = None
    access_token: str | None = None
    write_enabled: bool | None = None
    allowed_actions: frozenset[str] | None = None
    allowed_workflow_create_names: frozenset[str] | None = None
    allowed_project_create_names: frozenset[str] | None = None
    allowed_project_codes: frozenset[str] | None = None
    allowed_workflow_codes: frozenset[str] | None = None
    allowed_resource_prefixes: frozenset[str] | None = None


_request_ds_config: ContextVar[RequestDsConfig | None] = ContextVar("request_ds_config", default=None)


def get_request_ds_config() -> RequestDsConfig | None:
    return _request_ds_config.get()


def set_request_ds_config(config: RequestDsConfig | None) -> Token:
    return _request_ds_config.set(config)


def reset_request_ds_config(token: Token) -> None:
    _request_ds_config.reset(token)


def _csv_header(headers: Mapping[str, str], name: str) -> frozenset[str] | None:
    raw = headers.get(name)
    if raw is None:
        return None
    return frozenset(value for part in raw.split(",") if (value := unquote(part.strip())))


def parse_request_ds_config(request: Request) -> RequestDsConfig:
    headers = request.headers
    write_enabled: bool | None = None
    raw_write_enabled = headers.get("x-ds-write-enabled")
    if raw_write_enabled is not None:
        normalized = raw_write_enabled.strip().lower()
        if normalized not in {"true", "false"}:
            raise ValueError("x-ds-write-enabled 必须是 true 或 false")
        write_enabled = normalized == "true"

    return RequestDsConfig(
        api_url=headers.get("x-ds-api-url", "").strip() or None,
        access_token=headers.get("x-ds-access-token", "").strip() or None,
        write_enabled=write_enabled,
        allowed_actions=_csv_header(headers, "x-ds-allowed-write-actions"),
        allowed_workflow_create_names=_csv_header(headers, "x-ds-allowed-workflow-create-names"),
        allowed_project_create_names=_csv_header(headers, "x-ds-allowed-project-create-names"),
        allowed_project_codes=_csv_header(headers, "x-ds-allowed-project-codes"),
        allowed_workflow_codes=_csv_header(headers, "x-ds-allowed-workflow-codes"),
        allowed_resource_prefixes=_csv_header(headers, "x-ds-allowed-resource-prefixes"),
    )
