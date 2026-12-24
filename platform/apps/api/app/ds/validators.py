"""Business result validator registry. Validators are explicitly registered by deployments."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class ValidationResult:
    status: str
    validator: str | None
    summary: str
    evidence: dict[str, Any]


Validator = Callable[[dict[str, Any]], ValidationResult]
_registry: dict[str, Validator] = {}


def register(name: str, validator: Validator) -> None:
    if not name or name in _registry:
        raise ValueError("validator name must be unique and non-empty")
    _registry[name] = validator


def validate(name: str, context: dict[str, Any]) -> ValidationResult:
    validator = _registry.get(name)
    if validator is None:
        return ValidationResult(status="unverified", validator=None,
                                summary="未注册业务验证器，不能判定业务结果。", evidence={})
    result = validator(context)
    if result.status not in {"passed", "failed", "unverified"}:
        raise ValueError("validator returned unsupported status")
    return result


def names() -> tuple[str, ...]:
    return tuple(sorted(_registry))
