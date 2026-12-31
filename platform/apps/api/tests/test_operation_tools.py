import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from mcp.server import MCPServer
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.ds.client import DSClientError
from app.ds.jobs import create_job, record_tool_call
from app.mcp import operation_tools
from app.models import AgentJob, AuditEvent, ToolCall

KEY = 'private-idempotency-key-only'
URL = 'https://example.invalid'
TOKEN = 'test-only-no-credentials'


@pytest.fixture
def ops(monkeypatch):
    engine = create_engine('sqlite:///:memory:')
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(operation_tools, 'SessionLocal', sessions)
    monkeypatch.setenv('DS_API_URL', URL + '/')
    monkeypatch.setenv('DS_ACCESS_TOKEN', TOKEN)
    monkeypatch.delenv('DS_ALLOWED_RESOURCE_PREFIXES', raising=False)
    ds = AsyncMock(base_url=URL, _token=TOKEN)
    ds.get_workflow_definition.return_value = {'data': {'processDefinition': {
        'id': 8, 'code': 42, 'projectCode': 12, 'version': 2, 'releaseState': 'ONLINE', 'name': 'private-script'}}}
    ds.list_instances_by_trigger.return_value = {'data': [dict(id=77, processDefinitionCode=42,
        processDefinitionVersion=2, triggerCode=55, state='SUCCESS', host='private-script')]}
    server = MCPServer('local')
    events = []
    operation_tools.register(server, lambda: ds, lambda *args: events.append(args))

    def seed(kind, operation='releaseProcessDefinition', target='42', **request):
        with sessions() as db:
            job, _ = create_job(db, kind=kind, idempotency_key=KEY, request=request, provider_id='mcp',
                                project_code='12', workflow_code='42')
            job.status = 'reconcile_required'
            record_tool_call(db, job_id=job.id, tool_name=kind, operation_id=operation,
                             request={}, outcome='reconcile_required', error_code='private-script', ds_object_id=target)
            db.commit()

    def call(tool='reconcile_operation', key=KEY, **params):
        response = asyncio.run(server.call_tool('dolphinscheduler_' + tool, dict(idempotency_key=key, **params)))
        result = json.loads(response.content[0].text)
        assert result['readOnly'] and not result['retryAllowed'] and not result['operationSuccessVerified']
        for secret in (TOKEN, KEY, URL, 'private-script'):
            assert secret not in str((result, events))
        return result

    yield seed, call, ds, sessions
    ds.deploy_operation.assert_not_awaited()
    ds.switch_workflow_version.assert_not_awaited()
    with sessions() as db:
        assert all(j.status == 'reconcile_required' and j.revision == 1 for j in db.scalars(select(AgentJob)))
        assert all(c.outcome == 'reconcile_required' for c in db.scalars(select(ToolCall)))
        for detail in db.scalars(select(AuditEvent.detail)):
            assert all(value not in detail for value in (TOKEN, KEY, URL, 'private-script'))
    engine.dispose()


def test_status_scope_and_legacy(ops):
    seed, call, ds, sessions = ops
    seed('release_workflow')
    local = call('get_operation_status')
    assert local['observation'] == 'local_only' and local['operation']['localStatus'] == 'reconcile_required'
    unknown = call(key='never-present-local-key')
    assert not unknown['scopeVerified'] and 'operation' not in unknown
    ds._token = 'other'
    assert call() == unknown
    ds._token = TOKEN
    ds.base_url = 'https://other.invalid'
    assert call() == unknown
    ds.base_url = URL
    with sessions() as db:
        db.delete(db.scalar(select(AuditEvent)))
        db.commit()
    assert call() == unknown
    ds.get_workflow_definition.assert_not_awaited()


@pytest.mark.parametrize('kind,field,match', [('release_workflow','releaseStateMatches',True),
    ('offline_workflow','releaseStateMatches',False), ('rollback_workflow_version','versionMatches',True)])
def test_current_state_only(ops, kind, field, match):
    seed, call, ds, _ = ops
    seed(kind, target_version=2)
    assert call()['evidence'][field] is match
    ds.get_workflow_definition.return_value['data']['processDefinition']['projectCode'] = 999
    assert call()['observation'] == 'identity_mismatch'
    ds.get_workflow_definition.side_effect = DSClientError('permission_denied', 'private-script')
    assert call()['observation'] == 'unverified'


def test_schedule_and_unverified_scope(ops):
    seed, call, ds, _ = ops
    seed('set_schedule_state', 'publishScheduleOnline', schedule={})
    rows = [dict(id=7, processDefinitionCode=42, processDefinitionId=8, releaseState='ONLINE')]
    ds.list_schedules.return_value = {'data': {'total': 1, 'totalList': rows}}
    assert call()['evidence']['scheduleStateMatches'] is True
    rows[0]['processDefinitionId'] = 99
    assert call()['observation'] == 'identity_mismatch'


def test_trigger_does_not_retry(ops):
    seed, call, ds, _ = ops
    seed('backfill_workflow', 'startProcessInstance', '55')
    assert call()['observation'] == 'expected_count_required'
    assert call(expected_count=2)['observation'] == 'incomplete_or_ambiguous_trigger'
    assert call(expected_count=1)['evidence']['instances'][0]['instanceId'] == '77'
    ds.list_instances_by_trigger.return_value['data'][0]['triggerCode'] = 3
    assert call(expected_count=1)['observation'] == 'identity_mismatch'
    ds.list_instances_by_trigger.return_value = {'data': []}
    assert call(expected_count=1)['observation'] == 'pending'


def test_resource_requires_original_scope(ops):
    seed, call, ds, _ = ops
    path = '/demo/a.sql'
    seed('resource_write', 'updateResourceContent', path, action='resource.write', path=path,
         tenant='demo', sha256=operation_tools.sha256(b'private-script').hexdigest())
    assert call()['observation'] == 'resource_binding_required'
    assert call(tenant_code='different', full_name=path)['observation'] == 'identity_mismatch'
    ds.list_resources.assert_not_awaited()
    ds.list_resources.return_value = {'data': {'total': 1, 'totalList': [dict(id=12, fullName=path)]}}
    ds.view_resource.return_value = {'data': 'private-script'}
    assert call(tenant_code='demo', full_name=path)['observation'] == 'content_matches'
    ds.view_resource.return_value = {'data': 'other'}
    assert call(tenant_code='demo', full_name=path)['observation'] == 'content_differs'


def test_not_visible_is_not_confirmed_deletion(ops):
    seed, call, ds, _ = ops
    seed('delete_workflow_offline', 'deleteProcessDefinitionByCode')
    ds.list_workflow_definitions.return_value = {'data': {'total': 0, 'totalList': []}}
    assert call()['observation'] == 'not_visible'
    ds.list_workflow_definitions.return_value['data']['total'] = 5
    assert call()['observation'] == 'unverified'


def test_directory_is_checked_from_bound_parent(ops):
    seed, call, ds, _ = ops
    seed('resource_write', 'createDirectory', '/demo/child', action='resource.mkdir', tenantCode='demo',
         fields={'currentDir': '/demo', 'name': 'child'})
    ds.list_resources.return_value = {'data': {'total': 1, 'totalList': [
        dict(id=2, fullName='/demo/child', isDirectory=True, tenantCode='demo')]}}
    assert call(tenant_code='demo', full_name='/demo/child')['observation'] == 'directory_present'
    ds.view_resource.assert_not_called()


def test_instance_action_target_pending(ops):
    seed, call, ds, _ = ops
    seed('instance_action', 'execute_1', '77')
    ds.get_workflow_instance.return_value = {'data': dict(id=77, projectCode=12, processDefinitionCode=42,
                                                        processDefinitionVersion=2, state='RUNNING_EXECUTION')}
    assert call()['observation'] == 'instance_observed'
    ds.get_workflow_instance.return_value['data']['id'] = 88
    assert call()['observation'] == 'unverified'


def test_project_lookup(ops):
    seed, call, ds, _ = ops
    seed('project_create', 'createProject', '12')
    ds.list_projects.return_value = {'data': {'total': 1, 'totalList': [{'code': 12, 'name': 'private-script'}]}}
    assert call()['observation'] == 'project_visible'


def test_request_headers_override_process_scope(ops):
    from app.mcp.ds_context import RequestDsConfig, reset_request_ds_config, set_request_ds_config
    seed, call, ds, _ = ops
    token = set_request_ds_config(RequestDsConfig(api_url='https://alternate.invalid', access_token='different'))
    try:
        seed('release_workflow')
    finally:
        reset_request_ds_config(token)
    assert call()['scopeVerified'] is False
    ds.get_workflow_definition.assert_not_awaited()
    ds.base_url, ds._token = 'https://alternate.invalid', 'different'
    assert call()['scopeVerified'] is True


def test_missing_trigger_cannot_infer_start(ops):
    seed, call, ds, _ = ops
    seed('start_workflow', 'startProcessInstance', None)
    assert call()['observation'] == 'trigger_unknown'
    ds.list_instances_by_trigger.assert_not_awaited()
    ds.list_workflow_instances.assert_not_awaited()
