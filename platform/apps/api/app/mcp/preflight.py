"""Read-only checks for an explicit proposed workflow. No generation of DS task codes."""
from __future__ import annotations

import json
from hashlib import sha256
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from app.ds.client import DSClientError
from app.ds.definition_diff import validate_definition_structure
from app.ds.deployment import Step, _verify_children, definition_fields
from app.ds.pagination import metadata
from app.ds.policy import PolicySettings
from app.ds.resource_refs import ResourceBinding, numeric_code, parse_references
from app.ds.resources import ResourceDeployment
from app.database import SessionLocal


async def catalog(fetch, key: str) -> dict:
    items = {}
    total = None
    for number in range(1, 6):
        page = await fetch(number)
        if type(page.total) is not int or (total is not None and total != page.total):
            raise ValueError('unknown total')
        total = page.total
        if not (page.complete or page.hasMore) or len(page.items) != min(50, total - len(items)):
            raise ValueError('inconsistent page')
        for row in page.items:
            code = str(getattr(row, key))
            if code in items:
                raise ValueError('duplicate')
            items[code] = row
        if len(items) == total:
            return items
    raise ValueError('catalog limit')


async def _resource_row(client, tenant: str, path: str, cache: dict | None = None) -> dict | None:
    """DS storage backends may omit IDs. Check pagination using full paths as identities."""
    if not tenant or len(tenant) > 120 or len(path) > 1024 or any(c in path for c in '\x00?#'):
        raise ValueError('invalid resource')
    parse_references({'taskParams': {'resourceList': [path]}})
    parent = path.rsplit('/', 1)[0] or '/'
    scope = (tenant, parent)
    if cache is not None and scope in cache:
        return cache[scope].get(path)
    entries, ids = {}, set()
    total = None
    for number in range(1, 6):
        response = await client.list_resources(parent, tenant, 'FILE', number, 50)
        if str(response.get('code', 0)) != '0' or response.get('success') is False:
            raise ValueError('invalid response')
        page = response['data']
        rows = page['totalList']
        if not isinstance(rows, list):
            raise ValueError('invalid resource list')
        count, complete, more = metadata(page, number, 50, len(rows))
        if count is None or (total is not None and count != total) or not (complete or more):
            raise ValueError('incomplete resource page')
        total = count
        for row in rows:
            key = row['fullName']
            if not isinstance(key, str) or not key or key in entries:
                raise ValueError('invalid or duplicate path')
            entries[key] = row
            if row.get('id') is not None:
                rid = numeric_code(row['id'])
                if rid in ids:
                    raise ValueError('duplicate id')
                ids.add(rid)
        if complete and len(entries) == total:
            if cache is not None:
                cache[scope] = entries
            return entries.get(path)
    raise ValueError('resource catalog limit')


async def verify_resource(client, tenant: str, binding: ResourceBinding, expected_sha256: str | None = None,
                          *, cache: dict | None = None, evidence: dict | None = None) -> bool:
    if binding.resource_type != 'FILE' or binding.tenant_code not in (None, tenant):
        return False
    row = await _resource_row(client, tenant, binding.path, cache)
    if not row:
        return False
    if (row.get('directory') or row.get('isDirectory') or row.get('type') not in (None, '', 'FILE')
            or row.get('tenantCode') not in (None, '', tenant)):
        return False
    if binding.resource_id and numeric_code(row.get('id')) != binding.resource_id:
        return False
    if evidence is not None:
        evidence.update({field: 'response' if row.get(field) else 'request_scope' for field in ('type', 'tenantCode')})
    if expected_sha256 is not None:
        # Same limited UTF-8 text projection and policy as get_resource_checksum.
        resource = ResourceDeployment(client, SessionLocal, PolicySettings.for_mcp(), '', tenant, binding.path, '')
        resource.validate_target()
        digest = sha256((await resource._content()).encode('utf-8')).hexdigest()
        if digest != expected_sha256.lower():
            return False
        if await _resource_row(client, tenant, binding.path) != row:
            raise ValueError('resource drift')
    return True


async def preflight(client, project: str, name: str, steps: list[dict[str, Any]], tenant: str,
                    worker: str, resources: list[str], parse_sources, parse_projects, *, resource_cache: dict | None = None) -> dict:
    checks = []
    if resource_cache is None:
        resource_cache = {}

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
    bindings: set[ResourceBinding] = {ResourceBinding(p) for p in resources}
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
            bindings.update(refs.bindings)
            if refs.id_only:
                add('resource', 'unverified', '资源引用缺少完整路径')
    except (ValueError, KeyError, TypeError, ToolError, AttributeError):
        raise ToolError('步骤参数、任务名称或 DAG 校验失败，请检查重复节点、未知依赖与环。') from None
    add('dag', 'passed', '步骤和依赖结构已验证')
    sources = {(str(s.task_params['datasource']), s.task_params['type']) for s in parsed if s.task_type == 'SQL'}
    children = {(str(s.task_params['processDefinitionCode']), s.task_params.get('processDefinitionVersion'))
                for s in parsed if s.task_type == 'SUB_PROCESS'}
    paths = {b.path for b in bindings}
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

    async def child(code):
        params = [s.task_params for s in parsed if s.task_type == 'SUB_PROCESS'
                  and str(s.task_params['processDefinitionCode']) == code]
        targets = await _verify_children(client, project, '', params, check_graph=True)
        # Readiness also requires unpinned targets to be online.
        return targets[code]['releaseState'] == 'ONLINE'

    async def resource(path, evidence):
        matches = [b for b in bindings if b.path == path]
        if any(b.resource_type != 'FILE' or b.tenant_code not in (None, tenant) for b in matches):
            return False
        ids = {b.resource_id for b in matches if b.resource_id}
        if len(ids) > 1:
            return False
        return await verify_resource(client, tenant, ResourceBinding(path, next(iter(ids), None)), cache=resource_cache, evidence=evidence)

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
    dependents = [step.task_params for step in parsed if step.task_type == 'DEPENDENT']
    if dependents:
        from app.ds.plugin_contracts import verify_dependents

        async def dependent_bindings():
            await verify_dependents(client, project, '', dependents)
            return True

        await verify('dependents', dependent_bindings)
    for code in sorted({key for key, _ in children}):
        versions = sorted(str(pin or 'current') for key, pin in children if key == code)
        await verify(f'subProcess:{code}@{",".join(versions)}', lambda: child(code))
    for i, path in enumerate(sorted(paths)):
        evidence = {}
        await verify(f'resource:{i+1}', lambda: resource(path, evidence))
        if evidence:
            checks[-1]['evidence'] = evidence
    return dict(readOnly=True, projectCode=project, checks=checks, ready=all(x['status'] == 'passed' for x in checks),
                writePermissionVerified=False, resourceCount=len(paths), dataSourceCount=len(sources))
