"""Bounded, process-local observations of the current DS schedule configuration."""
from __future__ import annotations

from collections import OrderedDict, deque
from datetime import UTC, datetime
from threading import Lock

from mcp.server.mcpserver.exceptions import ToolError

from app.ds.client import DSClientError, DolphinSchedulerClient
from app.ds.jobs import request_digest
from app.ds.pagination import collect
from app.mcp import graph_tools as graph

_FIELDS = ('releaseState', 'crontab', 'timezoneId', 'startTime', 'endTime', 'warningType',
           'warningGroupId', 'failureStrategy', 'workerGroup', 'tenantCode', 'environmentCode',
           'processInstancePriority', 'execType', 'version')


def _projection(row: dict, node: graph.Node, identity: str) -> dict:
    if (graph._code(row.get('projectCode', node[0])) != node[0]
            or graph._code(row['processDefinitionCode']) != node[1]
            or graph._code(row.get('processDefinitionId', identity)) != identity
            or row['releaseState'] not in ('ONLINE', 'OFFLINE')
            or any(not isinstance(row.get(key), str) or not row[key].strip() for key in ('crontab', 'timezoneId'))):
        raise ValueError
    return {key: request_digest(row[key]) for key in _FIELDS if key in row}


class ScheduleHistory:
    """Only verified reads enter history. A failed scan never implies removal."""
    def __init__(self) -> None:
        self._entries: OrderedDict[tuple[str, graph.Node], deque] = OrderedDict()
        self._lock = Lock()

    async def observe(self, ds: DolphinSchedulerClient, scope: str, node: graph.Node, root: dict,
                      source: str) -> dict:
        try:
            identity = str(graph._version(root['id']))
            version = graph._version(root['version'])
            rows = await collect(lambda n: ds.list_schedules(node[0], identity, n, 20, node[1]),
                                 key='id', page_size=20, max_pages=5, keys=('totalList', 'list', 'schedules'))
            fields = {str(row['id']): _projection(row, node, identity) for row in rows}
            states = {str(row['id']): row['releaseState'] for row in rows}
        except (DSClientError, ToolError, ValueError, TypeError, KeyError, AttributeError, TimeoutError):
            return dict(available=False, digest=None, reason='schedule_unverified')
        key = scope, node
        with self._lock:
            items = self._entries.setdefault(key, deque(maxlen=32))
            self._entries.move_to_end(key)
            if len(self._entries) > 64:
                self._entries.popitem(last=False)
            item = dict(available=True, observedAt=datetime.now(UTC).isoformat(), source=source,
                        workflowVersion=version, definitionId=identity, digest=request_digest([identity, fields]),
                        states=states, comparison=None)
            if items and items[-1][0]['definitionId'] == identity:
                previous, old = items[-1]
                item['comparison'] = dict(previousObservedAt=previous['observedAt'], **graph._diff(old, fields))
            items.append((item, fields))
            return item

    def query(self, scope: str, node: graph.Node, limit: int) -> dict:
        with self._lock:
            items = self._entries.get((scope, node), ())
            return dict(**graph._node(node), source='local_observations', complete=False,
                        limitation='仅本进程成功采集的调度观测，非 DS 完整历史。缺少观测无法推断期间是否发生过变更。',
                        items=[item for item, _ in reversed(items)][:limit], hasMore=len(items) > limit)
