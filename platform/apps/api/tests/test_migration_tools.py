import asyncio
from unittest.mock import AsyncMock

import pytest
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from app.ds.restore_plan import restore_plan
from app.mcp import migration_tools, server


def flow(code, child=None, version=1):
    task = dict(code=101, name='task', taskType='SHELL', taskParams=dict(rawScript='PRIVATE', resourceList=[], localParams=[]))
    if child is not None:
        task.update(taskType='SUB_PROCESS', taskParams=dict(processDefinitionCode=child, processDefinitionVersion=version))
    return dict(processDefinition=dict(code=code, name='demo', version=1, releaseState='ONLINE', projectCode=12),
                taskDefinitionList=[task], processTaskRelationList=[dict(preTaskCode=0, postTaskCode=101)])


def test_restore_graph():
    plan = restore_plan('12', [flow(1, 3), flow(2, 3), flow(3)])
    assert plan['complete'] and plan['batches'] == [['3'], ['1', '2']]
    plan = restore_plan('12', [flow(1, 2), flow(2, 1)])
    assert plan['cycle'] and not plan['order'] and not plan['complete']
    assert not restore_plan('12', [flow(1, 2)])['complete']
    assert restore_plan('12', [flow(1, 2, 4), flow(2)])['conflicts']
    with pytest.raises(ValueError):
        restore_plan('12', [flow(1), flow(1)])


@pytest.fixture
def check():
    ds = AsyncMock()
    ds.discover_capabilities.return_value = {'version': '3.2.0'}
    ds.list_projects.return_value = {'data': {'total': 1, 'totalList': [{'code': 13, 'name': 'target'}]}}
    ds.list_workflow_definitions.return_value = {'data': {'total': 1, 'totalList': [{'code': 20, 'name': 'Existing'}]}}
    ds.get_workflow_definition.return_value = {'data': flow(11)}
    ds.list_tenants.return_value = {'data': [{'tenantCode': 'demo'}]}
    ds.list_worker_groups.return_value = {'data': ['default']}
    mcp = MCPServer('test')
    migration_tools.register(mcp, lambda: ds, lambda *_: None, server._data_source_page, server._project_page)
    def invoke(name, **kw):
        result = asyncio.run(mcp.call_tool('dolphinscheduler_' + name, kw))
        assert 'PRIVATE' not in str(result)
        return result.structured_content
    yield invoke
    ds.deploy_operation.assert_not_awaited()


def test_plan_and_validate(check):
    assert check('get_restore_plan', project_code='12', definition_codes=['11'])['complete']
    with pytest.raises(ToolError):
        check('get_restore_plan', project_code='12', definition_codes=['12'])
    def validate(**changes):
        entry = dict(definition_code='11', tenant_code='demo', target_name='new', mappings={'workers': {'default': 'default'}})
        return check('validate_project_migration', source_project_code='12', target_project_code='13', workflows=[{**entry, **changes}])
    assert validate()['ready']
    assert not validate(mappings={})['ready']
    assert validate(target_name='ExIsTinG')['items'][0]['reason'] == 'target_name_conflict'
    assert validate(expected_source_digest='0'*64)['items'][0]['reason'] == 'source_changed'


@pytest.mark.parametrize('scenario', ['cycle', 'nested_offline', 'nested_pin'])
def test_preflight_never_accepts_incomplete_descendants(scenario):
    client = AsyncMock()
    client.discover_capabilities.return_value = {'version': '3.2.0'}
    client.list_projects.return_value = {'data': {'total': 1, 'totalList': [{'code': 12, 'name': 'demo'}]}}
    client.list_tenants.return_value = {'data': [{'tenantCode': 'demo'}]}
    client.list_worker_groups.return_value = {'data': ['default']}
    docs = {'22': flow(22, 33, 99 if scenario == 'nested_pin' else 1),
            '33': flow(33, 22 if scenario == 'cycle' else None)}
    if scenario == 'nested_offline':
        docs['33']['processDefinition']['releaseState'] = 'OFFLINE'
    client.get_workflow_definition.side_effect = lambda project, code: {'data': docs[code]}
    client.list_workflow_versions.side_effect = lambda project, code, *args: {
        'data': {'total': 1, 'totalList': [{'code': int(code), 'version': 1}]}}
    result = asyncio.run(migration_tools.preflight(client, '12', 'root', [dict(
        id='a', name='a', dependencies=[], task_type='SUB_PROCESS', task_params={'processDefinitionCode': 22}
    )], 'demo', 'default', [], server._data_source_page, server._project_page))
    assert result['ready'] is False
    assert client.get_workflow_definition.await_count >= 2
    client.deploy_operation.assert_not_called()
