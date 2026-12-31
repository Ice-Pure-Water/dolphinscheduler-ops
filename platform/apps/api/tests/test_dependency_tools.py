import asyncio
import json
from unittest.mock import AsyncMock, Mock, call

import pytest
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from app.ds.client import DSClientError
from app.ds.dependencies import verify_tasks
from app.ds.deployment import _verify_children, verify_subprocess_bindings
from app.mcp.dependency_tools import register


def page(*rows):
    return dict(data=dict(total=len(rows), totalList=list(rows)))


def sub(code, target, **extra):
    return dict(code=code, taskType='SUB_PROCESS', taskParams=json.dumps(dict(processDefinitionCode=target, **extra)))


def dep(code, target, task=0, project=12):
    item = dict(projectCode=project, definitionCode=target, depTaskCode=task, cycle='day', dateValue='today')
    group = dict(relation='AND', dependItemList=[item])
    return dict(code=code, taskType='DEPENDENT', taskParams={'dependence': json.dumps(dict(relation='OR', dependTaskList=[group]))})


def workflow(code, *tasks, project=12, state='ONLINE'):
    return dict(processDefinition=dict(id=code, code=code, projectCode=project, releaseState=state, version=1),
                taskDefinitionList=list(tasks))


@pytest.fixture
def graph():
    docs = {('12', '10'): workflow(10, sub(101, 20), dep(102, 30), state='OFFLINE'),
            ('12', '20'): workflow(20, dep(201, 40, 401)),
            ('12', '30'): workflow(30, sub(301, 40, processDefinitionVersion=1)),
            ('12', '40'): workflow(40, dict(code=401, taskType='SQL', taskParams={'sql': 'private'})),
            ('13', '50'): workflow(50, dep(501, 10, 101), sub(502, 10, projectCode=12), project=13)}
    ds = AsyncMock()
    ds.get_workflow_definition.side_effect = lambda p, c: dict(data=docs[p, c])
    ds.list_workflow_versions.return_value = page(dict(projectCode=12, code=40, version=1))
    ds.list_projects.return_value = page(dict(code=12), dict(code=13))
    ds.list_workflow_definitions.side_effect = lambda p, *_: page(*[
        doc['processDefinition'] for (scope, _), doc in docs.items() if scope == p])
    ds.list_workflow_instances.return_value = page(dict(id=1, state='SUCCESS', processDefinitionCode=10))
    ds.list_schedules.return_value = page()
    server = MCPServer('test')
    audit = Mock()
    register(server, lambda: ds, audit)

    def invoke(name):
        tool = 'dolphinscheduler_' + name
        response = asyncio.run(server.call_tool(tool, dict(project_code='12', definition_code='10')))
        assert 'private' not in str(response)
        result = response.structured_content
        assert result['readOnly']
        audit.assert_called_with(tool, 'success' if result['complete'] else 'partial')
        return result

    yield docs, ds, invoke
    ds.deploy_operation.assert_not_called()
    ds.check_deployment_contract.assert_not_called()


def test_diamond_checks_late_pin_and_reads_once(graph):
    docs, ds, invoke = graph
    result = invoke('validate_recursive_dependencies')
    assert result['valid'] and len(result['dependencies']) == 3
    assert ds.get_workflow_definition.await_count == 4
    ds.list_workflow_versions.assert_awaited_once_with('12', '40', 1, 100)
    docs['12', '30']['taskDefinitionList'] = [sub(301, 40, processDefinitionVersion=2)]
    assert not invoke('validate_recursive_dependencies')['valid']
    docs['12', '30']['taskDefinitionList'] = [dep(301, 40, 499)]
    assert not invoke('validate_recursive_dependencies')['valid']


@pytest.mark.parametrize('last', [sub(401, 20), dep(401, 20)])
def test_mixed_cycle_outside_root(graph, last):
    docs, ds, invoke = graph
    docs['12', '40']['taskDefinitionList'] = [last]
    with pytest.raises(ToolError, match='循环'):
        asyncio.run(_verify_children(ds, '12', '10', [dict(processDefinitionCode=20)]))
    with pytest.raises(ToolError, match='循环'):
        asyncio.run(verify_subprocess_bindings(ds, '12', '10', {}, docs['12', '10']))
    assert not invoke('validate_recursive_dependencies')['valid']


def test_reverse_and_deletion_conditions(graph):
    docs, ds, invoke = graph
    result = invoke('get_reverse_dependencies')
    assert result['projectCount'] == 2 and result['workflowCount'] == 5
    assert {(r['projectCode'], r['taskCode'], r['type']) for r in result['references']} == {
        ('13', '501', 'DEPENDENT'), ('13', '502', 'SUB_PROCESS')}
    assert invoke('preview_workflow_deletion')['blockers'] == ['references']
    docs['13', '50']['taskDefinitionList'] = [dict(code=501, taskType='SQL')]
    result = invoke('preview_workflow_deletion')
    assert result['canDelete'] and result['expectedInstanceCount'] == 1
    ds.list_schedules.return_value = page(dict(id=5, processDefinitionCode=10, releaseState='OFFLINE'))
    ds.list_workflow_instances.return_value = page(dict(id=2, processDefinitionCode=10, state='PAUSE'))
    assert invoke('preview_workflow_deletion')['blockers'] == ['schedules', 'activeOrUnknownInstances']


@pytest.mark.parametrize('issue', ['incomplete', 'identity', 'malformed', 'denied', 'duplicate'])
def test_fail_closed(graph, issue):
    docs, ds, invoke = graph
    if issue == 'denied':
        ds.list_projects.side_effect = DSClientError('forbidden', 'private')
    elif issue == 'incomplete':
        ds.list_projects.return_value['data']['hasMore'] = True
    elif issue == 'identity':
        docs['13', '50']['processDefinition']['projectCode'] = 12
    elif issue == 'duplicate':
        docs['13', '50']['taskDefinitionList'][1]['code'] = 501
    else:
        docs['13', '50']['taskDefinitionList'][1]['taskParams'] = 'private'
    assert not invoke('get_reverse_dependencies')['complete']
    assert not invoke('preview_workflow_deletion')['canDelete']


def test_unchanged_sibling_does_not_extend_patch_scope(graph):
    docs, ds, _ = graph
    docs['12', '20']['taskDefinitionList'] = [dep(201, 50, project=13)]
    tasks = [dep(102, 50, project=13), dep(101, 20)]
    with pytest.raises(ToolError, match='指定项目'):
        asyncio.run(verify_tasks(ds, ('12', '10'), tasks, updated={'101': tasks[1]['taskParams']}))
    ds.get_workflow_definition.assert_awaited_once_with('12', '20')


def test_bare_subprocess_code_cannot_be_silently_ignored(graph):
    docs, _, invoke = graph
    docs['13', '50']['taskDefinitionList'] = [sub(502, 10)]
    result = invoke('preview_workflow_deletion')
    assert not result['canDelete'] and result['references'][0]['ambiguousProject']


def test_scans_second_project_page(graph):
    _, ds, invoke = graph
    ds.list_projects.side_effect = [dict(data=dict(total=101, totalList=[dict(code=12)] + [dict(code=i) for i in range(100, 199)])),
                                    dict(data=dict(total=101, totalList=[dict(code=13)]))]
    assert len(invoke('get_reverse_dependencies')['references']) == 2
    assert ds.list_projects.await_args_list == [call(1, 100), call(2, 100)]
