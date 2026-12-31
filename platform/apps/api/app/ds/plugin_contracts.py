"""Checked DS 3.2.0 subsets for DEPENDENT, SWITCH and SPARK tasks."""
from __future__ import annotations

import json
import re
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError
from app.ds.client import DSClientError

_DATES = {
    'hour': {'currentHour', 'last1Hour', 'last2Hours', 'last3Hours', 'last24Hours'},
    'day': {'today', 'last1Days', 'last2Days', 'last3Days', 'last7Days'},
    'week': {'thisWeek', 'lastWeek', 'lastMonday', 'lastTuesday', 'lastWednesday',
             'lastThursday', 'lastFriday', 'lastSaturday', 'lastSunday'},
    'month': {'thisMonth', 'thisMonthBegin', 'lastMonth', 'lastMonthBegin', 'lastMonthEnd'},
}


def _require(ok: bool, label: str) -> None:
    if not ok:
        raise ToolError(label)


def _object(value: Any) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            raise ToolError('任务嵌套参数不是有效 JSON') from None
    if not isinstance(value, dict):
        raise ToolError('任务嵌套参数必须为对象')
    return value


def _code(value: Any, *, allow_zero: bool = False) -> str:
    text = str(value)
    if allow_zero and text == '0':
        return text
    _require(bool(re.fullmatch('[1-9][0-9]{0,18}', text)) and int(text) < 2**63,
             'DEPENDENT/SWITCH 编码必须为正整数')
    return text


def dependent_params(value: Any) -> dict:
    """Only accept dates present in both the 3.2 UI and DependentUtils."""
    raw = _object(value)
    _require(set(raw) <= {'relation', 'dependTaskList', 'checkInterval', 'failurePolicy'} and
             raw.get('relation') in ('AND', 'OR'), 'DEPENDENT 仅支持 AND/OR 及明确的依赖配置')
    interval = raw.get('checkInterval', 10)
    _require(type(interval) is int and 1 <= interval <= 3600, 'DEPENDENT 检查间隔须为 1–3600')
    policy = raw.get('failurePolicy', 'DEPENDENT_FAILURE_FAILURE')
    _require(policy == 'DEPENDENT_FAILURE_FAILURE', 'DEPENDENT 仅支持失败即停止')
    groups = raw.get('dependTaskList')
    _require(isinstance(groups, list) and 1 <= len(groups) <= 20, 'DEPENDENT 需要 1–20 个依赖组')
    normalized = []
    count = 0
    for group in groups:
        _require(isinstance(group, dict) and set(group) == {'relation', 'dependItemList'}
                 and group['relation'] in ('AND', 'OR'), 'DEPENDENT 依赖组无效')
        items = group['dependItemList']
        _require(isinstance(items, list) and 1 <= len(items) <= 20, 'DEPENDENT 分组依赖项无效')
        count += len(items)
        _require(count <= 20, 'DEPENDENT 合计最多 20 个依赖项')
        entries = []
        for item in items:
            _require(isinstance(item, dict) and set(item) == {'projectCode', 'definitionCode', 'depTaskCode',
                                                             'cycle', 'dateValue'}, 'DEPENDENT 必须精确指定目标和日期')
            cycle = item['cycle']
            _require(isinstance(cycle, str) and isinstance(item['dateValue'], str)
                     and item['dateValue'] in _DATES.get(cycle, set()), 'DEPENDENT 周期与日期条件不匹配')
            entry = dict(projectCode=int(_code(item['projectCode'])), definitionCode=int(_code(item['definitionCode'])),
                         depTaskCode=int(_code(item['depTaskCode'], allow_zero=True)), cycle=cycle, dateValue=item['dateValue'])
            _require(entry not in entries, 'DEPENDENT 分组内依赖项重复')
            entries.append(entry)
        normalized.append(dict(relation=group['relation'], dependItemList=entries))
    return dict(relation=raw['relation'], checkInterval=interval, failurePolicy=policy, dependTaskList=normalized)


def dependency_refs(value: Any):
    dependency = dependent_params(value)
    for group in dependency['dependTaskList']:
        for item in group['dependItemList']:
            yield (str(item['projectCode']), str(item['definitionCode'])), str(item['depTaskCode'])


async def verify_dependents(client, project: str, owner: str, bindings: list[dict]) -> bool:
    """Verify direct and transitive targets within explicitly requested projects only."""
    targets = [pair for params in bindings for pair in dependency_refs(params.get('dependence'))]
    projects = {project} | {target[0] for target, _ in targets}
    visited: dict[tuple[str, str], set[str]] = {}
    visiting = set()

    async def visit(node: tuple[str, str], code: str) -> None:
        _require(node not in visiting and node != (project, owner), 'DEPENDENT 引用存在闭环')
        _require(node[0] in projects, 'DEPENDENT 间接引用超出指定项目范围')
        if node not in visited:
            _require(len(visited) + len(visiting) < 20, 'DEPENDENT 依赖图超过 20 个工作流，未完整验证')
            visiting.add(node)
            doc = (await client.get_workflow_definition(*node))['data']
            root = doc['processDefinition']
            _require((_code(root['projectCode']), _code(root['code'])) == node and root['releaseState'] == 'ONLINE',
                     'DEPENDENT 目标工作流身份不符或未上线')
            tasks = doc['taskDefinitionList']
            _require(isinstance(tasks, list) and 1 <= len(tasks) <= 1000, 'DEPENDENT 目标任务列表不完整')
            ids = set()
            for task in tasks:
                tid = _code(task['code'])
                _require(tid not in ids and str(task.get('projectCode', node[0])) == node[0]
                         and isinstance(task['taskType'], str) and task['taskType'].strip(), 'DEPENDENT 目标任务身份不明确')
                ids.add(tid)
                if task['taskType'] == 'DEPENDENT':
                    for child, key in dependency_refs(_object(task['taskParams'])['dependence']):
                        await visit(child, key)
                elif task['taskType'] == 'SUB_PROCESS':
                    params = _object(task['taskParams'])
                    _require(str(params.get('projectCode', node[0])) == node[0], 'DEPENDENT 子流程项目不匹配')
                    await visit((node[0], _code(params['processDefinitionCode'])), '0')
            visiting.remove(node)
            visited[node] = ids
        _require(code == '0' or code in visited[node], 'DEPENDENT 目标任务不属于指定工作流')

    try:
        for node, code in targets:
            await visit(node, code)
    except (DSClientError, KeyError, TypeError, AttributeError, ValueError):
        raise ToolError('DEPENDENT 目标依赖无法核实') from None
    return True


def switch_params(value: Any, direct: dict[str, int]) -> dict:
    """Creation maps step IDs; updates use actual task codes. Never evaluate expressions."""
    raw = _object(value)
    _require(set(raw) == {'nextNode', 'dependTaskList'} and isinstance(raw['dependTaskList'], list)
             and 1 <= len(raw['dependTaskList']) <= 99, 'SWITCH 需要默认目标及 1–99 个分支')
    seen = set()

    def resolve(values: Any) -> list[int]:
        if not isinstance(values, list):
            values = [values]
        _require(1 <= len(values) <= len(direct), 'SWITCH 分支目标数量无效')
        result = []
        for target in values:
            _require(type(target) in (int, str) and str(target) in direct and str(target) not in seen,
                     'SWITCH 目标必须是不同的直接下游')
            seen.add(str(target))
            result.append(int(_code(direct[str(target)])))
        return result

    default = resolve(raw['nextNode'])
    branches = []
    conditions = set()
    for branch in raw['dependTaskList']:
        _require(isinstance(branch, dict) and set(branch) == {'condition', 'nextNode'}, 'SWITCH 分支字段不完整')
        condition = branch['condition']
        _require(isinstance(condition, str) and len(condition) <= 256 and condition not in conditions and
                 bool(re.fullmatch(r'\$\{[A-Za-z_][A-Za-z0-9_.]*\} *(?:==|!=|>=|<=|>|<) *-?[0-9]+(?:\.[0-9]+)?', condition)),
                 'SWITCH 仅支持不重复的变量与数值比较条件')
        conditions.add(condition)
        branches.append(dict(condition=condition, nextNode=resolve(branch['nextNode'])))
    _require(seen == set(direct), 'SWITCH 目标未覆盖全部直接下游')
    return dict(nextNode=default, dependTaskList=branches)


def spark_limits(values: dict) -> None:
    for key in ('numExecutors', 'driverCores', 'executorCores'):
        if key in values:
            _require(type(values[key]) is int and 1 <= values[key] < 2**31, 'SPARK 执行器和核心数必须为正整数')
    for key in ('driverMemory', 'executorMemory'):
        if key in values:
            _require(isinstance(values[key], str) and bool(re.fullmatch(r'[1-9][0-9]{0,8}[mMgG]', values[key])),
                     'SPARK 内存参数须带 m 或 g 单位')
