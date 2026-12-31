import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from app.mcp.calendar_tools import register

CALENDAR = 'get_schedule_calendar'
MISSING = 'detect_missing_runs'
COVERAGE = 'verify_backfill_coverage'
TRIGGER = '9007199254740993'
WINDOW = dict(start_utc='2024-01-01T00:00:00Z', end_utc='2024-01-03T00:00:00Z')
BACKFILL = dict(trigger_code=TRIGGER, start_date='2024-01-01', end_date='2024-01-02', ds_timezone='Asia/Shanghai')


def page(*rows):
    return {'data': dict(total=len(rows), totalList=list(rows))}


def schedule(**kw):
    return dict(id=17, processDefinitionId=14, processDefinitionCode=42, releaseState='ONLINE',
                timezoneId='Asia/Shanghai', crontab='0 0 8 * * ?') | kw


def instance(i=1, **kw):
    return dict(id=i, projectCode=12, processDefinitionCode=42, processDefinitionVersion=3,
                triggerCode=TRIGGER, scheduleTime='2024-01-01 08:00:00', state='SUCCESS',
                commandType='COMPLEMENT_DATA') | kw


@pytest.fixture
def tools():
    server = MCPServer('simulated')
    ds = AsyncMock()
    ds.get_workflow_definition.return_value = {'data': {'processDefinition': {
        'id': 14, 'projectCode': 12, 'code': 42, 'releaseState': 'ONLINE'}}}
    ds.list_schedules.return_value = page(schedule())
    ds.list_workflow_instances.return_value = page()
    audit = []
    register(server, lambda: ds, lambda *a: audit.append(a))

    def call(name, **args):
        tool = 'dolphinscheduler_' + name
        result = asyncio.run(server.call_tool(tool, dict(project_code='12', definition_code='42', **args)))
        assert not result.is_error and audit[-1][0] == tool
        return json.loads(result.content[0].text)

    yield ds, call
    ds.deploy_operation.assert_not_called()


def test_calendar_half_open_zone_collision(tools):
    ds, call = tools
    ds.list_schedules.return_value = page(schedule(), schedule(id=18, crontab='0 0 * * *', timezoneId='UTC'),
                                          schedule(id=19, releaseState='OFFLINE'))
    result = call(CALENDAR, **WINDOW)
    assert result['verified']
    assert result['events'] == [dict(timeUtc=f'2024-01-0{i}T00:00:00+00:00', scheduleIds=['17', '18']) for i in (1, 2)]
    ds.list_workflow_instances.assert_not_called()


def test_partial_hour_and_validity_window(tools):
    ds, call = tools
    ds.list_schedules.return_value = page(schedule(crontab='0 * * * * ?', startTime='2024-01-01 08:02:00',
                                                   endTime='2024-01-01 08:05:00'))
    result = call(CALENDAR, start_utc=WINDOW['start_utc'], end_utc='2024-01-01T00:04:00Z')
    assert len(result['events']) == 2


@pytest.mark.parametrize('kwargs', [dict(start_utc='2024-01-01'), dict(end_utc='2024-01-01T00:00:01Z'),
                                    dict(end_utc='2025-01-01T00:00:00Z')])
def test_bad_window_rejected_before_ds(tools, kwargs):
    ds, call = tools
    with pytest.raises(ToolError):
        call(CALENDAR, **(WINDOW | kwargs))
    ds.get_workflow_definition.assert_not_called()


@pytest.mark.parametrize('bad', [dict(timezoneId='Invalid/Zone'), dict(crontab='0 0 1 L * ?'),
                                 dict(releaseState='OFFLINE'), dict(endTime='broken'),
                                 dict(updateTime='2024-01-02 00:00:00')])
def test_missing_schedule_evidence_never_reports_gap(tools, bad):
    ds, call = tools
    ds.list_schedules.return_value = page(schedule(**bad))
    result = call(MISSING, ds_timezone='UTC', **WINDOW)
    assert not result['verified'] and not result['comparisonComplete'] and not result['suspectedMissing']
    ds.list_workflow_instances.assert_not_called()


@pytest.mark.parametrize('bad', [dict(processDefinitionId=43), dict(projectCode=7), dict(processDefinitionCode=43),
                                 dict(crontab='* * * * * ?')])
def test_reject_cross_target_or_unbounded_events(tools, bad):
    ds, call = tools
    ds.list_schedules.return_value = page(schedule(**bad))
    with pytest.raises(ToolError):
        call(CALENDAR, **WINDOW)


def test_match_scheduler_only_and_not_run_state(tools):
    ds, call = tools
    ds.list_workflow_instances.return_value = page(instance(commandType='SCHEDULER', state='FAILURE'),
                                                  instance(2, scheduleTime='2024-01-02 08:00:00'))
    result = call(MISSING, ds_timezone='Asia/Shanghai', **WINDOW)
    assert result['comparisonComplete'] and not result['verified']
    assert result['matchedTimes'][0]['instanceIds'] == ['1']
    assert result['suspectedMissing'] == [dict(timeUtc='2024-01-02T00:00:00+00:00', scheduleIds=['17'])]


@pytest.mark.parametrize('bad', [dict(commandType=None), dict(scheduleTime=None), dict(processDefinitionVersion=None)])
def test_no_gap_from_incomplete_instances(tools, bad):
    ds, call = tools
    ds.list_workflow_instances.return_value = page(instance(**bad))
    result = call(MISSING, ds_timezone='Asia/Shanghai', **WINDOW)
    assert not result['comparisonComplete'] and not result['suspectedMissing']


def test_future_is_not_missing(tools):
    ds, call = tools
    result = call(MISSING, ds_timezone='Asia/Shanghai', start_utc='2198-01-01T00:00Z', end_utc='2198-01-02T00:00Z')
    assert result['dueTimes'] == 0 and result['suspectedMissing'] == []
    ds.list_workflow_instances.assert_not_called()


def test_trigger_exact_match_and_timezone(tools):
    ds, call = tools
    ds.list_instances_by_trigger.return_value = page(instance(), instance(2, scheduleTime='2024-01-01T16:00:00Z'))
    result = call(COVERAGE, **BACKFILL)
    ds.list_instances_by_trigger.assert_awaited_once_with('12', TRIGGER)
    assert result['verified'] and result['allDatesObserved'] and result['allDatesSucceeded']
    assert not result['businessResultVerified']


@pytest.mark.parametrize('state,status', [('FAILURE', 'failed'), ('RUNNING_EXECUTION', 'in_progress')])
def test_dates_are_not_instance_count(tools, state, status):
    ds, call = tools
    ds.list_instances_by_trigger.return_value = page(instance(), instance(2, state=state))
    result = call(COVERAGE, **BACKFILL)
    assert not result['allDatesObserved'] and not result['allDatesSucceeded']
    assert [d['status'] for d in result['dates']] == [status, 'not_observed']


@pytest.mark.parametrize('bad', [dict(triggerCode='9007199254740992'), dict(projectCode=90),
                                 dict(processDefinitionCode=43), dict(processDefinitionVersion=4)])
def test_wrong_backfill_identity(tools, bad):
    ds, call = tools
    ds.list_instances_by_trigger.return_value = page(instance(**bad))
    with pytest.raises(ToolError):
        call(COVERAGE, workflow_version=3, **BACKFILL)


@pytest.mark.parametrize('value', [None, page(instance(triggerCode=None)), page(instance(commandType='START_PROCESS')),
                                   page(instance(scheduleTime='2025-01-01 08:00:00')), page(instance(scheduleTime=None)),
                                   {'data': dict(total=2, totalList=[instance()])}])
def test_inconclusive_trigger(tools, value):
    ds, call = tools
    ds.list_instances_by_trigger.return_value = value
    result = call(COVERAGE, **BACKFILL)
    assert not result['verified'] and not result['allDatesSucceeded']
    assert all(row['status'] == 'unverified' for row in result['dates'])


def test_missing_short_page_cannot_advance(tools):
    ds, call = tools
    ds.list_workflow_instances.return_value = {'data': {'total': 51, 'totalList': [instance()]}}
    with pytest.raises(ToolError):
        call(MISSING, ds_timezone='Asia/Shanghai', **WINDOW)
    ds.list_workflow_instances.assert_awaited_once()


def test_trigger_code_collision_and_duplicate_id(tools):
    ds, call = tools
    ds.list_instances_by_trigger.return_value = page(instance(), instance())
    with pytest.raises(ToolError):
        call(COVERAGE, **BACKFILL)


@pytest.mark.parametrize('problem', ['ambiguous_schedules', 'ambiguous_instances'])
def test_never_credit_one_instance_for_multiple_plans(tools, problem):
    ds, call = tools
    history = [instance(commandType='SCHEDULER')]
    if problem == 'ambiguous_schedules':
        ds.list_schedules.return_value = page(schedule(), schedule(id=18))
    else:
        history.append(instance(2, commandType='SCHEDULER'))
    ds.list_workflow_instances.return_value = page(*history)
    result = call(MISSING, ds_timezone='Asia/Shanghai', **WINDOW)
    assert not result['comparisonComplete'] and not result['suspectedMissing'] and not result['matchedTimes']
    assert problem in result['unverifiedReasons']


@pytest.mark.parametrize('state', ['PAUSE', 'RUNNING_EXECUTION', 'FORCED_SUCCESS', 'BLOCK', 'UNKNOWN'])
def test_unconfirmed_backfill_is_not_verified(tools, state):
    ds, call = tools
    ds.list_instances_by_trigger.return_value = page(instance(state=state), instance(2, scheduleTime='2024-01-02 00:00:00'))
    result = call(COVERAGE, **BACKFILL)
    assert not result['verified'] and not result['allDatesSucceeded'] and result['unverifiedReasons']


def test_same_day_failed_and_running_not_verified(tools):
    ds, call = tools
    ds.list_instances_by_trigger.return_value = page(instance(state='FAILURE'), instance(2, state='RUNNING_EXECUTION'))
    result = call(COVERAGE, **(BACKFILL | {'end_date': BACKFILL['start_date']}))
    assert result['dates'][0]['status'] == 'failed' and result['allDatesObserved']
    assert not result['verified'] and not result['allDatesSucceeded']
