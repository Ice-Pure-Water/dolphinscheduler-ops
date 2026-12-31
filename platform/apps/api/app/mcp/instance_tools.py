"""Read-only, bounded instance observations. No retries of lifecycle operations."""
import asyncio
import re
from collections import Counter
from datetime import UTC, datetime
from graphlib import TopologicalSorter
from statistics import median
from typing import Any, Callable
from zoneinfo import ZoneInfo

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import StrictInt

from app.ds.client import DSClientError, DolphinSchedulerClient

_READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
_TERMINAL = {'SUCCESS', 'FAILURE', 'FAILED', 'STOP', 'STOPPED', 'CANCEL', 'CANCELED', 'CANCELLED', 'KILL', 'FORCED_SUCCESS'}
_ACTIVE = {'SUBMITTED_SUCCESS', 'RUNNING_EXECUTION', 'READY_PAUSE', 'READY_STOP', 'DELAY_EXECUTION',
           'WAITING_THREAD', 'WAITING_DEPEND', 'WAITING_DISPATCH', 'SERIAL_WAIT', 'DISPATCH', 'RUNNING'}
_STATES = _TERMINAL | _ACTIVE | {'PAUSE', 'BLOCK', 'NEED_FAULT_TOLERANCE', 'SKIPPED'}
_SMALL = 2**31 - 1
_APP_ID = re.compile(r'application_[0-9]{1,19}_[0-9]{1,19}|app-[0-9]{1,19}-[0-9]{1,19}|spark-[a-fA-F0-9]{32}')


def _require(ok: bool) -> None:
    if not ok:
        raise ToolError('请核对监控参数、DS 返回的身份、版本、数量与响应结构。')


def _id(value, maximum=2**63 - 1) -> str:
    text = str(value)
    _require(bool(re.fullmatch('[1-9][0-9]{0,18}', text)) and int(text) <= maximum)
    return text


def _check(row: dict, **expected) -> None:
    for key, value in expected.items():
        if row.get(key) is not None:
            _require(str(row[key]) == str(value))


def _data(response):
    if isinstance(response, dict) and 'data' in response:
        _require(str(response.get('code', 0)) == '0')
        return response['data']
    return response


def _rows(data, keys, limit):
    if isinstance(data, dict):
        found = [data[key] for key in keys if data.get(key) is not None]
        _require(len(found) == 1)
        data = found[0]
    _require(isinstance(data, list) and len(data) <= limit and all(isinstance(row, dict) for row in data))
    return data


def _time(value, zone):
    if not isinstance(value, str) or not 16 <= len(value) <= 48:
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            if not zone or dt.replace(tzinfo=zone, fold=0).utcoffset() != dt.replace(tzinfo=zone, fold=1).utcoffset():
                return None
            dt = dt.replace(tzinfo=zone)
        return dt.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _elapsed(start, end):
    if start is not None and end is not None and end >= start:
        return (end - start).total_seconds()
    return None


def _timing(row, zone):
    submit, start, end = (_time(row.get(k), zone) for k in ('submitTime', 'startTime', 'endTime'))
    return dict(submitTime=submit.isoformat() if submit else None, startTime=start.isoformat() if start else None,
                endTime=end.isoformat() if end else None, durationSeconds=_elapsed(start, end),
                queueSeconds=_elapsed(submit, start))


def _state(row):
    value = row.get('state', row.get('executionStatus'))
    return value if isinstance(value, str) and value in _STATES else 'UNKNOWN'


def _instance(row, project, definition, expected_version=None, identity=None, zone=None):
    _require(isinstance(row, dict) and str(row.get('processDefinitionCode')) == definition)
    _check(row, projectCode=project)
    observed = _id(row.get('id', row.get('processInstanceId')), _SMALL)
    _check(row, processInstanceId=observed)
    _require(identity is None or observed == identity)
    version = row.get('processDefinitionVersion')
    if version is not None:
        version = int(_id(version, _SMALL))
        _require(expected_version is None or expected_version == version)
    return dict(instanceId=observed, workflowVersion=version, state=_state(row), **_timing(row, zone))


def _result(issues, **fields):
    return dict(verified=not issues, unverifiedReasons=sorted(set(issues)), **fields)


def _issues(row):
    issues = []
    if row['workflowVersion'] is None:
        issues.append('missing_workflow_version')
    if row['state'] == 'UNKNOWN':
        issues.append('unknown_state')
    return issues


async def _snapshot(ds, project, definition, identity, expected_version, zone):
    _id(identity, _SMALL)
    raw = _data(await ds.get_workflow_instance(project, definition, identity))
    instance = _instance(raw, project, definition, expected_version, identity, zone)
    issues = _issues(instance)
    data = _data(await ds.list_instance_tasks(project, definition, identity))
    rows = _rows(data, ('taskList', 'taskInstanceList', 'totalList'), 500)
    if isinstance(data, dict):
        _check(data, processInstanceId=identity, projectCode=project, processDefinitionCode=definition)
        if data.get('total', len(rows)) != len(rows) or data.get('hasMore') or data.get('complete') is False:
            issues.append('incomplete_task_list')
    if not rows:
        issues.append('empty_task_list')
    tasks = {}
    for row in rows:
        tid = _id(row.get('taskInstanceId', row.get('id')), _SMALL)
        _require(tid not in tasks)
        _check(row, id=tid, processInstanceId=identity, projectCode=project, processDefinitionCode=definition)
        if instance['workflowVersion'] is not None:
            _check(row, processDefinitionVersion=instance['workflowVersion'])
        if row.get('processInstanceId') is None:
            issues.append('missing_task_owner')
        code = _id(row['taskCode']) if row.get('taskCode') is not None else None
        version = row.get('taskDefinitionVersion', row.get('taskVersion'))
        if version is not None:
            version = int(_id(version, _SMALL))
            _check(row, taskVersion=version)
        if not code or not version:
            issues.append('missing_task_identity_or_version')
        state = _state(row)
        if state == 'UNKNOWN':
            issues.append('unknown_task_state')
        retries = row.get('retryTimes')
        tasks[tid] = dict(taskInstanceId=tid, taskCode=code, taskVersion=version, state=state,
                          retryTimes=retries if type(retries) is int and 0 <= retries <= _SMALL else None,
                          **_timing(row, zone))
    return instance, list(tasks.values()), issues, rows


def _critical(data, project, definition, instance, tasks, issues):
    if issues or instance['state'] != 'SUCCESS' or any(t['state'] != 'SUCCESS' for t in tasks):
        return _result(issues + ['requires_complete_success'], instance=instance, path=None)
    _require(isinstance(data, dict) and isinstance(data.get('processDefinition'), dict))
    root = data['processDefinition']
    _require(str(root.get('code')) == definition and str(root.get('projectCode')) == project)
    if str(root.get('version')) != str(instance['workflowVersion']):
        return _result(['current_definition_version_mismatch'], instance=instance, path=None)
    runtime = {task['taskCode']: task for task in tasks}
    if len(runtime) != len(tasks) or any(t['durationSeconds'] is None for t in tasks):
        return _result(['ambiguous_attempts_or_missing_times'], instance=instance, path=None)
    graph = {}
    for row in _rows(data, ('taskDefinitionList',), 500):
        _check(row, projectCode=project)
        code = _id(row.get('code'))
        _require(code not in graph)
        if code not in runtime or str(row.get('version')) != str(runtime[code]['taskVersion']):
            return _result(['task_version_or_coverage_mismatch'], instance=instance, path=None)
        graph[code] = set()
    if graph.keys() != runtime.keys() or not data.get('processTaskRelationList'):
        return _result(['incomplete_definition'], instance=instance, path=None)
    roots = set()
    for edge in _rows(data, ('processTaskRelationList',), 3000):
        _check(edge, projectCode=project, processDefinitionCode=definition,
               processDefinitionVersion=instance['workflowVersion'])
        pre, post = str(edge.get('preTaskCode')), _id(edge.get('postTaskCode'))
        _require(post in graph and pre not in graph[post])
        _check(edge, postTaskVersion=runtime[post]['taskVersion'])
        if pre == '0':
            _require(post not in roots)
            roots.add(post)
        else:
            _require(pre in graph)
            _check(edge, preTaskVersion=runtime[pre]['taskVersion'])
            if datetime.fromisoformat(runtime[pre]['endTime']) > datetime.fromisoformat(runtime[post]['startTime']):
                issues.append('overlapping_dependencies')
            graph[post].add(pre)
    if roots != {code for code in graph if not graph[code]}:
        issues.append('missing_or_inconsistent_roots')
    if issues:
        return _result(issues, instance=instance, path=None)
    weights, previous = {}, {}
    for code in TopologicalSorter(graph).static_order():
        parent = max(graph[code], key=lambda key: (weights[key], key), default=None)
        previous[code] = parent
        weights[code] = weights.get(parent, 0) + runtime[code]['durationSeconds']
    end = max(weights, key=lambda key: (weights[key], key))
    path = []
    node = end
    while node:
        path.append(node)
        node = previous[node]
    return _result([], instance=instance, path=path[::-1], summedTaskSeconds=weights[end])


async def _history(ds, project, definition, limit, zone):
    data = _data(await ds.list_workflow_instances(project, definition, 1, limit))
    rows = _rows(data, ('totalList', 'list', 'processInstanceList'), limit)
    items = [_instance(row, project, definition, zone=zone) for row in rows]
    _require(len({i['instanceId'] for i in items}) == len(items))
    total = data.get('total', data.get('totalCount')) if isinstance(data, dict) else None
    issues = [issue for item in items for issue in _issues(item)]
    if (type(total) is not int or len(items) != min(limit, total) or
            (isinstance(data, dict) and (data.get('currentPage', 1) != 1 or data.get('start', 0) != 0))):
        issues.append('page_unverified')
    return items, issues, dict(pageNo=1, pageSize=limit, observed=len(items),
                               total=total if type(total) is int and total >= 0 else None)


def register(server: MCPServer, client: Callable[[], DolphinSchedulerClient], audit: Callable[[str, str], None]) -> None:
    async def run(name, project, definition, operation, workflow_version=None, timezone=None):
        tool = 'dolphinscheduler_' + name
        try:
            _id(project)
            _id(definition)
            if workflow_version is not None:
                _id(workflow_version, _SMALL)
            zone = ZoneInfo(timezone) if timezone is not None else None
            result = await operation(client(), zone)
        except asyncio.CancelledError:
            audit(tool, 'cancelled')
            raise
        except ToolError:
            audit(tool, 'error:validation')
            raise
        except (DSClientError, ValueError, TypeError, KeyError, OverflowError):
            audit(tool, 'error:unverified')
            raise ToolError('无法核实 DS 实例、任务、依赖或时间信息，未执行写入。') from None
        audit(tool, 'success' if result['verified'] else 'unverified')
        return dict(projectCode=project, definitionCode=definition, readOnly=True, **result)

    @server.tool(annotations=_READ)
    async def dolphinscheduler_wait_workflow_instance(
        project_code: str, definition_code: str, instance_id: str, workflow_version: StrictInt | None = None,
        timeout_seconds: StrictInt = 15, poll_seconds: StrictInt = 2,
    ) -> dict[str, Any]:
        """只读等待指定实例终态。最多 60 秒和 30 次查询。取消请求仅停止等待，终态不表示业务成功。"""
        async def wait(ds, zone):
            _id(instance_id, _SMALL)
            _require(1 <= timeout_seconds <= 60 and 1 <= poll_seconds <= 15)
            version, last, count = workflow_version, None, 0
            try:
                async with asyncio.timeout(timeout_seconds):
                    for count in range(1, 31):
                        raw = await ds.get_workflow_instance(project_code, definition_code, instance_id)
                        last = _instance(_data(raw), project_code, definition_code, version, instance_id)
                        state = last['state']
                        issues = _issues(last)
                        if issues or state not in _ACTIVE:
                            return _result(issues, instance=last, polls=count, terminal=state in _TERMINAL,
                                           outcome='unverified' if issues else 'terminal' if state in _TERMINAL else 'suspended')
                        version = last['workflowVersion']
                        if count < 30:
                            await asyncio.sleep(poll_seconds)
            except TimeoutError:
                return _result(['timeout'], instance=last, polls=count, outcome='timeout', terminal=False)
            return _result(['poll_limit'], instance=last, polls=count, outcome='poll_limit', terminal=False)
        return await run('wait_workflow_instance', project_code, definition_code, wait, workflow_version)

    @server.tool(annotations=_READ)
    async def dolphinscheduler_track_trigger(
        project_code: str, definition_code: str, trigger_code: str, workflow_version: StrictInt | None = None,
        expected_count: StrictInt = 1,
    ) -> dict[str, Any]:
        """只读追踪一次 trigger 回执。补数须指定预期实例数，最多 50 个，未齐时只重查同一 trigger。"""
        async def track(ds, zone):
            _id(trigger_code)
            _require(1 <= expected_count <= 50)
            data = _data(await ds.list_instances_by_trigger(project_code, trigger_code))
            rows = [] if data is None else _rows(data, ('list', 'totalList', 'processInstanceList'), 50)
            items, issues = [], []
            for row in rows:
                _check(row, triggerCode=trigger_code)
                item = _instance(row, project_code, definition_code, workflow_version)
                items.append(item)
                issues.extend(_issues(item))
            _require(len({r['instanceId'] for r in items}) == len(items))
            if len(items) != expected_count:
                issues.append('pending' if len(items) < expected_count else 'excess_instances')
            if len({r['workflowVersion'] for r in items}) > 1:
                issues.append('mixed_versions')
            if isinstance(data, dict):
                _check(data, triggerCode=trigger_code, projectCode=project_code, processDefinitionCode=definition_code)
                total = data.get('total', data.get('totalCount', len(rows)))
                if type(total) is not int or total != len(rows) or data.get('hasMore') or data.get('complete') is False:
                    issues.append('incomplete_trigger_list')
            return _result(issues, triggerCode=trigger_code, expectedCount=expected_count, instances=items,
                           allTerminal=not issues and all(r['state'] in _TERMINAL for r in items))
        return await run('track_trigger', project_code, definition_code, track, workflow_version)

    @server.tool(annotations=_READ)
    async def dolphinscheduler_get_failed_tasks(
        project_code: str, definition_code: str, instance_id: str, workflow_version: StrictInt | None = None,
    ) -> dict[str, Any]:
        """列出指定实例返回的 FAILURE/FAILED 任务、任务版本及重试次数。缺少证据时不推断没有失败。"""
        async def failed(ds, zone):
            instance, tasks, issues, _ = await _snapshot(ds, project_code, definition_code, instance_id, workflow_version, zone)
            rows = [t for t in tasks if t['state'] in {'FAILED', 'FAILURE'}]
            if any(row['retryTimes'] is None for row in rows):
                issues.append('missing_retry_count')
            if not rows and instance['state'] in {'FAILED', 'FAILURE'}:
                issues.append('failure_not_localized')
            return _result(issues, instance=instance, failedTasks=rows, taskCount=len(tasks))
        return await run('get_failed_tasks', project_code, definition_code, failed, workflow_version)

    @server.tool(annotations=_READ)
    async def dolphinscheduler_get_instance_timeline(
        project_code: str, definition_code: str, instance_id: str, workflow_version: StrictInt | None = None,
        ds_timezone: str | None = None,
    ) -> dict[str, Any]:
        """按提交时间展示任务排队、开始、结束及耗时。无偏移的时间需提供 DS 的 IANA 时区。"""
        async def timeline(ds, zone):
            instance, tasks, issues, _ = await _snapshot(ds, project_code, definition_code, instance_id, workflow_version, zone)
            tasks.sort(key=lambda item: (item['submitTime'] or item['startTime'] or '~', item['taskInstanceId']))
            if any(t['queueSeconds'] is None or t['durationSeconds'] is None for t in tasks):
                issues.append('missing_or_invalid_times')
            return _result(issues, instance=instance, tasks=tasks)
        return await run('get_instance_timeline', project_code, definition_code, timeline, workflow_version, ds_timezone)

    @server.tool(annotations=_READ)
    async def dolphinscheduler_get_critical_path(
        project_code: str, definition_code: str, instance_id: str, workflow_version: StrictInt | None = None,
        ds_timezone: str | None = None,
    ) -> dict[str, Any]:
        """对成功且完整匹配当前 DAG 和任务版本的实例计算耗时总和最大的依赖路径。排队时间不计入。"""
        async def critical(ds, zone):
            instance, tasks, issues, _ = await _snapshot(ds, project_code, definition_code, instance_id, workflow_version, zone)
            data = _data(await ds.get_workflow_definition(project_code, definition_code))
            return _critical(data, project_code, definition_code, instance, tasks, issues)
        return await run('get_critical_path', project_code, definition_code, critical, workflow_version, ds_timezone)

    @server.tool(annotations=_READ)
    async def dolphinscheduler_analyze_runtime_trend(
        project_code: str, definition_code: str, limit: StrictInt = 20, ds_timezone: str | None = None,
    ) -> dict[str, Any]:
        """对首页 1–50 条实例按版本分组，比较成功实例耗时与该版本此前样本中位数，时间无偏移时提供 ds_timezone。"""
        async def trend(ds, zone):
            _require(1 <= limit <= 50)
            items, issues, scope = await _history(ds, project_code, definition_code, limit, zone)
            groups = {}
            for row in items:
                if row['state'] != 'SUCCESS' or not row['workflowVersion']:
                    continue
                if row['durationSeconds'] is None:
                    issues.append('missing_or_invalid_times')
                    continue
                groups.setdefault(row['workflowVersion'], []).append(row)
            summaries = []
            for version, rows in sorted(groups.items()):
                rows.sort(key=lambda row: datetime.fromisoformat(row['startTime']))
                durations = [row['durationSeconds'] for row in rows]
                baseline = median(durations[:-1]) if len(rows) > 1 and rows[-1]['startTime'] != rows[-2]['startTime'] else None
                if baseline is None:
                    issues.append('insufficient_or_tied_samples')
                summaries.append(dict(workflowVersion=version, samples=len(rows), medianSeconds=median(durations),
                                      previousMedianSeconds=baseline, latestSeconds=durations[-1] if baseline is not None else None,
                                      deltaSeconds=durations[-1]-baseline if baseline is not None else None))
            if not summaries:
                issues.append('no_success_samples')
            return _result(issues, scope=scope, versions=summaries, observedStates=dict(Counter(i['state'] for i in items)))
        return await run('analyze_runtime_trend', project_code, definition_code, trend, timezone=ds_timezone)

    @server.tool(annotations=_READ)
    async def dolphinscheduler_detect_stuck_instances(
        project_code: str, definition_code: str, threshold_seconds: StrictInt = 3600, limit: StrictInt = 20,
        ds_timezone: str | None = None,
    ) -> dict[str, Any]:
        """标记首页内运行或排队时间达到阈值的实例，仅作排查线索，不代表无进展，不自动停止。"""
        async def detect(ds, zone):
            _require(1 <= threshold_seconds <= 31 * 86400 and 1 <= limit <= 50)
            items, issues, scope = await _history(ds, project_code, definition_code, limit, zone)
            now = datetime.now(UTC)
            suspects = []
            for row in items:
                if row['state'] not in _ACTIVE:
                    continue
                source = 'startTime' if row['state'] in {'RUNNING', 'RUNNING_EXECUTION'} else 'submitTime'
                elapsed = _elapsed(_time(row[source], zone), now)
                if elapsed is None or row['endTime']:
                    issues.append('missing_or_invalid_active_times')
                elif elapsed >= threshold_seconds:
                    suspects.append(dict(**row, ageSeconds=int(elapsed), ageFrom=source))
            return _result(issues, scope=scope, observedAt=now.isoformat(), thresholdSeconds=threshold_seconds,
                           suspects=suspects, progressVerified=False)
        return await run('detect_stuck_instances', project_code, definition_code, detect, timezone=ds_timezone)

    @server.tool(annotations=_READ)
    async def dolphinscheduler_compare_instances(
        project_code: str, definition_code: str, instance_id: str, other_instance_id: str,
        ds_timezone: str | None = None,
    ) -> dict[str, Any]:
        """比较同一工作流的两个实例，按任务编码对齐状态、版本和耗时，重复任务尝试不自动合并。"""
        async def compare(ds, zone):
            _require(_id(instance_id, _SMALL) != _id(other_instance_id, _SMALL))
            snapshots = [await _snapshot(ds, project_code, definition_code, key, None, zone)
                         for key in (instance_id, other_instance_id)]
            issues = snapshots[0][2] + snapshots[1][2]
            before, after = [s[0] for s in snapshots]
            def delta(a, b):
                if a['durationSeconds'] is None or b['durationSeconds'] is None:
                    issues.append('missing_or_invalid_times')
                    return None
                return b['durationSeconds'] - a['durationSeconds']
            overall = delta(before, after)
            maps = [{t['taskCode']: t for t in s[1]} for s in snapshots]
            if any(None in m or len(m) != len(s[1]) for m, s in zip(maps, snapshots)):
                return _result(issues + ['ambiguous_task_mapping'], before=before, after=after, tasks=None)
            left, right = maps
            tasks = [dict(taskCode=k, before=left.get(k), after=right.get(k),
                          deltaSeconds=delta(left[k], right[k]) if k in left and k in right else None)
                     for k in sorted(left.keys() | right.keys())]
            return _result(issues, before=before, after=after, deltaSeconds=overall, tasks=tasks)
        return await run('compare_instances', project_code, definition_code, compare, timezone=ds_timezone)

    @server.tool(annotations=_READ)
    async def dolphinscheduler_get_external_application(
        project_code: str, definition_code: str, instance_id: str, task_instance_id: str | None = None,
        workflow_version: StrictInt | None = None,
    ) -> dict[str, Any]:
        """仅返回任务结构化字段中可核实的 YARN 或 Spark 应用 ID。忽略 URL、任意文本、脚本和日志，不访问外部系统。"""
        async def apps(ds, zone):
            if task_instance_id is not None:
                _id(task_instance_id, _SMALL)
            instance, tasks, issues, rows = await _snapshot(ds, project_code, definition_code, instance_id, workflow_version, zone)
            if task_instance_id is not None:
                _require(any(t['taskInstanceId'] == task_instance_id for t in tasks))
            evidence = []
            for task, row in zip(tasks, rows):
                if task_instance_id and task['taskInstanceId'] != task_instance_id:
                    continue
                if not row.get('processInstanceId') or not task['taskCode'] or not task['taskVersion'] or not instance['workflowVersion']:
                    continue
                seen = set()
                for key in ('appLink', 'appId', 'applicationId', 'appIds', 'applicationIds'):
                    raw = row.get(key)
                    if not raw:
                        continue
                    values = raw.split(',') if isinstance(raw, str) and len(raw) <= 2048 else raw
                    if not isinstance(values, list) or len(values) > 20:
                        issues.append('unrecognized_application_field')
                        continue
                    for value in values:
                        if not isinstance(value, str) or not _APP_ID.fullmatch(value.strip()):
                            issues.append('unrecognized_application_field')
                            continue
                        app_id = value.strip()
                        if app_id not in seen:
                            if len(evidence) >= 100:
                                return _result(issues + ['application_limit'], instance=instance, applications=evidence)
                            evidence.append(dict(taskInstanceId=task['taskInstanceId'], taskCode=task['taskCode'],
                                                 taskVersion=task['taskVersion'], applicationId=app_id, sourceField=key))
                            seen.add(app_id)
            if not evidence:
                issues.append('no_verified_application_id')
            return _result(issues, instance=instance, applications=evidence, externalStatusVerified=False)
        return await run('get_external_application', project_code, definition_code, apps, workflow_version)
