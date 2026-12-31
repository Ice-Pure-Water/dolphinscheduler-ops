"""DS 3.2 静态工作流引用与历史比较。只输出经验证的编码和固定字段名。"""

import json
import re
from collections import defaultdict, deque
from graphlib import CycleError, TopologicalSorter
from typing import Callable

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from app.ds.client import DSClientError, DolphinSchedulerClient

Node = tuple[str, str]
_MAX_VERSION = 2**31 - 1
_READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)


def _code(value, *, zero=False) -> str:
    text = str(value)
    if not (zero and text == '0') and not re.fullmatch(r'[1-9][0-9]{0,18}', text):
        raise ValueError
    if int(text) > 2**63 - 1:
        raise ValueError
    return text


def _version(value) -> int:
    number = int(_code(value))
    if number > _MAX_VERSION:
        raise ValueError
    return number


def _object(value) -> dict:
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, dict):
        raise ValueError
    return value


def _rows(value, limit=1000) -> list[dict]:
    if not isinstance(value, list) or len(value) > limit or not all(isinstance(i, dict) for i in value):
        raise ValueError
    return value


def _data(payload) -> dict:
    obj = _object(payload)
    if 'data' in obj and str(obj.get('code', 0)) != '0':
        raise ValueError
    return _object(obj.get('data', obj))


def _page(payload, number):
    page = _data(payload)
    rows = _rows(page.get('totalList', page.get('list')), 50)
    # DS PageInfo.currentPage is one-based. Its start (internal pageNo) is an offset.
    if int(_code(page.get('currentPage', number))) != number or int(_code(page.get('pageSize', 50))) != 50:
        raise ValueError
    if 'start' in page and int(_code(page['start'], zero=True)) != (number - 1) * 50:
        raise ValueError
    total = int(_code(page['total'], zero=True)) if page.get('total') is not None else None
    if total is not None and (number - 1) * 50 + len(rows) > total:
        raise ValueError
    return rows, total


def _definition(payload, node):
    data = _data(payload)
    root = _object(data.get('processDefinition', data))
    if (_code(root.get('projectCode')), _code(root.get('code'))) != node:
        raise ValueError
    tasks = {}
    for task in _rows(data.get('taskDefinitionList', data.get('tasks'))):
        code = _code(task.get('code'))
        if code in tasks or _code(task.get('projectCode', node[0])) != node[0]:
            raise ValueError
        if not isinstance(task.get('taskType'), str) or not task['taskType'].strip():
            raise ValueError
        tasks[code] = task
    return root, _version(root.get('version')), tasks, data


def _references(task, project):
    kind = task['taskType'].strip().upper()
    if kind == 'SUB_PROCESS':
        params = _object(task.get('taskParams'))
        target = (_code(params.get('projectCode', project)), _code(params.get('processDefinitionCode')))
        pin = params.get('processDefinitionVersion')
        yield target, kind, None, None if pin in (None, 0, '0') else _version(pin)
    elif kind == 'DEPENDENT':
        params = _object(task.get('taskParams') or {})
        dependence = _object(params.get('dependence', task.get('dependence', params)))
        groups = _rows(dependence.get('dependTaskList'), 100)
        if not groups:
            raise ValueError
        for group in groups:
            items = _rows(group.get('dependItemList'), 100)
            if not items:
                raise ValueError
            for item in items:
                target = (_code(item.get('projectCode')), _code(item.get('definitionCode')))
                yield target, kind, _code(item.get('depTaskCode', 0), zero=True), None


def _node(key):
    return {'projectCode': key[0], 'definitionCode': key[1]}


def _walk(graph, root, depth, issues):
    distance = {root: 0}
    queue = deque([root])
    while queue:
        current = queue.popleft()
        for neighbor in sorted(graph[current]):
            if neighbor in distance:
                continue
            if distance[current] == depth:
                issues.add('depth_limit')
                continue
            distance[neighbor] = distance[current] + 1
            queue.append(neighbor)
    return distance


async def _impact(ds, root, projects, depth, limit):
    issues = set()
    catalog = {}
    # A single 50-row page per project covers the maximum 40 detail reads.
    for project in projects:
        try:
            rows, total = _page(await ds.list_workflow_definitions(project, 1, 50), 1)
            if total != len(rows):
                issues.add('catalog_incomplete')
            for row in rows:
                key = project, _code(row.get('code'))
                if key in catalog or _code(row.get('projectCode', project)) != project:
                    raise ValueError
                catalog[key] = _version(row['version']) if 'version' in row else None
        except (DSClientError, ValueError, RecursionError):
            issues.add('catalog_unverified')
    if root not in catalog:
        issues.add('root_not_listed')
    if len(catalog) > limit:
        issues.add('workflow_limit')
    upstream, downstream = defaultdict(set), defaultdict(set)
    versions, task_codes, edges = {}, {}, []
    # Prefer the target and its dependencies over unrelated reverse-search candidates.
    queue = deque([root, *catalog])
    attempted = set()
    while queue:
        current = queue.popleft()
        if current in attempted:
            continue
        if len(attempted) >= limit:
            issues.add('workflow_limit')
            break
        attempted.add(current)
        try:
            _, version, tasks, _ = _definition(await ds.get_workflow_definition(*current), current)
        except (DSClientError, ValueError, RecursionError):
            if current == root:
                raise ToolError('无法验证目标工作流身份、版本和任务。') from None
            issues.add('definition_unverified')
            continue
        versions[current] = version
        task_codes[current] = set(tasks)
        if current not in catalog or catalog[current] not in (None, version):
            issues.add('catalog_mismatch')
        for code, task in tasks.items():
            if len(edges) >= 500:
                issues.add('edge_limit')
                break
            try:
                for target, kind, dep, pin in _references(task, current[0]):
                    if len(edges) >= 500:
                        issues.add('edge_limit')
                        break
                    edges.append((target, current, kind, code, dep, pin))
                    upstream[current].add(target)
                    downstream[target].add(current)
                    if target[0] not in projects:
                        issues.add('outside_scope')
                    elif target not in attempted:
                        queue.appendleft(target)
            except (ValueError, RecursionError):
                issues.add('invalid_reference')
    up = _walk(upstream, root, depth, issues)
    down = _walk(downstream, root, depth, issues)
    reached = up.keys() | down.keys()
    result_edges = []
    for target, owner, kind, code, dep, pin in edges:
        if target not in reached or owner not in reached:
            continue
        if pin and versions.get(target) != pin:
            issues.add('subprocess_version_unverified')
        if dep not in (None, '0') and dep not in task_codes.get(target, set()):
            issues.add('dependent_task_unverified')
        result_edges.append({'upstream': _node(target), 'downstream': _node(owner), 'type': kind,
                             'taskCode': code, 'depTaskCode': dep, 'referencedVersion': pin})
    cycle = []
    try:
        TopologicalSorter({key: upstream[key] & reached for key in reached}).prepare()
    except CycleError as exc:
        cycle = [_node(key) for key in exc.args[1]]

    def nodes(distances):
        return [dict(_node(key), depth=d, version=versions.get(key)) for key, d in distances.items() if d]

    return {'target': dict(_node(root), version=versions[root]), 'upstream': nodes(up), 'downstream': nodes(down),
            'edges': result_edges, 'cycle': cycle, 'complete': not issues, 'incompleteReasons': sorted(issues),
            'scope': {'projectCodes': projects, 'maxDepth': depth, 'maxWorkflows': limit, 'maxEdges': 500,
                      'scannedWorkflows': len(versions), 'catalogPageSize': 50,
                      'meaning': '仅指定项目可见的当前定义。被调用子流程、被依赖工作流为上游，引用方为下游。'
                                 '深度 1 为直接引用。跨范围只展示已知引用，不读取。循环仅给出一条示例。'
                                 '不推断运行时分支、日期条件、历史版本或范围外反向引用。'}}


_META = ('name', 'description', 'releaseState', 'globalParams', 'timeout', 'tenantId', 'executionType',
         'warningGroupId', 'flag', 'locations')
_TASK = ('name', 'description', 'taskType', 'taskParams', 'workerGroup', 'environmentCode', 'flag', 'isCache',
         'failRetryTimes', 'failRetryInterval', 'timeoutFlag', 'timeoutNotifyStrategy', 'timeout', 'delayTime',
         'resourceIds', 'taskPriority', 'taskGroupId', 'taskGroupPriority', 'cpuQuota', 'memoryMax', 'taskExecuteType')


def _structure(definition, node):
    _, _, tasks, data = definition
    configs = {}
    for code, task in tasks.items():
        config = {k: task[k] for k in _TASK if k in task}
        config['taskParams'] = _object(task.get('taskParams'))
        configs[code] = config
    relations = {}
    for row in _rows(data.get('processTaskRelationList', data.get('relations')), 3000):
        pre, post = _code(row.get('preTaskCode'), zero=True), _code(row.get('postTaskCode'))
        if (pre != '0' and pre not in tasks) or post not in tasks or (pre, post) in relations:
            raise ValueError
        if (_code(row.get('projectCode', node[0])), _code(row.get('processDefinitionCode', node[1]))) != node:
            raise ValueError
        relations[pre, post] = {k: row.get(k) for k in ('name', 'conditionType', 'conditionParams')}
    return configs, relations


def _diff(before, after):
    def label(key):
        return key if isinstance(key, str) else {'preTaskCode': key[0], 'postTaskCode': key[1]}

    changed = []
    for key in sorted(before.keys() & after.keys()):
        left, right = before[key], after[key]
        fields = sorted(field for field in left.keys() | right.keys()
                        if field not in left or field not in right or
                        json.dumps(left[field], sort_keys=True) != json.dumps(right[field], sort_keys=True))
        if fields:
            changed.append({'key': label(key), 'fields': fields})
    return {'added': [label(k) for k in sorted(after.keys() - before.keys())],
            'removed': [label(k) for k in sorted(before.keys() - after.keys())], 'changed': changed}


async def _compare(ds, node, start, end, before, after):
    current = _definition(await ds.get_workflow_definition(*node), node)
    if end is None:
        end = current[1]
    if start == end:
        raise ToolError('请指定两个不同版本。')
    # DS 3.2.0 ProcessDefinitionController GET /{code}/versions/{version} switches versions.
    # Only the plural, paged ProcessDefinitionLog endpoint is safe here.
    history = {}
    for number in range(1, 11):
        rows, total = _page(await ds.list_workflow_versions(*node, number, 50), number)
        if number == 1:
            expected = total
        if total != expected:
            raise ValueError
        for row in rows:
            version = _version(row.get('version'))
            if version in history or (_code(row.get('projectCode', node[0])), _code(row.get('code'))) != node:
                raise ValueError
            history[version] = row
        if {start, end} <= history.keys():
            break
        if len(rows) < 50 or len(history) == total:
            break
    if not {start, end} <= history.keys():
        raise ToolError('在最多 10 页的版本历史中未核实两个版本，无法比较。')

    def resolve(version, snapshot):
        if snapshot is not None:
            definition = _definition(snapshot, node)
            if definition[1] != version:
                raise ValueError
            return 'user_snapshot', _structure(definition, node)
        if version == current[1]:
            try:
                return 'current', _structure(current, node)
            except (ValueError, RecursionError):
                return 'current_incomplete', None
        return 'history_metadata', None

    left, a = resolve(start, before)
    right, b = resolve(end, after)
    shared = [key for key in _META if key in history[start] and key in history[end]]
    result = dict(_node(node), fromVersion=start, toVersion=end, currentVersion=current[1],
                  fromSource=left, toSource=right, comparedMetadata=shared,
                  changedMetadata=[key for key in shared if history[start][key] != history[end][key]],
                  complete=a is not None and b is not None, tasks=None, relations=None,
                  scope='元数据仅比较版本日志共有字段。结构比较限任务配置和依赖边。用户快照仅核对身份及版本，内容未经 DS 认证。')
    if a is not None and b is not None:
        result.update(tasks=_diff(a[0], b[0]), relations=_diff(a[1], b[1]))
    else:
        result['requiredSnapshots'] = [key for key, value in [('from_snapshot', a), ('to_snapshot', b)] if value is None]
    return result


def register(server: MCPServer, client: Callable[[], DolphinSchedulerClient], audit: Callable[[str, str], None]) -> None:
    async def run(name, operation):
        try:
            result = await operation()
        except ToolError:
            audit(name, 'error:validation')
            raise
        except (DSClientError, ValueError, RecursionError, TypeError):
            audit(name, 'error:unverified')
            raise ToolError('无法核实 DS 响应、输入范围或快照身份与结构。') from None
        audit(name, 'success' if result['complete'] else 'partial')
        return result

    @server.tool(annotations=_READ)
    async def dolphinscheduler_get_workflow_impact(
        project_code: str, definition_code: str, additional_project_codes: list[str] | None = None,
        max_depth: int = 5, max_workflows: int = 20,
    ) -> dict:
        """扫描本项目和最多 4 个明确指定项目的当前定义，递归分析 SUB_PROCESS 和 DEPENDENT 静态上游及下游。深度 1–10，定义 1–40。complete 仅针对指定范围。"""
        async def operation():
            root = _code(project_code), _code(definition_code)
            extra = additional_project_codes or []
            if len(extra) > 4 or not 1 <= max_depth <= 10 or not 1 <= max_workflows <= 40:
                raise ValueError
            projects = list(dict.fromkeys([root[0], *map(_code, extra)]))
            return await _impact(client(), root, projects, max_depth, max_workflows)

        return await run('dolphinscheduler_get_workflow_impact', operation)

    @server.tool(annotations=_READ)
    async def dolphinscheduler_compare_workflow_versions(
        project_code: str, definition_code: str, from_version: int, to_version: int | None = None,
        from_snapshot: dict | None = None, to_snapshot: dict | None = None,
    ) -> dict:
        """只读比较版本日志元数据，默认与当前版本比较。DS 3.2 无只读历史 DAG 详情，需为历史侧提供含 processDefinition、taskDefinitionList、processTaskRelationList 的定义快照才能比较任务配置和边。仅返回编码、差异字段及来源，切勿提交明文凭据。"""
        async def operation():
            node = _code(project_code), _code(definition_code)
            start = _version(from_version)
            end = _version(to_version) if to_version is not None else None
            return await _compare(client(), node, start, end, from_snapshot, to_snapshot)

        return await run('dolphinscheduler_compare_workflow_versions', operation)
