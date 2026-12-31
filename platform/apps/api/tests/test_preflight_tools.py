import asyncio
from hashlib import sha256
from unittest.mock import AsyncMock

import pytest
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from app.ds.client import DSClientError
from app.mcp import preflight_tools, server


def page(*rows):
    return {'data': {'totalList': list(rows), 'total': len(rows)}}


PATH = '/demo/a.jar'
FILE = {'id': 123, 'fullName': PATH, 'tenantCode': 'demo', 'type': 'FILE', 'directory': False}
BINDING = {'full_name': PATH, 'resource_id': '123'}


def workflow(resource_id=123):
    return dict(workflow_name='demo', tenant_code='demo', steps=[{
        'name': 'spark', 'id': 's', 'task_type': 'SPARK', 'dependencies': [], 'task_params': {
            'mainJar': {'resourceName': PATH, 'id': resource_id}, 'programType': 'JAVA',
            'deployMode': 'cluster', 'mainArgs': 'private argument', 'mainClass': 'demo.Main'}}])


@pytest.fixture
def ds(monkeypatch):
    ds = AsyncMock()
    ds.list_projects.return_value = page({'code': 12, 'name': 'demo'})
    ds.discover_capabilities.return_value = {'version': '3.2.0'}
    ds.list_tenants.return_value = {'data': [{'tenantCode': 'demo'}]}
    ds.list_worker_groups.return_value = {'data': ['default']}
    ds.list_resources.return_value = page(FILE)
    ds.view_resource.return_value = {'data': 'private text'}
    ds.get_workflow_definition.return_value = {'data': {'processDefinition': {
        'projectCode': 12, 'code': 42, 'releaseState': 'ONLINE', 'version': 2}, 'taskDefinitionList': [dict(code=501, taskType='SQL')]}}
    ds.list_workflow_versions.return_value = page({'projectCode': 12, 'code': 42, 'version': 2})
    monkeypatch.setattr(server, '_client', lambda: ds)
    monkeypatch.setattr(server, '_record_tool_audit', lambda *_: None)
    monkeypatch.delenv('DS_ALLOWED_RESOURCE_PREFIXES', raising=False)
    yield ds
    ds.deploy_operation.assert_not_called()
    ds.check_deployment_contract.assert_not_called()


@pytest.fixture
def call(ds):
    mcp = MCPServer('test')
    preflight_tools.register(mcp, lambda: ds, lambda *_: None, server._data_source_page, server._project_page)

    def invoke(name, **kwargs):
        result = asyncio.run(mcp.call_tool('dolphinscheduler_' + name, kwargs))
        assert not result.is_error
        assert 'private' not in str(result)
        return result.structured_content
    return invoke


def check(work):
    return asyncio.run(server.dolphinscheduler_preflight_workflow(project_code='12', **work))


@pytest.mark.parametrize('change', [{'id': 321}, {'id': None}, {'fullName': '/other/a.jar'},
                                   {'tenantCode': 'other'}, {'type': 'UDF'}, {'directory': True}])
def test_mismatched_resource_blocks_both_tools(ds, call, change):
    ds.list_resources.return_value = page({**FILE, **change})
    assert not check(workflow())['ready']
    assert not call('validate_resource_bindings', tenant_code='demo', bindings=[BINDING])['verified']


def test_no_loss_of_binding_pairs_or_conflicting_ids(ds):
    work = workflow()
    params = work['steps'][0]['task_params']
    params['resourceList'] = [{'fullName': PATH, 'id': 321}]
    assert not check(work)['ready']
    params['resourceList'] = [{'fullName': PATH, 'id': 123}]
    assert check(work)['ready']
    params['resourceList'] = [{'fullName': PATH, 'id': 123, 'tenantCode': 'other'}]
    assert not check(work)['ready']
    params['resourceList'] = [{'fullName': '/demo/b.jar', 'id': 321}]
    ds.list_resources.return_value = page({**FILE, 'id': 321}, {**FILE, 'fullName': '/demo/b.jar'})
    assert not check(work)['ready']


def test_valid_resource_checksum_and_postread_drift(ds, call):
    spec = {**BINDING, 'expected_sha256': sha256(b'private text').hexdigest()}
    assert call('validate_resource_bindings', tenant_code='demo', bindings=[spec])['verified']
    assert not call('validate_resource_bindings', tenant_code='demo',
                    bindings=[{**spec, 'expected_sha256': '0' * 64}])['verified']
    ds.list_resources.side_effect = [page(FILE), page({**FILE, 'id': 999})]
    assert not call('validate_resource_bindings', tenant_code='demo', bindings=[spec])['verified']


def test_resource_scan_incomplete_and_duplicate_pages(ds, call):
    rows = [{'id': i, 'fullName': f'/demo/{i}/a.jar'} for i in range(1, 51)]
    first = {'data': {'total': 51, 'totalList': rows}}
    last = {'data': {'total': 51, 'totalList': [FILE]}}
    ds.list_resources.side_effect = [first, last]
    assert call('validate_resource_bindings', tenant_code='demo', bindings=[BINDING])['verified']
    for bad in ({'total': 51, 'totalList': [FILE]}, {'total': 1, 'totalList': [FILE], 'hasMore': True},
                {'total': 2, 'totalList': [FILE, FILE]}):
        ds.list_resources.side_effect = [{'data': bad}]
        assert not call('validate_resource_bindings', tenant_code='demo', bindings=[BINDING])['verified']


def subflow(pinned=True):
    params = {'processDefinitionCode': 42}
    if pinned:
        params['processDefinitionVersion'] = 2
    return dict(workflow_name='demo', tenant_code='demo', steps=[dict(
        id='child', name='child', task_type='SUB_PROCESS', task_params=params, dependencies=[])])


@pytest.mark.parametrize('history', [page({'code': 42, 'version': 1}), page({'code': 43, 'version': 2}),
                                     page({'projectCode': 13, 'code': 42, 'version': 2}),
                                     {'data': {'total': 2, 'totalList': [{'code': 42, 'version': 2}]}}])
def test_invalid_child_history_rejects_readiness(ds, history):
    ds.list_workflow_versions.return_value = history
    assert not check(subflow())['ready']
    ds.list_workflow_versions.assert_awaited_once_with('12', '42', 1, 100)


def test_unpinned_offline_child_not_ready(ds):
    ds.get_workflow_definition.return_value['data']['processDefinition']['releaseState'] = 'OFFLINE'
    assert not check(subflow(False))['ready']
    ds.list_workflow_versions.assert_not_called()


def test_batch_isolates_invalid_inputs_and_checks_each_binding(ds, call):
    ds.list_resources.side_effect = [page(FILE), DSClientError('timeout', 'private text')]
    args = [workflow(), {'extra': 'private text'}, {**workflow(), 'tenant_code': 'different'}, workflow(321)]
    result = call('batch_preflight_workflows', project_code='12', workflows=args)
    assert [item['ready'] for item in result['items']] == [True, False, False, False]
    assert not result['ready'] and not result['writePermissionVerified']
    ds.list_projects.assert_awaited_once()
    ds.list_worker_groups.assert_awaited_once()
    ds.list_tenants.assert_awaited_once()
    assert ds.list_resources.await_count == 2
    assert call('batch_preflight_workflows', project_code='12', workflows=[subflow()])['ready']
    assert ds.list_projects.await_count == 2


def test_batch_and_binding_limits(call, ds):
    with pytest.raises(ToolError):
        call('batch_preflight_workflows', project_code='12', workflows=[workflow()] * 11)
    with pytest.raises(ToolError):
        call('validate_resource_bindings', tenant_code='demo', bindings=[BINDING] * 21)
    ds.list_resources.assert_not_called()


def test_conflicting_versions_do_not_pass_in_separate_checks(ds):
    work = subflow()
    other = dict(work['steps'][0], id='second', name='second',
                 task_params={'processDefinitionCode': 42, 'processDefinitionVersion': 3})
    work['steps'].append(other)
    assert not check(work)['ready']
    ds.get_workflow_definition.assert_not_called()


def test_dependent_uses_deployment_target_validation(ds):
    item = {'projectCode': 12, 'definitionCode': 42, 'depTaskCode': 55, 'cycle': 'day', 'dateValue': 'today'}
    params = {'dependence': {'relation': 'AND', 'dependTaskList': [{'relation': 'AND', 'dependItemList': [item]}]}}
    work = dict(workflow_name='validate', tenant_code='demo', steps=[dict(
        name='wait', id='wait', dependencies=[], task_type='DEPENDENT', task_params=params)])
    assert not check(work)['ready']
    ds.get_workflow_definition.return_value['data']['taskDefinitionList'] = [{'code': 55, 'taskType': 'SQL'}]
    assert check(work)['ready']


@pytest.mark.parametrize('field', ['type', 'tenantCode'])
def test_missing_tenant_or_type_explicitly_scoped(ds, call, field):
    ds.list_resources.return_value = page({k: v for k, v in FILE.items() if k != field})
    result = check(workflow())
    assert result['ready'] and result['checks'][-1]['evidence'][field] == 'request_scope'
    ds.list_resources.assert_awaited_once_with('/demo', 'demo', 'FILE', 1, 50)
    validation = call('validate_resource_bindings', tenant_code='demo', bindings=[BINDING])
    assert validation['verified'] and validation['items'][0]['evidence'][field] == 'request_scope'


def test_lookup_shares_directory_but_not_binding_decisions(ds, call):
    ds.list_resources.return_value = page(FILE, {**FILE, 'id': 456, 'fullName': '/demo/b.jar'})
    result = call('validate_resource_bindings', tenant_code='demo', bindings=[BINDING,
        {'full_name': '/demo/b.jar', 'resource_id': 123}, {'full_name': '/demo/b.jar', 'resource_id': 456}])
    assert [row['status'] for row in result['items']] == ['passed', 'blocked', 'passed']
    ds.list_resources.assert_awaited_once()
