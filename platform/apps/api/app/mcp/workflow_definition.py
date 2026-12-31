"""Read definition fingerprints and project only exactly representable DS 3.2 creates."""
from __future__ import annotations

import json
from copy import deepcopy
from graphlib import TopologicalSorter
from typing import Any

from app.ds.deployment import Step, definition_fields
from app.ds.jobs import request_digest
from app.ds.plugin_contracts import dependent_params, switch_params
from app.ds.resource_refs import numeric_code, parse_references
from app.ds.sql_params import sql_params_with_arrays
from app.mcp import graph_tools as graph


class Unsupported(ValueError):
    """The create contract cannot reproduce the supplied definition."""


def _unique(items: list[tuple]) -> dict:
    result = dict(items)
    if len(result) != len(items):
        raise ValueError
    return result


def unpack(value: Any) -> Any:
    return json.loads(value, object_pairs_hook=_unique) if isinstance(value, str) else value


def _equal(a: Any, b: Any) -> bool:
    # Do not silently convert true to 1, or 1.0 to 1.
    return json.dumps(a, sort_keys=True, allow_nan=False) == json.dumps(b, sort_keys=True, allow_nan=False)


def _check_fields(row: dict, generated: dict, metadata: set[str]) -> None:
    for field, value in row.items():
        if field not in metadata and (field not in generated or not _equal(value, generated[field])):
            raise Unsupported


def inspect_definition(data: dict, node: graph.Node) -> tuple[dict, dict, list[str], dict]:
    if not isinstance(data, dict) or 'data' in data:
        raise ValueError
    definition = graph._definition(data, node)
    root, version, tasks, _ = definition
    if not tasks or not isinstance(root.get('name'), str) or not root['name'].strip():
        raise ValueError
    if root.get('releaseState') not in ('OFFLINE', 'ONLINE'):
        raise ValueError
    if any(not isinstance(t.get('name'), str) or not t['name'].strip() for t in tasks.values()):
        raise ValueError
    if len({t['name'] for t in tasks.values()}) != len(tasks):
        raise ValueError
    for row in tasks.values():
        if not isinstance(unpack(row['taskParams']), dict):
            raise ValueError
    _, edges = graph._structure(definition, node)
    incoming = {code: set() for code in tasks}
    for source, dest in edges:
        incoming[dest].add(source)
    if any(not sources or ('0' in sources and len(sources) > 1) for sources in incoming.values()):
        raise ValueError
    parents = {code: sorted(sources - {'0'}) for code, sources in incoming.items()}
    order = list(TopologicalSorter(parents).static_order())
    for row in data.get('processTaskRelationList', data.get('relations')):
        if graph._version(row.get('processDefinitionVersion', version)) != version:
            raise ValueError
        for side in ('pre', 'post'):
            task = tasks.get(str(row[side + 'TaskCode']))
            ref = row.get(side + 'TaskVersion')
            if ref is not None and task and 'version' in task and graph._version(ref) != graph._version(task['version']):
                raise ValueError
            if task is None and ref not in (None, '0', 0):
                raise ValueError
    return root, tasks, order, parents


def plugin_params(row: dict, parents: dict) -> dict:
    """Decode nested JSON without losing duplicate keys or guessing branch targets."""
    params = unpack(row['taskParams'])
    field = {'DEPENDENT': 'dependence', 'SWITCH': 'switchResult'}.get(row['taskType'])
    if field is None:
        return params
    nested = unpack(params.get(field))
    if not isinstance(nested, dict):
        raise Unsupported
    if field == 'dependence':
        return {**params, field: dependent_params(nested)}
    direct = {code: int(code) for code, sources in parents.items() if str(row['code']) in sources}
    return {**params, field: switch_params(nested, direct)}


def portable(data: dict, inspected: tuple, name: str) -> tuple[list[Step], str, dict]:
    """Rebuild using the real create serializer. Fail on every unrepresented field."""
    root, tasks, order, parents = inspected
    if set(data) != {'processDefinition', 'taskDefinitionList', 'processTaskRelationList'}:
        raise Unsupported
    if not name.strip() or name != name.strip() or len(name) > 200:
        raise Unsupported
    worker = tasks[order[0]].get('workerGroup', 'default')
    if not isinstance(worker, str) or not worker.strip() or worker != worker.strip():
        raise Unsupported
    options = dict(description=root.get('description', ''), global_params=unpack(root.get('globalParams', [])),
                   timeout=root.get('timeout', 0), execution_type=root.get('executionType', 'PARALLEL'))
    if not isinstance(options['global_params'], list) or type(options['timeout']) is not int:
        raise Unsupported
    if 'locations' in root:
        points = graph._rows(unpack(root['locations']), 100)
        if len(points) != len(order) or any(set(p) != {'taskCode', 'x', 'y'} for p in points):
            raise Unsupported
        options['task_layout'] = {graph._code(p['taskCode']): {'x': p['x'], 'y': p['y']} for p in points}
    steps = []
    for code in order:
        row = tasks[code]
        params = plugin_params(row, parents)
        if row['taskType'] not in ('SHELL', 'SQL', 'SUB_PROCESS', 'PYTHON', 'SPARK', 'DEPENDENT', 'SWITCH'):
            raise Unsupported
        shell = row['taskType'] == 'SHELL'
        steps.append(Step(id=code, dependencies=parents[code], name=row['name'], task_type=row['taskType'],
                          description=row.get('description', ''), command=params.get('rawScript') if shell else None,
                          task_params=None if shell else params, environment_code=row.get('environmentCode', -1),
                          fail_retry_times=row.get('failRetryTimes', 0), fail_retry_interval=row.get('failRetryInterval', 1)))
    fields = definition_fields(name, steps, [int(c) for c in order], worker, **options)
    # Only server-controlled identity, author and timestamp fields are regenerated.
    identity = {'id', 'code', 'projectCode', 'version', 'userId', 'createTime', 'updateTime'}
    _check_fields(root, {k: fields[k] for k in ('description', 'timeout', 'executionType')},
                  identity | {'name', 'releaseState', 'globalParams', 'locations'})
    for code, generated in zip(order, json.loads(fields['taskDefinitionJson']), strict=True):
        row = tasks[code]
        _check_fields(row, generated, identity | {'taskParams'})
        original = plugin_params(row, parents)
        if row['taskType'] == 'SQL':
            original = sql_params_with_arrays(original)
        if not _equal(original, plugin_params(generated, parents)):
            raise Unsupported
    for edge in data['processTaskRelationList']:
        _check_fields(edge, {'name': '', 'conditionType': 'NONE'},
                      {'id', 'projectCode', 'processDefinitionCode', 'processDefinitionVersion',
                       'createTime', 'updateTime', 'preTaskCode', 'postTaskCode', 'preTaskVersion',
                       'postTaskVersion', 'conditionParams'})
        if not _equal(unpack(edge.get('conditionParams', {})), {}):
            raise Unsupported
    return steps, worker, options


def _require_mapping(condition: bool) -> None:
    if not condition:
        raise ValueError('invalid_mapping')


def remap(data: dict, mappings: dict, project: str, require_all: bool) -> dict:
    """Only change explicit, structured links. Never rewrite SQL or scripts."""
    doc = deepcopy(data)
    root = doc['processDefinition']
    _, _, _, parents = inspect_definition(doc, (numeric_code(root['projectCode']), numeric_code(root['code'])))
    project = numeric_code(project)
    _require_mapping(isinstance(mappings, dict) and all(isinstance(m, dict) for m in mappings.values()))
    _require_mapping(set(mappings) <= {'sources', 'children', 'resources', 'environments', 'workers', 'queues', 'dependents'})
    used = set()
    definitions, targets = {}, {}
    source_project = str(root['projectCode'])

    def bind(source: tuple, dest: tuple) -> None:
        _require_mapping(definitions.setdefault(source[:2], dest[:2]) == dest[:2])
        _require_mapping(targets.setdefault(dest, source) == source)

    def mapped(kind, value):
        k = str(value)
        if k not in mappings.get(kind, {}):
            _require_mapping(not require_all)
            return value
        used.add((kind, k))
        return mappings[kind][k]

    root['projectCode'] = int(project)
    for edge in doc['processTaskRelationList']:
        if 'projectCode' in edge:
            edge['projectCode'] = int(project)
    for task in doc['taskDefinitionList']:
        task['projectCode'] = int(project)
        params = plugin_params(task, parents)
        task['taskParams'] = params
        if task['taskType'] == 'DEPENDENT':
            for group in params['dependence']['dependTaskList']:
                for item in group['dependItemList']:
                    fields = ('projectCode', 'definitionCode', 'depTaskCode')
                    source = tuple(str(item[k]) for k in fields)
                    key = ':'.join(source)
                    if key in mappings.get('dependents', {}):
                        target = mapped('dependents', key)
                        _require_mapping(isinstance(target, dict) and set(target) == set(fields))
                        _require_mapping((source[2] == '0') == (str(target['depTaskCode']) == '0'))
                        item.update(target)
                    else:
                        _require_mapping(not require_all)
                    bind(source, tuple(str(item[k]) for k in fields))
            params['dependence'] = dependent_params(params['dependence'])
        if task['taskType'] == 'SQL':
            params['datasource'] = int(numeric_code(mapped('sources', params['datasource'])))
        if task['taskType'] == 'SUB_PROCESS':
            code = params['processDefinitionCode']
            if str(code) in mappings.get('children', {}):
                target = mapped('children', code)
                _require_mapping(set(target) == {'code', 'version'})
                params.update(processDefinitionCode=int(numeric_code(target['code'])),
                              processDefinitionVersion=int(numeric_code(target['version'])))
            else:
                _require_mapping(not require_all)
            bind((source_project, numeric_code(code)), (project, numeric_code(params['processDefinitionCode'])))
        if task.get('environmentCode', -1) != -1:
            task['environmentCode'] = int(numeric_code(mapped('environments', task['environmentCode'])))
        task['workerGroup'] = mapped('workers', task.get('workerGroup', 'default'))
        if params.get('yarnQueue'):
            params['yarnQueue'] = mapped('queues', params['yarnQueue'])
        _require_mapping(not parse_references(task).id_only)
        refs = params.get('resourceList', [])
        if params.get('mainJar'):
            refs = [*refs, params['mainJar']]
        for ref in refs:
            _require_mapping(isinstance(ref, dict))
            keys = [k for k in ('resourceName', 'fullName') if ref.get(k)]
            _require_mapping(keys and len({ref[k] for k in keys}) == 1)
            old = ref[keys[0]]
            if old in mappings.get('resources', {}):
                target = mapped('resources', old)
                _require_mapping(set(target) == {'path', 'id'})
                for k in keys:
                    ref[k] = target['path']
                ref['id'] = int(numeric_code(target['id']))
            else:
                _require_mapping(not require_all)
        _require_mapping(not parse_references(task).id_only)
    _require_mapping(used == {(k, old) for k, section in mappings.items() for old in section})
    return doc


def snapshot(data: dict, node: graph.Node) -> dict:
    root, tasks, order, parents = inspect_definition(data, node)
    edges = data.get('processTaskRelationList', data.get('relations'))
    return dict(format='ds-structure-v1', projectCode=node[0], definitionCode=node[1],
                version=graph._version(root['version']), releaseState=root['releaseState'],
                definitionDigest=request_digest(data), metadataDigest=request_digest(root),
                tasks=[dict(code=c, taskType=tasks[c]['taskType'] if tasks[c]['taskType'] in
                            {'SQL', 'SHELL', 'SPARK', 'SUB_PROCESS', 'DEPENDENT', 'SWITCH', 'HTTP',
                             'PYTHON', 'DATAX', 'CONDITIONS'} else 'OTHER',
                            dependencies=parents[c], digest=request_digest(tasks[c])) for c in order],
                relations=[dict(preTaskCode=str(edge['preTaskCode']), postTaskCode=str(edge['postTaskCode']),
                                digest=request_digest(edge)) for edge in edges],
                redacted=True, executable=False)
