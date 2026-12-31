"""Bounded local operation evidence and aggregate service diagnostics."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
import json
import re
from typing import Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import StrictInt
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError

from app.database import SessionLocal
from app.ds.client import DSClientError
from app.ds.jobs import operation_scope
from app.ds.resource_refs import numeric_code
from app.ds.validators import names
from app.mcp.version_info import version_info
from app.models import AgentJob, AuditEvent

_READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
_Status = Literal['queued', 'planning', 'executing', 'reconcile_required', 'succeeded', 'failed', 'cancelled']


def _iso(stamp: datetime) -> str:
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return stamp.astimezone(UTC).isoformat()


def _own_history(ds, start, end, project, workflow, status, limit):
    query = (select(AgentJob.id, AgentJob.kind, AgentJob.status, AgentJob.stage, AgentJob.revision,
                    AgentJob.created_at, AgentJob.updated_at, AgentJob.project_code, AgentJob.workflow_code,
                    AuditEvent.detail)
             .join(AuditEvent, AgentJob.id == AuditEvent.id)
             .where(AgentJob.provider_id == 'mcp', AuditEvent.object_type == 'agent_job',
                    AuditEvent.action == 'operation_scope_v1', AuditEvent.object_id == AgentJob.id,
                    AgentJob.created_at >= start, AgentJob.created_at < end))
    if project:
        query = query.where(AgentJob.project_code == project)
    if workflow:
        query = query.where(AgentJob.workflow_code == workflow)
    if status:
        query = query.where(AgentJob.status == status)
    items = []
    with SessionLocal() as session:
        for idx, row in enumerate(session.execute(query.order_by(AgentJob.created_at.desc(), AgentJob.id.desc()).limit(2001))):
            if idx >= 2000:
                return items, False
            try:
                marker = json.loads(row.detail)
                if marker.get('scope') != operation_scope(row.id, ds.base_url, ds._token):
                    continue
            except (ValueError, TypeError, AttributeError):
                continue
            if len(items) >= limit:
                return items, False
            items.append(dict(jobId=row.id, kind=row.kind, localStatus=row.status, stage=row.stage,
                              projectCode=row.project_code, definitionCode=row.workflow_code,
                              revision=row.revision, createdAt=_iso(row.created_at), updatedAt=_iso(row.updated_at)))
    return items, True


def _database():
    with SessionLocal() as session:
        session.execute(select(AgentJob.id).limit(1)).first()
        session.execute(select(AuditEvent.id).limit(1)).first()
        result = dict(readable=True, engine=session.get_bind().dialect.name)
        if result['engine'] == 'sqlite':
            result['allocatedBytes'] = (session.scalar(text('PRAGMA page_size')) *
                                        session.scalar(text('PRAGMA page_count')))
        return result


def register(server: MCPServer, client: Callable, audit: Callable) -> None:
    @server.tool(annotations=_READ)
    async def dolphinscheduler_get_operation_history(
        start_utc: str, end_utc: str, project_code: str | None = None, definition_code: str | None = None,
        status: _Status | None = None, limit: StrictInt = 20,
    ) -> dict[str, Any]:
        """按作业创建时间读取同一 DS 地址与账号的本地操作，UTC 左闭右开，最长 31 天。无幂等键、原始参数及脚本。"""
        try:
            begin, end = (datetime.fromisoformat(t) for t in (start_utc, end_utc))
            if (begin.utcoffset() != timedelta(0) or end.utcoffset() != timedelta(0)
                    or not timedelta(0) < end - begin <= timedelta(days=31) or not 1 <= limit <= 100):
                raise ValueError
            if project_code is not None:
                project_code = numeric_code(project_code)
            if definition_code is not None:
                if not project_code:
                    raise ValueError
                definition_code = numeric_code(definition_code)
            items, complete = _own_history(client(), begin, end, project_code, definition_code, status, limit)
        except (ValueError, OverflowError, SQLAlchemyError):
            raise ToolError('请核对 UTC 窗口、目标、1–100 条上限与本地作业存储。') from None
        audit('dolphinscheduler_get_operation_history', 'success' if complete else 'partial')
        return dict(items=items, complete=complete, readOnly=True, scope='local_scoped_jobs',
                    includesLegacyJobs=False, remoteStateVerified=False, narrowWindow=not complete)

    @server.tool(annotations=_READ)
    async def dolphinscheduler_get_mcp_health_report(check_ds: bool = False) -> dict[str, Any]:
        """汇总进程、Git、工具、审计存储和限额。check_ds=true 时仅请求 DS 版本和一条可见项目，不返回项目内容。"""
        version = await asyncio.to_thread(version_info, 1)
        checks = []
        if version['restartNeeded'] is not False:
            checks.append('restart_needed' if version['restartNeeded'] else 'git_unverified')
        tools = await server.list_tools()
        readers = sum(bool(t.annotations and t.annotations.read_only_hint) for t in tools)
        writers = sum(bool(t.annotations and t.annotations.destructive_hint) for t in tools)
        if not tools or any(not t.annotations or bool(t.annotations.read_only_hint) == bool(t.annotations.destructive_hint)
                            for t in tools) or len({t.name for t in tools}) != len(tools):
            checks.append('invalid_tool_inventory')
        try:
            store = _database()
        except SQLAlchemyError:
            store = dict(readable=False)
            checks.append('storage_unavailable')
        remote = dict(status='not_checked')
        try:
            ds = client()
            remote['budget'] = ds.request_budget()
            if check_ds:
                document = await ds.discover_capabilities()
                if document.get('version') != '3.2.0':
                    raise ValueError
                payload = await ds.list_projects(1, 1)
                page = payload['data']
                rows = page['totalList']
                from app.ds.pagination import metadata
                total, complete, more = metadata(page, 1, 1, len(rows))
                if not isinstance(rows, list) or total is None or not (complete or more):
                    raise ValueError
                if rows:
                    numeric_code(rows[0].get('code', rows[0].get('projectCode')))
                remote.update(status='reachable', version='3.2.0', budget=ds.request_budget())
        except (ToolError, DSClientError, TypeError, KeyError, ValueError, AttributeError) as exc:
            remote['status'] = 'unverified'
            if isinstance(exc, DSClientError) and re.fullmatch('[a-z_]{1,50}', exc.code):
                remote['errorCode'] = exc.code
            if check_ds:
                checks.append('ds_unverified')
        samples = server.tool_metrics() if hasattr(server, 'tool_metrics') else {}
        result = dict(healthy=not checks, issues=checks, version=version, storage=store,
                      tools=dict(total=len(tools), readOnly=readers, destructive=writers),
                      observations=dict(calls=sum(x['calls'] for x in samples.values()),
                                        failures=sum(x['failures'] for x in samples.values())),
                      validatorsRegistered=len(names()), ds=remote, dsChecked=check_ds,
                      writePermissionVerified=False, businessResultVerified=False)
        if store['readable']:
            audit('dolphinscheduler_get_mcp_health_report', 'success' if not checks else 'unverified')
        return result
