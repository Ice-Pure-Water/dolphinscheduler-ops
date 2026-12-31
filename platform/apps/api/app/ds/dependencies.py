"""Request-local verification of current DS definitions and their static references."""
from dataclasses import dataclass
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from app.ds.client import DSClientError
from app.ds.pagination import collect
from app.ds.plugin_contracts import _code, _object, dependency_refs

Node = tuple[str, str]
TERMINAL_STATES = {'SUCCESS', 'FAILURE', 'FAILED', 'STOP', 'STOPPED', 'CANCEL', 'CANCELED'}
_READ_ERRORS = (DSClientError, KeyError, TypeError, ValueError, AttributeError, RecursionError, TimeoutError)


@dataclass(frozen=True)
class Reference:
    target: Node
    kind: str
    task: str = '0'
    pin: int | None = None
    implicit_project: bool = False


def references(project: str, kind: str, params: dict) -> list[Reference]:
    if kind == 'DEPENDENT':
        return [Reference(node, kind, code) for node, code in dependency_refs(params.get('dependence'))]
    code = params.get('processDefinitionCode')
    pin = params.get('processDefinitionVersion')
    if type(code) is not int or not 1 <= code < 2**63:
        raise ToolError('SUB_PROCESS 目标编号无效')
    if 'processDefinitionVersion' in params and (type(pin) is not int or not 1 <= pin < 2**31):
        raise ToolError('SUB_PROCESS 目标工作流版本无效')
    return [Reference((_code(params.get('projectCode', project)), str(code)), kind, pin=pin,
                      implicit_project='projectCode' not in params)]


def task_refs(project: str, task: dict) -> list[Reference]:
    kind = task.get('taskType') if isinstance(task, dict) else None
    if not isinstance(kind, str) or not kind.strip() or kind.strip().upper() != kind:
        raise ToolError('引用检查时任务类型不明确')
    if kind not in ('SUB_PROCESS', 'DEPENDENT'):
        return []
    return references(project, kind, _object(task.get('taskParams')))


async def definition(client, node: Node) -> dict:
    payload = await client.get_workflow_definition(*node)
    if str(payload.get('code', 0)) != '0' or payload.get('success') is False:
        raise ToolError('目标工作流读取失败')
    data = payload['data']
    root = data['processDefinition']
    if ((_code(root['projectCode']), _code(root['code'])) != node or any(
            item.get('complete', True) is not True or item.get('hasMore', False) is not False
            for item in (payload, data))):
        raise ToolError('目标工作流身份不匹配或详情不完整')
    return data


def checked_tasks(data: dict, project: str) -> dict[str, dict]:
    tasks = data.get('taskDefinitionList')
    if not isinstance(tasks, list) or not 1 <= len(tasks) <= 1000:
        raise ToolError('引用检查时目标任务列表不完整')
    result = {}
    for task in tasks:
        code = _code(task['code'])
        if code in result or str(task.get('projectCode', project)) != project:
            raise ToolError('引用检查时目标任务身份不明确')
        result[code] = task
    return result


async def _check_pin(client, node: Node, pin: int, root: dict) -> None:
    if str(root.get('version')) != str(pin):
        raise ToolError('SUB_PROCESS 只能绑定同项目当前 ONLINE 版本')
    versions = await collect(lambda n: client.list_workflow_versions(*node, n, 100), key='version',
                             page_size=100, max_pages=50, keys=('totalList',))
    if any(str(row.get('code')) != node[1] or str(row.get('projectCode', node[0])) != node[0]
           for row in versions):
        raise ToolError('SUB_PROCESS 版本历史身份不匹配')
    if not any(str(row['version']) == str(pin) for row in versions):
        raise ToolError('SUB_PROCESS 目标版本不在完整版本历史中，拒绝绑定')


async def verify_graph(client, owner: Node, edges: list[Reference], changed: list[Reference]) -> dict[Node, dict]:
    """Check edge-specific constraints even on a second visit to a completed subtree."""
    projects = {owner[0]} | {edge.target[0] for edge in changed}
    active = {owner}
    done: dict[Node, dict] = {}
    ids: dict[Node, set[str]] = {}
    pins: dict[Node, int] = {}
    requested: dict[Node, int] = {}
    for edge in edges:
        if edge.pin is not None and requested.setdefault(edge.target, edge.pin) != edge.pin:
            raise ToolError('SUB_PROCESS 同一目标存在不一致的版本绑定')

    async def visit(source: Node, edge: Reference) -> None:
        node = edge.target
        if node in active:
            raise ToolError(f'{edge.kind} 引用存在闭环（循环依赖 {node[0]}/{node[1]}）')
        if edge.kind == 'SUB_PROCESS' and source[0] != node[0]:
            raise ToolError('SUB_PROCESS 目标工作流不属于当前项目')
        if node[0] not in projects:
            raise ToolError('DEPENDENT 间接引用超出指定项目范围')
        if node not in done:
            if len(ids) >= 20:
                raise ToolError('依赖图超过 20 个工作流，未完整验证')
            data = await definition(client, node)
            root = data['processDefinition']
            if root.get('releaseState') != 'ONLINE':
                raise ToolError(f'{edge.kind} 目标工作流未上线，要求 ONLINE')
        else:
            root = done[node]
        if edge.pin is not None:
            if node in pins and pins[node] != edge.pin:
                raise ToolError('SUB_PROCESS 同一目标存在不一致的版本绑定')
            if node not in pins:
                await _check_pin(client, node, edge.pin, root)
                pins[node] = edge.pin
        if node not in done:
            tasks = checked_tasks(data, node[0])
            ids[node] = set(tasks)
            active.add(node)
            for task in tasks.values():
                for child in task_refs(node[0], task):
                    await visit(node, child)
            active.remove(node)
            done[node] = root
        if edge.task != '0' and edge.task not in ids[node]:
            raise ToolError('DEPENDENT 目标任务不属于指定工作流')

    try:
        # An unchanged sibling must not grant extra project scope to a DEPENDENT patch.
        for edge in changed:
            await visit(owner, edge)
        projects.update(edge.target[0] for edge in edges if edge.kind == 'DEPENDENT')
        for edge in edges:
            await visit(owner, edge)
    except _READ_ERRORS:
        raise ToolError('SUB_PROCESS/DEPENDENT 目标工作流或依赖无法完整核验') from None
    return done


async def verify_tasks(client, owner: Node, tasks: list[dict], *, updated: dict | None = None) -> dict[Node, dict]:
    changed, edges = [], []
    for task in tasks:
        refs = task_refs(owner[0], task)
        if updated and task['taskType'] == 'DEPENDENT' and str(task['code']) in updated:
            changed.extend(refs)
        else:
            edges.extend(refs)
    return await verify_graph(client, owner, edges, changed)


async def _pages(fetch, key: str) -> list[dict]:
    return await collect(fetch, key=key, page_size=100, max_pages=50, keys=('totalList',))


async def reverse_dependencies(client, target: Node, *, expected_name: str | None = None,
                               preview: bool = False) -> dict[str, Any]:
    """Fail closed on any unreadable definition, including in another visible project."""
    try:
        own = await definition(client, target)
        root = own['processDefinition']
        own_tasks = checked_tasks(own, target[0])
        projects = await _pages(lambda n: client.list_projects(n, 100), 'code')
        found = False
        refs = []
        count = 0
        for project in projects:
            scope = str(project['code'])
            rows = await _pages(lambda n: client.list_workflow_definitions(scope, n, 100), 'code')
            count += len(rows)
            if count > 5000:
                raise ToolError('反向引用扫描超过 5000 个工作流，无法完整核验')
            local_codes = {str(row['code']) for row in rows}
            for row in rows:
                source = scope, str(row['code'])
                if str(row.get('projectCode', scope)) != scope:
                    raise ToolError('反向引用检查时工作流列表项目不符')
                if source == target:
                    found = True
                    if expected_name is not None and (row.get('name') != expected_name or root.get('name') != expected_name):
                        raise ToolError('项目列表未确认待删除工作流身份')
                    data = own
                else:
                    data = await definition(client, source)
                identity = data['processDefinition']
                if any(k in row and str(row[k]) != str(identity.get(k)) for k in ('version', 'id')):
                    raise ToolError('反向引用检查时工作流身份或版本变化')
                tasks = own_tasks if source == target else checked_tasks(data, scope)
                for code, task in tasks.items():
                    item = dict(projectCode=scope, definitionCode=source[1], taskCode=code)
                    if source != target and code in own_tasks:
                        refs.append(dict(item, type='SHARED_TASK'))
                    for edge in task_refs(scope, task):
                        # Older SUB_PROCESS payloads may contain a bare globally allocated code.
                        ambiguous = edge.implicit_project and edge.target[1] == target[1] and target[1] not in local_codes
                        if edge.target == target or ambiguous:
                            refs.append(dict(item, type=edge.kind, targetTaskCode=edge.task, version=edge.pin,
                                             ambiguousProject=ambiguous))
                    if len(refs) > 5000:
                        raise ToolError('反向引用超过 5000 项，无法完整返回')
        if not found:
            raise ToolError('可见项目列表未确认目标工作流身份')
        result = dict(complete=True, scope='visibleProjects', projectCount=len(projects),
                      workflowCount=count, references=refs)
        if preview:
            result.update(await _deletion_conditions(client, target, root, bool(refs)))
        return result
    except _READ_ERRORS:
        raise ToolError('反向引用或删除条件无法完整核验，拒绝删除') from None


async def _deletion_conditions(client, target: Node, root: dict, referenced: bool) -> dict:
    identity = _code(root['id'])
    version = _code(root['version'])
    state = root['releaseState']
    if state not in ('ONLINE', 'OFFLINE'):
        raise ToolError('工作流状态不明确')
    instances = await _pages(lambda n: client.list_workflow_instances(*target, n, 100), 'id')
    schedules = await _pages(lambda n: client.list_schedules(target[0], identity, n, 100, target[1]), 'id')
    if (any(str(row['processDefinitionCode']) != target[1] or str(row.get('projectCode', target[0])) != target[0]
            for row in instances + schedules) or any(row['releaseState'] not in ('ONLINE', 'OFFLINE') or
            (row.get('processDefinitionId') is not None and str(row['processDefinitionId']) != identity)
            for row in schedules)):
        raise ToolError('实例或调度身份、状态不明确')
    active = sum(row['state'] not in TERMINAL_STATES for row in instances)
    blockers = [key for key, blocked in [('references', referenced), ('online', state != 'OFFLINE'),
                                        ('schedules', schedules), ('activeOrUnknownInstances', active)] if blocked]
    return dict(version=version, releaseState=state, instanceCount=len(instances), scheduleCount=len(schedules),
                activeOrUnknownInstanceCount=active, blockers=blockers, canDelete=not blockers,
                expectedInstanceCount=len(instances), writePermissionVerified=False)
