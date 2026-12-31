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


@pytest.fixture
def isolated_http(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    monkeypatch.setenv('DS_MCP_HTTP_API_KEY', 'test-only')
    monkeypatch.setenv('DS_MCP_GITHUB_WEBHOOK_SECRET', 'test-webhook')
    monkeypatch.delenv('DS_MCP_RUNTIME_CONFIG_FILE', raising=False)
    from app.mcp import http_server, runtime
    controller = runtime.RuntimeController()
    monkeypatch.setattr(http_server, 'RuntimeController', lambda: controller)
    monkeypatch.setattr(http_server, '_restart_after_response', AsyncMock())
    git = Mock(return_value=SimpleNamespace(returncode=0, stdout='{"ok":true,"updated":false,"current":"example"}'))
    monkeypatch.setattr(runtime.subprocess, 'run', git)
    return controller, http_server.build_app(), git


def test_deferred_update_keeps_serving_and_retries_on_demand(isolated_http, monkeypatch):
    from app.mcp import runtime
    controller, app, git = isolated_http
    monkeypatch.setattr(runtime, 'UPDATE_DRAIN_SECONDS', 0.02)
    controller.begin_request()

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://localhost',
                                     headers={'x-api-key': 'test-only'}) as client:
            first = await asyncio.wait_for(client.post('/admin/reload'), 1)
            assert first.status_code == 200
            status = first.json()['optimization']['githubUpdate']
            assert status['status'] == 'deferred' and status['trigger'] == 'daily'
            assert status['deferredCount'] == 1 and status['reason'] == 'active_requests'
            assert status['retryAt'] > status['startedAt'] and status['durationMs'] > 0
            assert not controller.update_gate.locked()
            assert controller.active_requests() == 1
            controller.finish_request()
            assert (await client.post('/admin/reload')).status_code == 200
            git.assert_not_called()
            # Expire the cooldown without sleeping for a minute.
            controller._retry_after = 1.e-9
            assert controller.github_update_due()
            assert (await client.get('/healthz')).status_code == 200
            assert (await client.get('/metrics')).status_code == 200
            git.assert_not_called()
            retry = (await client.post('/admin/reload')).json()['optimization']['githubUpdate']
            assert retry['status'] == 'current' and retry['trigger'] == 'retry'
            assert retry['lastCheckAt'] and retry['deferredCount'] == 1 and 'retryAt' not in retry
            assert not controller.github_update_due()
            git.assert_called_once()
    asyncio.run(exercise())


def test_push_deferred_after_recent_check_retries_and_restarts_once(isolated_http, monkeypatch):
    from app.mcp import http_server, runtime
    controller, app, git = isolated_http
    monkeypatch.setattr(runtime, 'UPDATE_DRAIN_SECONDS', 0.02)
    body = json.dumps({'ref': 'refs/heads/main', 'repository': {'full_name': 'Ice-Pure-Water/dolphinscheduler-ops'}}).encode()
    signature = hmac.new(b'test-webhook', body, hashlib.sha256).hexdigest()
    headers = {'x-github-event': 'push', 'x-hub-signature-256': 'sha256=' + signature}

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://localhost',
                                     headers={'x-api-key': 'test-only'}) as client:
            assert (await client.post('/admin/reload')).status_code == 200
            assert not controller.github_update_due()
            controller.begin_request()
            for _ in range(2):
                response = await asyncio.wait_for(client.post('/admin/github/push', content=body, headers=headers), 1)
                assert response.status_code == 202 and response.json()['reason'] == 'deferred'
                status = response.json()['githubUpdate']
                assert status['trigger'] == 'webhook' and status['deferredCount'] == 1
            controller.finish_request()
            git.assert_called_once()
            git.return_value.stdout = '{"ok":true,"updated":true,"current":"new"}'
            controller._retry_after = 1.e-9
            for path in ['/admin/reload', '/healthz', '/metrics']:
                response = await client.post(path) if path == '/admin/reload' else await client.get(path)
                assert response.status_code == 503 and response.headers['retry-after'] == '2'
            assert git.call_count == 2 and controller.active_requests() == 0
            http_server._restart_after_response.assert_awaited_once_with(controller)
    asyncio.run(exercise())


def test_probes_bypass_drain_and_git_but_keep_auth(isolated_http, monkeypatch):
    import threading
    from types import SimpleNamespace
    from app.mcp import http_server
    controller, app, git = isolated_http
    monkeypatch.setattr(http_server, 'UPDATE_GATE_TIMEOUT', 0.05)
    release = threading.Event()

    def slow_git(*args, **kwargs):
        assert release.wait(4)
        return SimpleNamespace(returncode=0, stdout='{"ok":true,"updated":false,"current":"example"}')

    git.side_effect = slow_git

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://localhost') as client:
            auth = {'Authorization': 'Bearer test-only'}
            controller.begin_request()
            pending = asyncio.create_task(client.post('/admin/reload', headers=auth))
            try:
                for phase in ('draining', 'checking'):
                    async with asyncio.timeout(1):
                        while controller.report()['githubUpdate']['status'] != phase:
                            await asyncio.sleep(0.005)
                        for url in ('/healthz', '/metrics'):
                            assert (await client.get(url)).status_code == 401
                            response = await client.get(url, headers=auth)
                            assert response.status_code == 200
                            data = response.json()
                            status = data.get('optimization', data)['githubUpdate']
                            assert status['status'] == phase
                            assert status['activeRequests'] == (1 if phase == 'draining' else 0)
                    if phase == 'draining':
                        controller.finish_request()
                busy = await asyncio.wait_for(client.post('/admin/reload', headers=auth), 1)
                assert busy.status_code == 503 and busy.headers['retry-after'] == '2'
                assert busy.json()['reason'] == 'update_busy'
                assert not pending.done()
            finally:
                release.set()
            assert (await pending).status_code == 200
            assert controller.active_requests() == 0 and not controller.update_gate.locked()
            git.assert_called_once()
    asyncio.run(exercise())


def test_cancelled_drain_releases_gate_and_preserves_retry(isolated_http):
    controller, app, git = isolated_http

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://localhost',
                                     headers={'x-api-key': 'test-only'}) as client:
            controller.begin_request()
            pending = asyncio.create_task(client.post('/admin/reload'))
            async with asyncio.timeout(1):
                while not controller.update_gate.locked():
                    await asyncio.sleep(0)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert not controller.update_gate.locked() and controller.active_requests() == 1
            assert controller.report()['githubUpdate']['reason'] == 'cancelled'
            controller.finish_request()
            git.assert_not_called()
            assert controller.github_update_due()
            assert (await client.post('/admin/reload')).status_code == 200
            git.assert_called_once()
    asyncio.run(exercise())


def test_updater_failure_preserves_current_service(isolated_http):
    controller, app, git = isolated_http
    git.return_value.stdout = '[]'

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://localhost',
                                     headers={'x-api-key': 'test-only'}) as client:
            assert (await client.post('/admin/reload')).status_code == 200
            status = (await client.get('/metrics')).json()['githubUpdate']
            assert status['status'] == 'check_failed' and status['lastCheckAt'] is not None
            assert status['activeRequests'] == 0 and not status['restartPending']
            assert not controller.update_gate.locked()
            git.assert_called_once()
    asyncio.run(exercise())
