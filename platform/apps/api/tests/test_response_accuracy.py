import asyncio
from unittest.mock import AsyncMock

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from app.mcp import server as s


@pytest.mark.parametrize('total,page,count,complete,more', [
    (45, 3, 0, False, False), (5, 1, 1, False, False), (45, 3, 5, True, False),
    (0, 1, 0, True, False), (20, 2, 0, False, False), (40, 1, 20, False, True),
])
def test_exact_final_page(total, page, count, complete, more):
    assert s._page_metadata({'total': total}, page, 20, count) == (total, complete, more)


def test_page_position_and_overrun():
    for payload in [{'total': 25, 'currentPage': 1}, {'total': 21}, {'total': 25, 'start': 0}]:
        with pytest.raises(ToolError):
            s._page_metadata(payload, 2, 20, 2)


def test_log_resume_does_not_skip_hidden_lines():
    lines = ['x' * 500] * 25 + ['OutOfMemoryError']
    first = s._safe_log_excerpt({'data': '\n'.join(lines)}, '1', 0, 200)
    assert first.nextSkipLineNum == 19 and not first.complete
    rest = s._safe_log_excerpt({'data': '\n'.join(lines[first.nextSkipLineNum:])}, '1', first.nextSkipLineNum, 200)
    assert first.excerpt.splitlines() + rest.excerpt.splitlines() == lines
    assert rest.complete and rest.nextSkipLineNum == len(lines)


@pytest.mark.parametrize('key', ['taskList', 'taskInstanceList', 'totalList', None])
def test_failure_diagnosis(monkeypatch, key):
    ds = AsyncMock()
    monkeypatch.setattr(s, '_client', lambda: ds)
    ds.get_workflow_instance.return_value = {'data': dict(id=77, processDefinitionCode=44, state='FAILURE')}
    tasks = [dict(id=5, processInstanceId=77, state='FAILURE', retryTimes=2)]
    ds.list_instance_tasks.return_value = {'data': {key: tasks} if key else tasks}
    result = asyncio.run(s.dolphinscheduler_diagnose_instance('12', '44', '77'))
    assert result['failedTasks'][0]['taskInstanceId'] == 5 and result['taskCount'] == 1
    tasks[0]['processInstanceId'] = 88
    with pytest.raises(ToolError):
        asyncio.run(s.dolphinscheduler_diagnose_instance('12', '44', '77'))


def test_return_instance_version():
    data = {'total': 1, 'totalList': [dict(id=77, processDefinitionCode=44, processDefinitionVersion=8)]}
    assert s._instance_page(data, '12', '44', 1, 20).items[0].processDefinitionVersion == 8
