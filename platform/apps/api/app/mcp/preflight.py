"""Read-only checks for an explicit proposed workflow. No generation of DS task codes."""
from __future__ import annotations

import json
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from app.ds.client import DSClientError
from app.ds.definition_diff import validate_definition_structure
from app.ds.deployment import Step, definition_fields
from app.ds.resource_refs import parse_references


async def catalog(fetch, key: str) -> dict:
    items = {}
    total = None
    for number in range(1, 6):
        page = await fetch(number)
        if type(page.total) is not int or (total is not None and total != page.total):
            raise ValueError('unknown total')
        total = page.total
        if len(page.items) != min(50, total - len(items)):
            raise ValueError('inconsistent page')
        for row in page.items:
            code = str(getattr(row, key))
            if code in items:
                raise ValueError('duplicate')
            items[code] = row
        if len(items) == total:
            return items
    raise ValueError('catalog limit')


async def preflight(client, project: str, name: str, steps: list[dict[str, Any]], tenant: str,
                    worker: str, resources: list[str], parse_sources, parse_projects) -> dict:
    checks = []

    def add(label, status, detail):
        checks.append(dict(check=label, status=status, detail=detail))

    async def verify(label, check):
        try:
            ok = await check()
            add(label, 'passed' if ok else 'blocked', '已核实' if ok else '目标缺失、不可见或配置不匹配')
        except DSClientError as exc:
            add(label, 'unverified', exc.code)
        except (ValueError, TypeError, KeyError, AttributeError, ToolError):
            add(label, 'unverified', '响应不完整或无法验证身份')

    if not name.strip() or len(name) > 200 or not 1 <= len(steps) <= 100:
        raise ToolError('工作流名称必填，步骤应为 1–100 项。')
    paths = set(resources)
    try:
        parsed = [Step.model_validate(step) for step in steps]
        fields = definition_fields(name, parsed, list(range(1, len(parsed) + 1)), worker)
        tasks = json.loads(fields['taskDefinitionJson'])
        issues = validate_definition_structure({'taskDefinitionList': tasks,
                                                'processTaskRelationList': json.loads(fields['taskRelationJson'])})
        if issues:
            raise ValueError('invalid DAG')
        for step in parsed:
            try:
                refs = parse_references({'taskParams': step.task_params or {}})
            except ValueError:
                add('resource', 'unverified', '无法解析资源引用')
                continue
            paths.update(refs.paths)
            if refs.id_only:
                add('resource', 'unverified', '资源引用缺少完整路径')
    except (ValueError, KeyError, TypeError, ToolError, AttributeError):
        raise ToolError('步骤参数、任务名称或 DAG 校验失败，请检查重复节点、未知依赖与环。') from None
    add('dag', 'passed', '步骤和依赖结构已验证')
    sources = {(str(s.task_params['datasource']), s.task_params['type']) for s in parsed if s.task_type == 'SQL'}
    children = {(str(s.task_params['processDefinitionCode']), s.task_params.get('processDefinitionVersion'))
                for s in parsed if s.task_type == 'SUB_PROCESS'}
    if len(paths) + len(children) > 20:
        raise ToolError('资源和子流程引用合计最多 20 项。')

    async def version():
        return (await client.discover_capabilities()).get('version') == '3.2.0'

    async def projects():
        async def fetch(n):
            return parse_projects(await client.list_projects(n, 50), n, 50)
        return project in await catalog(fetch, 'projectCode')

    async def directory(loader, field, expected):
        rows = (await loader())['data']
        if not isinstance(rows, list):
            raise ValueError('invalid list')
        names = [row[field] if isinstance(row, dict) else row for row in rows]
        return names.count(expected) == 1

    async def databases():
        async def fetch(n):
            return parse_sources(await client.list_data_sources(n, 50), n, 50)
        directory = await catalog(fetch, 'id')
        return all(code in directory and directory[code].type.upper() == kind.upper() for code, kind in sources)

    async def child(code, pinned):
        root = (await client.get_workflow_definition(project, code))['data']['processDefinition']
        return (str(root['projectCode']) == project and str(root['code']) == code and
                root['releaseState'] == 'ONLINE' and (pinned is None or str(root['version']) == str(pinned)))

    async def resource(path):
        if not tenant or not path.startswith(('/', 'hdfs://', 's3a://', 'file://')) or '..' in path.split('/'):
            raise ValueError('invalid path')
        parent = path.rsplit('/', 1)[0] or '/'
        page = (await client.list_resources(parent, tenant, 'FILE', 1, 50, path.rsplit('/', 1)[1]))['data']
        rows = page['totalList']
        if not isinstance(rows, list) or type(page['total']) is not int or len(rows) != page['total']:
            raise ValueError('incomplete')
        matches = [row for row in rows if row['fullName'] == path]
        return (len(matches) == 1 and not matches[0].get('directory') and not matches[0].get('isDirectory')
                and matches[0].get('type', 'FILE') == 'FILE' and matches[0].get('tenantCode', tenant) == tenant)

    await verify('version', version)
    await verify('project', projects)
    for label, loader, field, expected in [('tenant', client.list_tenants, 'tenantCode', tenant),
                                           ('workerGroup', client.list_worker_groups, 'name', worker)]:
        if expected:
            await verify(label, lambda: directory(loader, field, expected))
        else:
            add(label, 'unverified', '未指定，无法核实默认配置')
    environments = {s.environment_code for s in parsed if s.environment_code != -1}
    queues = {s.task_params['yarnQueue'] for s in parsed if s.task_type == 'SPARK' and s.task_params.get('yarnQueue')}

    async def environment_check():
        rows = (await client.list_environments())['data']
        return all(sum(str(row['code']) == str(code) for row in rows) == 1 for code in environments)

    async def queue_check():
        rows = (await client.list_queues())['data']
        return all(sum(row['queue'] == name for row in rows) == 1 for name in queues)

    if environments:
        await verify('environments', environment_check)
    if queues:
        await verify('queues', queue_check)
    if sources:
        await verify('dataSources', databases)
    for code, pinned in sorted(children, key=str):
        await verify(f'subProcess:{code}@{pinned or "current"}', lambda: child(code, pinned))
    for i, path in enumerate(sorted(paths)):
        await verify(f'resource:{i+1}', lambda: resource(path))
    return dict(readOnly=True, projectCode=project, checks=checks, ready=all(x['status'] == 'passed' for x in checks),
                writePermissionVerified=False, resourceCount=len(paths), dataSourceCount=len(sources))
