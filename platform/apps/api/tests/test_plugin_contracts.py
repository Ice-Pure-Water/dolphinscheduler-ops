import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from app.ds.plugin_contracts import dependent_params, spark_limits, switch_params, verify_dependents
from app.ds.deployment import Step, definition_fields, pages


def item(**values):
    return {**dict(projectCode=12, definitionCode=22, depTaskCode=99, cycle='day', dateValue='today'), **values}


def dependent(**values):
    return dict(relation='AND', dependTaskList=[dict(relation='OR', dependItemList=[item(**values)])])


@pytest.mark.parametrize('values', [{'definitionCode': 0}, {'depTaskCode': -1}, {'depTaskCode': False},
                                   {'projectCode': 2**63}, {'cycle': 'week'}, {'dateValue': 'any'},
                                   {'status': 'SUCCESS'}, {'depTaskCode': '0001'}])
def test_bad_dependencies(values):
    with pytest.raises(ToolError):
        dependent_params(dependent(**values))


@pytest.mark.parametrize('values', [{'relation': 'EMPTY'}, {'failurePolicy': 'DEPENDENT_FAILURE_WAITING'},
                                    {'dependTaskList': []}, {'checkInterval': 0}, {'failureWaitingTime': 1}])
def test_bad_dependency_config(values):
    with pytest.raises(ToolError):
        dependent_params({**dependent(), **values})


def test_reference_scope_cycle_and_task():
    client = AsyncMock()
    task = {'code': 99, 'taskType': 'SQL'}
    root = dict(code=22, projectCode=12, releaseState='ONLINE')
    client.get_workflow_definition.return_value = dict(data=dict(processDefinition=root, taskDefinitionList=[task]))
    def run(**values):
        return asyncio.run(verify_dependents(client, '12', '44', [{'dependence': dependent(**values)}]))
    assert run() and run(depTaskCode=0)
    with pytest.raises(ToolError, match='目标任务'):
        run(depTaskCode=1)
    root['releaseState'] = 'OFFLINE'
    with pytest.raises(ToolError, match='上线'):
        run()
    root['releaseState'] = 'ONLINE'
    task.update(taskType='DEPENDENT', taskParams=dict(dependence=json.dumps(dependent(definitionCode=44))))
    with pytest.raises(ToolError, match='闭环'):
        run()
    task['taskParams']['dependence'] = dependent(projectCode=13)
    with pytest.raises(ToolError, match='指定项目'):
        run()
    assert all(call.args == ('12', '22') for call in client.get_workflow_definition.await_args_list)


def test_switch_large_id_mapping():
    params = dict(nextNode='no', dependTaskList=[dict(nextNode=['yes'], condition='${flag} == 1')])
    steps = [Step(id='s', name='switch', task_type='SWITCH', task_params={'switchResult': params}, dependencies=[]),
             Step(id='yes', name='yes', command='true', dependencies=['s']),
             Step(id='no', name='no', command='true', dependencies=['s'])]
    fields = definition_fields('demo', steps, [101, 9007199254740993, 103], 'default')
    actual = json.loads(json.loads(json.loads(fields['taskDefinitionJson'])[0]['taskParams'])['switchResult'])
    assert actual == dict(nextNode=[103], dependTaskList=[dict(nextNode=[9007199254740993], condition='${flag} == 1')])
    assert params['nextNode'] == 'no'


@pytest.mark.parametrize('target,expression', [('yes', 'x'), ('other', '${a} != 0'), ('no', '${a} != 0'),
                                                (None, '${a} != 0'), ('yes', '')])
def test_invalid_switch(target, expression):
    with pytest.raises(ToolError, match='SWITCH'):
        switch_params(dict(nextNode='no', dependTaskList=[dict(condition=expression, nextNode=target)]),
                      {'yes': 104, 'no': 105})


@pytest.mark.parametrize('invalid', [dict(driverCores=True), dict(executorCores=-1), dict(numExecutors=2**31),
                                     dict(driverMemory='2'), dict(executorMemory='-2g')])
def test_invalid_spark(invalid):
    with pytest.raises(ToolError, match='SPARK'):
        spark_limits(invalid)


def test_partial_middle_page_refused_before_scanning_next():
    fetch = AsyncMock(return_value={'data': {'total': 120, 'totalList': [{'id': 1}]}})
    with pytest.raises(ToolError, match='分页'):
        asyncio.run(pages(fetch, 'id'))
    fetch.assert_awaited_once_with(1)
