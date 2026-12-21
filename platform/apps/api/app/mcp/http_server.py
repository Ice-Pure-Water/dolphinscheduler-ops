"""Authenticated Streamable HTTP entry point for the DolphinScheduler MCP.

The default MCP entry point remains stdio. This module is opt-in for a remote
Data Loop deployment and requires DS_MCP_HTTP_API_KEY before serving requests.
The DS Access Token is still held only by this process through DS_ACCESS_TOKEN.
"""

from __future__ import annotations

import hmac
import os
from typing import Any

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.mcp.server import server


class ApiKeyMiddleware(BaseHTTPMiddleware):
    def __init__(self, app: Any, *, expected_key: str, path: str) -> None:
        super().__init__(app)
        self.expected_key = expected_key
        self.path = path

    async def dispatch(self, request: Request, call_next: Any) -> Response:
        if request.url.path != self.path:
            return await call_next(request)
        supplied = request.headers.get("x-api-key", "")
        if not supplied:
            authorization = request.headers.get("authorization", "")
            if authorization.lower().startswith("bearer "):
                supplied = authorization[7:].strip()
        if not supplied or not hmac.compare_digest(supplied, self.expected_key):
            return JSONResponse({"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
        return await call_next(request)


def build_app() -> Any:
    path = os.getenv("DS_MCP_HTTP_PATH", "/mcp").strip() or "/mcp"
    expected_key = os.getenv("DS_MCP_HTTP_API_KEY", "").strip()
    if not expected_key:
        raise RuntimeError("DS_MCP_HTTP_API_KEY is required for the HTTP MCP entry point")
    app = server.streamable_http_app(
        streamable_http_path=path,
        stateless_http=True,
        host=os.getenv("DS_MCP_HTTP_HOST", "0.0.0.0"),
    )
    app.add_middleware(ApiKeyMiddleware, expected_key=expected_key, path=path)
    return app


app = build_app()
