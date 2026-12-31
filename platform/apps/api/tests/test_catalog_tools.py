import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from app.mcp import server
from app.ds.client import DolphinSchedulerClient, DSSettings, DSClientError


def call(tool, **params):
    result = asyncio.run(server.server.call_tool('dolphinscheduler_' + tool, params))
    return json.loads(result.content[0].text)


@pytest.fixture
def ds(monkeypatch):
    client = AsyncMock()
    monkeypatch.setattr(server, '_client', lambda: client)
    monkeypatch.setattr(server, '_record_tool_audit', lambda *_: None)
    return client


@pytest.mark.parametrize('tool,rows,field', [
    ('list_tenants', [{'tenantCode': 'demo', 'password': 'hidden'}], 'tenantCode'),
    ('list_worker_groups', ['default'], 'name'),
    ('list_environments', [{'code': 9007199254740993, 'config': 'hidden'}], 'code'),
    ('list_queues', [{'id': 1, 'secret': 'hidden'}], 'id'),
])
def test_safe_inventory(ds, tool, rows, field):
    getattr(ds, tool).return_value = {'data': rows}
    result = call(tool)
    assert result['complete'] and field in result['items'][0] and 'hidden' not in str(result)
    if field == 'code':
        assert result['items'][0]['code'] == '9007199254740993'
    getattr(ds, tool).return_value = {'data': rows * 2}
    with pytest.raises(ToolError):
        call(tool)


def test_matrix_and_validators(ds):
    ds.discover_capabilities.return_value = {'version': '3.2.0'}
    matrix = {x['taskType']: x for x in call('get_task_capabilities')['items']}
    assert matrix['SQL']['create'] and set(matrix['SPARK']['updateFields']) == {'mainArgs', 'driverCores', 'driverMemory', 'executorCores', 'executorMemory', 'numExecutors'}
    assert not matrix['HTTP']['update']
    assert isinstance(call('list_business_validators')['names'], list)


def test_data_source_probe(ds):
    for payload in [{'success': True}, {'code': 0, 'data': False}, {'code': 0, 'success': False}]:
        ds.test_data_source.return_value = payload
        assert call('test_data_source', data_source_id=4)['status'] == 'unverified'
    ds.test_data_source.return_value = {'code': 0, 'msg': 'hidden'}
    assert call('test_data_source', data_source_id=4) == {'dataSourceId': 4, 'status': 'passed'}


def test_connection_contract_and_refresh(monkeypatch):
    paths = []
    def handle(request):
        assert request.method == 'GET'
        paths.append(request.url.path)
        if request.url.path == '/v3/api-docs':
            return httpx.Response(200, json={'info': {'version': '3.2.0'}, 'paths': {
                '/datasources/{id}/connect-test': {'get': {'operationId': 'connectionTest'}}}})
        return httpx.Response(200, json={'code': 0})
    ds = DolphinSchedulerClient(DSSettings('http://localhost', 'dummy'), httpx.MockTransport(handle))
    monkeypatch.setattr(server, '_client', lambda: ds)
    monkeypatch.setattr(server, '_record_tool_audit', lambda *_: None)
    assert call('test_data_source', data_source_id=42)['status'] == 'passed'
    call('discover_capabilities')
    assert paths == ['/v3/api-docs', '/datasources/42/connect-test']
    call('discover_capabilities', refresh=True)
    ds._openapi_at -= 301
    call('discover_capabilities')
    assert paths.count('/v3/api-docs') == 3
    assert call('get_request_budget')['remaining'] == 56
    for _ in range(56):
        ds._claim_request()
    assert call('get_request_budget')['retryAfterSeconds'] > 0
    with pytest.raises(DSClientError):
        ds._claim_request()


def test_tool_metrics_and_connection_isolation(monkeypatch):
    from app.ds import transport
    from app.ds.transport import connection_scope, outbound
    original = httpx.AsyncClient
    created = []
    def make(**kwargs):
        created.append(original(**kwargs))
        return created[-1]
    monkeypatch.setattr(transport.httpx, 'AsyncClient', make)
    a, b = (server._client_for(DSSettings('http://localhost', user)) for user in ('a', 'b'))
    assert a is not b and server._client_for(DSSettings('http://localhost', 'a')) is a

    async def exercise():
        async with connection_scope():
            for owner in (a, b, a):
                async with outbound(owner, timeout=3, headers={'token': owner._token}) as current:
                    assert current.headers['token'] == owner._token
        assert len(created) == 2 and all(c.is_closed for c in created)
    asyncio.run(exercise())
    with pytest.raises(ToolError):
        call('get_mcp_version', limit=1000)
    stats = server.server.tool_metrics()['dolphinscheduler_get_mcp_version']
    assert stats['failures'] >= 1 and stats['p95Ms'] >= 0


def test_initialize_once_per_engine(monkeypatch):
    from app import database
    from unittest.mock import Mock
    create = Mock(wraps=database.Base.metadata.create_all)
    monkeypatch.setattr(database.Base.metadata, 'create_all', create)
    for _ in range(2):
        engine = database.make_engine('sqlite:///:memory:')
        database.ensure_schema(engine)
        database.ensure_schema(engine)
        engine.dispose()
    assert create.call_count == 2
