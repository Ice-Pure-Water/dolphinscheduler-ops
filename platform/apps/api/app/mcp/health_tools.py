"""Bounded read-only DS history scans and run health summaries."""
from __future__ import annotations

from collections import Counter, OrderedDict
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from secrets import token_urlsafe
from threading import Lock
from time import monotonic
from statistics import median
from typing import Any, Callable, Literal
from weakref import ref
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import StrictInt

from app.ds.client import DSClientError, DolphinSchedulerClient
from app.ds.pagination import collect, metadata
from app.mcp import instance_tools as inst

_READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
_FIELD = Literal['startTime', 'scheduleTime']
_FAILED = {'FAILED', 'FAILURE'}
_COMMANDS = {'SCHEDULER', 'START_PROCESS', 'COMPLEMENT_DATA', 'REPEAT_RUNNING',
             'RECOVER_SUSPENDED_PROCESS', 'START_FAILURE_TASK_PROCESS', 'RECOVER_TOLERANCE_FAULT_PROCESS',
             'RECOVER_WAITING_THREAD', 'RECOVER_SERIAL_WAIT'}
_ERRORS = (DSClientError, ToolError, KeyError, TypeError, ValueError, OverflowError)


def _window(start_utc: str, end_utc: str, timezone: str | None):
    try:
        start, end = (datetime.fromisoformat(v) for v in (start_utc, end_utc))
        if (start.utcoffset() != timedelta(0) or end.utcoffset() != timedelta(0)
                or not timedelta(0) < end - start <= timedelta(days=366)):
            raise ValueError
        return start, end, ZoneInfo(timezone) if timezone is not None else None
    except (ValueError, ZoneInfoNotFoundError, OverflowError):
        raise ToolError('请指定有效的 UTC 起止时间、最长 366 天的正向窗口及有效 IANA 时区。') from None


def _validate_codes(codes: list[str], limit: int) -> None:
    if not 1 <= len(codes) <= limit or len(set(codes)) != len(codes):
        raise ToolError(f'请明确指定 1–{limit} 个不重复的工作流。')
    for code in codes:
        inst._id(code)


def _bounds(start, end, zone):
    # DS uses inclusive local seconds. Expand edges, then check exact UTC membership.
    try:
        left = (start - timedelta(seconds=1)).astimezone(zone)
        right = (end + timedelta(seconds=1)).astimezone(zone)
        if left.utcoffset() == right.utcoffset() and all(
                d.replace(fold=0).utcoffset() == d.replace(fold=1).utcoffset() for d in (left, right)):
            return tuple(d.strftime('%Y-%m-%d %H:%M:%S') for d in (left, right))
    except OverflowError:
        pass
    return None


def _slices(ds, start, end, zone, time_field, days):
    if (time_field == 'startTime' and zone is not None
            and callable(getattr(type(ds), 'list_workflow_instances_in_range', None))):
        windows = []
        left = start
        while left < end:
            right = left + min(end - left, timedelta(days=days))
            bounds = _bounds(left, right, zone)
            if not bounds:
                break
            windows.append((left, right, bounds))
            left = right
        else:
            return windows
    # A start-time filter cannot cover scheduled-time membership. Scan history once.
    return [(start, end, None)]


@dataclass
class _Progress:
    index: int = 0
    number: int = 1
    expected: int | None = None
    pages: int = 0
    scanned: int = 0
    observed: int = 0
    missing: int = 0
    issues: set[str] = field(default_factory=set)
    seen: dict[str, tuple] = field(default_factory=dict)
    states: Counter = field(default_factory=Counter)
    durations: list[float] = field(default_factory=list)
    failure_types: Counter = field(default_factory=Counter)
    failure_hours: Counter = field(default_factory=Counter)
    failure_commands: Counter = field(default_factory=Counter)

    def copy(self):
        return replace(self, **{k: v.copy() for k, v in vars(self).items() if hasattr(v, 'copy')})


def _retry_delay(ds) -> int | None:
    if callable(getattr(type(ds), 'request_budget', None)):
        budget = ds.request_budget()
        if budget.get('remaining') == 0:
            return budget.get('retryAfterSeconds') or 60
    elif callable(getattr(type(ds), 'remaining_requests', None)) and ds.remaining_requests() == 0:
        return 60
    return None


class History:
    """Opaque, process-local checkpoints. Never retain raw DS payloads or credentials."""
    def __init__(self):
        self.cache = OrderedDict()
        self.lock = Lock()

    def _resume(self, cursor, scope):
        if cursor is None:
            return _Progress()
        with self.lock:
            entry = self.cache.get(cursor)
            if not entry or entry[0] <= monotonic() or entry[1] != scope:
                raise ToolError('游标无效、已过期或与查询范围不匹配，请重新查询。')
            # Keep the prior checkpoint usable if a read fails or the response is lost.
            return entry[2].copy()

    def _save(self, scope, state):
        token = token_urlsafe(24)
        with self.lock:
            self.cache[token] = (monotonic() + 900, scope, state)
            while (len(self.cache) > 32 or sum(len(v[2].seen) for v in self.cache.values()) > 100_000
                   or next(iter(self.cache.values()))[0] <= monotonic()):
                self.cache.popitem(last=False)
        return token

    async def query(self, ds, project, definition, start, end, zone, max_pages, time_field,
                    cursor, slice_days, summarize=None):
        inst._id(project)
        inst._id(definition)
        if not 1 <= max_pages <= 10 or (slice_days is not None and not 1 <= slice_days <= 31):
            raise ToolError('每次最多读取 1–10 页，分片长度为 1–31 天。')
        windows = _slices(ds, start, end, zone, time_field, slice_days or 366)
        scope = (ref(ds), project, definition, start, end, zone.key if zone else None,
                 time_field, slice_days, summarize, bool(windows[0][2]))
        state = self._resume(cursor, scope)
        items, pages, retry = [], 0, None
        while state.index < len(windows) and pages < max_pages and state.pages < 1000:
            left, right, bounds = windows[state.index]
            try:
                retry = _retry_delay(ds)
                if retry is not None:
                    break
                await _read_page(ds, project, definition, left, right, bounds, zone, time_field, state, items)
            except DSClientError as exc:
                if exc.code != 'rate_limited':
                    raise
                retry = _retry_delay(ds) or 60
                break
            pages += 1
            state.pages += 1
        issues = set(state.issues)
        more = state.index < len(windows)
        token = None
        if more:
            if state.pages >= 1000:
                issues.add('scan_limit')
            else:
                issues.add('rate_limited' if retry is not None else 'page_limit')
                token = self._save(scope, state)
        if summarize:
            result = summarize(state, issues)
        else:
            items.sort(key=lambda row: (datetime.fromisoformat(row[time_field]), int(row['instanceId'])))
            result = dict(items=items, total=len(items))
        return inst._result(issues, **result, complete=not issues, hasMore=more, nextCursor=token,
                            retryAfterSeconds=retry, pagesRead=pages, scanned=state.scanned,
                            coverageComplete=not more and not state.missing,
                            observed=state.observed, unknownTimeCount=state.missing,
                            completedSlices=state.index, totalSlices=len(windows),
                            definitionCode=definition, timeField=time_field)


async def _read_page(ds, project, definition, left, right, bounds, zone, time_field, state, items):
    if bounds:
        payload = await ds.list_workflow_instances_in_range(project, definition, state.number, 50, *bounds)
    else:
        payload = await ds.list_workflow_instances(project, definition, state.number, 50)
    inst._require(isinstance(payload, dict) and str(payload.get('code', 0)) == '0' and payload.get('success') is not False)
    data = inst._data(payload)
    inst._require(isinstance(data, dict))
    inst._check(data, projectCode=project, processDefinitionCode=definition)
    keys = [key for key in ('totalList', 'list', 'processInstanceList') if key in data]
    inst._require(len(keys) == 1 and isinstance(data[keys[0]], list))
    rows = data[keys[0]]
    total, complete, more = metadata(data, state.number, 50, len(rows))
    if total is None or (state.expected is not None and state.expected != total) or not (more or complete):
        raise ToolError('DS 分页不完整或总数变化，请重新查询。')
    for row in rows:
        item = inst._instance(row, project, definition, zone=zone)
        identity = inst._id(row.get('id'))
        stamp = inst._time(row.get(time_field), zone)
        kind = row.get('failureType')
        kind = kind if isinstance(kind, str) and kind in _FAILURE_TYPES else 'UNKNOWN'
        command = row.get('commandType')
        command = command if isinstance(command, str) and command in _COMMANDS else 'UNKNOWN'
        signature = (stamp, item['state'], item['workflowVersion'], item['durationSeconds'], command, kind)
        previous = state.seen.get(identity)
        if previous:
            if previous[0] == state.index or previous[1] != signature:
                raise ToolError('DS 同一分片内 ID 重复或跨分片实例信息冲突，请重新查询。')
        state.seen[identity] = (state.index, signature)
        if stamp is None:
            state.missing += int(previous is None)
            state.issues.add('unknown_window_membership')
            continue
        if not left <= stamp < right:
            continue
        state.issues.update(inst._issues(item))
        schedule = inst._time(row.get('scheduleTime'), zone)
        item.update(scheduleTime=schedule.isoformat() if schedule else None, commandType=command)
        items.append(item)
        state.observed += 1
        state.states[item['state']] += 1
        if item['durationSeconds'] is not None and (item['state'] == 'SUCCESS' or item['state'] in _FAILED):
            state.durations.append(item['durationSeconds'])
        if item['state'] in _FAILED:
            state.failure_hours[stamp.strftime('%H')] += 1
            state.failure_commands[item['commandType']] += 1
            state.failure_types[kind] += 1
    state.scanned += len(rows)
    if complete:
        state.index += 1
        state.number, state.expected = 1, None
    else:
        state.number += 1
        state.expected = total


_FAILURE_TYPES = {'TIMEOUT', 'OUT_OF_MEMORY', 'NETWORK', 'PERMISSION_DENIED', 'SQL_ERROR', 'DISK_FULL'}


async def scan_instances(ds: DolphinSchedulerClient, project: str, definition: str, start: datetime,
                         end: datetime, zone: ZoneInfo | None, max_pages: int,
                         time_field: _FIELD = 'startTime') -> dict[str, Any]:
    """Strict, single-window callers cannot use a truncated history as a complete sample."""
    if (type(max_pages) is not int or time_field not in ('startTime', 'scheduleTime')
            or start.utcoffset() is None or end.utcoffset() is None or start >= end):
        raise ToolError('时间字段、窗口或分页上限无效。')
    result = await History().query(ds, project, definition, start, end, zone, max_pages, time_field, None, None)
    if result['hasMore']:
        raise ToolError('DS 分页不完整或超过扫描页数限制。')
    return result


def _summary(observed: dict) -> dict:
    rows = observed['items']
    states = Counter(r['state'] for r in rows)
    failed = sum(states[k] for k in _FAILED)
    durations = [r['durationSeconds'] for r in rows if r['state'] == 'SUCCESS' and r['durationSeconds'] is not None]
    issues = list(observed['unverifiedReasons'])
    if not rows:
        issues.append('no_observations')
    if len(durations) != states['SUCCESS']:
        issues.append('missing_success_duration')
    if failed:
        status = 'failures_observed'
    elif issues:
        status = 'unverified'
    elif states['SUCCESS'] == len(rows):
        status = 'all_succeeded'
    else:
        status = 'other_states_observed'
    return inst._result(issues, definitionCode=observed['definitionCode'], status=status,
                        complete=observed['complete'], scanned=observed['scanned'], observed=len(rows),
                        states=dict(states), failed=failed, successDurationSamples=len(durations),
                        medianSuccessSeconds=median(durations) if durations else None,
                        unknownTimeCount=observed['unknownTimeCount'], businessVerified=False)


def _error(exc: Exception) -> str:
    return exc.code if isinstance(exc, DSClientError) else 'invalid_or_incomplete_response'


async def _catalog(ds, project):
    async def fetch(number):
        payload = await ds.list_workflow_definitions(project, number, 50)
        page = inst._data(payload)
        if not isinstance(page, dict):
            raise ToolError('DS 未返回工作流目录。')
        inst._check(page, projectCode=project)
        return payload

    rows = await collect(fetch, key='code', page_size=50, max_pages=5,
                         keys=('totalList', 'list', 'processDefinitionList'))
    for row in rows:
        inst._check(row, projectCode=project)
    return sorted((str(row['code']) for row in rows), key=int)


async def _failed(ds, project, definitions, start, end, zone, max_pages, time_field):
    results, failures, issues = [], [], []
    remaining = 8  # Each task snapshot may perform three DS reads.
    for code in definitions:
        try:
            window = await scan_instances(ds, project, code, start, end, zone, max_pages, time_field)
        except _ERRORS as exc:
            issues.append('workflow_scan_failed')
            results.append(dict(definitionCode=code, complete=False, error=_error(exc)))
            continue
        failed = [item for item in window['items'] if item['state'] in _FAILED]
        details = []
        for item in failed:
            if not remaining:
                issues.append('detail_limit')
                break
            remaining -= 1
            identity = item['instanceId']
            try:
                instance, tasks, gaps, _ = await inst._snapshot(ds, project, code, identity, item['workflowVersion'], zone)
                if instance['state'] != item['state'] or instance['workflowVersion'] != item['workflowVersion']:
                    raise ToolError('实例状态或版本已变化。')
                bad = [task for task in tasks if task['state'] in _FAILED]
                if not bad:
                    gaps.append('failure_not_localized')
                if any(t['retryTimes'] is None for t in bad):
                    gaps.append('missing_retry_count')
                for task in bad:
                    if len(failures) >= 200:
                        gaps.append('task_limit')
                        break
                    failures.append(dict(definitionCode=code, instanceId=identity, workflowVersion=instance['workflowVersion'],
                                         **{k: task[k] for k in ('taskInstanceId', 'taskCode', 'taskVersion', 'state', 'retryTimes')}))
                details.append(inst._result(gaps, instanceId=identity, failedTasksObserved=len(bad)))
            except _ERRORS as exc:
                details.append(inst._result([_error(exc)], instanceId=identity))
        complete = window['complete'] and len(failed) == len(details) and all(d['verified'] for d in details)
        if not complete:
            issues.append('incomplete_failure_scan')
        results.append(dict(definitionCode=code, complete=complete, scanned=window['scanned'],
                            observed=window['total'], failedInstances=len(failed), details=details,
                            unverifiedReasons=window['unverifiedReasons']))
    return inst._result(issues, complete=not issues, workflows=results, failedTasks=failures,
                        scope='仅检查窗口内 FAILURE 或 FAILED 实例，最多 8 个实例、200 条失败任务。')


def register(server: MCPServer, client: Callable[[], DolphinSchedulerClient], audit: Callable) -> None:
    history = History()

    async def run(name, project, begin, finish, timezone, field, operation):
        tool = 'dolphinscheduler_' + name
        try:
            inst._id(project)
            start, end, zone = _window(begin, finish, timezone)
            result = await operation(client(), start, end, zone)
        except ToolError:
            audit(tool, 'error:validation')
            raise
        except _ERRORS as exc:
            audit(tool, 'error:' + _error(exc))
            raise ToolError(f'DS 历史查询未核实（{_error(exc)}）。') from None
        audit(tool, 'success' if result['verified'] else 'partial')
        return dict(projectCode=project, startUtc=start.isoformat(), endUtcExclusive=end.isoformat(),
                    readOnly=True, **{**result, 'timeField': field})

    @server.tool(annotations=_READ)
    async def dolphinscheduler_list_instances_by_time_range(
        project_code: str, definition_code: str, start_utc: str, end_utc: str,
        ds_timezone: str | None = None, time_field: _FIELD = 'startTime', max_pages: StrictInt = 5,
        cursor: str | None = None, slice_days: StrictInt = 7,
    ) -> dict[str, Any]:
        """按 UTC 左闭右开区间查询本批实例。每次最多 10 页。用 nextCursor 续查，observed 为累计实例数。"""
        async def operation(ds, start, end, zone):
            return await history.query(ds, project_code, definition_code, start, end, zone, max_pages,
                                       time_field, cursor, slice_days)
        return await run('list_instances_by_time_range', project_code, start_utc, end_utc, ds_timezone, time_field, operation)

    @server.tool(annotations=_READ)
    async def dolphinscheduler_batch_get_failed_tasks(
        project_code: str, definition_codes: list[str], start_utc: str, end_utc: str,
        ds_timezone: str | None = None, time_field: _FIELD = 'startTime', max_pages: StrictInt = 3,
    ) -> dict[str, Any]:
        """批量汇总 1–10 个工作流中失败实例的失败任务。限制 8 个实例、200 项，超限或单项异常标记不完整。"""
        async def operation(ds, start, end, zone):
            _validate_codes(definition_codes, 10)
            if not 1 <= max_pages <= 3:
                raise ToolError('批量查询每个工作流最多 3 页。')
            return await _failed(ds, project_code, definition_codes, start, end, zone, max_pages, time_field)
        return await run('batch_get_failed_tasks', project_code, start_utc, end_utc, ds_timezone, time_field, operation)

    @server.tool(annotations=_READ)
    async def dolphinscheduler_get_workflow_health_report(
        project_code: str, definition_code: str, start_utc: str, end_utc: str,
        ds_timezone: str | None = None, time_field: _FIELD = 'startTime', max_pages: StrictInt = 5,
    ) -> dict[str, Any]:
        """汇总一个工作流窗口内的运行状态、失败数量及成功耗时中位数。无观测不判成功。"""
        async def operation(ds, start, end, zone):
            observed = await scan_instances(ds, project_code, definition_code, start, end, zone, max_pages, time_field)
            return _summary(observed)
        return await run('get_workflow_health_report', project_code, start_utc, end_utc, ds_timezone, time_field, operation)

    @server.tool(annotations=_READ)
    async def dolphinscheduler_get_project_health_report(
        project_code: str, start_utc: str, end_utc: str, definition_codes: list[str] | None = None,
        ds_timezone: str | None = None, time_field: _FIELD = 'startTime', max_pages: StrictInt = 4,
        offset: StrictInt = 0,
    ) -> dict[str, Any]:
        """汇总项目可见目录中按编码排序的 10 个工作流，或指定 1–10 个编码。单项失败隔离。仅核验运行状态。"""
        async def operation(ds, start, end, zone):
            if not 1 <= max_pages <= 4 or offset < 0:
                raise ToolError('每工作流最多 4 页，offset 必须非负。')
            if definition_codes is None:
                codes = await _catalog(ds, project_code)
                if offset and offset >= len(codes):
                    raise ToolError('目录偏移超限，请重查目录。')
            else:
                _validate_codes(definition_codes, 10)
                if offset:
                    raise ToolError('指定工作流时不能使用目录偏移。')
                codes = definition_codes
            more = len(codes) > offset + 10
            full = definition_codes is None and not offset and not more
            reports, issues = [], []
            for code in codes[offset:offset+10]:
                try:
                    sample = await scan_instances(ds, project_code, code, start, end, zone, max_pages, time_field)
                    reports.append(_summary(sample))
                except _ERRORS as exc:
                    reports.append(inst._result([_error(exc)], definitionCode=code, status='unverified', complete=False))
            if not reports:
                issues.append('empty_project')
            if not all(row['verified'] for row in reports):
                issues.append('unverified_workflows')
            if not full:
                issues.append('subset_only')
            return inst._result(issues, workflows=reports, scope='selected' if definition_codes else 'visible_catalog',
                                totalWorkflows=len(codes), nextOffset=offset+10 if more else None,
                                complete=full and all(row['complete'] for row in reports), businessVerified=False,
                                observedStatuses=dict(Counter(r['status'] for r in reports)))
        return await run('get_project_health_report', project_code, start_utc, end_utc, ds_timezone, time_field, operation)
