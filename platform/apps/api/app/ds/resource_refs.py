"""Explicit DS task resource references. Never search script or SQL bodies."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class References:
    ids: frozenset[str]
    paths: frozenset[str]
    id_only: bool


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
            rid = ref.get('id')
            if rid not in (None, ''):
                ids.add(numeric_code(rid))
            candidates = [ref.get(k) for k in ('fullName', 'resourceName') if ref.get(k) not in (None, '')]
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
    return References(frozenset(ids), frozenset(paths), id_only or bool(ids and not paths))
