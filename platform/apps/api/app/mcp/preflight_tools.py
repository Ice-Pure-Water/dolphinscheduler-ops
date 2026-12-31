"""Read-only checks. Share only trusted catalog methods within a single batch."""
from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.ds.client import DSClientError, DolphinSchedulerClient
from app.ds.resource_refs import ResourceBinding, numeric_code
from app.mcp.preflight import preflight, verify_resource

_READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
_INVALID = (ToolError, ValueError, TypeError, KeyError, AttributeError, DSClientError)


class Binding(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    full_name: str = Field(min_length=1, max_length=1024)
    resource_id: str | int
    expected_sha256: str | None = Field(None, pattern='^[a-fA-F0-9]{64}$')


class ProposedWorkflow(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    workflow_name: str = Field(min_length=1, max_length=200)
    steps: list[dict[str, Any]] = Field(min_length=1, max_length=100)
    tenant_code: str = Field(min_length=1, max_length=120)
    worker_group: str = 'default'
    resource_paths: list[str] = Field(default_factory=list, max_length=20)


class _BatchCatalog:
    """No cross-account cache. Definitions and version history are always read live."""
    _catalogs = frozenset({'discover_capabilities', 'list_projects', 'list_tenants', 'list_worker_groups',
                           'list_data_sources', 'list_environments', 'list_queues'})

    def __init__(self, ds: DolphinSchedulerClient):
        self.ds = ds
        self.cache: dict[tuple, Any] = {}

    async def _lookup(self, name: str, *args):
        key = (name, *args)
        if key not in self.cache:
            self.cache[key] = await getattr(self.ds, name)(*args)
        return self.cache[key]

    def __getattr__(self, name: str):
        if name in self._catalogs:
            return partial(self._lookup, name)
        return getattr(self.ds, name)


def register(server: MCPServer, client: Callable[[], DolphinSchedulerClient], audit: Callable,
             parse_sources: Callable, parse_projects: Callable) -> None:
    @server.tool(annotations=_READ)
    async def dolphinscheduler_validate_resource_bindings(tenant_code: str, bindings: list[Binding]) -> dict[str, Any]:
        """校验 1–20 项 FILE 资源 ID、完整路径、租户和可选 UTF-8 文本摘要。仅返回输入序号和状态。"""
        tenant = tenant_code.strip()
        if not 1 <= len(bindings) <= 20 or not tenant or len(tenant) > 120:
            raise ToolError('租户必填，资源绑定数量为 1–20。')
        ds, items, cache = client(), [], {}
        for index, binding in enumerate(bindings, 1):
            evidence = {}
            try:
                ref = ResourceBinding(binding.full_name, numeric_code(binding.resource_id))
                ok = await verify_resource(ds, tenant, ref, binding.expected_sha256, cache=cache, evidence=evidence)
                state = 'passed' if ok else 'blocked'
            except _INVALID:
                state = 'unverified'
            items.append(dict(index=index, status=state, evidence=evidence, checksumRequested=binding.expected_sha256 is not None))
        verified = all(item['status'] == 'passed' for item in items)
        audit('dolphinscheduler_validate_resource_bindings', 'passed' if verified else 'needs_review')
        return dict(readOnly=True, verified=verified, items=items)

    @server.tool(annotations=_READ)
    async def dolphinscheduler_batch_preflight_workflows(project_code: str, workflows: list[dict[str, Any]]) -> dict[str, Any]:
        """预检同一项目的 1–10 份工作流创建方案。每项含 workflow_name、tenant_code、steps，可选 worker_group 和 resource_paths。"""
        try:
            project = numeric_code(project_code)
        except ValueError:
            raise ToolError('项目编码须为正整数。') from None
        if not 1 <= len(workflows) <= 10:
            raise ToolError('预检工作流数量为 1–10。')
        ds = _BatchCatalog(client())
        resource_cache = {}
        items = []
        for index, entry in enumerate(workflows, 1):
            try:
                spec = ProposedWorkflow.model_validate(entry)
                result = await preflight(ds, project, spec.workflow_name, spec.steps, spec.tenant_code.strip(),
                                         spec.worker_group.strip(), spec.resource_paths, parse_sources, parse_projects,
                                         resource_cache=resource_cache)
                items.append(dict(index=index, **result))
            except ValidationError:
                items.append(dict(index=index, ready=False, error='invalid_workflow_input'))
            except _INVALID:
                items.append(dict(index=index, ready=False, error='preflight_failed'))
        ready = all(item['ready'] for item in items)
        audit('dolphinscheduler_batch_preflight_workflows', 'passed' if ready else 'needs_review')
        return dict(readOnly=True, projectCode=project, writePermissionVerified=False, ready=ready, items=items)
