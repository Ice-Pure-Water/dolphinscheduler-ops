import asyncio
import hashlib
import hmac
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from app.mcp import server


def workflow():
    return {
        'processDefinition': {'projectCode': 12, 'code': 42, 'version': 7},
        'taskDefinitionList': [
            {'code': n, 'taskType': 'SHELL', 'taskParams': {'rawScript': 'SECRET_SENTINEL'}}
            for n in range(1, 7)
        ],
        'processTaskRelationList': [
            {'preTaskCode': a, 'postTaskCode': b}
            for a, b in [(0, 1), (1, 2), (2, 3), (2, 4), (3, 5), (4, 5)]
        ],
    }


def test_impact_diamond_and_disconnected_task(monkeypatch):
    client = AsyncMock()
    client.get_workflow_definition.return_value = {'data': workflow()}
    monkeypatch.setattr(server, '_client', lambda: client)
    monkeypatch.setattr(server, '_record_tool_audit', lambda *_: None)
    result = asyncio.run(server.server.call_tool('dolphinscheduler_get_task_impact', {
        'project_code': '12', 'definition_code': '42', 'task_code': '2',
    }))
    client.get_workflow_definition.assert_awaited_once_with('12', '42')
    assert 'SECRET_SENTINEL' not in str(result)
    data = json.loads(result.content[0].text)
    assert data['definitionVersion'] == 7
    assert data['directUpstream'] == data['allUpstream'] == ['1']
    assert data['directDownstream'] == ['3', '4']
    assert data['allDownstream'] == ['3', '4', '5']
    assert server._task_impact(workflow(), '12', '42', '6').allUpstream == []


@pytest.mark.parametrize('problem', ['cycle', 'missing', 'project', 'definition', 'unknown', 'duplicate', 'cross_project', 'bad_switch'])
def test_invalid_graph_is_not_an_empty_impact(problem):
    data = workflow()
    edges = data['processTaskRelationList']
    if problem == 'cross_project':
        data['taskDefinitionList'][1]['projectCode'] = 13
    if problem == 'bad_switch':
        data['taskDefinitionList'][1].update(taskType='SWITCH', taskParams='invalid')
    if problem == 'cycle':
        edges.append({'preTaskCode': 5, 'postTaskCode': 2})
    if problem == 'missing':
        del data['processTaskRelationList']
    if problem == 'project':
        del data['processDefinition']['projectCode']
    if problem == 'definition':
        data['processDefinition']['code'] = 43
    if problem == 'duplicate':
        edges.append(edges[0])
    with pytest.raises(ToolError):
        server._task_impact(data, '12', '42', '99' if problem == 'unknown' else '2')


@pytest.mark.parametrize('last,total,complete', [(51, 51, True), (1, 51, False), (51, 52, False), (None, 51, False)])
def test_project_scan_checks_all_pages(last, total, complete):
    client = AsyncMock()
    client.list_projects.side_effect = [
        {'total': 51, 'totalList': [{'code': n, 'name': str(n)} for n in range(1, 51)]},
        {'total': total, 'totalList': [] if last is None else [{'code': last, 'name': 'target'}]},
    ]
    matches, verified = asyncio.run(server._find_project_by_name(client, 'target'))
    assert verified is complete
    if verified:
        assert [m.projectCode for m in matches] == ['51']


def test_signed_webhook_does_not_wait_on_itself(monkeypatch):
    monkeypatch.setenv('DS_MCP_HTTP_API_KEY', 'test-only')
    monkeypatch.setenv('DS_MCP_GITHUB_WEBHOOK_SECRET', 'test-webhook')
    monkeypatch.delenv('DS_MCP_RUNTIME_CONFIG_FILE', raising=False)
    from app.mcp import http_server
    controller = http_server.RuntimeController()
    monkeypatch.setattr(http_server, 'RuntimeController', lambda: controller)
    calls = []

    def check(*, force):
        calls.append((force, controller.active_requests()))
        return True

    restart = AsyncMock()
    monkeypatch.setattr(http_server, '_restart_after_response', restart)
    monkeypatch.setattr(controller, 'restart_pending', lambda: bool(calls))
    monkeypatch.setattr(controller, 'claim_restart', lambda: bool(calls) and not restart.await_count)

    monkeypatch.setattr(controller, 'check_github_update_daily', check)
    monkeypatch.setattr(controller, 'github_update_due', lambda: False)
    app = http_server.build_app()

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://localhost') as client:
            assert (await client.get('/healthz', headers={'x-api-key': 'test-only'})).status_code == 200
            assert controller.active_requests() == 0
            body = json.dumps({'ref': 'refs/heads/main', 'repository': {'full_name': 'Ice-Pure-Water/dolphinscheduler-ops'}}).encode()
            headers = {'x-github-event': 'push'}
            path = '/admin/github/push'
            assert (await client.post(path, content=body, headers=headers)).status_code == 401
            headers['x-hub-signature-256'] = 'sha256=' + hmac.new(b'test-webhook', body, hashlib.sha256).hexdigest()
            controller.begin_request()
            pending = asyncio.create_task(client.post(path, content=body, headers=headers))
            async with asyncio.timeout(2):
                while not controller.update_gate.locked():
                    await asyncio.sleep(0)
            assert not calls
            controller.finish_request()
            response = await asyncio.wait_for(pending, timeout=3)
            assert response.status_code == 202 and response.json()['accepted']
            restart.assert_awaited_once_with(controller)
            duplicate = await client.post(path, content=body, headers=headers)
            assert duplicate.json()['reason'] == 'restart_pending'
            retry = await client.get('/healthz', headers={'x-api-key': 'test-only'})
            assert retry.status_code == 503 and retry.headers['retry-after'] == '2'
            assert calls == [(True, 0)]
            assert controller.active_requests() == 0

    asyncio.run(exercise())
