"""Identity-aware, secret-safe preview of DS definition payload changes."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import re
from typing import Any


_SENSITIVE = re.compile(r"password|passwd|token|secret|credential|api.?key|private.?key", re.I)
_PARAMETER_FIELDS = {"taskParams", "rawScript", "sql", "content", "script"}


@dataclass(frozen=True)
class DefinitionChange:
    path: str
    operation: str
    risk: str
    before: Any
    after: Any


@dataclass(frozen=True)
class DefinitionPreview:
    baseline_digest: str
    proposed_digest: str
    changes: tuple[DefinitionChange, ...]
    complete: bool = True
    source: str = "dolphinscheduler"
    structural_issues: tuple[str, ...] = ()


def _digest(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return sha256(encoded.encode("utf-8")).hexdigest()


def _display(value: Any, key: str) -> Any:
    if _SENSITIVE.search(key):
        return {"redacted": True}
    if key in _PARAMETER_FIELDS:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
        return {"changed": True, "characters": len(text)}
    if isinstance(value, (dict, list)):
        return {"kind": "object" if isinstance(value, dict) else "array", "items": len(value)}
    if isinstance(value, str) and len(value) > 200:
        return {"kind": "text", "characters": len(value)}
    return value


def preview_definition_change(current: dict[str, Any], proposed: dict[str, Any]) -> DefinitionPreview:
    """Compare full definitions by exact object identity and preserve unknown paths."""
    for identity_field in ("code", "projectCode"):
        current_identity = current.get(identity_field)
        proposed_identity = proposed.get(identity_field)
        if current_identity is None or proposed_identity is None:
            raise ValueError(f"工作流缺少 {identity_field}，拒绝生成可执行预览")
        if str(current_identity) != str(proposed_identity):
            raise ValueError(f"工作流 {identity_field} 不一致，拒绝生成可执行预览")
    changes: list[DefinitionChange] = []

    def visit(before: Any, after: Any, path: str) -> None:
        if type(before) is not type(after):
            key = path.rsplit("/", 1)[-1]
            changes.append(DefinitionChange(path or "/", "replace", _risk(path), _display(before, key), _display(after, key)))
            return
        if isinstance(before, dict):
            for key in sorted(set(before) | set(after)):
                child = f"{path}/{key.replace('~', '~0').replace('/', '~1')}"
                if key not in before:
                    changes.append(DefinitionChange(child, "add", _risk(child), None, _display(after[key], key)))
                elif key not in after:
                    changes.append(DefinitionChange(child, "remove", _risk(child), _display(before[key], key), None))
                else:
                    visit(before[key], after[key], child)
        elif isinstance(before, list):
            if len(before) == len(after):
                for index, (old_item, new_item) in enumerate(zip(before, after)):
                    visit(old_item, new_item, f"{path}/{index}")
            elif before != after:
                key = path.rsplit("/", 1)[-1]
                changes.append(DefinitionChange(path or "/", "replace", _risk(path), _display(before, key), _display(after, key)))
        elif before != after:
            key = path.rsplit("/", 1)[-1]
            changes.append(DefinitionChange(path or "/", "replace", _risk(path), _display(before, key), _display(after, key)))

    visit(current, proposed, "")
    return DefinitionPreview(_digest(current), _digest(proposed), tuple(changes), structural_issues=tuple(validate_definition_structure(proposed)))


def validate_definition_structure(definition: dict[str, Any]) -> list[str]:
    """Check generic DAG structure without guessing plugin-specific task rules."""
    issues: list[str] = []
    tasks = definition.get("taskDefinitionList", [])
    relations = definition.get("processTaskRelationList", [])
    if not isinstance(tasks, list):
        return ["taskDefinitionList_not_array"]
    if not isinstance(relations, list):
        return ["processTaskRelationList_not_array"]
    codes: list[str] = []
    for task in tasks:
        if not isinstance(task, dict) or task.get("code") is None:
            issues.append("task_missing_code")
            continue
        code = str(task["code"])
        codes.append(code)
        params = task.get("taskParams")
        if isinstance(params, str):
            try:
                json.loads(params)
            except ValueError:
                issues.append(f"task_params_invalid_json:{code}")
        if not task.get("taskType"):
            issues.append(f"task_type_missing:{code}")
    if len(codes) != len(set(codes)):
        issues.append("task_code_duplicate")
    known = set(codes)
    adjacency = {code: [] for code in codes}
    seen_edges: set[tuple[str, str]] = set()
    for relation in relations:
        if not isinstance(relation, dict):
            issues.append("relation_invalid")
            continue
        source, target = relation.get("preTaskCode"), relation.get("postTaskCode")
        if source is None or target is None:
            issues.append("relation_endpoint_missing")
            continue
        source, target = str(source), str(target)
        if source not in known and source != "0":
            issues.append(f"relation_source_unknown:{source}")
        if target not in known and target != "0":
            issues.append(f"relation_target_unknown:{target}")
        edge = (source, target)
        if edge in seen_edges:
            issues.append("relation_duplicate")
        seen_edges.add(edge)
        if source in adjacency and target in adjacency:
            adjacency[source].append(target)
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(node: str) -> None:
        if node in visiting:
            raise ValueError("DAG 存在循环依赖")
        if node in visited:
            return
        visiting.add(node)
        for neighbor in adjacency[node]:
            visit(neighbor)
        visiting.remove(node)
        visited.add(node)

    try:
        for code in codes:
            visit(code)
    except ValueError:
        issues.append("relation_cycle")
    return issues


def _risk(path: str) -> str:
    lowered = path.lower()
    if any(part in lowered for part in ("release", "schedule", "resource", "tenant", "worker", "taskparams", "script", "relations")):
        return "high"
    if any(part in lowered for part in ("name", "description", "locations")):
        return "low"
    return "review"
