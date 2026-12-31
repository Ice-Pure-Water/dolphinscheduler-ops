"""Read-only migration checks for explicitly selected DS workflows."""
from collections import Counter
from collections.abc import Callable
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field

from app.ds.client import DSClientError
from app.ds.jobs import request_digest
from app.ds.pagination import collect
from app.ds.restore_plan import restore_plan
from app.mcp.graph_tools import _code, _data
from app.mcp.preflight import preflight
from app.mcp.preflight_tools import _BatchCatalog
from app.mcp.workflow_definition import inspect_definition, portable, remap

_READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
_ERRORS = (ToolError, DSClientError, ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError)


class Migration(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    definition_code: str = Field(pattern=r'^[1-9][0-9]{0,18}$')
    target_name: str = Field(min_length=1, max_length=200)
    tenant_code: str = Field(min_length=1, max_length=120)
    mappings: dict[str, dict[str, Any]] = Field(default_factory=dict)
    expected_source_digest: str | None = Field(None, pattern=r'^[a-f0-9]{64}$')


async def _load(ds, project, codes):
    if not 1 <= len(codes) <= 40 or len(set(codes)) != len(codes):
        raise ValueError
    docs = {}
    for code in codes:
        node = project, _code(code)
        doc = _data(await ds.get_workflow_definition(*node))
        inspect_definition(doc, node)
        docs[code] = doc
    return docs


async def _target_names(ds, target):
    rows = await collect(lambda n: ds.list_workflow_definitions(target, n, 50), key='code',
                         keys=('totalList', 'list', 'processDefinitionList'))
    names = set()
    for row in rows:
        if _code(row.get('projectCode', target)) != target or not isinstance(row['name'], str) or not row['name'].strip():
            raise ValueError
        names.add(row['name'].strip().casefold())
    return names


def register(server: MCPServer, client: Callable, audit: Callable, parse_sources: Callable, parse_projects: Callable):
    @server.tool(annotations=_READ)
    async def dolphinscheduler_get_restore_plan(project_code: str, definition_codes: list[str]) -> dict[str, Any]:
        """按同项目 1–40 个工作流的当前依赖生成恢复批次。只分析显式选择的定义，未选引用列为外部依赖。"""
        tool = 'dolphinscheduler_get_restore_plan'
        try:
            project = _code(project_code)
            docs = await _load(client(), project, definition_codes)
            result = restore_plan(project, list(docs.values()))
        except _ERRORS:
            audit(tool, 'error:unverified')
            raise ToolError('无法核实所选工作流的定义、依赖或版本。请确认编码、可见性和范围。') from None
        audit(tool, 'success' if result['complete'] else 'partial')
        return result

    @server.tool(annotations=_READ)
    async def dolphinscheduler_validate_project_migration(source_project_code: str, target_project_code: str,
                                                         workflows: list[Migration]) -> dict[str, Any]:
        """按显式映射只读核对同一 DS 的 1–10 个工作流、同名冲突和目标执行环境。不提交创建、切换或调度。"""
        tool = 'dolphinscheduler_validate_project_migration'
        try:
            source, target = _code(source_project_code), _code(target_project_code)
            if not 1 <= len(workflows) <= 10:
                raise ValueError
            ds = _BatchCatalog(client())
            docs = await _load(ds, source, [w.definition_code for w in workflows])
            plan = restore_plan(source, list(docs.values()))
            existing = await _target_names(ds, target)
        except _ERRORS:
            audit(tool, 'error:invalid_scope')
            raise ToolError('无法完整读取源定义或目标目录。请核查项目、重复编码、数量及账号权限。') from None
        counts = Counter(w.target_name.strip().casefold() for w in workflows)
        items = []
        for w in workflows:
            code = w.definition_code
            original = docs[code]
            name = w.target_name.strip().casefold()
            item = dict(definitionCode=code, ready=False, sourceDigest=request_digest(original))
            items.append(item)
            if not name or name in existing or counts[name] != 1:
                item['reason'] = 'target_name_conflict'
                continue
            if w.expected_source_digest and w.expected_source_digest != item['sourceDigest']:
                item['reason'] = 'source_changed'
                continue
            try:
                data = remap(original, w.mappings, target, source != target)
                steps, worker, _ = portable(data, inspect_definition(data, (target, code)), w.target_name)
                checked = await preflight(ds, target, w.target_name, [s.model_dump() for s in steps],
                                          w.tenant_code.strip(), worker, [], parse_sources, parse_projects)
                item.update(ready=checked['ready'], checks=checked['checks'], targetDigest=request_digest(data))
            except _ERRORS:
                item['reason'] = 'unverified_mapping_or_contract'
        ready = plan['complete'] and all(item['ready'] for item in items)
        audit(tool, 'success' if ready else 'needs_review')
        return dict(readOnly=True, ready=ready, items=items, sourcePlan=plan, targetProjectCode=target,
                    writePermissionVerified=False, scriptReferencesVerified=False)
