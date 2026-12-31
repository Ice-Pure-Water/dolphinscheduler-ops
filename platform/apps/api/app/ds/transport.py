"""Reuse HTTP clients only inside one MCP call and one DS identity."""
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar

import httpx

_scope = ContextVar('ds_http_scope', default=None)


@asynccontextmanager
async def connection_scope():
    async with AsyncExitStack() as stack:
        token = _scope.set((stack, {}))
        try:
            yield
        finally:
            _scope.reset(token)


@asynccontextmanager
async def outbound(owner, **options):
    scope = _scope.get()
    if scope is None:
        async with httpx.AsyncClient(**options) as client:
            yield client
        return
    stack, clients = scope
    # Preserve separate connect/read/deploy timeout and header profiles.
    key = (owner, str(options['timeout']), tuple(sorted(options['headers'])))
    if key not in clients:
        clients[key] = await stack.enter_async_context(httpx.AsyncClient(**options))
    yield clients[key]
