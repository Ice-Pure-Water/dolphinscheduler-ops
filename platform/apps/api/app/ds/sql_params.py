"""DS 3.2 SQL Worker 所需数组及不含参数明文的读取摘要。"""
from __future__ import annotations

from hashlib import sha256
import json
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError


SQL_ARRAYS = ('localParams', 'resourceList', 'preStatements', 'postStatements')


def sql_params_with_arrays(params: dict[str, Any], *, previous: dict[str, Any] | None = None) -> dict[str, Any]:
    """只为写入补默认值。保留旧节点的非空配置，防止客户端默认空数组将其覆盖。"""
    if not isinstance(params, dict):
        raise ToolError('SQL task_params 必须为对象')
    result = dict(params)
    for key in SQL_ARRAYS:
        value = result.get(key)
        if value is not None and not isinstance(value, list):
            raise ToolError(f'SQL task_params 校验失败：{key} 必须为数组')
        old = previous.get(key) if previous is not None else None
        if old is not None and not isinstance(old, list):
            raise ToolError(f'SQL 旧节点 {key} 不是数组，拒绝覆盖')
        if not value:
            result[key] = old or []
    return result


def sql_summary(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    if not isinstance(raw, dict):
        # 参数整体不可解析时，不能断言具体字段缺失。
        return {}
    summary: dict[str, Any] = {'missingSqlArrays': [key for key in SQL_ARRAYS if raw.get(key) is None]}
    if (not isinstance(raw.get('sql'), str) or not raw['sql'].strip()
            or not isinstance(raw.get('type'), str) or not raw['type'].strip()
            or str(raw.get('sqlType')) not in ('0', '1')
            or not str(raw.get('datasource')).isdecimal() or not str(raw['datasource']).strip('0')
            or any(raw.get(key) is not None and not isinstance(raw[key], list) for key in SQL_ARRAYS)):
        return summary
    values = [raw['sql'], str(raw['sqlType']), str(raw['datasource']), raw['type']]
    summary['sqlInputSha256'] = sha256(json.dumps(values, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    return summary
