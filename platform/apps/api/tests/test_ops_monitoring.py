import asyncio
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from app.ds.client import DSClientError, DolphinSchedulerClient, DSSettings
from app.mcp import monitoring, server, version_info


@pytest.fixture
def ds(monkeypatch):
    client = AsyncMock()
    monkeypatch.setattr(server, '_client', lambda: client)
    monkeypatch.setattr(server, '_record_tool_audit', lambda *_: None)
    client.discover_capabilities.return_value = {'version': '3.2.0'}
    client.list_projects.return_value = page({'code': 12, 'name': 'demo'})
    client.list_data_sources.return_value = page({'id': 4, 'name': 'warehouse', 'type': 'STARROCKS'})
    client.list_resources.return_value = page({'fullName': '/demo/sql/example.sql', 'tenantCode': 'demo', 'type': 'FILE', 'directory': False})
    client.list_tenants.return_value = {'data': [{'tenantCode': 'demo'}]}
    client.list_worker_groups.return_value = {'data': ['default']}
    client.get_workflow_definition.return_value = {'data': {'processDefinition': {
        'id': 1, 'code': 42, 'projectCode': 12, 'releaseState': 'ONLINE', 'version': 2}, 'taskDefinitionList': [dict(code=501, taskType='SQL')]}}
    client.list_workflow_versions.return_value = page({'code': 42, 'projectCode': 12, 'version': 2})
    client.list_workflow_instances.return_value = page(*[
        {'id': n, 'processDefinitionCode': 42, 'state': 'FAILURE', 'scheduleTime': '2026-01-01 02:00:00'}
        for n in (7, 8)])
    return client


def page(*rows):
    return {'data': {'total': len(rows), 'totalList': list(rows)}}


def call(name, **args):
    result = asyncio.run(server.server.call_tool('dolphinscheduler_' + name, args))
    assert not result.is_error
    return json.loads(result.content[0].text)


def plan():
    return dict(project_code='12', workflow_name='demo', tenant_code='demo', steps=[
        dict(id='a', name='SQL', dependencies=[], task_type='SQL', task_params={
            'sql': 'SELECT 1', 'type': 'STARROCKS', 'datasource': 4, 'sqlType': '0',
            'resourceList': [{'fullName': '/demo/sql/example.sql'}]}),
        dict(id='b', name='child', dependencies=['a'], task_type='SUB_PROCESS',
             task_params={'processDefinitionCode': 42, 'processDefinitionVersion': 2})])


def test_preflight(ds):
    result = call('preflight_workflow', **plan())
    assert result['ready'] and not result['writePermissionVerified']
    assert result['resourceCount'] == result['dataSourceCount'] == 1
    assert 'SELECT' not in str(result)
    ds.deploy_operation.assert_not_called()


@pytest.mark.parametrize('label,method', [('tenant', 'list_tenants'), ('workerGroup', 'list_worker_groups'),
                                         ('dataSources', 'list_data_sources'), ('project', 'list_projects'),
                                         ('resource:1', 'list_resources'), ('subProcess:42@2', 'get_workflow_definition')])
def test_preflight_unknown(ds, label, method):
    getattr(ds, method).side_effect = DSClientError('permission_denied', 'SENSITIVE_TEXT')
    result = call('preflight_workflow', **plan())
    assert not result['ready'] and 'SENSITIVE_TEXT' not in str(result)
    assert any(c['check'] == label and c['status'] == 'unverified' for c in result['checks'])


def test_preflight_invalid(ds):
    args = plan()
    args['steps'][0]['dependencies'] = ['b']
    with pytest.raises(ToolError):
        call('preflight_workflow', **args)
    ds.list_projects.assert_not_called()
    ds.list_worker_groups.return_value = {'data': ['other']}
    ds.list_data_sources.return_value = page({'id': 4, 'name': 'db', 'type': 'MYSQL'})
    result = call('preflight_workflow', **plan())
    assert {c['check'] for c in result['checks'] if c['status'] == 'blocked'} == {'workerGroup', 'dataSources'}


def test_operations_match_contract(monkeypatch):
    client = DolphinSchedulerClient(DSSettings('http://localhost', 'fake'))
    operation = AsyncMock()
    monkeypatch.setattr(client, '_get_read_operation', operation)
    asyncio.run(client.list_worker_groups())
    operation.assert_awaited_with('queryAllWorkerGroups', '/worker-groups/all', '/worker-groups/all', {})
    asyncio.run(client.list_tenants())
    operation.assert_awaited_with('queryTenantlist', '/tenants/list', '/tenants/list', {})


def test_partial_batch(ds):
    ds.list_workflow_instances.side_effect = [ds.list_workflow_instances.return_value,
                                              DSClientError('timeout', 'secret'), page({'id': 9, 'processDefinitionCode': 99})]
    result = call('batch_workflow_status', project_code='12', definition_codes=['42', '43', '44'])
    assert result['observedStates'] == {'FAILURE': 2} and not result['complete']
    assert result['workflows'][0]['possibleDuplicates'][0]['instanceIds'] == ['7', '8']
    assert [r['error'] for r in result['workflows'][1:]] == ['timeout', 'invalid_response']
    assert 'secret' not in str(result)
    with pytest.raises(ToolError):
        call('batch_workflow_status', project_code='12', definition_codes=['42', '42'])


def test_failure_signals_require_ownership(ds):
    ds.list_instance_tasks.return_value = {'data': {'taskInstanceList': [{'id': 9}]}}
    ds.get_task_log.return_value = {'data': 'Permission denied password=secret\nOutOfMemoryError'}
    args = dict(project_code='12', definition_code='42', instance_id='7', task_instance_id='9', skip_line_num=10)
    result = call('analyze_task_failure', **args)
    assert {r['category'] for r in result['possibleCauses']} == {'memory', 'permission'}
    assert 'secret' not in str(result) and result['possibleCauses'][0]['lineNumbers'] == [12]
    assert monitoring.classify('no matching pattern', 0) == []
    args['task_instance_id'] = '10'
    with pytest.raises(ToolError):
        call('analyze_task_failure', **args)
    ds.get_task_log.assert_awaited_once()


def test_schedule_collision_and_partial_window(ds):
    def row(i, cron, zone='UTC', state='ONLINE', **kwargs):
        return dict(id=i, processDefinitionId=1, processDefinitionCode=42, releaseState=state,
                    timezoneId=zone, crontab=cron, **kwargs)
    ds.list_schedules.return_value = page(row(1, '0 0 10 * * ? *', 'Asia/Shanghai'),
                                          row(2, '0 2 * * *'), row(3, '0 0 2 L * ?'),
                                          row(4, '0 2 * * *', state='OFFLINE'),
                                          row(5, '0 2 * * *', startTime='2027-01-01 00:00:00'))
    r = call('check_schedule_conflicts', project_code='12', definition_codes=['42'],
             start_utc='2026-01-01T00:00:00Z', hours=48)
    assert r['conflicts'] == [{'scheduleIds': ['1', '2'], 'occurrences': 2, 'firstUtc': '2026-01-01T02:00:00+00:00'}]
    assert r['unverifiedScheduleIds'] == ['3'] and not r['scheduleScanComplete']
    assert r['history'][0]['possibleDuplicates']
    ds.deploy_operation.assert_not_called()


def test_cron_seconds_and_weekday():
    rows = [server.ScheduleSummary(id=i, timezoneId='UTC', crontab=c, releaseState='ONLINE')
            for i, c in enumerate(['0/15 * * ? * 5', '15,30 * * ? * 5', '0 0 * * 4'], 1)]
    result = monitoring.collisions(rows, datetime(2026, 1, 1, tzinfo=UTC), 1)
    assert [pair['occurrences'] for pair in result['conflicts']] == [120, 1]


def test_version_history_no_secrets(monkeypatch):
    monkeypatch.setattr(version_info, 'LOADED_COMMIT', 'a' * 40)
    monkeypatch.setattr(version_info, '_git', lambda *args: 'b' * 40 if args[0] == 'rev-parse' else
                        'b' * 40 + ' HEAD@{1234}\ninvalid private message')
    result = call('get_mcp_version')
    assert result['restartNeeded'] and result['checkoutHistory'] == [{'commit': 'b' * 40, 'changedAtUnix': 1234}]
    monkeypatch.setattr(version_info, '_git', lambda *args: '')
    assert call('get_mcp_version')['restartNeeded'] is None


def test_http_inventory_and_version(monkeypatch):
    from starlette.testclient import TestClient
    monkeypatch.setenv('DS_MCP_HTTP_API_KEY', 'isolated-test')
    monkeypatch.delenv('DS_MCP_RUNTIME_CONFIG_FILE', raising=False)
    monkeypatch.setenv('DS_MCP_HTTP_PATH', '/mcp')
    from app.mcp import http_server
    monkeypatch.setattr(http_server.RuntimeController, 'github_update_due', lambda _: False)
    with TestClient(http_server.build_app(), base_url='http://127.0.0.1:8790') as client:
        def rpc(method, params):
            response = client.post('/mcp', json=dict(jsonrpc='2.0', id=1, method=method, params=params),
                                   headers={'Authorization': 'Bearer isolated-test',
                                            'Accept': 'application/json, text/event-stream'})
            assert response.status_code == 200
            return next(json.loads(line[5:]) for line in response.text.splitlines() if line.startswith('data:'))['result']

        assert client.post('/mcp').status_code == 401
        names = {tool['name'] for tool in rpc('tools/list', {})['tools']}
        assert {'dolphinscheduler_get_mcp_version', 'dolphinscheduler_get_workflow_impact',
                'dolphinscheduler_sync_resource_directory'} <= names
        result = rpc('tools/call', dict(name='dolphinscheduler_get_mcp_version', arguments={'limit': 1}))
        assert not result['isError'] and len(result['structuredContent']['checkoutHistory']) <= 1
