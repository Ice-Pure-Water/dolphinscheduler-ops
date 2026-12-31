"""Read-only cumulative workflow statistics from validated DS instance pages."""
from __future__ import annotations

from statistics import median
from typing import Any, Callable

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import StrictInt

from app.ds.client import DolphinSchedulerClient
from app.mcp import health_tools as health


def _statistics(state: health._Progress, issues: set[str]) -> dict:
    success = state.states['SUCCESS']
    failed = sum(state.states[k] for k in health._FAILED)
    samples = state.durations
    if not state.observed:
        issues.add('no_observations')
    if len(samples) < success + failed:
        issues.add('missing_duration')
    return dict(states=dict(state.states), succeeded=success, failed=failed,
                other=state.observed - success - failed,
                successRate=success / state.observed if state.observed else None,
                failureRate=failed / state.observed if state.observed else None,
                durationSamples=len(samples), medianDurationSeconds=median(samples) if samples else None,
                averageDurationSeconds=sum(samples) / len(samples) if samples else None,
                maxDurationSeconds=max(samples, default=None))


def _patterns(state: health._Progress, issues: set[str]) -> dict:
    if not state.observed:
        issues.add('no_observations')
    if state.failure_types['UNKNOWN']:
        issues.add('missing_failure_type_evidence')
    return dict(failed=sum(state.failure_types.values()),
                failureTypes=dict(state.failure_types), failureTypeEvidence='failureType',
                byUtcHour=dict(sorted(state.failure_hours.items())),
                byCommandType=dict(state.failure_commands), rootCauseVerified=False)


def register(server: MCPServer, client: Callable[[], DolphinSchedulerClient], audit: Callable) -> None:
    history = health.History()

    async def run(name, summarize, project, definition, begin, finish, timezone, field, pages, cursor, days):
        tool = 'dolphinscheduler_' + name
        try:
            start, end, zone = health._window(begin, finish, timezone)
            result = await history.query(client(), project, definition, start, end, zone, pages,
                                         field, cursor, days, summarize)
        except health._ERRORS:
            audit(tool, 'error:validation_or_read')
            raise ToolError('无法核实实例统计，请检查查询参数、游标有效性、分页一致性与访问权限。') from None
        audit(tool, 'success' if result['verified'] else 'partial')
        return dict(readOnly=True, businessVerified=False, projectCode=project, startUtc=start.isoformat(),
                    endUtcExclusive=end.isoformat(), **result)

    @server.tool(annotations=health._READ)
    async def dolphinscheduler_get_execution_statistics(
        project_code: str, definition_code: str, start_utc: str, end_utc: str,
        ds_timezone: str | None = None, time_field: health._FIELD = 'startTime', max_pages: StrictInt = 5,
        cursor: str | None = None, slice_days: StrictInt = 7,
    ) -> dict[str, Any]:
        """按 UTC 左闭右开窗口累计状态、成功率、失败率与耗时。用 nextCursor 续查，勿累加各批统计。"""
        return await run('get_execution_statistics', _statistics, project_code, definition_code, start_utc,
                         end_utc, ds_timezone, time_field, max_pages, cursor, slice_days)

    @server.tool(annotations=health._READ)
    async def dolphinscheduler_analyze_failure_patterns(
        project_code: str, definition_code: str, start_utc: str, end_utc: str,
        ds_timezone: str | None = None, time_field: health._FIELD = 'startTime', max_pages: StrictInt = 5,
        cursor: str | None = None, slice_days: StrictInt = 7,
    ) -> dict[str, Any]:
        """累计失败实例的 UTC 小时、命令与结构化失败类型。无明确类型记 UNKNOWN，不读日志。用 nextCursor 续查。"""
        return await run('analyze_failure_patterns', _patterns, project_code, definition_code, start_utc,
                         end_utc, ds_timezone, time_field, max_pages, cursor, slice_days)
