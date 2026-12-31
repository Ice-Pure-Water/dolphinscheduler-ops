import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.orm import sessionmaker

from app.database import make_engine, ensure_schema
from app.ds.jobs import create_job
from app.mcp import diagnostics_tools as diag


@pytest.fixture
def fixture(monkeypatch):
    db = make_engine('sqlite:///:memory:')
    ensure_schema(db)
    sessions = sessionmaker(bind=db, expire_on_commit=False)
    monkeypatch.setattr(diag, 'SessionLocal', sessions)
    ds = AsyncMock(base_url='https://example.invalid')
    ds._token = 'private-token'
    monkeypatch.setenv('DS_API_URL', ds.base_url)
    monkeypatch.setenv('DS_ACCESS_TOKEN', ds._token)
    ds.request_budget = lambda: {'remaining': 10}
    ds.discover_capabilities.return_value = {'version': '3.2.0'}
    ds.list_projects.return_value = {'data': {'total': 1, 'totalList': [{'code': 12, 'name': 'PRIVATE'}]}}
    mcp = MCPServer('diagnostics')
    diag.register(mcp, lambda: ds, lambda *_: None)
    def run(name, **args):
        response = asyncio.run(mcp.call_tool('dolphinscheduler_' + name, args))
        assert 'PRIVATE' not in str(response) and 'private-token' not in str(response)
        return json.loads(response.content[0].text)
    yield ds, sessions, run
    ds.deploy_operation.assert_not_called()
    db.dispose()


def test_local_history(fixture):
    ds, sessions, run = fixture
    now = datetime.now(UTC)
    args = dict(start_utc=(now-timedelta(hours=1)).isoformat(), end_utc=(now+timedelta(hours=1)).isoformat())
    with sessions.begin() as session:
        for index in range(2):
            create_job(session, kind='deploy', provider_id='mcp', idempotency_key=f'PRIVATE-local-key-{index}',
                       request={'sql': 'PRIVATE'}, project_code=str(12+index), workflow_code='45')
    assert not run('get_operation_history', **args, limit=1)['complete']
    assert len(run('get_operation_history', **args, project_code='12')['items']) == 1
    assert not run('get_operation_history', **args, status='failed')['items']
    ds._token = 'other'
    assert not run('get_operation_history', **args)['items']
    with pytest.raises(ToolError):
        run('get_operation_history', **args, definition_code='99')


def test_health(fixture):
    ds, _, run = fixture
    assert run('get_mcp_health_report')['ds']['status'] == 'not_checked'
    ds.discover_capabilities.assert_not_awaited()
    result = run('get_mcp_health_report', check_ds=True)
    assert result['tools']['total'] == 2 and result['ds']['status'] == 'reachable'
    assert result['storage']['readable'] and not result['writePermissionVerified']
    ds.list_projects.return_value = {'data': {'total': 1, 'totalList': []}}
    assert not run('get_mcp_health_report', check_ds=True)['healthy']
