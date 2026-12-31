import asyncio
from unittest.mock import AsyncMock

import pytest
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from app.mcp.instance_tools import register
from app.ds.client import DSClientError


BASE = dict(project_code='12', definition_code='42')
ONE = dict(instance_id='77')


def stamp(second):
    return f'2026-01-01T00:00:{second:02}Z'


def instance(i=77, start=0, end=12, **changes):
    row = dict(id=i, processDefinitionVersion=2, projectCode=12, processDefinitionCode=42,
               state='SUCCESS', startTime=stamp(start), endTime=stamp(end))
    return {**row, **changes}


def task(code, start, end, **changes):
    row = dict(id=code+100, taskCode=code, taskDefinitionVersion=1, processInstanceId=77,
               state='SUCCESS', submitTime=stamp(0), startTime=stamp(start), endTime=stamp(end),
               taskParams='private data', varPool='private data')
    return {**row, **changes}


@pytest.fixture
def env():
    ds = AsyncMock()
    ds.get_workflow_instance.return_value = {'data': instance()}
    ds.list_instances_by_trigger.return_value = {'data': [instance(triggerCode='9007199254740993')]}
    ds.list_workflow_instances.return_value = {'data': {'totalList': [instance(2, 20, 30), instance(1, 0, 5)], 'total': 2}}
    ds.list_instance_tasks.return_value = {'data': {'totalList': [task(1, 0, 1), task(2, 1, 8), task(3, 1, 4), task(4, 8, 12)]}}
    ds.get_workflow_definition.return_value = {'data': {
        'processDefinition': dict(code=42, projectCode=12, version=2),
        'taskDefinitionList': [dict(code=i, version=1) for i in range(1, 5)],
        'processTaskRelationList': [dict(preTaskCode=a, postTaskCode=b) for a, b in ((0, 1), (1, 2), (1, 3), (2, 4), (3, 4))]}}
    server = MCPServer('offline')
    audit = []
    register(server, lambda: ds, lambda *args: audit.append(args))
    def call(name, **args):
        res = asyncio.run(server.call_tool('dolphinscheduler_' + name, {**BASE, **args}))
        assert not res.is_error and 'private data' not in str(res) + str(audit)
        assert res.structured_content['readOnly']
        return res.structured_content
    yield ds, call, server
    ds.deploy_operation.assert_not_called()
    ds.get_task_log.assert_not_called()


def test_tools(env):
    tools = asyncio.run(env[2].list_tools())
    assert len(tools) == 9 and all(t.annotations.read_only_hint and not t.annotations.destructive_hint for t in tools)


def test_wait_terminal_failure(env):
    ds, call, _ = env
    ds.get_workflow_instance.return_value = instance(state='FAILURE')
    result = call('wait_workflow_instance', **ONE, workflow_version=2)
    assert result['terminal'] and result['verified'] and result['instance']['state'] == 'FAILURE'
    ds.get_workflow_instance.return_value = instance(state='PAUSE')
    assert call('wait_workflow_instance', **ONE)['outcome'] == 'suspended'


def test_wait_timeout_and_cancel(env):
    ds, call, server = env
    ds.get_workflow_instance.return_value = instance(state='RUNNING_EXECUTION', endTime=None)
    result = call('wait_workflow_instance', **ONE, timeout_seconds=1)
    assert not result['verified'] and result['outcome'] == 'timeout'
    async def cancel():
        job = asyncio.create_task(server.call_tool('dolphinscheduler_wait_workflow_instance', {**BASE, **ONE}))
        await asyncio.sleep(.01)
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
    asyncio.run(cancel())


@pytest.mark.parametrize('change', [dict(id=76), dict(projectCode=99), dict(processDefinitionCode=43),
                                     dict(processDefinitionVersion=3), dict(id=True)])
def test_identity(env, change):
    ds, call, _ = env
    ds.get_workflow_instance.return_value = {'data': instance(**change)}
    with pytest.raises(ToolError):
        call('get_failed_tasks', **ONE, workflow_version=2)
    ds.list_instance_tasks.assert_not_called()


def test_trigger(env):
    ds, call, _ = env
    args = dict(trigger_code='9007199254740993')
    assert call('track_trigger', **args)['allTerminal']
    ds.list_instances_by_trigger.assert_awaited_once_with('12', args['trigger_code'])
    assert not call('track_trigger', **args, expected_count=2)['verified']
    for rows in ([instance(), instance()], [instance(triggerCode=12)], [instance(projectCode=13)]):
        ds.list_instances_by_trigger.return_value = {'data': rows}
        with pytest.raises(ToolError):
            call('track_trigger', **args)
    ds.list_instances_by_trigger.return_value = {'data': None}
    assert not call('track_trigger', **args)['verified']


def test_timeline_and_failed(env):
    ds, call, _ = env
    assert call('get_instance_timeline', **ONE)['tasks'][-1]['queueSeconds'] == 8
    ds.list_instance_tasks.return_value = {'data': {'taskInstanceList': [task(1, 0, 2, state='FAILED', retryTimes=3)]}}
    result = call('get_failed_tasks', **ONE)
    assert result['failedTasks'][0]['retryTimes'] == 3
    ds.list_instance_tasks.return_value = {'data': [task(1, 0, 2, processInstanceId=78)]}
    with pytest.raises(ToolError):
        call('get_instance_timeline', **ONE)


def test_naive_clock(env):
    ds, call, _ = env
    ds.list_instance_tasks.return_value = {'data': [task(1, 1, 2, startTime=stamp(1)[:-1])]}
    assert not call('get_instance_timeline', **ONE)['verified']
    assert call('get_instance_timeline', **ONE, ds_timezone='UTC')['verified']


def test_path(env):
    ds, call, _ = env
    result = call('get_critical_path', **ONE)
    assert result['verified'] and result['path'] == ['1', '2', '4'] and result['summedTaskSeconds'] == 12
    ds.get_workflow_definition.return_value['data']['processDefinition']['version'] = 3
    assert call('get_critical_path', **ONE)['path'] is None


@pytest.mark.parametrize('change', [dict(taskDefinitionVersion=2), dict(taskCode=2), dict(endTime=None),
                                     dict(processInstanceId=None), dict(taskDefinitionVersion=None)])
def test_path_insufficient_evidence(env, change):
    ds, call, _ = env
    ds.list_instance_tasks.return_value['data']['totalList'][0].update(change)
    assert not call('get_critical_path', **ONE)['verified']


def test_trend_and_long_running(env):
    ds, call, _ = env
    result = call('analyze_runtime_trend')
    assert result['versions'][0]['deltaSeconds'] == 5
    ds.list_workflow_instances.return_value['data']['totalList'][0]['processDefinitionVersion'] = 3
    assert not call('analyze_runtime_trend')['verified']
    ds.list_workflow_instances.return_value = {'data': {'total': 2, 'totalList': [
        instance(state='RUNNING_EXECUTION', startTime='2020-01-01T00:00:00Z', endTime=None),
        instance(78, state='RUNNING_EXECUTION', startTime=None, endTime=None)]}}
    result = call('detect_stuck_instances')
    assert not result['verified'] and [r['instanceId'] for r in result['suspects']] == ['77']


def test_compare(env):
    ds, call, _ = env
    ds.get_workflow_instance.side_effect = [instance(), instance(78, 0, 14, processDefinitionVersion=4)]
    ds.list_instance_tasks.side_effect = [[task(1, 0, 2)], [task(1, 0, 4, processInstanceId=78, taskDefinitionVersion=3)]]
    result = call('compare_instances', **ONE, other_instance_id='78')
    assert result['verified'] and result['deltaSeconds'] == 2 and result['tasks'][0]['after']['taskVersion'] == 3


def test_application_evidence(env):
    ds, call, _ = env
    row = ds.list_instance_tasks.return_value['data']['totalList'][0]
    row.update(appLink='https://example.invalid/application_123_001?private data', name='application_123_001')
    assert not call('get_external_application', **ONE)['applications']
    row.update(appLink='application_123_001,app-123-4')
    result = call('get_external_application', **ONE, task_instance_id='101')
    assert result['verified'] and len(result['applications']) == 2 and not result['externalStatusVerified']
    row['processInstanceId'] = None
    assert not call('get_external_application', **ONE)['applications']
    with pytest.raises(ToolError):
        call('get_external_application', **ONE, task_instance_id='999')


def test_bounds_and_error_redaction(env):
    ds, call, _ = env
    with pytest.raises(ToolError):
        call('analyze_runtime_trend', limit=51)
    ds.list_workflow_instances.assert_not_called()
    ds.list_workflow_instances.side_effect = DSClientError('timeout', 'private data')
    with pytest.raises(ToolError) as caught:
        call('analyze_runtime_trend')
    assert 'private data' not in str(caught.value)


def test_trigger_incomplete_metadata(env):
    ds, call, _ = env
    ds.list_instances_by_trigger.return_value = {'data': {'list': [instance()], 'complete': False}}
    assert not call('track_trigger', trigger_code='7')['verified']


def test_unverified_missing_runtime_version(env):
    ds, call, _ = env
    ds.get_workflow_instance.return_value = instance(processDefinitionVersion=None)
    assert not call('wait_workflow_instance', **ONE)['verified']
    assert not call('get_failed_tasks', **ONE)['verified']


def test_critical_invalid_edge(env):
    ds, call, _ = env
    ds.get_workflow_definition.return_value['data']['processTaskRelationList'][0]['postTaskVersion'] = 3
    with pytest.raises(ToolError):
        call('get_critical_path', **ONE)
