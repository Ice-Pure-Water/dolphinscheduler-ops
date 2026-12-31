"""Read-only, explicitly bounded schedule forecasts and historical evidence."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import StrictInt

from app.ds.client import DSClientError, DolphinSchedulerClient
from app.ds.pagination import collect
from app.mcp.health_tools import scan_instances
from app.mcp.instance_tools import _ACTIVE, _TERMINAL, _check, _data, _id, _instance, _rows, _time
from app.mcp.monitoring import _schedule_minutes

_READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
_MAX_EVENTS = 1000


def _window(start_text: str, end_text: str) -> tuple[datetime, datetime]:
    start, end = datetime.fromisoformat(start_text), datetime.fromisoformat(end_text)
    if (any(t.utcoffset() != timedelta(0) or t.second or t.microsecond or not 1970 <= t.year <= 2198
            for t in (start, end)) or not timedelta(0) < end - start <= timedelta(days=31)):
        raise ToolError('起止时间须为带 UTC 时区的整分钟，窗口须大于零且不超过 31 天。')
    return start, end


def _events(rows: list[dict], start: datetime, end: datetime) -> tuple[dict, list[str]]:
    hours = int((end - start + timedelta(minutes=59)) // timedelta(hours=1))
    events = defaultdict(list)
    unsupported = []
    count = 0
    for row in rows:
        if row.get('releaseState') == 'OFFLINE':
            continue
        identity = str(row['id'])
        schedule = SimpleNamespace(**{k: row.get(k) for k in ('crontab', 'timezoneId', 'startTime', 'endTime')})
        try:
            if row.get('releaseState') != 'ONLINE' or not isinstance(schedule.crontab, str):
                raise ValueError
            zone = ZoneInfo(schedule.timezoneId)
            for bound in (schedule.startTime, schedule.endTime):
                if bound is not None and _time(bound, zone) is None:
                    raise ValueError
            for offset, seconds in _schedule_minutes(schedule, start, hours):
                stamp = start + timedelta(minutes=offset)
                if stamp >= end:
                    break
                for second in sorted(seconds):
                    count += 1
                    if count > _MAX_EVENTS:
                        raise ToolError('窗口内触发次数超过 1000，请缩短查询窗口。')
                    events[stamp + timedelta(seconds=second)].append(identity)
        except (ValueError, TypeError, OverflowError, ZoneInfoNotFoundError):
            unsupported.append(identity)
    return events, unsupported


async def _calendar(ds, project, definition, start, end):
    root = _data(await ds.get_workflow_definition(project, definition))['processDefinition']
    if str(root['code']) != definition or str(root['projectCode']) != project:
        raise ToolError('工作流身份与请求不一致。')
    identity = _id(root['id'], 2**31 - 1)
    rows = await collect(lambda n: ds.list_schedules(project, identity, n, 20, definition),
                         key='id', page_size=20, max_pages=1, keys=('totalList', 'list', 'schedules'))
    for row in rows:
        if str(row.get('processDefinitionCode')) != definition:
            raise ToolError('调度定义编码无法核实。')
        _check(row, projectCode=project, processDefinitionId=identity)
    events, unsupported = await asyncio.to_thread(_events, rows, start, end)
    # The schedule list reports the latest configuration, not its effective history.
    # A known edit inside/after the interval invalidates historical comparison.
    changed = []
    for row in rows:
        if row.get('releaseState') != 'ONLINE' or str(row['id']) in unsupported:
            continue
        for field in ('updateTime', 'createTime'):
            if row.get(field) is not None:
                stamp = _time(row[field], ZoneInfo(row['timezoneId']))
                if stamp is None or stamp > start:
                    changed.append(str(row['id']))
                    break
    reasons = []
    if unsupported:
        reasons.append('unverified_schedule')
    if root.get('releaseState') != 'ONLINE':
        reasons.append('workflow_not_online')
    online = [str(row['id']) for row in rows if row.get('releaseState') == 'ONLINE']
    return dict(startUtc=start.isoformat(), endUtcExclusive=end.isoformat(),
                basis='current_configuration', onlineScheduleIds=online,
                changedSinceStartIds=changed, unverifiedScheduleIds=unsupported, unverifiedReasons=reasons,
                verified=not reasons, events=[dict(timeUtc=stamp.isoformat(), scheduleIds=sorted(ids))
                                              for stamp, ids in sorted(events.items())])


async def _missing(ds, project, definition, start, end, zone, grace, max_pages):
    if not 0 <= grace <= 1440 or not 1 <= max_pages <= 10:
        raise ToolError('grace_minutes 为 0–1440，max_pages 为 1–10。')
    cutoff = datetime.now(UTC) - timedelta(minutes=grace)
    calendar = await _calendar(ds, project, definition, start, end)
    reasons = list(calendar['unverifiedReasons'])
    if calendar['changedSinceStartIds']:
        reasons.append('configuration_changed_since_start')
    if not calendar['onlineScheduleIds']:
        reasons.append('no_online_schedule')
    due = [x for x in calendar['events'] if datetime.fromisoformat(x['timeUtc']) <= cutoff]
    if any(len(x['scheduleIds']) != 1 for x in due):
        reasons.append('ambiguous_schedules')
    if not due:
        reasons.append('no_due_events')
    index = defaultdict(list)
    if not reasons:
        history = await scan_instances(ds, project, definition, start, end, zone, max_pages, time_field='scheduleTime')
        if not history['complete'] or not history['verified']:
            reasons.extend(history['unverifiedReasons'] or ['incomplete_instances'])
        for item in history['items']:
            if item.get('commandType') == 'SCHEDULER':
                index[item['scheduleTime']].append(item['instanceId'])
            elif item.get('commandType') in (None, 'UNKNOWN'):
                reasons.append('unknown_command_type')
    if any(len(index.get(x['timeUtc'], [])) > 1 for x in due):
        reasons.append('ambiguous_instances')
    missing, matches = [], []
    if not reasons:
        for event in due:
            ids = index.get(event['timeUtc'], [])
            if ids:
                matches.append(dict(**event, instanceIds=ids))
            else:
                missing.append(event)
    return dict(startUtc=start.isoformat(), endUtcExclusive=end.isoformat(), cutoffUtc=cutoff.isoformat(),
                dueTimes=len(due), matchedTimes=matches, suspectedMissing=missing,
                comparisonComplete=not reasons, unverifiedScheduleIds=calendar['unverifiedScheduleIds'],
                verified=False, unverifiedReasons=sorted(set([*reasons, 'historical_schedule_not_proven'])))


async def _coverage(ds, project, definition, trigger, first, last, zone, version):
    _id(trigger)
    if version is not None:
        _id(version, 2**31 - 1)
    days = (last - first).days + 1
    if not 1 <= days <= 31:
        raise ToolError('补数覆盖核对按本地自然日期含首尾，限 1–31 天。')
    data = _data(await ds.list_instances_by_trigger(project, trigger))
    rows = [] if data is None else _rows(data, ('list', 'totalList', 'processInstanceList'), 500)
    envelope = data if isinstance(data, dict) else {}
    _check(envelope, triggerCode=trigger, projectCode=project, processDefinitionCode=definition)
    reasons = set()
    if (any(type(envelope[k]) is not int or envelope[k] != len(rows) for k in ('total', 'totalCount') if k in envelope)
            or envelope.get('hasMore') or envelope.get('complete') is False):
        reasons.add('incomplete_trigger_list')
    ids, versions = set(), set()
    dates = defaultdict(list)
    for row in rows:
        _check(row, triggerCode=trigger)
        item = _instance(row, project, definition, version, zone=zone)
        if item['instanceId'] in ids:
            raise ToolError('同一触发返回重复实例。')
        ids.add(item['instanceId'])
        if row.get('triggerCode') is None and envelope.get('triggerCode') is None:
            reasons.add('trigger_not_echoed')
        if row.get('commandType') != 'COMPLEMENT_DATA':
            reasons.add('backfill_command_unverified')
        if item['workflowVersion'] is None:
            reasons.add('missing_workflow_version')
        else:
            versions.add(item['workflowVersion'])
        if item['state'] == 'UNKNOWN':
            reasons.add('unknown_state')
        stamp = _time(row.get('scheduleTime'), zone)
        if stamp is None:
            reasons.add('missing_or_invalid_schedule_time')
            continue
        day = stamp.astimezone(zone).date()
        if not first <= day <= last:
            reasons.add('out_of_window')
            continue
        dates[day].append(dict(instanceId=item['instanceId'], state=item['state'], scheduleTimeUtc=stamp.isoformat()))
    if len(versions) > 1:
        reasons.add('mixed_versions')
    if not rows:
        reasons.add('pending')
    findings = []
    for i in range(days):
        day = first + timedelta(days=i)
        instances = dates[day]
        states = {item['state'] for item in instances}
        if reasons:
            status = 'unverified'
        elif not states:
            status = 'not_observed'
        elif states == {'SUCCESS'}:
            status = 'success'
        elif states & {'FAILED', 'FAILURE', 'STOP', 'STOPPED', 'CANCEL', 'CANCELED', 'CANCELLED', 'KILL'}:
            status = 'failed'
        elif states <= _ACTIVE | {'SUCCESS'}:
            status = 'in_progress'
        else:
            status = 'unverified'
        findings.append(dict(date=day.isoformat(), status=status, instances=instances))
    observed = not reasons and all(x['instances'] for x in findings)
    for finding in findings:
        if any(i['state'] not in _TERMINAL for i in finding['instances']):
            reasons.add('nonterminal_or_unknown_instance')
        if finding['status'] in {'in_progress', 'unverified', 'not_observed'}:
            reasons.add('date_' + finding['status'])
    return dict(triggerCode=trigger, timeZone=zone.key, dates=findings, observedCount=len(rows),
                verified=not reasons, unverifiedReasons=sorted(reasons),
                allDatesObserved=observed,
                allDatesSucceeded=not reasons and all(x['status'] == 'success' for x in findings),
                businessResultVerified=False)


def register(server: MCPServer, client: Callable[[], DolphinSchedulerClient], audit: Callable) -> None:
    async def run(name, project, definition, query):
        tool = 'dolphinscheduler_' + name
        try:
            _id(project)
            _id(definition)
            result = await query(client())
        except ToolError:
            audit(tool, 'error:validation')
            raise
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError, DSClientError):
            audit(tool, 'error:unverified')
            raise ToolError('请核对日期、时区、查询范围和 DS 返回的身份及调度数据。') from None
        audit(tool, 'success' if result['verified'] else 'unverified')
        return dict(projectCode=project, definitionCode=definition, readOnly=True, **result)

    @server.tool(annotations=_READ)
    async def dolphinscheduler_get_schedule_calendar(project_code: str, definition_code: str,
                                                    start_utc: str, end_utc: str) -> dict:
        """按当前在线计划计算 31 天内的调度日历。输入 UTC 整分钟，左闭右开。仅预测，不触发运行。"""
        return await run('get_schedule_calendar', project_code, definition_code, lambda ds: _calendar(
            ds, project_code, definition_code, *_window(start_utc, end_utc)))

    @server.tool(annotations=_READ)
    async def dolphinscheduler_detect_missing_runs(project_code: str, definition_code: str, start_utc: str,
                                                  end_utc: str, ds_timezone: str, grace_minutes: StrictInt = 10,
                                                  max_pages: StrictInt = 10) -> dict:
        """比对当前调度与已过宽限期的定时实例。历史配置未核实，仅返回疑似漏跑，不自动补数。"""
        return await run('detect_missing_runs', project_code, definition_code, lambda ds: _missing(
            ds, project_code, definition_code, *_window(start_utc, end_utc), ZoneInfo(ds_timezone), grace_minutes, max_pages))

    @server.tool(annotations=_READ)
    async def dolphinscheduler_verify_backfill_coverage(project_code: str, definition_code: str, trigger_code: str,
                                                       start_date: str, end_date: str, ds_timezone: str,
                                                       workflow_version: StrictInt | None = None) -> dict:
        """按原 trigger 查询补数实例并核对 1–31 个本地自然日的覆盖和执行状态。不证明业务产出。"""
        return await run('verify_backfill_coverage', project_code, definition_code, lambda ds: _coverage(
            ds, project_code, definition_code, trigger_code, date.fromisoformat(start_date),
            date.fromisoformat(end_date), ZoneInfo(ds_timezone), workflow_version))
