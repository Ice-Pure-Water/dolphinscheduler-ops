"""Process-local measurements. Do not record arguments, identities or response bodies."""
import math
from collections import Counter, defaultdict, deque
from threading import Lock
from time import perf_counter
from typing import Any

from mcp.server import MCPServer

from app.ds.transport import connection_scope
from app.database import ensure_schema, engine


class OperationsServer(MCPServer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._samples = defaultdict(lambda: deque(maxlen=128))
        self._calls = Counter()
        self._failures = Counter()
        self._stats_lock = Lock()

    async def call_tool(self, name: str, arguments: dict[str, Any], context=None):
        started = perf_counter()
        failed = True
        try:
            if self._tool_manager.get_tool(name) is not None:
                ensure_schema(engine)
            async with connection_scope():
                result = await super().call_tool(name, arguments, context)
            failed = bool(getattr(result, 'is_error', False))
            return result
        finally:
            # Bound cardinality to registered tool names, including for invalid requests.
            if self._tool_manager.get_tool(name) is not None:
                with self._stats_lock:
                    self._calls[name] += 1
                    self._failures[name] += int(failed)
                    self._samples[name].append((perf_counter() - started) * 1000)

    def tool_metrics(self) -> dict:
        with self._stats_lock:
            return {name: dict(calls=self._calls[name], failures=self._failures[name],
                               errorRate=round(self._failures[name] / self._calls[name], 4),
                               sampleSize=len(values), p95Ms=round(sorted(values)[math.ceil(len(values)*.95)-1], 2))
                    for name, values in self._samples.items()}
