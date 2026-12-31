import asyncio
from argparse import Namespace
from importlib import util
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from cryptography.fernet import Fernet, InvalidToken
from mcp.server.mcpserver.exceptions import ToolError

from app.ds.deployment import definition_fields

from app.mcp import workflow_tools
from app.database import make_engine
from sqlalchemy.orm import sessionmaker

spec = util.spec_from_file_location('workflow_archive', Path(__file__).resolve().parents[4] / 'scripts/workflow_archive.py')
archive = util.module_from_spec(spec)
spec.loader.exec_module(archive)


def definition():
    return {'processDefinition': {'name': 'one', 'projectCode': 12, 'code': 42, 'version': 1, 'releaseState': 'ONLINE'},
            'taskDefinitionList': [{'code': 10, 'name': 'sql', 'taskType': 'SQL', 'taskParams': {
                'type': 'MYSQL', 'datasource': 3, 'sql': 'SELECT private_marker', 'sqlType': '0'}}],
            'processTaskRelationList': [{'preTaskCode': 0, 'postTaskCode': 10}]}


def test_mapping_is_explicit():
    data = definition()
    mapping = {'sources': {'3': 9}, 'workers': {'default': 'custom'}}
    doc = archive.remap(data, mapping, '44', True)
    assert doc['taskDefinitionList'][0]['taskParams']['datasource'] == 9
    assert data == definition() and doc['processDefinition']['projectCode'] == 44
    for wrong in [{}, {'workers': {'default': 'custom'}}, {**mapping, 'queues': {'unused': 'x'}}]:
        with pytest.raises(ValueError):
            archive.remap(data, wrong, '44', True)


def test_backup_restore(tmp_path, monkeypatch):
    ds = AsyncMock(base_url='https://example.invalid')
    ds._token = 'test-marker'
    ds.discover_capabilities.return_value = {'version': '3.2.0'}
    ds.get_workflow_definition.return_value = {'data': definition()}
    monkeypatch.setattr(archive, 'DolphinSchedulerClient', lambda _: ds)
    monkeypatch.setattr(archive.server, 'dolphinscheduler_preflight_workflow', AsyncMock(return_value={'ready': True, 'checks': []}))
    db = make_engine('sqlite:///:memory:')
    monkeypatch.setattr(workflow_tools, 'engine', db)
    monkeypatch.setattr(workflow_tools, 'SessionLocal', sessionmaker(bind=db, expire_on_commit=False))
    docs = []
    async def listed(*args):
        return {'data': {'totalList': docs, 'total': len(docs)}}
    ds.list_workflow_definitions = listed
    async def write(op, project, code, fields):
        if op == 'genTaskCodeList':
            return {'data': [99]}
        assert op == 'createProcessDefinition'
        root = {k: fields[k] for k in ('name', 'description', 'locations', 'globalParams', 'timeout', 'executionType')}
        root.update(code=55, id=101, projectCode=12, version=1, releaseState='OFFLINE')
        docs.append(root)
        ds.get_workflow_definition.return_value = {'data': dict(processDefinition=root,
            taskDefinitionList=json.loads(fields['taskDefinitionJson']), processTaskRelationList=json.loads(fields['taskRelationJson']))}
        return {'data': {'code': 55}}
    ds.deploy_operation.side_effect = write
    def run(command, **overrides):
        opts = dict(key=tmp_path/'key', archive=tmp_path/'file', code='42', project='12', tenant='demo',
                    name='two', mapping=None, apply=False, idempotency_key='test-restore-marker-1')
        result = asyncio.run(archive.run(Namespace(command=command, **{**opts, **overrides})))
        assert 'private_marker' not in str(result) and 'test-marker' not in str(result)
        return result
    run('keygen')
    with pytest.raises(FileExistsError):
        run('keygen')
    assert run('backup')['definitionDigest'] == run('verify')['definitionDigest']
    assert b'private_marker' not in (tmp_path/'file').read_bytes()
    docs.append(dict(code=55, projectCode=12, name=' TWO '))
    with pytest.raises(ValueError):
        run('restore')
    docs.clear()
    plan = run('restore')
    docs.append(dict(code=56, projectCode=12, name='two'))
    with pytest.raises(ValueError):
        run('restore', apply=True, expected_digest=plan['planDigest'])
    docs.clear()
    with pytest.raises(ValueError):
        run('restore', apply=True, expected_digest='stale')
    ds.deploy_operation.assert_not_called()
    assert run('restore', apply=True, expected_digest=plan['planDigest'])['releaseState'] == 'OFFLINE'
    assert ds.deploy_operation.await_count == 2
    (tmp_path/'file').write_bytes(b'corrupt')
    with pytest.raises(InvalidToken):
        run('verify')
    db.dispose()


def dependent():
    data = definition()
    item = dict(projectCode=12, definitionCode=44, depTaskCode=10, cycle='day', dateValue='today')
    dependence = dict(relation='AND', dependTaskList=[dict(relation='OR', dependItemList=[item])])
    data['taskDefinitionList'][0].update(taskType='DEPENDENT', taskParams={'dependence': json.dumps(dependence)})
    return data


def test_dependent_mapping_and_serialization():
    data = dependent()
    target = dict(projectCode='22', definitionCode=77, depTaskCode=80)
    mapping = dict(workers={'default': 'default'}, dependents={'12:44:10': target})
    doc = archive.remap(data, mapping, '22', True)
    steps, worker, options = archive.portable(doc, archive.inspect_definition(doc, ('22', '42')), 'new')
    fields = definition_fields('new', steps, [999], worker, **options)
    raw = json.loads(json.loads(fields['taskDefinitionJson'])[0]['taskParams'])
    item = json.loads(raw['dependence'])['dependTaskList'][0]['dependItemList'][0]
    assert item == dict(projectCode=22, definitionCode=77, depTaskCode=80, cycle='day', dateValue='today')
    assert data == dependent()
    for bad in [{}, {'12:44:10': dict(target, depTaskCode=0)}, {'12:44:10': dict(target, extra=1)}]:
        with pytest.raises(ValueError):
            archive.remap(data, dict(mapping, dependents=bad), '22', True)
    data['taskDefinitionList'][0]['taskParams']['dependence'] = '{"relation":"AND","relation":"OR"}'
    with pytest.raises(ValueError):
        archive.remap(data, mapping, '22', True)


def test_subprocess_and_dependent_must_agree_on_target():
    data = dependent()
    data['taskDefinitionList'].append(dict(code=11, name='child', taskType='SUB_PROCESS',
                                           taskParams=dict(processDefinitionCode=44)))
    data['processTaskRelationList'].append(dict(preTaskCode=10, postTaskCode=11))
    mapping = dict(workers={'default': 'default'}, children={'44': dict(code=78, version=1)},
                   dependents={'12:44:10': dict(projectCode=22, definitionCode=77, depTaskCode=80)})
    with pytest.raises(ValueError):
        archive.remap(data, mapping, '22', True)
    mapping['children']['44']['code'] = 77
    assert archive.remap(data, mapping, '22', True)['processDefinition']['projectCode'] == 22


def test_switch_rebound_to_generated_codes():
    data = definition()
    switch = dict(nextNode=11, dependTaskList=[dict(condition='${flag} == 1', nextNode=[12])])
    data['taskDefinitionList'][0].update(taskType='SWITCH', taskParams={'switchResult': switch})
    for code in (11, 12):
        data['taskDefinitionList'].append(dict(definition()['taskDefinitionList'][0], code=code, name=str(code)))
        data['processTaskRelationList'].append(dict(preTaskCode=10, postTaskCode=code))
    steps, worker, options = archive.portable(data, archive.inspect_definition(data, ('12', '42')), 'new')
    fields = definition_fields('new', steps, [777, 888, 999], worker, **options)
    raw = json.loads(json.loads(fields['taskDefinitionJson'])[0]['taskParams'])
    assert json.loads(raw['switchResult']) == dict(nextNode=[888], dependTaskList=[
        dict(condition='${flag} == 1', nextNode=[999])])
    for bad in (12, 99, 10):
        switch['nextNode'] = bad
        with pytest.raises(ToolError):
            archive.remap(data, {}, '12', False)


def page(*rows):
    return {'data': {'totalList': list(rows), 'total': len(rows)}}


def test_project_backup_plan_and_selective_restore(tmp_path, monkeypatch):
    ds = AsyncMock(base_url='https://example.invalid')
    ds._token = 'private_marker'
    ds.discover_capabilities.return_value = {'version': '3.2.0'}
    docs = {'42': dependent(), '44': definition()}
    docs['42']['processDefinition'].update(id=7, name='downstream')
    docs['44']['processDefinition'].update(id=8, code=44)
    resources = [dict(id=4, fullName='/a.py'), dict(id=5, fullName='/a.jar')]
    docs['44']['taskDefinitionList'][0]['taskParams']['resourceList'] = resources
    ds.list_workflow_definitions.return_value = page(*(d['processDefinition'] for d in docs.values()))
    ds.get_workflow_definition.side_effect = lambda project, code: {'data': docs[code]}
    schedule = dict(id=3, processDefinitionCode=42, processDefinitionId=7, crontab='0 0 1 * * ?',
                    releaseState='ONLINE', timezoneId='Asia/Shanghai', extra='private_marker')
    ds.list_schedules.side_effect = lambda p, i, n, s, c: page(schedule) if c == '42' else page()
    ds.list_resources.return_value = page(*resources)
    ds.view_resource.return_value = {'data': {'content': 'private_marker'}}
    monkeypatch.setattr(archive, 'DolphinSchedulerClient', lambda _: ds)
    monkeypatch.setattr(archive.server, 'dolphinscheduler_preflight_workflow', AsyncMock(return_value={'ready': True, 'checks': []}))
    monkeypatch.delenv('DS_ALLOWED_RESOURCE_PREFIXES', raising=False)
    key, dest = tmp_path/'key', tmp_path/'project'

    def run(command, **options):
        args = Namespace(command=command, key=key, archive=dest, project='12', tenant='demo',
                         name='restored', mapping=None, apply=False, **options)
        result = asyncio.run(archive.run(args))
        assert all(marker not in str(result) for marker in ('private_marker', '/a.', 'downstream', 'Asia/Shanghai'))
        return result

    run('keygen')
    schedule['processDefinitionId'] = 8
    with pytest.raises(ValueError):
        run('backup-project')
    assert not dest.exists()
    schedule['processDefinitionId'] = 7
    saved = run('backup-project')
    ds.view_resource.assert_awaited_once_with('/a.py', 'demo', 0, 2000)
    assert saved['metadataOnlyCount'] == saved['textResourceCount'] == saved['scheduleCount'] == 1
    assert b'private_marker' not in dest.read_bytes() and dest.stat().st_mode & 0o077 == 0
    stored = json.loads(Fernet(key.read_bytes()).decrypt(dest.read_bytes()))
    assert stored['schedules'] == [schedule]
    assert stored['resources'][0] == dict(metadata=resources[1], mode='metadataOnly')
    assert stored['resources'][1]['content'] == 'private_marker'
    ds.reset_mock()
    assert run('verify')['archiveDigest'] == saved['archiveDigest']
    plan = run('plan')
    assert plan['complete'] and plan['batches'] == [['44'], ['42']] and not ds.mock_calls
    with pytest.raises(ValueError):
        run('restore', code='50')
    assert run('restore', code='44')['ready']
    ds.deploy_operation.assert_not_called()


@pytest.mark.parametrize('case', ['ok', 'redirect', 'missing_attachment', 'short', 'oversize', 'wrong_contract'])
def test_binary_asset_contract(case):
    import httpx
    from app.ds.client import DSClientError, DolphinSchedulerClient, DSSettings
    data = b'PK\x00\xff'
    def handle(request):
        assert request.method == 'GET'
        if request.url.path == '/v3/api-docs':
            operation = {'operationId': 'unknown' if case == 'wrong_contract' else 'downloadResource',
                         'parameters': [{'name': 'fullName', 'in': 'query', 'required': True}]}
            return httpx.Response(200, json={'info': {'version': '3.2.0'}, 'paths': {'/resources/download': {'get': operation}}})
        assert request.url.path == '/resources/download' and request.url.params['fullName'] == '/demo/a.jar'
        headers = {} if case == 'missing_attachment' else {'Content-Disposition': 'attachment; filename="a.jar"'}
        raw = data[:-1] if case == 'short' else data+b'x' if case == 'oversize' else data
        return httpx.Response(302 if case == 'redirect' else 200, headers=headers, content=raw)
    ds = DolphinSchedulerClient(DSSettings('https://example.invalid', 'fake'), httpx.MockTransport(handle))
    if case == 'ok':
        assert asyncio.run(ds.download_archive_resource('/demo/a.jar', len(data))) == data
    else:
        with pytest.raises(DSClientError):
            asyncio.run(ds.download_archive_resource('/demo/a.jar', len(data)))


def test_local_binary_extraction(tmp_path):
    import base64
    from hashlib import sha256
    key, dest, output = tmp_path/'key', tmp_path/'backup', tmp_path/'copy.jar'
    archive.save(key, Fernet.generate_key())
    raw = b'PK\xff\x00archive-test'
    asset = dict(metadata={'fullName': '/demo/a.jar'}, mode='binary', content=base64.b64encode(raw).decode(),
                 sha256=sha256(raw).hexdigest())
    archive.seal(Fernet(key.read_bytes()), dest, dict(format=archive.PROJECT_FORMAT, projectCode='12',
                 definitions=[definition()], resources=[asset], schedules=[]))
    assert b'archive-test' not in dest.read_bytes()
    args = Namespace(command='extract-resource', key=key, archive=dest, resource='/demo/a.jar', output=output)
    assert asyncio.run(archive.run(args))['size'] == len(raw)
    assert output.read_bytes() == raw and output.stat().st_mode & 0o077 == 0
    with pytest.raises(FileExistsError):
        asyncio.run(archive.run(args))


def test_project_rate_limit_only_retries_reads(monkeypatch):
    from app.ds.client import DSClientError
    from unittest.mock import Mock
    ds = AsyncMock()
    ds.request_budget = Mock(return_value={'retryAfterSeconds': 5})
    ds.list_schedules.side_effect = [DSClientError('rate_limited', 'limit'), page()]
    reader = archive._ArchiveReader(ds)
    delay = AsyncMock()
    monkeypatch.setattr(archive.asyncio, 'sleep', delay)
    assert asyncio.run(reader.list_schedules()) == page()
    delay.assert_awaited_once_with(5)
    with pytest.raises(AttributeError):
        reader.deploy_operation
    ds.list_schedules.side_effect = DSClientError('permission_denied', 'denied')
    with pytest.raises(DSClientError):
        asyncio.run(reader.list_schedules())
    assert ds.list_schedules.await_count == 3
