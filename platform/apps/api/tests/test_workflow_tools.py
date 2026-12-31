import asyncio
from copy import deepcopy
import json

import pytest
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.ds.client import DSClientError
from app.mcp import workflow_tools as tools


PRIVATE = 'DO_NOT_ECHO_7c812'
NODE = {'project_code': '12', 'definition_code': '41'}


def source():
    return {'processDefinition': {'code': 41, 'projectCode': 12, 'name': 'Sample', 'version': 2,
                                  'releaseState': 'ONLINE', 'description': PRIVATE, 'timeout': 5,
                                  'globalParams': [{'prop': 'date', 'value': PRIVATE, 'type': 'VARCHAR', 'direct': 'IN'}]},
            'taskDefinitionList': [
                {'code': 32, 'name': 'load', 'taskType': 'SQL', 'taskParams': json.dumps({
                    'datasource': 1, 'type': 'MYSQL', 'sqlType': '1', 'sql': 'insert into db.final select * from db.stage'})},
                {'code': 31, 'name': 'run', 'taskType': 'SHELL',
                 'taskParams': {'rawScript': PRIVATE, 'localParams': [], 'resourceList': []}}],
            'processTaskRelationList': [{'preTaskCode': 0, 'postTaskCode': 31},
                                        {'preTaskCode': 31, 'postTaskCode': 32}]}


def page(rows):
    return {'data': {'total': len(rows), 'totalList': rows}}


class FakeDS:
    base_url = 'https://example.invalid'
    _token = PRIVATE
    partial = False
    bad_readback = False

    def __init__(self):
        self.defs = {'41': source()}
        self.writes = []

    async def get_workflow_definition(self, project, code):
        if code not in self.defs:
            raise DSClientError('missing', PRIVATE)
        return {'data': deepcopy(self.defs[code])}

    async def list_workflow_definitions(self, project, number, size):
        if project == '13':
            raise DSClientError('timeout', PRIVATE)
        result = page([d['processDefinition'] for d in self.defs.values()])
        if self.partial:
            result['data']['total'] += 1
        return result

    async def list_workflow_versions(self, project, code, number, size):
        return page([dict(code=41, version=i, operator=123, description=PRIVATE+str(i),
                          updateTime='2026-01-01 10:00:00') for i in [1, 2]])

    async def check_deployment_contract(self, op, fields):
        assert op in ('genTaskCodeList', 'createProcessDefinition')

    async def deploy_operation(self, operation, project, target, fields):
        self.writes.append(operation)
        if operation == 'genTaskCodeList':
            return {'data': [101, 102]}
        assert operation == 'createProcessDefinition' and project == '12' and not target
        root = {k: fields[k] for k in ('name', 'description', 'locations', 'globalParams', 'timeout', 'executionType')}
        root.update(code=42, id=99, version=1, projectCode=12, releaseState='ONLINE' if self.bad_readback else 'OFFLINE')
        self.defs['42'] = {'processDefinition': root, 'taskDefinitionList': json.loads(fields['taskDefinitionJson']),
                           'processTaskRelationList': json.loads(fields['taskRelationJson'])}
        return {'data': {'code': 42}}


@pytest.fixture
def fixture(monkeypatch):
    db = create_engine('sqlite:///:memory:')
    monkeypatch.setattr(tools, 'engine', db)
    monkeypatch.setattr(tools, 'SessionLocal', sessionmaker(bind=db, expire_on_commit=False))
    server = MCPServer('workflow-test')
    client = FakeDS()
    events = []
    tools.register(server, lambda: client, lambda *args: events.append(args))

    def call(name, **args):
        result = asyncio.run(server.call_tool('dolphinscheduler_' + name, args))
        assert PRIVATE not in str(result) and 'db.stage' not in str(result)
        assert not result.is_error
        return result.structured_content

    yield client, call, server
    assert PRIVATE not in str(events)
    with db.connect() as conn:
        dump = '\n'.join(conn.connection.driver_connection.iterdump())
        assert PRIVATE not in dump and 'db.stage' not in dump
    db.dispose()


def test_annotations(fixture):
    _, _, server = fixture
    tools_list = asyncio.run(server.list_tools())
    assert len(tools_list) == 11
    assert {'dolphinscheduler_get_schedule_history', 'dolphinscheduler_verify_deployment_result'} <= {
        tool.name for tool in tools_list}
    for tool in tools_list:
        if tool.name.endswith('import_workflow_definition'):
            assert tool.annotations.destructive_hint
        else:
            assert tool.annotations.read_only_hint


@pytest.fixture
def observed(fixture):
    ds, call, _ = fixture
    ds.defs['41']['processDefinition']['id'] = 9
    for row in ds.defs['41']['taskDefinitionList']:
        row.update(environmentCode=-1, workerGroup=PRIVATE)
    ds.schedule_rows = [dict(id=7, processDefinitionId=9, processDefinitionCode=41, projectCode=12,
                             releaseState='ONLINE', crontab=PRIVATE, timezoneId='Asia/Shanghai', tenantCode=PRIVATE)]

    async def schedules(project, identity, number, size, code):
        assert (project, identity, number, size, code) == ('12', '9', 1, 20, '41')
        return page(ds.schedule_rows)

    ds.list_schedules = schedules
    return ds, call


def test_observation_scope_and_sampling(observed):
    ds, call = observed
    assert not call('get_schedule_history', **NODE, refresh=False)['items']
    first = call('snapshot_workflow', **NODE)
    ds.schedule_rows[0].update(releaseState='OFFLINE', crontab='0 0 0 * * ?')
    diff = call('get_deployment_diff', **NODE, snapshot_id=first['snapshotId'])
    assert not diff['definitionChanged'] and diff['schedule']['states'] == {'7': 'OFFLINE'}
    history = call('get_schedule_history', **NODE)
    assert not history['complete'] and history['source'] == 'local_observations'
    assert [item['source'] for item in history['items']] == ['query', 'diff', 'snapshot']
    assert history['items'][1]['comparison']['changed'] == [{'key': '7', 'fields': ['crontab', 'releaseState']}]
    assert history['items'][2]['comparison'] is None and '0 0 0 * * ?' not in str(history)
    assert call('get_schedule_history', **NODE, refresh=False, limit=1)['hasMore']
    for args in (dict(NODE, project_code='13'), dict(NODE, definition_code='42')):
        assert not call('get_schedule_history', **args, refresh=False)['items']
    ds._token = 'other'
    assert not call('get_schedule_history', **NODE, refresh=False)['items']
    ds._token = PRIVATE
    ds.base_url = 'https://another.invalid'
    assert not call('get_schedule_history', **NODE, refresh=False)['items'] and not ds.writes


@pytest.mark.parametrize('fault', ['denied', 'wrong_code', 'wrong_id', 'duplicate', 'partial', 'missing_cron'])
def test_unverified_schedule_is_not_a_deletion(observed, fault):
    ds, call = observed
    first = call('snapshot_workflow', **NODE)
    row = ds.schedule_rows[0]
    if fault == 'denied':
        async def denied(*args):
            raise DSClientError('denied', PRIVATE)
        ds.list_schedules = denied
    elif fault == 'wrong_code':
        row['processDefinitionCode'] = 42
    elif fault == 'wrong_id':
        row['processDefinitionId'] = 10
    elif fault == 'duplicate':
        ds.schedule_rows.append(row)
    elif fault == 'partial':
        async def partial(*args):
            return {'data': {'total': 1, 'totalList': []}}
        ds.list_schedules = partial
    else:
        del row['crontab']
    args = dict(**NODE, snapshot_id=first['snapshotId'])
    assert not call('get_deployment_diff', **args)['schedule']['available']
    result = call('verify_deployment_result', **args, expected_version=2)
    assert result['verified'] is None and result['unverifiedChecks'] == ['schedule']
    assert result['evidence']['schedule']['changed'] is None and not result['failedChecks']
    assert not call('snapshot_workflow', **NODE)['snapshot']['schedule']['available']
    history = call('get_schedule_history', **NODE)
    assert not history['current']['available'] and len(history['items']) == 1 and not ds.writes


def test_verify_paths_and_digests(observed):
    ds, call = observed
    first = call('snapshot_workflow', **NODE)
    data = ds.defs['41']
    data['processDefinition'].update(version=3, timeout=6)
    data['taskDefinitionList'][1]['taskParams']['rawScript'] = 'updated private script'
    data['processTaskRelationList'][1]['preTaskCode'] = 0
    paths = ['metadata.timeout', 'tasks.31.taskParams', 'relations.31.32.removed', 'relations.0.32.added']
    args = dict(**NODE, snapshot_id=first['snapshotId'], expected_version=3, expected_changes=paths)
    result = call('verify_deployment_result', **args)
    assert result['verified'] and result['complete'] and result['actualChanges'] == sorted(paths)
    assert 'updated private script' not in str(result)
    assert call('get_schedule_history', **NODE, refresh=False)['items'][0]['source'] == 'verify'
    args.update(expected_version=2, expected_changes=['metadata.description'], expected_digest='0'*64)
    failed = call('verify_deployment_result', **args)
    assert failed['verified'] is False and failed['missingChanges'] == ['metadata.description']
    assert failed['unexpectedChanges'] == sorted(paths)
    assert set(failed['failedChecks']) == {'version', 'changes', 'definitionDigest'}
    for invalid in (dict(expected_changes=[PRIVATE]), dict(expected_digest=PRIVATE), dict(expected_version=True)):
        with pytest.raises(ToolError) as ex:
            call('verify_deployment_result', **dict(args, **invalid))
        assert PRIVATE not in str(ex.value)
    ds._token = 'other'
    with pytest.raises(ToolError):
        call('verify_deployment_result', **args)
    assert not ds.writes


def test_unexpected_extension_is_redacted(observed):
    ds, call = observed
    first = call('snapshot_workflow', **NODE)
    ds.defs['41']['processDefinition']['updateTime'] = PRIVATE
    ds.defs['41']['taskDefinitionList'][1][PRIVATE] = PRIVATE
    ds.defs['41'][PRIVATE] = True
    result = call('verify_deployment_result', **NODE, snapshot_id=first['snapshotId'], expected_version=2)
    assert result['verified'] is False
    assert result['unexpectedChanges'] == ['metadata.otherSections', 'tasks.31.otherFields']


def test_failed_definition_does_not_refresh_cached_observation(observed):
    ds, call = observed
    first = call('snapshot_workflow', **NODE)

    async def invalid_read(*args):
        return {'success': False, 'data': ds.defs['41'], 'message': PRIVATE}

    ds.get_workflow_definition = invalid_read
    history = call('get_schedule_history', **NODE)
    assert history['current']['reason'] == 'workflow_unverified'
    assert history['items'] == [first['snapshot']['schedule']]
    with pytest.raises(ToolError) as ex:
        call('verify_deployment_result', **NODE, snapshot_id=first['snapshotId'], expected_version=2)
    assert PRIVATE not in str(ex.value) and not ds.writes


def test_no_baseline_schedule_and_bounded_history(observed):
    ds, call = observed
    root = ds.defs['41']['processDefinition']
    del root['id']
    first = call('snapshot_workflow', **NODE)
    root['id'] = 9
    result = call('verify_deployment_result', **NODE, snapshot_id=first['snapshotId'], expected_version=2)
    assert result['verified'] is None and result['unverifiedChecks'] == ['schedule']
    assert result['evidence']['schedule']['after']['comparison'] is None
    for _ in range(32):
        call('get_schedule_history', **NODE, limit=1)
    history = call('get_schedule_history', **NODE, refresh=False, limit=32)
    assert len(history['items']) == 32 and all(item['source'] == 'query' for item in history['items'])
    with pytest.raises(ToolError):
        call('get_schedule_history', **NODE, limit=33)
    assert not ds.writes


def test_verify_schedule_environment_and_resources(observed):
    ds, call = observed
    task = ds.defs['41']['taskDefinitionList'][1]
    refs = task['taskParams']['resourceList'] = [dict(id=1, fullName='/'+PRIVATE), dict(id=2, fullName='/demo')]
    first = call('snapshot_workflow', **NODE)
    task['environmentCode'] = 45
    refs[0]['id'], refs[1]['id'] = 2, 1
    ds.schedule_rows.clear()
    args = dict(**NODE, snapshot_id=first['snapshotId'], expected_version=2,
                expected_changes=['tasks.31.environmentCode', 'tasks.31.taskParams'])
    result = call('verify_deployment_result', **args)
    assert result['verified'] is False and set(result['failedChecks']) == {'environment', 'resources', 'schedule'}
    evidence = result['evidence']
    assert evidence['schedule']['after']['comparison']['removed'] == ['7']
    assert not evidence['schedule']['after']['states']
    assert call('verify_deployment_result', **args, expected_digest=result['afterDigest'],
                expected_environment_digest=evidence['environment']['after']['digest'],
                expected_resource_digest=evidence['resources']['after']['digest'],
                expected_schedule_digest=evidence['schedule']['after']['digest'])['verified']
    del task['environmentCode']
    del refs[0]['fullName']
    result = call('verify_deployment_result', **args)
    assert set(result['unverifiedChecks']) == {'environment', 'resources'} and not ds.writes


def test_snapshot_and_compare(fixture):
    ds, call, _ = fixture
    first = call('snapshot_workflow', **NODE)
    ds.defs['41']['taskDefinitionList'][1]['taskParams']['rawScript'] = 'another command'
    second = call('snapshot_workflow', **NODE, previous_snapshot_id=first['snapshotId'])
    assert second['comparison']['tasks']['changed'] == [{'key': '31', 'fields': ['digest']}]
    assert not second['comparison']['relations']['changed'] and not ds.writes
    ds._token = 'different'
    with pytest.raises(ToolError):
        call('snapshot_workflow', **NODE, previous_snapshot_id=first['snapshotId'])
    ds._token = PRIVATE
    ds.base_url = 'https://different.invalid'
    with pytest.raises(ToolError):
        call('snapshot_workflow', **NODE, previous_snapshot_id=first['snapshotId'])


def test_expired_snapshot(fixture, monkeypatch):
    _, call, _ = fixture
    first = call('snapshot_workflow', **NODE)
    from types import SimpleNamespace
    monkeypatch.setattr(tools, 'time', SimpleNamespace(monotonic=lambda: 10**12))
    with pytest.raises(ToolError):
        call('snapshot_workflow', **NODE, previous_snapshot_id=first['snapshotId'])


def test_export_validation(fixture):
    ds, call, _ = fixture
    exported = call('export_workflow_definition', **NODE)
    assert exported['createCompatible'] and exported['snapshot']['redacted']
    assert [t['dependencies'] for t in exported['snapshot']['tasks']] == [[], ['31']]
    digest = exported['snapshot']['definitionDigest']
    assert call('validate_workflow_definition', definition=source(), expected_digest=digest)['valid']
    assert not call('validate_workflow_definition', definition=source(), expected_digest='0'*64)['valid']
    assert not call('validate_workflow_definition', definition=exported['snapshot'])['valid']
    ds.defs['41']['processDefinition']['unknown'] = PRIVATE
    assert not call('export_workflow_definition', **NODE)['createCompatible']
    assert not ds.writes


def args(data=None):
    return dict(project_code='12', workflow_name='New', definition=data if data is not None else source())


def approved(plan):
    return dict(confirm=True, expected_digest=plan['planDigest'], idempotency_key='workflow-test-create')


def test_create_round_trip_and_reject_duplicate(fixture):
    ds, call, _ = fixture
    plan = call('import_workflow_definition', **args())
    assert plan['preview'] and not ds.writes
    result = call('import_workflow_definition', **args(), **approved(plan))
    assert result['verified'] and result['created'] and result['releaseState'] == 'OFFLINE'
    copy = ds.defs['42']
    assert json.loads(copy['taskDefinitionList'][0]['taskParams'])['rawScript'] == PRIVATE
    assert copy['processTaskRelationList'][1]['preTaskCode'] == 101
    assert copy['processTaskRelationList'][1]['postTaskCode'] == 102
    assert ds.defs['41'] == source()
    with pytest.raises(ToolError):
        call('import_workflow_definition', **args(), **approved(plan))
    assert ds.writes == ['genTaskCodeList', 'createProcessDefinition']


@pytest.mark.parametrize('change', ['script', 'name', 'actor', 'endpoint', 'project', 'same_name', 'partial', 'key'])
def test_reject_changed_context(fixture, change):
    ds, call, _ = fixture
    request = args()
    request.update(approved(call('import_workflow_definition', **request)))
    if change == 'script':
        request['definition']['taskDefinitionList'][1]['taskParams']['rawScript'] = 'edited'
    elif change == 'name':
        request['workflow_name'] = 'other'
    elif change == 'actor':
        ds._token = 'different actor'
    elif change == 'endpoint':
        ds.base_url = 'https://other.invalid'
    elif change == 'project':
        request['project_code'] = '21'
    elif change == 'same_name':
        ds.defs['41']['processDefinition']['name'] = 'new'
    elif change == 'partial':
        ds.partial = True
    elif change == 'key':
        request['idempotency_key'] = ''
    with pytest.raises(ToolError) as ex:
        call('import_workflow_definition', **request)
    assert PRIVATE not in str(ex.value) and not ds.writes


@pytest.mark.parametrize('change', ['task', 'edge', 'root', 'top', 'cycle', 'duplicate', 'param', 'version', 'layout', 'unsupported', 'cross', 'ambiguous_json'])
def test_never_drop_unknown_inputs(fixture, change):
    ds, call, _ = fixture
    data = source()
    task, edge, root = data['taskDefinitionList'][1], data['processTaskRelationList'][1], data['processDefinition']
    if change in ('task', 'edge', 'root', 'top'):
        {'task': task, 'edge': edge, 'root': root, 'top': data}[change]['unknown'] = PRIVATE
    elif change == 'cycle':
        data['processTaskRelationList'][0]['preTaskCode'] = 32
    elif change == 'duplicate':
        data['taskDefinitionList'].append(task)
    elif change == 'param':
        task['taskParams']['unknown'] = PRIVATE
    elif change == 'version':
        edge['processDefinitionVersion'] = 9
    elif change == 'layout':
        root['locations'] = [{'taskCode': 31, 'x': 2, 'y': 2}]
    elif change == 'unsupported':
        task['taskType'] = 'UNREGISTERED'
    elif change == 'cross':
        task['projectCode'] = 1
    elif change == 'ambiguous_json':
        task['taskParams'] = '{"rawScript":"a","rawScript":"b"}'
    assert not call('validate_workflow_definition', definition=data)['valid']
    with pytest.raises(ToolError):
        call('import_workflow_definition', **args(data))
    assert not ds.writes


def test_readback_must_be_offline(fixture):
    ds, call, _ = fixture
    ds.bad_readback = True
    plan = call('import_workflow_definition', **args())
    with pytest.raises(ToolError):
        call('import_workflow_definition', **args(), **approved(plan))
    assert ds.writes == ['genTaskCodeList', 'createProcessDefinition']


def test_search_batch_history_lineage(fixture):
    ds, call, _ = fixture
    result = call('search_workflows', project_codes=['12', '13'], query='sAm', release_state='ONLINE')
    assert result['items'][0]['definitionCode'] == '41' and result['incompleteProjects'] == ['13']
    assert call('search_workflows', project_codes=['12'], query='41')['complete']
    batch = call('batch_get_workflow_summary', project_code='12', definition_codes=['41', '42'])
    assert not batch['complete'] and batch['items'][0]['taskCount'] == 2 and batch['items'][1]['error'] == 'unverified'
    history = call('get_workflow_change_history', **NODE)
    assert history['items'][0]['operatorId'] == '123' and history['items'][0]['changedFields'] == ['description']
    lineage = call('get_workflow_lineage', **NODE)
    assert [s['direction'] for s in lineage['sqlSignals']] == ['write', 'read']
    ds.defs['41']['taskDefinitionList'][0]['taskParams'] = {'sql': "select 'from x'", 'datasource': 1}
    assert call('get_workflow_lineage', **NODE)['unparsedSqlTasks'] == ['32']
    ds.partial = True
    assert not call('search_workflows', project_codes=['12'])['complete']
    assert not ds.writes


def test_no_confirmation_by_string_or_after_restart(fixture, monkeypatch):
    ds, call, _ = fixture
    request = args()
    request.update(approved(call('import_workflow_definition', **request)))
    with pytest.raises(ToolError):
        call('import_workflow_definition', **dict(request, confirm='true'))
    monkeypatch.setattr(tools, '_PREVIEW_KEY', b'x' * 32)
    with pytest.raises(ToolError):
        call('import_workflow_definition', **request)
    assert not ds.writes


def test_wrong_history_identity(fixture):
    ds, call, _ = fixture

    async def history(*args):
        return page([dict(code=41, projectCode=13, version=1)])

    ds.list_workflow_versions = history
    with pytest.raises(ToolError):
        call('get_workflow_change_history', **NODE)
    assert not ds.writes


def test_subprocess_reference(fixture):
    ds, call, _ = fixture
    ds.defs['42'] = source()
    ds.defs['42']['processDefinition'].update(code=42, name='child')
    ds.defs['41']['taskDefinitionList'][1].update(taskType='SUB_PROCESS', taskParams={'processDefinitionCode': 42})
    result = call('get_workflow_lineage', **NODE)
    assert result['workflowImpact']['upstream'][0]['definitionCode'] == '42'
    assert not ds.writes


def test_deployment_diff_returns_names_only(fixture):
    ds, call, _ = fixture
    args = dict(**NODE, snapshot_id=call('snapshot_workflow', **NODE)['snapshotId'])
    before = call('get_deployment_diff', **args)
    assert not before['definitionChanged'] and before['expectationMatched'] is None
    ds.defs['41']['processDefinition'].update(version=3, releaseState='OFFLINE')
    ds.defs['41']['taskDefinitionList'][1]['taskParams']['rawScript'] = 'changed private command'
    result = call('get_deployment_diff', **args, expected_version=3, expected_digest=before['afterDigest'])
    assert result['expectationMatched'] is False and result['metadata'] == ['releaseState']
    assert result['tasks']['changed'] == [{'key': '31', 'fields': ['taskParams']}]
    assert 'changed private command' not in str(result) and not ds.writes
    ds._token = 'other'
    with pytest.raises(ToolError):
        call('get_deployment_diff', **args)


@pytest.mark.parametrize('mode', ['success', 'drift', 'overlap', 'scope', 'expired'])
def test_catalog_checkpoint(fixture, mode, monkeypatch):
    ds, call, _ = fixture
    async def listed(project, number, size):
        assert size == 50
        start = (number - 1) * size
        ids = list(range(start + 1, min(start + 50, 51) + 1))
        if number == 2 and mode == 'overlap':
            ids[0] = 1
        return {'data': dict(total=52 if number == 2 and mode == 'drift' else 51,
                             start=start, totalList=[dict(projectCode=12, code=i, version=1,
                             releaseState='ONLINE', name='demo') for i in ids])}
    ds.list_workflow_definitions = listed
    args = dict(project_codes=['12'], max_pages=1)
    result = call('search_workflows', **args)
    assert not result['complete'] and len(result['items']) == 50
    args['cursor'] = result['nextCursor']
    if mode == 'scope':
        ds._token = 'other'
    if mode == 'expired':
        monkeypatch.setattr('app.mcp.search_cursor.monotonic', lambda: float('inf'))
    if mode == 'success':
        last = call('search_workflows', **args)
        assert last['complete'] and last['nextCursor'] is None and last['items'][0]['definitionCode'] == '51'
    with pytest.raises(ToolError):
        call('search_workflows', **args)
