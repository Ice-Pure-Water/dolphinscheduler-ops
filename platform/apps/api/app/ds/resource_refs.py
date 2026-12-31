"""Explicit DS task resource references. Never search script or SQL bodies."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ResourceBinding:
    path: str
    resource_id: str | None = None
    tenant_code: str | None = None
    resource_type: str = 'FILE'


@dataclass(frozen=True)
class References:
    ids: frozenset[str]
    paths: frozenset[str]
    id_only: bool
    # Keep each ID associated with its own path; separate sets lose swapped bindings.
    bindings: frozenset[ResourceBinding] = frozenset()


def numeric_code(value: Any) -> str:
    code = str(value).strip()
    if not re.fullmatch(r'[1-9][0-9]{0,18}', code) or int(code) >= 2**63:
        raise ValueError('资源引用编码无效')
    return code


def parse_references(task: dict[str, Any]) -> References:
    """Recognize the DS ID list, named resource objects, absolute strings and mainJar."""
    params = task.get('taskParams')
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except ValueError:
            raise ValueError('资源引用检查无法解析任务参数') from None
    if not isinstance(params, dict):
        raise ValueError('资源引用检查缺少任务参数')
    ids: set[str] = set()
    paths: set[str] = set()
    id_only = False
    bindings: set[ResourceBinding] = set()
    for source in (task, params):
        raw_ids = source.get('resourceIds')
        if raw_ids not in (None, ''):
            parts = raw_ids if isinstance(raw_ids, list) else str(raw_ids).split(',')
            ids.update(numeric_code(part) for part in parts)
        refs = source.get('resourceList', [])
        if not isinstance(refs, list):
            raise ValueError('资源引用列表结构不完整')
        jar = source.get('mainJar')
        if jar not in (None, ''):
            refs = [*refs, jar]
        for ref in refs:
            if isinstance(ref, str):
                ref = {'fullName': ref}
            if not isinstance(ref, dict):
                raise ValueError('资源引用格式不完整')
            rid = numeric_code(ref['id']) if ref.get('id') not in (None, '') else None
            if rid:
                ids.add(rid)
            tenant = ref.get('tenantCode')
            kind = ref.get('type', 'FILE')
            if (tenant is not None and not isinstance(tenant, str)) or not isinstance(kind, str):
                raise ValueError('资源租户或类型格式不正确')
            candidates = [ref.get(k) for k in ('fullName', 'resourceName') if ref.get(k) not in (None, '')]
            if len(candidates) == 2 and candidates[0] != candidates[1]:
                raise ValueError('同一资源引用的完整路径不一致')
            if not candidates:
                if rid in (None, ''):
                    raise ValueError('资源引用缺少路径和 ID')
                id_only = True
            for path in candidates:
                if (not isinstance(path, str) or path != path.strip() or path.startswith('//') or '\\' in path
                        or not path.startswith(('/', 'hdfs://', 's3a://', 'file://'))
                        or any(seg in ('', '.', '..') for seg in path.split('://')[-1].lstrip('/').split('/'))):
                    raise ValueError('资源引用缺少规范全路径')
                paths.add(path)
                bindings.add(ResourceBinding(path, rid, tenant, kind))
    paired = {item.resource_id for item in bindings if item.resource_id}
    return References(frozenset(ids), frozenset(paths), id_only or not ids <= paired, frozenset(bindings))
