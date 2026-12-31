"""Bounded, read-only inventory and static review candidates."""
from collections.abc import AsyncIterator, Awaitable, Callable
import re
from urllib.parse import urlsplit

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from app.ds.client import DSClientError, DolphinSchedulerClient
from app.ds.pagination import collect
from app.ds.resource_refs import parse_references
from app.mcp.graph_tools import Node, _code, _definition, _references, _version

_READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
_MAX_WORKFLOWS = 100
_NOTICE = '仅供人工复核。范围限指定可见项目的当前定义，不覆盖历史版本、外部触发、脚本隐式引用或其他项目，不能据此删除。'


def _path(value: str) -> None:
    if (not isinstance(value, str) or not value or value != value.strip() or len(value) > 1024 or not value.isprintable()
            or any(c in value for c in '\\%?#') or value.startswith('//')):
        raise ValueError
    parsed = urlsplit(value)
    if not value.startswith('/') and (parsed.scheme not in ('hdfs', 's3a', 'file')
            or not re.fullmatch(r'[\w.-]+(:[0-9]+)?', parsed.netloc) or not parsed.path.startswith('/')):
        raise ValueError
    if value != '/' and any(not part or part != part.strip() or part in ('.', '..')
                            for part in parsed.path.split('/')[1:]):
        raise ValueError


async def _inventory(ds: DolphinSchedulerClient, directory: str, tenant: str) -> dict:
    _path(directory)
    if not re.fullmatch(r'[\w.-]{1,120}', tenant) or tenant in ('.', '..'):
        raise ValueError
    rows = await collect(lambda n: ds.list_resources(directory, tenant, 'FILE', n, 50), key='id')
    seen = set()
    items = []
    for row in rows:
        path = row.get('fullName')
        _path(path)
        is_dir = row.get('directory', row.get('isDirectory'))
        if (path == '/' or (path.rsplit('/', 1)[0] or '/') != directory or path in seen
                or row.get('tenantCode', tenant) != tenant or row.get('type', 'FILE') != 'FILE'
                or type(is_dir) is not bool or row.get('isDirectory', is_dir) is not is_dir):
            raise ValueError
        seen.add(path)
        size = row.get('size')
        if size is not None and (type(size) is not int or size < 0):
            raise ValueError
        items.append(dict(resourceId=_code(row['id']), fullName=path, directory=is_dir, size=size))
    files = [item for item in items if not item['directory']]
    return dict(scope=dict(fullName=directory, tenantCode=tenant, type='FILE', recursive=False),
                complete=True, items=items, fileCount=len(files), directoryCount=len(items) - len(files),
                totalBytes=sum(f['size'] for f in files) if all(f['size'] is not None for f in files) else None)


async def _projects(ds: DolphinSchedulerClient, requested: list[str]) -> list[str]:
    if not isinstance(requested, list) or not 1 <= len(requested) <= 5:
        raise ValueError
    projects = [_code(code) for code in requested]
    if len(set(projects)) != len(projects):
        raise ValueError

    async def page(number: int) -> dict:
        payload = await ds.list_projects(number, 50)
        data = payload.get('data', payload)
        key, = [k for k in ('totalList', 'list', 'projects') if k in data]
        if not isinstance(data[key], list) or len(data[key]) > 50:
            raise ValueError
        rows = []
        for row in data[key]:
            code = _code(row.get('code', row.get('projectCode')))
            if _code(row.get('projectCode', code)) != code:
                raise ValueError
            rows.append({'code': code})
        return {**payload, 'data': {**data, key: rows}}

    visible = await collect(page, key='code', keys=('totalList', 'list', 'projects'))
    if not set(projects) <= {row['code'] for row in visible}:
        raise ValueError
    return projects


async def _definitions(ds: DolphinSchedulerClient, projects: list[str]) -> AsyncIterator[tuple[Node, dict, dict]]:
    catalog = {}
    for project in projects:
        rows = await collect(lambda n: ds.list_workflow_definitions(project, n, 50), key='code', max_pages=2)
        for row in rows:
            if _code(row.get('projectCode', project)) != project or len(catalog) >= _MAX_WORKFLOWS:
                raise ValueError
            catalog[project, _code(row['code'])] = row
    for node, row in catalog.items():
        payload = await ds.get_workflow_definition(*node)
        if payload.get('success') is False or payload.get('complete') is False or payload.get('hasMore') is True:
            raise ValueError
        root, version, tasks, data = _definition(payload, node)
        if (_version(row.get('version', version)) != version or data.get('complete') is False
                or data.get('hasMore') is True or not tasks or ('taskDefinitionList' in data and 'tasks' in data)):
            raise ValueError
        if 'id' in row and _code(row['id']) != _code(root.get('id')):
            raise ValueError
        yield node, root, tasks


async def _unused(ds: DolphinSchedulerClient, directory: str, tenant: str, requested: list[str]) -> dict:
    _path(directory)
    projects = await _projects(ds, requested)
    inventory = await _inventory(ds, directory, tenant)
    remaining = {item['resourceId']: item for item in inventory['items'] if not item['directory']}
    paths = {item['fullName']: rid for rid, item in remaining.items()}
    scanned = 0
    async for _, _, tasks in _definitions(ds, projects):
        scanned += 1
        for task in tasks.values():
            refs = parse_references(task)
            for rid in refs.ids:
                remaining.pop(rid, None)
            for path in refs.paths:
                _path(path)
                if path in paths:
                    remaining.pop(paths[path], None)
    if not scanned:
        raise ValueError
    return dict(complete=True, scope=dict(inventory['scope'], projectCodes=projects), scannedWorkflows=scanned,
                scannedFiles=inventory['fileCount'], candidates=list(remaining.values()), notice=_NOTICE)


async def _orphans(ds: DolphinSchedulerClient, requested: list[str]) -> dict:
    projects = await _projects(ds, requested)
    definitions = {}
    incoming = set()
    edges = []
    async for node, root, tasks in _definitions(ds, projects):
        definitions[node] = (_code(root.get('id')), _version(root['version']), set(tasks))
        for task in tasks.values():
            for target, _, dep, pin in _references(task, node[0]):
                if len(edges) >= 5000:
                    raise ValueError
                edges.append((target, dep, pin))
                incoming.add(target)
    for target, dep, pin in edges:
        if target[0] in projects:
            _, version, codes = definitions[target]
            if pin not in (None, version) or dep not in (None, '0') and dep not in codes:
                raise ValueError
    candidates = []
    for (project, code), (identity, version, _) in definitions.items():
        if (project, code) in incoming:
            continue
        schedules = await collect(lambda n: ds.list_schedules(project, identity, n, 20, code),
                                  key='id', page_size=20, max_pages=2, keys=('totalList', 'list', 'schedules'))
        for row in schedules:
            if (_code(row.get('projectCode', project)) != project or _code(row.get('processDefinitionCode')) != code
                    or _code(row.get('processDefinitionId', identity)) != identity):
                raise ValueError
        if not schedules:
            candidates.append(dict(projectCode=project, definitionCode=code, version=version))
    return dict(complete=True, scope=dict(projectCodes=projects), scannedWorkflows=len(definitions),
                candidates=candidates, notice=_NOTICE)


def register(server: MCPServer, client: Callable[[], DolphinSchedulerClient], audit: Callable[[str, str], None]) -> None:
    async def run(name: str, operation: Callable[[DolphinSchedulerClient], Awaitable[dict]]) -> dict:
        try:
            result = await operation(client())
        except (DSClientError, ToolError, ValueError, TypeError, KeyError, AttributeError, RecursionError, TimeoutError):
            audit(name, 'error:unverified')
            raise ToolError('输入范围无效或 DS 证据不完整，请核对目录、可见项目、分页上限和定义详情。') from None
        audit(name, 'success')
        return result

    @server.tool(annotations=_READ)
    async def dolphinscheduler_get_resource_inventory(full_name: str, tenant_code: str) -> dict:
        """只读盘点指定租户 FILE 目录的直接子项，最多 500 项，不递归、不读取正文。"""
        return await run('dolphinscheduler_get_resource_inventory', lambda ds: _inventory(ds, full_name, tenant_code))

    @server.tool(annotations=_READ)
    async def dolphinscheduler_detect_unused_resources(full_name: str, tenant_code: str, project_codes: list[str]) -> dict:
        """仅列出指定目录中在 1–5 个明确可见项目的当前定义中未发现显式引用的文件候选。最多 100 个定义，禁止据此删除。"""
        return await run('dolphinscheduler_detect_unused_resources', lambda ds: _unused(ds, full_name, tenant_code, project_codes))

    @server.tool(annotations=_READ)
    async def dolphinscheduler_detect_orphan_workflows(project_codes: list[str]) -> dict:
        """在 1–5 个明确可见项目中查找没有调度且未发现 SUB_PROCESS 或 DEPENDENT 入引用的工作流候选。最多 100 个定义，不执行删除。"""
        return await run('dolphinscheduler_detect_orphan_workflows', lambda ds: _orphans(ds, project_codes))
