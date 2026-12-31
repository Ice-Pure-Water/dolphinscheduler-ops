"""Short-lived single-use cursors for one visible workflow catalog. No payloads retained."""
from collections import OrderedDict
from dataclasses import dataclass, field
from secrets import token_urlsafe
from threading import Lock
from time import monotonic

from mcp.server.mcpserver.exceptions import ToolError

from app.ds.pagination import metadata
from app.mcp.graph_tools import _code, _data, _rows


@dataclass
class Scan:
    scope: str
    number: int = 1
    total: int | None = None
    seen: set[str] = field(default_factory=set)


class SearchCursors:
    def __init__(self):
        self._lock = Lock()
        self._entries = OrderedDict()

    def resume(self, scope: str, cursor: str) -> Scan:
        if not cursor:
            return Scan(scope)
        with self._lock:
            entry = self._entries.get(cursor)
            if not entry or entry[0] <= monotonic() or entry[1].scope != scope:
                raise ToolError('游标已失效或查询条件改变，请丢弃已读结果并从头查询。')
            return self._entries.pop(cursor)[1]

    def save(self, scan: Scan) -> str:
        with self._lock:
            token = token_urlsafe(24)
            self._entries[token] = (monotonic() + 600, scan)
            while len(self._entries) > 32:
                self._entries.popitem(last=False)
            return token


async def scan_pages(ds, project: str, limit: int, scan: Scan):
    result = []
    for _ in range(limit):
        page = _data(await ds.list_workflow_definitions(project, scan.number, 50))
        rows = _rows(page.get('totalList', page.get('list')), 50)
        total, complete, more = metadata(page, scan.number, 50, len(rows))
        if (total is None or not (complete or more) or scan.total not in (None, total)
                or len(scan.seen) != (scan.number - 1) * 50):
            raise ValueError('incomplete_page')
        scan.total = total
        for row in rows:
            identity = _code(row.get('code'))
            if identity in scan.seen or _code(row.get('projectCode', project)) != project:
                raise ValueError('identity_changed')
            scan.seen.add(identity)
        result.extend(rows)
        scan.number += 1
        if complete:
            if len(scan.seen) != total:
                raise ValueError('incomplete_scan')
            return result, True
    return result, False
