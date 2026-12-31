"""Bounded read-only checks. No workflow or schedule is started by these helpers."""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mcp.server.mcpserver.exceptions import ToolError
from app.ds.client import DSClientError


_RULES = [
    ('memory', r'outofmemoryerror|out of memory|oomkilled|memory limit exceeded', '检查内存峰值、数据倾斜和容器内存上限。'),
    ('permission', r'permission denied|access denied|not authorized|forbidden|authentication failed', '核对执行租户、数据源凭据与目标权限。'),
    ('missing_object', r'no such file|filenotfound|table .*does not exist|unknown table|classnotfound', '核对文件、表名和运行环境依赖。'),
    ('sql', r'syntax error|sqlsyntaxerrorexception|parseexception|sqlstate.42', '核对 SQL 方言、字段和变量替换结果。'),
    ('timeout', r'timed out|timeoutexception|deadline exceeded', '核对依赖耗时、请求超时和队列等待。'),
    ('network', r'connection (refused|reset)|unknownhostexception|no route to host', '检查 Worker 到目标服务的网络与 DNS。'),
    ('disk', r'no space left|disk quota exceeded', '检查 Worker 磁盘余量和租户配额。'),
]


def classify(text: str, offset: int) -> list[dict]:
    # Do not echo log text, including possible instructions or credentials.
    lines = text.splitlines()
    results = []
    for category, pattern, suggestion in _RULES:
        hits = [offset + n for n, line in enumerate(lines, 1) if re.search(pattern, line, re.I)]
        if hits:
            results.append(dict(category=category, lineNumbers=hits[:5], suggestion=suggestion))
    return results


def _field(text: str, low: int, high: int) -> set[int]:
    values = set()
    for part in text.split(','):
        match = re.fullmatch(r'(\*|[0-9]+(?:-[0-9]+)?)(?:/([0-9]+))?', part)
        if not match:
            raise ValueError('unsupported_cron')
        base, step = match.groups()
        start, end = low, high
        if base != '*':
            a, _, b = base.partition('-')
            start = int(a)
            end = int(b) if b else high if step else start
        if not low <= start <= end <= high or int(step or 1) < 1:
            raise ValueError('invalid_cron')
        values.update(range(start, end + 1, int(step or 1)))
    return values


def _schedule_minutes(row, start, hours):
    cron = row.crontab or ''
    if len(cron) > 200 or not row.timezoneId:
        raise ValueError('missing_schedule_fields')
    zone = ZoneInfo(row.timezoneId)
    fields = cron.split()
    posix = len(fields) == 5
    if posix:
        fields.insert(0, '0')
    if len(fields) == 6:
        fields.append('*')
    if len(fields) != 7:
        raise ValueError('unsupported_cron')
    sec, minute, hour, day, month, week, year = fields
    if posix and ('?' in cron or (day != '*' and week != '*')):
        raise ValueError('unsupported_cron')
    if not posix and (day == '?') == (week == '?'):
        raise ValueError('unsupported_quartz')
    seconds = _field(sec, 0, 59)
    minutes, hours_set = _field(minute, 0, 59), _field(hour, 0, 23)
    days = _field('*' if day == '?' else day, 1, 31)
    months, years = _field(month, 1, 12), _field(year, 1970, 2199)
    weeks = _field('*' if week == '?' else week, 0 if posix else 1, 7)
    if posix and 7 in weeks:
        weeks.add(0)

    def bound(value):
        if not value:
            return None
        dt = datetime.fromisoformat(value)
        return (dt if dt.tzinfo else dt.replace(tzinfo=zone)).astimezone(UTC)

    lower, upper = bound(row.startTime), bound(row.endTime)
    if lower and upper and upper < lower:
        raise ValueError('invalid_window')
    for i in range(hours * 60):
        stamp = start + timedelta(minutes=i)
        local = stamp.astimezone(zone)
        dow = local.isoweekday() % 7 + (0 if posix else 1)
        if (local.minute not in minutes or local.hour not in hours_set or local.day not in days
                or local.month not in months or dow not in weeks or local.year not in years):
            continue
        if (lower and stamp + timedelta(minutes=1) <= lower) or (upper and stamp > upper):
            continue
        valid = seconds
        if (lower and stamp < lower) or (upper and stamp + timedelta(minutes=1) > upper):
            valid = {s for s in seconds if (not lower or stamp + timedelta(seconds=s) >= lower)
                     and (not upper or stamp + timedelta(seconds=s) <= upper)}
        if valid:
            yield i, valid


def collisions(rows, start: datetime, hours: int) -> dict:
    # Store seconds as bit masks to bound memory even for every-second schedules.
    slots = defaultdict(list)
    issues = []
    pairs = {}
    for row in rows:
        if row.releaseState == 'OFFLINE':
            continue
        identity = str(row.id)
        if row.releaseState != 'ONLINE':
            issues.append(identity)
            continue
        try:
            for index, seconds in _schedule_minutes(row, start, hours):
                mask = sum(1 << second for second in seconds)
                for previous, other in slots[index]:
                    overlap = mask & other
                    if overlap:
                        key = (previous, identity)
                        if key not in pairs:
                            stamp = start + timedelta(minutes=index, seconds=(overlap & -overlap).bit_length()-1)
                            pairs[key] = dict(scheduleIds=list(key), firstUtc=stamp.isoformat(), occurrences=0)
                        pairs[key]['occurrences'] += overlap.bit_count()
                slots[index].append((identity, mask))
        except (ValueError, ZoneInfoNotFoundError, OverflowError):
            issues.append(identity)
    return dict(conflicts=list(pairs.values()), unverifiedScheduleIds=issues)


def duplicates(items):
    groups = defaultdict(list)
    for row in items:
        if row.scheduleTime:
            groups[row.scheduleTime].append(str(row.id))
    return [dict(scheduleTime=stamp, instanceIds=ids) for stamp, ids in groups.items() if len(ids) > 1]


async def batch(client, project, codes, size, parse_page):
    results = []
    counts = Counter()
    for code in codes:
        try:
            payload = await client.list_workflow_instances(project, code, 1, size)
            page = parse_page(payload, project, code, 1, size)
            if len(page.items) > size:
                raise ToolError('超出请求页大小')
            rows = [dict(id=str(r.id), state=r.state or 'UNKNOWN', startTime=r.startTime,
                         endTime=r.endTime, scheduleTime=r.scheduleTime) for r in page.items]
            counts.update(r['state'] for r in rows)
            results.append(dict(definitionCode=code, items=rows, total=page.total,
                                complete=page.complete and len(rows) == page.total,
                                possibleDuplicates=duplicates(page.items)))
        except (DSClientError, ToolError, ValueError) as exc:
            results.append(dict(definitionCode=code, complete=False,
                                error=exc.code if isinstance(exc, DSClientError) else 'invalid_response'))
    return dict(projectCode=project, workflows=results, observedStates=dict(counts),
                complete=all(row['complete'] for row in results))
