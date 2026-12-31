import asyncio
from unittest.mock import AsyncMock

import pytest
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from app.ds.client import DSClientError
from app.mcp import health_tools, statistics_tools

LIST = 'list_instances_by_time_range'
STATS = 'get_execution_statistics'
PATTERNS = 'analyze_failure_patterns'
ARGS = dict(project_code='12', definition_code='41', start_utc='2026-01-01T00:00:00Z',
            end_utc='2026-01-03T00:00:00Z', ds_timezone='UTC')


def row(identity, day=1, **fields):
    return {**dict(id=identity, processDefinitionCode=41, processDefinitionVersion=2,
                   startTime=f'2026-01-0{day}T00:00:00Z', endTime=f'2026-01-0{day}T00:00:30Z',
                   state='SUCCESS', host='SECRET', name='SECRET', log='SECRET', executorName='SECRET'), **fields}


def page(*rows, total=None):
    return {'data': {'totalList': list(rows), 'total': len(rows) if total is None else total}}


class Offline:
    def __init__(self):
        self.fetch = AsyncMock()
        self.remaining = 60

    def request_budget(self):
        return dict(remaining=self.remaining, retryAfterSeconds=12)

    async def list_workflow_instances_in_range(self, *args):
        self.remaining -= 1
        return await self.fetch(*args)


@pytest.fixture
def api():
    ds, events = Offline(), []
    server = MCPServer('offline')
    for module in (health_tools, statistics_tools):
        module.register(server, lambda: ds, lambda *event: events.append(event))
    tools = asyncio.run(server.list_tools())
    assert len(tools) == 6 and all(tool.annotations.read_only_hint for tool in tools)

    def call(name=STATS, **args):
        result = asyncio.run(server.call_tool('dolphinscheduler_' + name, {**ARGS, **args}))
        assert not result.is_error and result.structured_content['readOnly']
        assert 'SECRET' not in str(result) + str(events)
        assert events[-1] == ('dolphinscheduler_' + name, 'success' if result.structured_content['verified'] else 'partial')
        return result.structured_content

    return ds, call


@pytest.mark.parametrize('tool', [LIST, STATS, PATTERNS])
def test_slice_edges_resume_and_deduplicate(api, tool):
    ds, call = api
    failed = row(2, 2, state='FAILURE', failureType='TIMEOUT', commandType='SCHEDULER')
    ds.fetch.side_effect = [page(row(1), failed), page(failed, row(3, 3))]
    first = call(tool, slice_days=1, max_pages=1)
    assert first['hasMore'] and first['nextCursor'] and not first['complete']
    assert first['observed'] == first['completedSlices'] == 1
    last = call(tool, slice_days=1, cursor=first['nextCursor'])
    assert last['complete'] and last['verified'] and not last['hasMore'] and last['nextCursor'] is None
    assert last['observed'] == 2 and last['scanned'] == 4
    assert ds.fetch.await_args_list[1].args[2:] == (1, 50, '2026-01-01 23:59:59', '2026-01-03 00:00:01')
    if tool == LIST:
        assert [r['instanceId'] for r in first['items'] + last['items']] == ['1', '2']
    elif tool == STATS:
        assert last['states'] == {'SUCCESS': 1, 'FAILURE': 1}
        assert last['successRate'] == last['failureRate'] == 0.5
        assert last['medianDurationSeconds'] == 30 and last['durationSamples'] == 2
    else:
        assert last['failed'] == 1 and last['failureTypes'] == {'TIMEOUT': 1}
        assert last['byUtcHour'] == {'00': 1} and last['byCommandType'] == {'SCHEDULER': 1}


def test_budget_pause_before_and_during_page_and_scope_validation(api):
    ds, call = api
    ds.remaining = 0
    start = call()
    ds.fetch.assert_not_called()
    assert start['retryAfterSeconds'] == 12 and start['nextCursor'] and not start['complete']
    ds.remaining = 1
    ds.fetch.side_effect = [page(*(row(i) for i in range(1, 51)), total=51),
                            DSClientError('rate_limited', 'SECRET'), page(row(51), total=51)]
    first = call(cursor=start['nextCursor'])
    assert first['observed'] == 50 and first['unverifiedReasons'] == ['rate_limited']
    ds.remaining = 10
    for overrides in ({'project_code': '13'}, {'definition_code': '42'}, {'slice_days': 1},
                      {'ds_timezone': None}, {'name': PATTERNS}, {'time_field': 'scheduleTime'}):
        with pytest.raises(ToolError):
            call(cursor=first['nextCursor'], **overrides)
    assert ds.fetch.await_count == 1
    paused = call(cursor=first['nextCursor'])
    assert paused['observed'] == 50 and not paused['complete']
    last = call(cursor=paused['nextCursor'])
    assert last['complete'] and last['observed'] == 51
    assert [entry.args[2] for entry in ds.fetch.await_args_list] == [1, 2, 2]


def test_unknown_type_never_guessed_from_log_or_command(api):
    ds, call = api
    ds.fetch.return_value = page(row(1, state='FAILED', commandType='SECRET', failureType='SECRET',
                                     log='OutOfMemoryError SECRET'), row(2, state='FAILURE'),
                                row(3, failureType='TIMEOUT'))
    data = call(PATTERNS)
    assert data['failureTypes'] == data['byCommandType'] == {'UNKNOWN': 2}
    assert not data['verified'] and not data['rootCauseVerified'] and not data['hasMore']
    assert 'missing_failure_type_evidence' in data['unverifiedReasons']
    assert 'instanceId' not in str(data)


def test_changed_total_or_duplicate_after_resume_rejected(api):
    ds, call = api
    ds.fetch.side_effect = [page(*(row(i) for i in range(1, 51)), total=51),
                            page(row(51), row(52), total=52), page(row(1), total=51)]
    first = call(max_pages=1)
    for _ in range(2):
        with pytest.raises(ToolError):
            call(cursor=first['nextCursor'])


def test_persistent_unknown_time_and_empty_statistics(api):
    ds, call = api
    ds.fetch.side_effect = [page(row(1, startTime=None)), page(row(1, startTime=None), row(2, 2)), page()]
    first = call(slice_days=1, max_pages=1)
    last = call(slice_days=1, cursor=first['nextCursor'])
    assert last['unknownTimeCount'] == 1 and last['observed'] == 1 and not last['complete']
    assert last['unverifiedReasons'] == ['unknown_window_membership']
    empty = call()
    assert not empty['verified'] and empty['failureRate'] is None and empty['medianDurationSeconds'] is None


def test_full_year_is_bounded_and_expired_cursor_fails_before_read(api, monkeypatch):
    ds, call = api
    ds.fetch.return_value = page()
    args = dict(end_utc='2027-01-02T00:00:00Z', max_pages=10)
    first = call(**args)
    assert first['completedSlices'] == first['pagesRead'] == ds.fetch.await_count == 10
    assert first['totalSlices'] == 53 and not first['coverageComplete']
    monkeypatch.setattr(health_tools, 'monotonic', lambda: float('inf'))
    with pytest.raises(ToolError):
        call(**args, cursor=first['nextCursor'])
    assert ds.fetch.await_count == 10


def test_partial_duration_cannot_be_hidden_by_active_rows(api):
    ds, call = api
    ds.fetch.return_value = page(row(1, endTime=None), row(2, state='RUNNING'))
    result = call()
    assert result['coverageComplete'] and not result['complete']
    assert result['durationSamples'] == 0 and result['successRate'] == 0.5
    assert result['unverifiedReasons'] == ['missing_duration']


@pytest.mark.parametrize('args', [{'cursor': 'fake'}, {'max_pages': 0}, {'slice_days': 32}, {'slice_days': 0}])
def test_limits_before_read(api, args):
    ds, call = api
    with pytest.raises(ToolError):
        call(**args)
    ds.fetch.assert_not_called()
