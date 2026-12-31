import asyncio
import json

import pytest
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from app.ds.client import DSClientError
from app.mcp.graph_tools import register

IMPACT = 'dolphinscheduler_get_workflow_impact'
COMPARE = 'dolphinscheduler_compare_workflow_versions'
SECRET = 'token=do-not-echo-script'


def definition(code, tasks=(), project=1, version=2, edges=()):
    return {
        'processDefinition': dict(code=code, version=version, projectCode=project, name=SECRET),
        'taskDefinitionList': list(tasks),
        'processTaskRelationList': [dict(preTaskCode=a, postTaskCode=b) for a, b in edges],
    }


def sub(target, pin=2):
    return dict(code=51, taskType='SUB_PROCESS', taskParams=json.dumps({
        'processDefinitionCode': target, 'processDefinitionVersion': pin,
    }))


def dependent(project, code):
    return dict(code=52, taskType='DEPENDENT', taskParams={'dependence': {'dependTaskList': [
        {'dependItemList': [dict(projectCode=project, definitionCode=code, depTaskCode=0)]},
    ]}})


def shell(code, script=SECRET):
    return dict(code=code, taskType='SHELL', taskParams={'rawScript': script})


class Fake:
    def __init__(self):
        self.docs = {
            ('1', '10'): definition(10, [sub(20), shell(53)], edges=[(0, 51), (51, 53)]),
            ('1', '20'): definition(20, [dependent(2, 30)]),
            ('2', '30'): definition(30, [shell(55)], project=2),
            ('1', '40'): definition(40, [dependent(1, 10)]),
            ('1', '50'): definition(50, [sub(40)]),
        }
        self.logs = [dict(code=10, projectCode=1, version=v, description=SECRET + str(v)) for v in (2, 1)]
        self.reads = []
        self.audit = []
        self.server = MCPServer('offline')
        register(self.server, lambda: self, lambda *args: self.audit.append(args))

    async def list_workflow_definitions(self, project, number, size):
        assert number == 1 and size == 50
        rows = [dict(projectCode=p, code=c) for p, c in self.docs if p == project]
        return {'data': {'totalList': rows[:50], 'total': len(rows)}}

    async def get_workflow_definition(self, project, code):
        key = project, code
        self.reads.append(key)
        if not self.docs.get(key):
            raise DSClientError('forbidden', SECRET)
        return {'data': self.docs[key]}

    async def list_workflow_versions(self, project, code, number, size):
        assert (project, code, size) == ('1', '10', 50)
        offset = (number - 1) * size
        return {'data': dict(totalList=self.logs[offset:offset + size], total=len(self.logs),
                             currentPage=number, start=offset, pageSize=size)}

    def call(self, name, **params):
        fn = self.server._tool_manager.get_tool(name).fn
        result = asyncio.run(fn('1', '10', **params))
        assert SECRET not in json.dumps([result, self.audit])
        return result


def test_registration_and_recursive_impact():
    ds = Fake()
    tools = asyncio.run(ds.server.list_tools())
    assert {t.name for t in tools} == {IMPACT, COMPARE}
    assert all(t.annotations.read_only_hint and not t.annotations.open_world_hint for t in tools)
    result = ds.call(IMPACT, additional_project_codes=['2'])
    assert result['complete'] and not result['cycle']
    assert [(n['definitionCode'], n['depth']) for n in result['upstream']] == [('20', 1), ('30', 2)]
    assert [n['definitionCode'] for n in result['downstream']] == ['40', '50']
    assert len(result['edges']) == 4 and len(ds.reads) == 5
    assert ds.audit == [(IMPACT, 'success')]


def test_cycle_is_finite_and_root_is_not_its_own_neighbor():
    ds = Fake()
    ds.docs['1', '20'] = definition(20, [sub(10)])
    result = ds.call(IMPACT)
    assert result['cycle'][0] == result['cycle'][-1]
    assert all(n['definitionCode'] != '10' for n in result['upstream'] + result['downstream'])
    assert len(ds.reads) == len(set(ds.reads)) == 4


def test_bounds_and_external_project_are_explicit():
    ds = Fake()
    result = ds.call(IMPACT, max_depth=1)
    assert not result['complete'] and {'depth_limit', 'outside_scope'} <= set(result['incompleteReasons'])
    assert {key[0] for key in ds.reads} == {'1'}
    ds.reads.clear()
    assert 'workflow_limit' in ds.call(IMPACT, max_workflows=1)['incompleteReasons']
    assert ds.reads == [('1', '10')]
    assert ds.audit[-1] == (IMPACT, 'partial')


def test_incomplete_or_bad_identity():
    ds = Fake()
    ds.docs['1', '40'] = None
    ds.docs['1', '20'] = definition(20, [dict(taskType='DEPENDENT', code=2, taskParams=SECRET)], version=1)
    result = ds.call(IMPACT)
    assert {'definition_unverified', 'invalid_reference', 'subprocess_version_unverified'} <= set(result['incompleteReasons'])
    ds.docs['1', '10'] = definition(10, project=9)
    with pytest.raises(ToolError):
        ds.call(IMPACT)
    assert ds.audit[-1] == (IMPACT, 'error:validation')


def test_metadata_only_never_fabricates_a_dag():
    ds = Fake()
    ds.logs = [dict(code=10, version=v, description=SECRET + str(v)) for v in range(51, 0, -1)]
    result = ds.call(COMPARE, from_version=1)
    assert result['changedMetadata'] == ['description']
    assert not result['complete'] and result['tasks'] is None and result['relations'] is None
    assert result['requiredSnapshots'] == ['from_snapshot'] and result['toSource'] == 'current'
    assert ds.reads == [('1', '10')]


def test_partial_current_definition_preserves_metadata_diff():
    ds = Fake()
    del ds.docs['1', '10']['taskDefinitionList'][0]['taskParams']
    result = ds.call(COMPARE, from_version=1)
    assert result['changedMetadata'] == ['description'] and not result['complete']
    assert result['toSource'] == 'current_incomplete' and result['tasks'] is None


def test_incomplete_catalog_and_reference_budget():
    ds = Fake()
    for code in range(100, 155):
        ds.docs['1', str(code)] = definition(code)
    ds.docs['1', '10'] = definition(10, [dict(sub(20), code=i) for i in range(1, 510)])
    result = ds.call(IMPACT)
    assert {'catalog_incomplete', 'workflow_limit', 'edge_limit'} <= set(result['incompleteReasons'])
    assert len(result['edges']) == 500 and len(ds.reads) == 20


def test_snapshot_vs_current():
    old = definition(10, [shell(53, 'before'), shell(55)], version=1, edges=[(0, 53)])
    result = Fake().call(COMPARE, from_version=1, from_snapshot={'data': old})
    assert result['complete'] and result['fromSource'] == 'user_snapshot'
    assert result['tasks'] == {'added': ['51'], 'removed': ['55'], 'changed': [{'key': '53', 'fields': ['taskParams']}]}
    assert result['relations']['removed'] == [{'preTaskCode': '0', 'postTaskCode': '53'}]
    assert len(result['relations']['added']) == 2


def test_two_user_snapshots_and_normalized_params():
    ds = Fake()
    ds.logs.append(dict(code=10, version=3))
    left = definition(10, [shell(53)], version=1)
    right = definition(10, [dict(shell(53), taskParams=json.dumps(shell(53)['taskParams']))], version=3)
    result = ds.call(COMPARE, from_version=1, to_version=3, from_snapshot=left, to_snapshot=right)
    assert result['complete'] and result['tasks']['changed'] == []
    assert result['fromSource'] == result['toSource'] == 'user_snapshot'


@pytest.mark.parametrize('bad', [definition(99, version=1), definition(10, version=4),
                                 definition(10, version=1, edges=[(0, 999)]),
                                 definition(10, [shell(2), shell(2)], version=1),
                                 definition(10, project=9, version=1)])
def test_unverified_snapshots_fail_closed(bad):
    ds = Fake()
    with pytest.raises(ToolError) as error:
        ds.call(COMPARE, from_version=1, from_snapshot=bad)
    assert SECRET not in str(error.value) and ds.audit[-1][1].startswith('error:')


def test_unverified_version_history_and_invalid_limits():
    ds = Fake()
    with pytest.raises(ToolError):
        ds.call(IMPACT, max_workflows=41)
    assert not ds.reads
    with pytest.raises(ToolError):
        ds.call(COMPARE, from_version=9)
    ds.logs[0]['code'] = 666
    with pytest.raises(ToolError):
        ds.call(COMPARE, from_version=1)
