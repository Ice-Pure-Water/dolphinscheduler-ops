"""Named DS workflow tools. No script, parameter or free text enters returned projections."""
from __future__ import annotations

import hmac
import re
import time
from collections import OrderedDict
from datetime import UTC, datetime
from secrets import token_bytes, token_hex
from threading import Lock
from typing import Any, Callable

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import StrictBool

from app.database import ensure_schema, SessionLocal, engine
from app.ds.client import DSClientError, DolphinSchedulerClient
from app.ds.deployment import Deployment, pages
from app.ds.jobs import request_digest
from app.mcp import graph_tools as graph
from app.mcp.search_cursor import SearchCursors, scan_pages
from app.mcp.workflow_definition import inspect_definition, portable, snapshot, unpack

_PREVIEW_KEY = token_bytes(32)
_READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
_INVALID = (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError, ToolError)


class _Snapshots:
    """Only redacted structures are cached, never source payloads or connection settings."""
    def __init__(self):
        self.entries = OrderedDict()
        self.lock = Lock()

    def baseline(self, scope, node, identity):
        with self.lock:
            expires, owner, target, old, fields = self.entries[identity]
            if expires <= time.monotonic() or owner != scope or target != node:
                raise ValueError
            return old, fields

    def access(self, scope, node, current, previous, fields):
        with self.lock:
            now = time.monotonic()
            while self.entries and next(iter(self.entries.values()))[0] <= now:
                self.entries.popitem(last=False)
            result = dict(snapshot=current, capturedAt=datetime.now(UTC).isoformat(), ttlSeconds=3600)
            if previous:
                _, owner, target, old, _ = self.entries[previous]
                if owner != scope or target != node:
                    raise ValueError

                def indexed(item, key):
                    rows = item[key]
                    return {(row['code'] if key == 'tasks' else (row['preTaskCode'], row['postTaskCode'])):
                            {'digest': row['digest']} for row in rows}

                result['comparison'] = dict(fromVersion=old['version'], toVersion=current['version'],
                    metadataChanged=old['metadataDigest'] != current['metadataDigest'],
                    **{k: graph._diff(indexed(old, k), indexed(current, k)) for k in ('tasks', 'relations')})
            identity = token_hex(16)
            self.entries[identity] = (now + 3600, scope, node, current, fields)
            if len(self.entries) > 64:
                self.entries.popitem(last=False)
            return dict(result, snapshotId=identity)


def _fingerprints(data, node):
    root, _, _, _ = inspect_definition(data, node)
    tasks, edges = graph._structure(graph._definition(data, node), node)
    def hashed(row):
        return {k: request_digest(v) for k, v in row.items()}
    return (hashed({k: root[k] for k in graph._META if k in root}),
            {k: hashed(v) for k, v in tasks.items()}, {k: hashed(v) for k, v in edges.items()})


def _scope(ds):
    # Equality only; this value is never returned to the client or persisted.
    if not ds.base_url or not ds._token:
        raise ValueError
    return request_digest([ds.base_url, ds._token])


def _node(project, code):
    return graph._code(project), graph._code(code)


async def _read(ds, node):
    return graph._data(await ds.get_workflow_definition(*node))


def _support(data, node):
    inspected = inspect_definition(data, node)
    try:
        portable(data, inspected, inspected[0]['name'])
    except _INVALID:
        return False
    return True


async def _page(fetch, limit, identity):
    result, seen, total = [], set(), None
    for number in range(1, limit + 1):
        rows, count = graph._page(await fetch(number), number)
        if count is None or (number > 1 and count != total) or len(rows) != min(50, count - len(result)):
            raise ValueError
        total = count
        for row in rows:
            code = identity(row)
            if code in seen:
                raise ValueError
            seen.add(code)
            result.append(row)
        if len(result) == total:
            return result, True
    return result, False


def _state(value):
    if value not in ('ONLINE', 'OFFLINE'):
        raise ValueError
    return value


async def _history(ds, node, limit):
    if not 1 <= limit <= 10:
        raise ValueError
    rows, complete = await _page(lambda n: ds.list_workflow_versions(*node, n, 50), limit,
                                 lambda row: graph._version(row['version']))
    rows.sort(key=lambda r: int(r['version']), reverse=True)
    result = []
    for index, row in enumerate(rows):
        if _node(row.get('projectCode', node[0]), row['code']) != node:
            raise ValueError
        version = graph._version(row['version'])
        entry = dict(version=version, changedFields=None)
        if index + 1 < len(rows) and int(rows[index + 1]['version']) == version - 1:
            prior = rows[index + 1]
            common = [key for key in graph._META if key in prior and key in row]
            entry.update(comparedFields=common, changedFields=[k for k in common if row[k] != prior[k]])
        if row.get('releaseState') is not None:
            entry['releaseState'] = _state(row['releaseState'])
        for key in ('operator', 'operatorId'):
            if str(row.get(key, '')).isdecimal():
                entry['operatorId'] = graph._code(row[key], zero=True)
                break
        for key in ('operateTime', 'updateTime', 'createTime'):
            if isinstance(row.get(key), str):
                try:
                    entry[key] = datetime.fromisoformat(row[key]).isoformat()
                except ValueError:
                    pass
        result.append(entry)
    return dict(**graph._node(node), items=result, complete=complete, metadataOnly=True)


# Conservative static hints. Strip literals and comments and hash identifiers; never return SQL.
_SQL = re.compile(r'\b(insert\s+(?:into|overwrite)(?:\s+table)?|update|from|join)\s+'
                  r'([A-Za-z_]\w*(?:\.[A-Za-z_]\w*){0,2})(?=\s|;|,|\)|$)', re.I | re.ASCII)


def _tables(tasks):
    evidence, unknown = [], []
    for code, task in tasks.items():
        if task['taskType'] != 'SQL':
            continue
        params = unpack(task['taskParams'])
        sql = params.get('sql')
        source = params.get('datasource')
        if (not isinstance(sql, str) or len(sql) > 65536 or type(source) is not int or source <= 0 or
                re.search(r'''['"`$#]|--|/\*|\b(?:with|delete|merge|create|truncate|drop|alter)\b''', sql, re.I)):
            unknown.append(code)
            continue
        signals = [{'taskCode': code, 'direction': 'read' if verb.lower() in ('from', 'join') else 'write',
                    'tableDigest': request_digest([source, table])} for verb, table in _SQL.findall(sql)]
        if not signals:
            unknown.append(code)
        evidence.extend(signals)
        if len(evidence) > 500:
            return evidence[:500], unknown, True
    return evidence, unknown, False


async def _import(ds, project, name, data, confirm, expected, key):
    target = graph._code(project)
    root = data['processDefinition']
    node = _node(root['projectCode'], root['code'])
    steps, worker, options = portable(data, inspect_definition(data, node), name)
    # No implicit remapping of account-scoped data sources, environments or subprocess codes.
    if node[0] != target:
        raise ValueError
    summary = snapshot(data, node)
    # Bind confirmation to this server process and the preview's exact source and target.
    binding = request_digest(['ds-create-v1', _scope(ds), target, name, summary['definitionDigest']])
    digest = hmac.digest(_PREVIEW_KEY, binding.encode(), 'sha256').hex()
    if confirm and (not hmac.compare_digest(expected, digest) or key.strip() != key or not 16 <= len(key) <= 128):
        raise ValueError
    catalog = await pages(lambda n: ds.list_workflow_definitions(target, n, 100), 'code')
    for row in catalog:
        if (graph._code(row.get('projectCode', target)) != target or not isinstance(row.get('name'), str)
                or not row['name'].strip() or row['name'].strip().casefold() == name.casefold()):
            raise ValueError
    plan = dict(projectCode=target, targetNameDigest=request_digest(name), planDigest=digest,
                source=summary, releaseState='OFFLINE', preview=not confirm, created=False)
    if not confirm:
        return plan
    ensure_schema(engine)
    deployment = Deployment(ds, SessionLocal, 'create_workflow_offline', target, '', name, '', key)
    try:
        created = await deployment.create(steps, worker, **options)
        if created.get('created') is not True or created.get('verified') is not True or created['releaseState'] != 'OFFLINE':
            raise ValueError
        return dict(plan, definitionCode=graph._code(created['definitionCode']), version=graph._version(created['version']),
                    created=True, verified=True)
    except Exception:
        deployment.finish(False)
        raise


def register(server: MCPServer, client: Callable[[], DolphinSchedulerClient], audit: Callable[[str, str], None]) -> None:
    cache = _Snapshots()
    cursors = SearchCursors()

    async def run(name, execute):
        tool = 'dolphinscheduler_' + name
        try:
            result = await execute()
        except Exception:
            audit(tool, 'error:unverified')
            if name == 'import_workflow_definition':
                raise ToolError('导入未核实。请检查同名对象、字段支持、预览摘要和创建回执，禁止盲目重发。') from None
            raise ToolError('无法核实工作流身份、定义结构、快照范围或分页，未返回原始内容。') from None
        if result.get('valid') is False:
            audit(tool, 'invalid')
        elif result.get('preview'):
            audit(tool, 'preview')
        else:
            audit(tool, 'partial' if result.get('complete') is False else 'success')
        return result

    @server.tool(annotations=_READ)
    async def dolphinscheduler_snapshot_workflow(project_code: str, definition_code: str,
                                                previous_snapshot_id: str = '') -> dict[str, Any]:
        """保存当前定义的脱敏结构与摘要，可与同账号同对象的缓存快照比较。进程内保留一小时，最多 64 份。"""
        async def execute():
            ds, node = client(), _node(project_code, definition_code)
            data = await _read(ds, node)
            return cache.access(_scope(ds), node, snapshot(data, node), previous_snapshot_id,
                                _fingerprints(data, node))
        return await run('snapshot_workflow', execute)

    @server.tool(annotations=_READ)
    async def dolphinscheduler_get_deployment_diff(
        project_code: str, definition_code: str, snapshot_id: str, expected_version: int | None = None,
        expected_digest: str | None = None,
    ) -> dict[str, Any]:
        """对照同一账号、项目和工作流的部署前快照，回读当前版本并列出变化字段，不返回原文或参数。"""
        async def execute():
            ds, node = client(), _node(project_code, definition_code)
            before, (old, tasks, edges) = cache.baseline(_scope(ds), node, snapshot_id)
            if expected_digest is not None and not re.fullmatch('[a-f0-9]{64}', expected_digest):
                raise ValueError
            payload = await _read(ds, node)
            after = snapshot(payload, node)
            new, now_tasks, now_edges = _fingerprints(payload, node)
            matches = []
            if expected_version is not None:
                matches.append(after['version'] == graph._version(expected_version))
            if expected_digest is not None:
                matches.append(after['definitionDigest'] == expected_digest)
            return dict(**graph._node(node), beforeVersion=before['version'], afterVersion=after['version'],
                        beforeState=before['releaseState'], afterState=after['releaseState'],
                        definitionChanged=before['definitionDigest'] != after['definitionDigest'],
                        afterDigest=after['definitionDigest'], expectationMatched=all(matches) if matches else None,
                        metadata=sorted(k for k in old.keys() | new.keys() if old.get(k) != new.get(k)),
                        tasks=graph._diff(tasks, now_tasks), relations=graph._diff(edges, now_edges),
                        scope='只比较同一工作流的定义、任务及关系。调度、资源文件内容和业务产出需另行核验。')
        return await run('get_deployment_diff', execute)

    @server.tool(annotations=_READ)
    async def dolphinscheduler_export_workflow_definition(project_code: str, definition_code: str) -> dict[str, Any]:
        """导出不可执行的脱敏 DAG 和内容摘要。导入须由可信调用方另交完整定义，不能从摘要还原。"""
        async def execute():
            node = _node(project_code, definition_code)
            data = await _read(client(), node)
            return dict(snapshot=snapshot(data, node), createCompatible=_support(data, node),
                        requiredInput=['processDefinition', 'taskDefinitionList', 'processTaskRelationList'])
        return await run('export_workflow_definition', execute)

    @server.tool(annotations=_READ)
    async def dolphinscheduler_validate_workflow_definition(definition: dict[str, Any], expected_digest: str = '') -> dict[str, Any]:
        """离线校验 DS 定义身份、任务、关系、DAG 和新建契约。可核对导出摘要，不验证账号授权或执行环境。"""
        async def execute():
            try:
                root = definition['processDefinition']
                node = _node(root['projectCode'], root['code'])
                summary = snapshot(definition, node)
                matches = expected_digest == summary['definitionDigest'] if expected_digest else None
                compatible = _support(definition, node)
                return dict(valid=compatible and matches is not False, structuralValid=True,
                            digestMatches=matches, createCompatible=compatible, snapshot=summary)
            except _INVALID:
                return dict(valid=False, structuralValid=False, createCompatible=False)
        return await run('validate_workflow_definition', execute)

    @server.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
    async def dolphinscheduler_import_workflow_definition(
        project_code: str, workflow_name: str, definition: dict[str, Any], confirm: StrictBool = False,
        expected_digest: str = '', idempotency_key: str = '',
    ) -> dict[str, Any]:
        """预览同项目完整定义导入。明确确认时提交原定义、confirm=true、预览 planDigest 及幂等键。只建全新 OFFLINE，不覆盖、发布或恢复调度。"""
        return await run('import_workflow_definition', lambda: _import(
            client(), project_code, workflow_name, definition, confirm, expected_digest, idempotency_key))

    @server.tool(annotations=_READ)
    async def dolphinscheduler_search_workflows(project_codes: list[str], query: str = '', release_state: str = '',
                                               max_pages: int = 2, cursor: str = '') -> dict[str, Any]:
        """按名称子串、精确编码或发布状态搜索指定的 1–5 个项目。返回编码及名称摘要，每项目每次最多 5 页，单项目可用 nextCursor 续读。"""
        async def execute():
            ds = client()
            if not 1 <= len(project_codes) <= 5 or not 1 <= max_pages <= 5 or len(query) > 200:
                raise ValueError
            if release_state:
                _state(release_state)
            if cursor and len(project_codes) != 1:
                raise ValueError
            items, partial, next_cursor, invalid = [], [], None, False
            for project in dict.fromkeys(map(graph._code, project_codes)):
                try:
                    scope = request_digest([_scope(ds), project, query, release_state])
                    scan = cursors.resume(scope, cursor)
                    rows, complete = await scan_pages(ds, project, max_pages, scan)
                    found = []
                    for row in rows:
                        node = _node(row.get('projectCode', project), row['code'])
                        name, state = row['name'], _state(row['releaseState'])
                        if node[0] != project or not isinstance(name, str) or not name.strip():
                            raise ValueError
                        if (not release_state or release_state == state) and (
                                query == node[1] or query.casefold() in name.casefold()):
                            found.append(dict(**graph._node(node), version=graph._version(row['version']),
                                              releaseState=state, nameDigest=request_digest(name)))
                    items.extend(found)
                    if not complete:
                        partial.append(project)
                        if len(project_codes) == 1 and len(scan.seen) < 10000:
                            next_cursor = cursors.save(scan)
                except (*_INVALID, DSClientError):
                    if cursor:
                        raise ToolError('续查未核实，请丢弃前页并重查。') from None
                    invalid = True
                    partial.append(project)
            return dict(items=items, incompleteProjects=partial, complete=not partial,
                        nextCursor=next_cursor, restartRequired=invalid or bool(partial and not next_cursor))
        return await run('search_workflows', execute)

    @server.tool(annotations=_READ)
    async def dolphinscheduler_batch_get_workflow_summary(project_code: str, definition_codes: list[str]) -> dict[str, Any]:
        """批量核实同项目 1–20 个工作流的版本、任务数、关系数、状态与摘要。单项无法读取时保留其他结果。"""
        async def execute():
            if not 1 <= len(definition_codes) <= 20 or len(set(definition_codes)) != len(definition_codes):
                raise ValueError
            ds, items = client(), []
            for node in [_node(project_code, code) for code in definition_codes]:
                try:
                    current = snapshot(await _read(ds, node), node)
                    items.append(dict(**graph._node(node), taskCount=len(current['tasks']),
                                      relationCount=len(current['relations']), version=current['version'],
                                      releaseState=current['releaseState'], definitionDigest=current['definitionDigest']))
                except (*_INVALID, DSClientError):
                    items.append(dict(**graph._node(node), error='unverified'))
            return dict(items=items, complete=not any('error' in item for item in items))
        return await run('batch_get_workflow_summary', execute)

    @server.tool(annotations=_READ)
    async def dolphinscheduler_get_workflow_change_history(project_code: str, definition_code: str,
                                                         max_pages: int = 2) -> dict[str, Any]:
        """分页核实工作流版本历史，返回相邻版本共有元数据的变化字段、时间与可用操作者编码，不切换版本。"""
        return await run('get_workflow_change_history', lambda: _history(
            client(), _node(project_code, definition_code), max_pages))

    @server.tool(annotations=_READ)
    async def dolphinscheduler_get_workflow_lineage(project_code: str, definition_code: str,
                                                 additional_project_codes: list[str] | None = None,
                                                 max_depth: int = 5, max_workflows: int = 20) -> dict[str, Any]:
        """组合静态工作流引用、目标任务 DAG 和 SQL 表读写摘要线索。仅识别简单 SQL，不能证明完整血缘。"""
        async def execute():
            ds, node = client(), _node(project_code, definition_code)
            extra = additional_project_codes or []
            if len(extra) > 4 or not 1 <= max_depth <= 10 or not 1 <= max_workflows <= 40:
                raise ValueError
            projects = list(dict.fromkeys([node[0], *map(graph._code, extra)]))
            impact = await graph._impact(ds, node, projects, max_depth, max_workflows)
            data = await _read(ds, node)
            current = snapshot(data, node)
            if current['version'] != impact['target']['version']:
                raise ValueError
            signals, unknown, limited = _tables(graph._definition(data, node)[2])
            return dict(workflowImpact=impact, targetTasks=current['tasks'], sqlSignals=signals,
                        unparsedSqlTasks=unknown, sqlTruncated=limited, complete=False, staticOnly=True)
        return await run('get_workflow_lineage', execute)
