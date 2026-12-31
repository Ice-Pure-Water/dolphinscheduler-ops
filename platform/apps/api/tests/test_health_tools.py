import asyncio
from unittest.mock import AsyncMock

import pytest
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from app.ds.client import DSClientError
from app.mcp.health_tools import register

BASE = dict(start_utc='2026-01-01T00:00:00Z', end_utc='2026-01-02T00:00:00Z', project_code='12')
LIST = 'list_instances_by_time_range'
REPORT = 'get_workflow_health_report'
PROJECT = 'get_project_health_report'
BATCH = 'batch_get_failed_tasks'


def row(identity=1, **override):
    return {**dict(id=identity, projectCode=12, processDefinitionCode=41, processDefinitionVersion=2,
                   startTime=BASE['start_utc'], endTime='2026-01-01T00:00:30Z', state='SUCCESS',
                   commandType='SCHEDULER', scheduleTime='2026-01-01 08:00:00', taskParams='SECRET'), **override}


def page(rows, **params):
    return {'data': {'total': len(rows), 'totalList': rows, **params}}


@pytest.fixture
def api():
    ds = AsyncMock()
    ds.list_workflow_instances.return_value = page([row()])
    ds.list_workflow_definitions.return_value = page([{'code': 41, 'projectCode': 12}])
    ds.get_workflow_instance.return_value = {'data': row(state='FAILURE')}
    task = dict(id=123, taskCode=5, taskDefinitionVersion=1, state='FAILURE', retryTimes=2,
                processInstanceId=1, processDefinitionCode=41, projectCode=12, taskParams='SECRET')
    ds.list_instance_tasks.return_value = {'data': {'taskList': [task]}}
    server = MCPServer('offline')
    events = []
    register(server, lambda: ds, lambda *event: events.append(event))

    def call(tool, **args):
        if tool in {LIST, REPORT}:
            args.setdefault('definition_code', '41')
        if tool == BATCH:
            args.setdefault('definition_codes', ['41'])
        result = asyncio.run(server.call_tool('dolphinscheduler_' + tool, {**BASE, **args}))
        assert not result.is_error and result.structured_content['readOnly']
        assert 'SECRET' not in str(result) + str(events)
        return result.structured_content

    yield ds, call, server
    ds.deploy_operation.assert_not_called()
    ds.get_task_log.assert_not_called()


def test_tool_registration(api):
    tools = asyncio.run(api[2].list_tools())
    assert {t.name for t in tools} == {'dolphinscheduler_' + name for name in (LIST, REPORT, PROJECT, BATCH)}
    assert all(t.annotations.read_only_hint and not t.annotations.destructive_hint for t in tools)


def test_two_pages_half_open_time_range_no_order_assumption(api):
    ds, call, _ = api
    ds.list_workflow_instances.side_effect = [
        page([row(n, startTime=BASE['end_utc']) for n in range(1, 51)], total=51, start=0),
        page([row(51, startTime='2026-01-01 08:00:00')], total=51, currentPage=2, start=50)]
    result = call(LIST, ds_timezone='Asia/Shanghai')
    assert result['verified'] and result['complete'] and result['scanned'] == 51 and result['total'] == 1
    assert result['items'][0]['instanceId'] == '51'
    assert result['items'][0]['startTime'] == '2026-01-01T00:00:00+00:00'
    assert result['items'][0]['commandType'] == 'SCHEDULER'


@pytest.mark.parametrize('args', [dict(ds_timezone='Invalid/Timezone'), dict(start_utc='2026-01-01'),
                                  dict(end_utc=BASE['start_utc']), dict(start_utc='2010-01-01T00:00:00Z'),
                                  dict(max_pages=11), dict(project_code='0'), dict(definition_code='0')])
def test_validation_precedes_network(api, args):
    ds, call, _ = api
    with pytest.raises(ToolError):
        call(LIST, **args)
    ds.list_workflow_instances.assert_not_called()


def test_schedule_time_independent_of_start(api):
    ds, call, _ = api
    ds.list_workflow_instances.return_value = page([row(startTime=BASE['end_utc']), row(2, scheduleTime=None)])
    data = call(LIST, time_field='scheduleTime', ds_timezone='Asia/Shanghai')
    assert [r['instanceId'] for r in data['items']] == ['1']
    assert not data['complete'] and data['unknownTimeCount'] == 1
    assert call(LIST, time_field='scheduleTime')['unknownTimeCount'] == 2


@pytest.mark.parametrize('last,total', [(1, 51), (51, 52)])
def test_duplicate_or_changing_history(api, last, total):
    ds, call, _ = api
    ds.list_workflow_instances.side_effect = [page([row(i) for i in range(1, 51)], total=51),
                                              page([row(last)], total=total)]
    with pytest.raises(ToolError):
        call(LIST)


@pytest.mark.parametrize('payload', [page([row()], total=51), page([row()], projectCode=13),
                                     page([row(projectCode=13)]), page([row(processDefinitionCode=42)]),
                                     page([row()], total=None)])
def test_no_mixed_or_missing_history(api, payload):
    ds, call, _ = api
    ds.list_workflow_instances.return_value = payload
    with pytest.raises(ToolError):
        call(LIST)


def test_report_observations_do_not_imply_business_success(api):
    ds, call, _ = api
    data = call(REPORT)
    assert data['status'] == 'all_succeeded' and data['medianSuccessSeconds'] == 30
    assert data['verified'] and not data['businessVerified']
    ds.list_workflow_instances.return_value = page([])
    assert call(REPORT)['status'] == 'unverified'
    ds.list_workflow_instances.return_value = page([row(), row(2, state='FAILURE'), row(3, state='RUNNING')])
    data = call(REPORT)
    assert data['verified'] and data['failed'] == 1 and data['status'] == 'failures_observed'
    ds.list_workflow_instances.return_value = page([row(endTime=None)])
    assert not call(REPORT)['verified']


def test_project_scope_offset_and_partial_error(api):
    ds, call, _ = api
    assert call(PROJECT)['verified']
    ds.list_workflow_definitions.return_value = page([{'code': n} for n in range(41, 52)])

    async def results(project, code, number, size):
        if code == '42':
            raise DSClientError('permission_denied', 'SECRET')
        return page([row(processDefinitionCode=code)])

    ds.list_workflow_instances.side_effect = results
    data = call(PROJECT)
    assert not data['verified'] and not data['complete'] and data['nextOffset'] == 10
    assert data['observedStatuses'] == {'unverified': 1, 'all_succeeded': 9}
    final = call(PROJECT, offset=10)
    assert final['nextOffset'] is None and final['workflows'][0]['definitionCode'] == '51'
    assert not final['complete']
    subset = call(PROJECT, definition_codes=['41'])
    assert subset['scope'] == 'selected' and not subset['complete']
    with pytest.raises(ToolError):
        call(PROJECT, definition_codes=['41', '41'])


def test_batch_fails_in_isolation(api):
    ds, call, _ = api
    ds.list_workflow_instances.side_effect = [page([row(state='FAILURE')]), DSClientError('timeout', 'SECRET')]
    result = call(BATCH, definition_codes=['41', '42'])
    assert not result['complete'] and result['workflows'][0]['complete']
    assert result['workflows'][1]['error'] == 'timeout'
    assert result['failedTasks'][0]['taskCode'] == '5' and result['failedTasks'][0]['retryTimes'] == 2


def test_batch_does_not_hide_failed_instances_without_failed_tasks(api):
    ds, call, _ = api
    ds.list_workflow_instances.return_value = page([row(state='FAILURE')])
    ds.list_instance_tasks.return_value = {'data': []}
    result = call(BATCH)
    assert not result['complete'] and not result['failedTasks']
    assert 'failure_not_localized' in result['workflows'][0]['details'][0]['unverifiedReasons']
    ds.get_workflow_instance.return_value = {'data': row()}
    assert not call(BATCH)['verified']


def test_batch_enforces_task_lookup_limit(api):
    ds, call, _ = api
    ds.list_workflow_instances.return_value = page([row(i, state='FAILURE') for i in range(1, 12)])
    result = call(BATCH)
    assert not result['verified'] and 'detail_limit' in result['unverifiedReasons']
    assert ds.get_workflow_instance.await_count == 8


def test_server_window_rechecked_as_utc_and_schedule_never_prefiltered(api, monkeypatch):
    ds, call, _ = api
    filtered = AsyncMock(return_value=page([row(), row(2, startTime=BASE['end_utc'])]))
    monkeypatch.setattr(type(ds), 'list_workflow_instances_in_range', filtered, raising=False)
    result = call(LIST, ds_timezone='Asia/Shanghai')
    filtered.assert_awaited_once_with('12', '41', 1, 50, '2026-01-01 07:59:59', '2026-01-02 08:00:01')
    assert result['total'] == 1 and result['scanned'] == 2
    ds.list_workflow_instances.assert_not_called()
    call(LIST, time_field='scheduleTime', ds_timezone='Asia/Shanghai')
    call(LIST, ds_timezone='America/New_York', start_utc='2026-11-01T04:00:00Z', end_utc='2026-11-01T11:00:00Z')
    assert ds.list_workflow_instances.await_count == 2 and filtered.await_count == 1


def test_unknown_dst_fold_does_not_count_as_success(api):
    ds, call, _ = api
    ds.list_workflow_instances.return_value = page([row(startTime='2026-11-01 01:15:00')])
    result = call(REPORT, ds_timezone='America/New_York', start_utc='2026-11-01T04:00:00Z', end_utc='2026-11-01T11:00:00Z')
    assert not result['verified'] and result['status'] == 'unverified' and result['unknownTimeCount'] == 1
