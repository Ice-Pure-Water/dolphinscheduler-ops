"""Read-only, exact-key operation evidence. Never replay or settle a write."""
from __future__ import annotations

from collections.abc import Callable
from hashlib import sha256
import json
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import StrictInt
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.database import SessionLocal
from app.ds.client import DSClientError, DolphinSchedulerClient
from app.ds.deployment import pages
from app.ds.jobs import operation_scope, request_digest
from app.ds.policy import PolicySettings
from app.ds.resource_refs import numeric_code
from app.ds.resources import ResourceDeployment
from app.mcp.instance_tools import _instance, _issues
from app.models import AgentJob, AuditEvent, ToolCall

_READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
_START = {'start_workflow', 'start_workflow_task', 'backfill_workflow'}
_STATES = {'ONLINE', 'OFFLINE'}


def _load(ds, key: str):
    if not 16 <= len(key) <= 128:
        raise ToolError('幂等键长度须为 16–128 字符。')
    with SessionLocal() as session:
        job = session.scalar(select(AgentJob).where(AgentJob.provider_id == 'mcp', AgentJob.idempotency_key == key))
        event = session.get(AuditEvent, job.id) if job else None
        if not event or event.action != 'operation_scope_v1' or event.object_id != job.id:
            return None
        marker = json.loads(event.detail)
        if marker.get('scope') != operation_scope(job.id, ds.base_url, ds._token):
            return None
        calls = session.scalars(select(ToolCall).where(ToolCall.job_id == job.id)
                                .order_by(ToolCall.started_at.desc(), ToolCall.id.desc()).limit(21)).all()
        # Do not surface stored requests, user keys, resource paths, error text or baseline fields.
        summary = dict(jobId=job.id, kind=job.kind, localStatus=job.status, stage=job.stage,
                       revision=job.revision, updatedAt=job.updated_at.isoformat(),
                       projectCode=job.project_code or None, definitionCode=job.workflow_code or None,
                       instanceId=job.ds_instance_id or None, callsTruncated=len(calls) > 20,
                       calls=[dict(operationId=c.operation_id, outcome=c.outcome) for c in calls[:20]])
        if calls and calls[0].operation_id in {'startProcessInstance', 'execute_1'} and calls[0].ds_object_id:
            field = 'triggerCode' if calls[0].operation_id == 'startProcessInstance' else 'instanceId'
            summary[field] = numeric_code(calls[0].ds_object_id)
        return summary, marker


def _observation(status: str, **evidence) -> dict:
    return dict(observation=status, evidence=evidence)


async def _trigger(ds, op, expected_count):
    trigger = op.get('triggerCode')
    if not trigger:
        return _observation('trigger_unknown')
    if op['kind'] == 'backfill_workflow' and expected_count is None:
        return _observation('expected_count_required')
    project, code = numeric_code(op['projectCode']), numeric_code(op['definitionCode'])
    data = (await ds.list_instances_by_trigger(project, trigger))['data']
    rows = data
    if isinstance(data, dict):
        rows = data.get('totalList', data.get('list', data.get('processInstanceList')))
        if (str(data.get('triggerCode', trigger)) != trigger or str(data.get('projectCode', project)) != project
                or str(data.get('processDefinitionCode', code)) != code or data.get('hasMore')
                or data.get('complete') is False or data.get('total', data.get('totalCount', len(rows))) != len(rows)):
            return _observation('incomplete_trigger')
    if rows is None or rows == []:
        return _observation('pending')
    if not isinstance(rows, list) or len(rows) > 50:
        return _observation('incomplete_trigger')
    items = []
    for row in rows:
        if str(row.get('triggerCode', trigger)) != trigger:
            return _observation('identity_mismatch')
        item = _instance(row, project, code)
        if _issues(item) or (op['instanceId'] and item['instanceId'] != op['instanceId']):
            return _observation('unverified_instance')
        items.append(item)
    count = expected_count if op['kind'] == 'backfill_workflow' else 1
    if (len(items) != len({item['instanceId'] for item in items}) or len(items) != count
            or len({item['workflowVersion'] for item in items}) != 1):
        return _observation('incomplete_or_ambiguous_trigger')
    return _observation('instances_observed', instances=items)


async def _resource(ds, op, marker, tenant, path):
    if not marker.get('resource') or not tenant or not path:
        return _observation('resource_binding_required')
    if marker['resource'] != request_digest([tenant, path]):
        return _observation('identity_mismatch')
    policy = PolicySettings.for_mcp()
    resource = ResourceDeployment(ds, SessionLocal, policy, op['projectCode'], tenant, path, '')
    if marker.get('directory'):
        from app.mcp.resource_tools import _directory
        prefixes = policy.allowed_resource_prefixes
        if prefixes and not any(path.startswith(prefix.rstrip('/') + '/') for prefix in prefixes):
            return _observation('unverified')
        identity = await _directory(resource, path.rsplit('/', 1)[0] or '/', path)
        return _observation('directory_present', resourceId=identity) if identity else _observation('not_visible')
    parent, _ = resource.validate_target()
    row = await resource._find(parent)
    if not row:
        return _observation('not_visible')
    identity = numeric_code(row.get('id'))
    if not marker.get('contentDigest'):
        return _observation('resource_present', resourceId=identity)
    digest = sha256((await resource._content()).encode()).hexdigest()
    after = await resource._find(parent)
    if not after or any(after.get(k) != row.get(k) for k in ('id', 'updateTime', 'size')):
        return _observation('resource_changed_during_read')
    return _observation('content_matches' if digest == marker['contentDigest'] else 'content_differs',
                        resourceId=identity)


async def _observe(ds, op, marker, tenant, path, count):
    kind = op['kind']
    if not op['projectCode']:
        return _observation('target_unknown')
    project = numeric_code(op['projectCode'])
    if kind == 'project_create':
        rows = await pages(lambda n: ds.list_projects(n, 100), 'code')
        return _observation('project_visible' if any(str(row['code']) == project for row in rows) else 'not_visible')
    if kind == 'resource_write':
        return await _resource(ds, op, marker, tenant, path)
    if not op['definitionCode'] or kind == 'workflow_preview':
        return _observation('no_remote_target')
    code = numeric_code(op['definitionCode'])
    if kind in _START:
        return await _trigger(ds, op, count)
    if kind == 'instance_action':
        if not op['instanceId']:
            return _observation('instance_unknown')
        iid = numeric_code(op['instanceId'])
        row = (await ds.get_workflow_instance(project, code, iid))['data']
        item = _instance(row, project, code, identity=iid)
        return _observation('unverified_instance' if _issues(item) else 'instance_observed', instance=item)
    if kind == 'delete_workflow_offline':
        rows = await pages(lambda n: ds.list_workflow_definitions(project, n, 100), 'code')
        return _observation('definition_present' if any(str(r['code']) == code for r in rows) else 'not_visible')
    root = (await ds.get_workflow_definition(project, code))['data']['processDefinition']
    if str(root['code']) != code or str(root['projectCode']) != project or root['releaseState'] not in _STATES:
        return _observation('identity_mismatch')
    evidence = dict(version=numeric_code(root['version']), releaseState=root['releaseState'])
    if kind == 'set_schedule_state':
        identity = numeric_code(root['id'])
        rows = await pages(lambda n: ds.list_schedules(project, identity, n, 100, code), 'id')
        if len(rows) != 1:
            return _observation('schedule_not_unique')
        row = rows[0]
        if (str(row.get('projectCode', project)) != project or str(row['processDefinitionCode']) != code
                or str(row.get('processDefinitionId', identity)) != identity or row['releaseState'] not in _STATES):
            return _observation('identity_mismatch')
        evidence.update(scheduleId=numeric_code(row['id']), scheduleState=row['releaseState'],
                        scheduleStateMatches=marker.get('scheduleState') == row['releaseState'])
    if kind in ('release_workflow', 'offline_workflow'):
        evidence['releaseStateMatches'] = root['releaseState'] == ('ONLINE' if kind == 'release_workflow' else 'OFFLINE')
    if kind == 'rollback_workflow_version':
        evidence['versionMatches'] = evidence['version'] == numeric_code(marker['targetVersion'])
    return _observation('definition_observed', **evidence)


def register(server: MCPServer, client: Callable[[], DolphinSchedulerClient], audit: Callable) -> None:
    async def run(key: str, reconcile: bool, tenant='', path='', count=None) -> dict[str, Any]:
        tool = 'dolphinscheduler_' + ('reconcile_operation' if reconcile else 'get_operation_status')
        result = dict(readOnly=True, retryAllowed=False, operationSuccessVerified=False,
                      observation='unverified', scopeVerified=False)
        try:
            ds = client()
            found = _load(ds, key)
            if found:
                op, marker = found
                result.update(scopeVerified=True, operation=op, observation='local_only')
                if reconcile:
                    result.update(await _observe(ds, op, marker, tenant, path, count))
        except (DSClientError, ToolError, SQLAlchemyError, KeyError, AttributeError, ValueError, TypeError):
            result['observation'] = 'unverified'
        audit(tool, result['observation'])
        return result

    @server.tool(annotations=_READ)
    async def dolphinscheduler_get_operation_status(idempotency_key: str) -> dict[str, Any]:
        """按原幂等键查询同一 DS 地址和 Token 下的本地作业状态。无匹配、历史无绑定或凭据轮换均返回未核实，禁止据此重发。"""
        return await run(idempotency_key, False)

    @server.tool(annotations=_READ)
    async def dolphinscheduler_reconcile_operation(
        idempotency_key: str, tenant_code: str = '', full_name: str = '', expected_count: StrictInt | None = None,
    ) -> dict[str, Any]:
        """按原幂等键只读回查当前 DS 状态。资源需原租户及路径，补数需预期实例数。只提供证据，不更改作业、不重试、不认定原操作成功。"""
        if expected_count is not None and not 1 <= expected_count <= 50:
            raise ToolError('预期实例数须为 1–50。')
        return await run(idempotency_key, True, tenant_code, full_name, expected_count)
