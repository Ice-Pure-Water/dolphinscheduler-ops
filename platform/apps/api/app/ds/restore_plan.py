"""Plan only, using source identities. Never send writes or evaluate scripts."""
from graphlib import CycleError, TopologicalSorter

from app.mcp.graph_tools import _code, _data, _definition, _references


def restore_plan(project: str, definitions: list[dict]) -> dict:
    """Accept DS detail data (or response envelopes) from a single explicit project."""
    project = _code(project)
    if not 1 <= len(definitions) <= 1000:
        raise ValueError('invalid_definition_count')
    parents, versions, task_sets, references = {}, {}, {}, []
    for payload in definitions:
        data = _data(payload)
        code = _code(data['processDefinition']['code'])
        if code in parents:
            raise ValueError('duplicate_definition')
        _, versions[code], tasks, _ = _definition(data, (project, code))
        if not tasks:
            raise ValueError('empty_definition')
        parents[code] = set()
        task_sets[code] = set(tasks)
        for tid, task in tasks.items():
            for target, kind, dep, pin in _references(task, project):
                if len(references) >= 10000:
                    raise ValueError('reference_limit')
                references.append(dict(owner=code, taskCode=tid, type=kind, projectCode=target[0],
                                       definitionCode=target[1], depTaskCode=dep, version=pin))
    external, conflicts = [], []
    for link in references:
        code = link['definitionCode']
        if link['projectCode'] != project or code not in parents:
            external.append(link)
            continue
        parents[link['owner']].add(code)
        if link['version'] and link['version'] != versions[code]:
            conflicts.append(dict(link, reason='pinned_version_mismatch'))
        if link['depTaskCode'] not in (None, '0') and link['depTaskCode'] not in task_sets[code]:
            conflicts.append(dict(link, reason='missing_dependency_task'))
    sorter = TopologicalSorter(parents)
    batches, cycle = [], []
    try:
        sorter.prepare()
    except CycleError as exc:
        cycle = list(exc.args[1])
    if not cycle:
        while sorter.is_active():
            batch = sorted(sorter.get_ready(), key=int)
            batches.append(batch)
            sorter.done(*batch)
    return dict(projectCode=project, complete=not (cycle or external or conflicts), cycle=cycle,
                batches=batches, order=[code for group in batches for code in group],
                externalDependencies=external, conflicts=conflicts, versions=versions,
                referenceCount=len(references), readOnly=True, writePermissionVerified=False)
