import asyncio
import json

import pytest
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from app.ds.client import DSClientError
from app.mcp.inventory_tools import register

INVENTORY = 'dolphinscheduler_get_resource_inventory'
UNUSED = 'dolphinscheduler_detect_unused_resources'
ORPHAN = 'dolphinscheduler_detect_orphan_workflows'
SECRET = 'sensitive-script-value'


def page(rows, n, size):
    return {'data': dict(totalList=rows[(n - 1) * size:n * size], total=len(rows), currentPage=n, pageSize=size)}


class Fake:
    def __init__(self):
        self.files = [dict(id=i, fullName=f'/dir/{i}', directory=i == 5, size=i, description=SECRET)
                      for i in range(1, 6)]
        self.tasks = {
            ('1', '10'): [dict(code=1, taskType='SUB_PROCESS', taskParams='{"processDefinitionCode":20}'),
                          dict(code=2, taskType='DEPENDENT', taskParams={'dependence': {'dependTaskList': [
                              {'dependItemList': [dict(projectCode=2, definitionCode=30, depTaskCode=4)]}]}})],
            ('1', '20'): [dict(code=3, taskType='SHELL', resourceIds='1',
                               taskParams=dict(rawScript=SECRET + '/dir/4', resourceList=['/dir/2']))],
            ('2', '30'): [dict(code=4, taskType='SPARK', taskParams=dict(mainJar={'id': 3}))],
            ('2', '40'): [dict(code=5, taskType='SHELL', taskParams={})],
        }
        self.schedules = {'40': [dict(id=7, processDefinitionCode=40, releaseState='OFFLINE')]}
        self.calls = []
        self.audit = []
        self.server = MCPServer('offline')
        register(self.server, lambda: self, lambda *args: self.audit.append(args))

    async def list_projects(self, n, size):
        return page([{'code': 1}, {'projectCode': 2}, {'code': 3}], n, size)

    async def list_resources(self, directory, tenant, kind, n, size):
        assert (directory, tenant, kind) == ('/dir', 'tenant', 'FILE')
        self.calls.append(('resources', n))
        return page(self.files, n, size)

    async def list_workflow_definitions(self, project, n, size):
        self.calls.append(('catalog', project))
        return page([dict(code=c, version=1) for p, c in self.tasks if p == project], n, size)

    async def get_workflow_definition(self, project, code):
        self.calls.append(('detail', project, code))
        tasks = self.tasks[project, code]
        if tasks is None:
            raise DSClientError('forbidden', SECRET)
        return {'data': dict(processDefinition=dict(code=code, id=int(code) + 1, projectCode=project, version=1),
                             taskDefinitionList=tasks)}

    async def list_schedules(self, project, identity, n, size, code):
        assert int(identity) == int(code) + 1
        self.calls.append(('schedule', project, code))
        return page(self.schedules.get(code, []), n, size)

    def call(self, name, *args):
        result = asyncio.run(self.server._tool_manager.get_tool(name).fn(*args))
        assert SECRET not in json.dumps([result, self.audit])
        assert self.audit[-1] == (name, 'success') and result['complete']
        return result

    def reject(self, name, *args):
        with pytest.raises(ToolError) as error:
            self.call(name, *args)
        assert SECRET not in str(error.value)
        assert self.audit[-1] == (name, 'error:unverified')


def test_read_only_registration_and_inventory():
    ds = Fake()
    tools = asyncio.run(ds.server.list_tools())
    assert {t.name for t in tools} == {INVENTORY, UNUSED, ORPHAN}
    assert all(t.annotations.read_only_hint and not t.annotations.open_world_hint for t in tools)
    result = ds.call(INVENTORY, '/dir', 'tenant')
    assert (result['fileCount'], result['directoryCount'], result['totalBytes']) == (4, 1, 10)
    assert ds.calls == [('resources', 1)]


def test_explicit_references_and_scope():
    ds = Fake()
    result = ds.call(UNUSED, '/dir', 'tenant', ['1'])
    assert [r['resourceId'] for r in result['candidates']] == ['3', '4']
    assert result['scannedWorkflows'] == 2 and ('catalog', '2') not in ds.calls
    assert [r['resourceId'] for r in ds.call(UNUSED, '/dir', 'tenant', ['1', '2'])['candidates']] == ['4']


def test_orphans_skip_incoming_and_any_schedule():
    ds = Fake()
    assert ds.call(ORPHAN, ['1', '2'])['candidates'] == [dict(projectCode='1', definitionCode='10', version=1)]
    assert [c for c in ds.calls if c[0] == 'schedule'] == [('schedule', '1', '10'), ('schedule', '2', '40')]
    ds.calls.clear()
    ds.call(ORPHAN, ['1'])
    assert ('detail', '2', '30') not in ds.calls


@pytest.mark.parametrize('directory', ['', '../dir', '/dir/..', '/dir/%2e%2e', '//dir', '/dir\\x', '/dir/', 's3a://a:b@c/x'])
def test_directory_validation(directory):
    ds = Fake()
    ds.reject(INVENTORY, directory, 'tenant')
    assert not ds.calls


@pytest.mark.parametrize('bad', [dict(fullName='/dir2/1'), dict(fullName='/dir/sub/1'), dict(fullName='/dir/2'),
                                 dict(id=2), dict(tenantCode='other'), dict(type='UDF'), dict(directory=None)])
def test_unverified_inventory(bad):
    ds = Fake()
    ds.files[0].update(bad)
    ds.reject(UNUSED, '/dir', 'tenant', ['1'])


@pytest.mark.parametrize('projects', [[], ['4'], ['1', '1'], ['1', '2', '3', '4', '5', '6'], ['0']])
def test_explicit_visible_projects(projects):
    ds = Fake()
    ds.reject(ORPHAN, projects)
    assert not ds.calls


def test_bound_and_complete_pagination():
    ds = Fake()
    ds.files = [dict(id=i, fullName=f'/dir/{i}', directory=False) for i in range(1, 502)]
    ds.reject(INVENTORY, '/dir', 'tenant')
    assert len(ds.calls) == 10
    ds.files = ds.files[:51]
    result = ds.call(INVENTORY, '/dir', 'tenant')
    assert result['fileCount'] == 51 and result['totalBytes'] is None
    ds.tasks = {('1', str(i)): [] for i in range(1, 102)}
    ds.reject(ORPHAN, ['1'])
    assert not any(c[0] == 'detail' for c in ds.calls)


def test_incomplete_evidence_suppresses_all_candidates():
    ds = Fake()
    ds.reject(UNUSED, '/dir', 'tenant', ['3'])
    ds.tasks['2', '40'] = None
    ds.reject(ORPHAN, ['1', '2'])
    ds.reject(UNUSED, '/dir', 'tenant', ['1', '2'])
    ds.tasks['2', '40'] = [dict(code=5, taskType='DEPENDENT', taskParams=SECRET)]
    ds.reject(ORPHAN, ['1', '2'])
    ds.reject(UNUSED, '/dir', 'tenant', ['1', '2'])
    ds.tasks['2', '40'] = []
    ds.reject(UNUSED, '/dir', 'tenant', ['1', '2'])
    ds.tasks['2', '40'] = [dict(code=5, taskType='SHELL', taskParams={})]
    ds.schedules['40'][0]['processDefinitionCode'] = 10
    ds.reject(ORPHAN, ['1', '2'])

    async def incomplete(*args):
        return {'data': dict(totalList=[])}

    ds.list_schedules = incomplete
    ds.reject(ORPHAN, ['1'])
    ds.list_workflow_definitions = incomplete
    ds.reject(UNUSED, '/dir', 'tenant', ['1'])
