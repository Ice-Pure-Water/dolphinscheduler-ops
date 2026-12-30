"""Resource path safeguards for DolphinScheduler MCP mutations.

Workflow and project permissions are delegated to the current DS Access Token
user. Resource writes additionally require an explicit local path-prefix bound.
"""

from __future__ import annotations

from dataclasses import dataclass
import os


@dataclass(frozen=True)
class PolicySettings:
    allowed_resource_prefixes: frozenset[str] = frozenset()
    resource_delete_global_scan_confirmed: bool = False

    @classmethod
    def for_mcp(cls) -> "PolicySettings":
        return cls.from_environment()

    @classmethod
    def from_environment(cls) -> "PolicySettings":
        from app.mcp.ds_context import get_request_ds_config

        request_config = get_request_ds_config()
        prefixes = (request_config.allowed_resource_prefixes if request_config
                    and request_config.allowed_resource_prefixes is not None else
                    frozenset(value.strip() for value in
                              os.getenv("DS_ALLOWED_RESOURCE_PREFIXES", "").split(",")
                              if value.strip()))
        return cls(
            allowed_resource_prefixes=prefixes,
            resource_delete_global_scan_confirmed=(
                os.getenv("DS_RESOURCE_DELETE_GLOBAL_SCAN_CONFIRMED", "false").strip().lower()
                in {"true", "1", "yes"}
            ),
        )
