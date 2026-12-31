import asyncio
from argparse import Namespace
from importlib import util
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from cryptography.fernet import InvalidToken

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
    plan = run('restore')
    with pytest.raises(ValueError):
        run('restore', apply=True, expected_digest='stale')
    ds.deploy_operation.assert_not_called()
    assert run('restore', apply=True, expected_digest=plan['planDigest'])['releaseState'] == 'OFFLINE'
    assert ds.deploy_operation.await_count == 2
    (tmp_path/'file').write_bytes(b'corrupt')
    with pytest.raises(InvalidToken):
        run('verify')
    db.dispose()
