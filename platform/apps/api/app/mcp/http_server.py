"""Authenticated and hot-reloadable Streamable HTTP entry point for DS MCP.

The default MCP entry point remains stdio. This module is opt-in for a remote
Data Loop deployment. It requires DS_MCP_HTTP_API_KEY or a runtime JSON config
file and never changes DS write policy automatically.
"""

from __future__ import annotations

import hmac
import os
import time
from typing import Any

from mcp.server import MCPServer
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from app.mcp.runtime import RuntimeController
from app.mcp.server import server
from app.mcp.source_repair import repair_and_upload


class ApiKeyAndMetricsMiddleware(BaseHTTPMiddleware):
    def __init__(self, app: Any, *, controller: RuntimeController, mcp_path: str) -> None:
        super().__init__(app)
        self.controller = controller
        self.mcp_path = mcp_path

    async def dispatch(self, request: Request, call_next: Any) -> Response:
        config = self.controller.config
        protected = request.url.path in {self.mcp_path, "/metrics", "/admin/reload", "/admin/source/repair"}
        if protected:
            supplied = request.headers.get("x-api-key", "")
            if not supplied:
                authorization = request.headers.get("authorization", "")
                if authorization.lower().startswith("bearer "):
                    supplied = authorization[7:].strip()
            if not supplied or not hmac.compare_digest(supplied, config.api_key):
                return JSONResponse({"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            self.controller.record((time.perf_counter() - started) * 1000, 500)
            raise
        self.controller.record((time.perf_counter() - started) * 1000, response.status_code)
        return response


def build_app() -> Any:
    path = os.getenv("DS_MCP_HTTP_PATH", "/mcp").strip() or "/mcp"
    controller = RuntimeController()
    if not controller.config.api_key:
        raise RuntimeError("DS_MCP_HTTP_API_KEY or DS_MCP_RUNTIME_CONFIG_FILE.apiKey is required")

    app = server.streamable_http_app(
        streamable_http_path=path,
        stateless_http=True,
        host=os.getenv("DS_MCP_HTTP_HOST", "0.0.0.0"),
        max_request_body_size=controller.config.max_request_body_size,
    )

    async def healthz(_request: Request) -> JSONResponse:
        controller.reload_if_changed()
        return JSONResponse({"ok": True, "service": "dolphinscheduler-platform-mcp", "optimization": controller.report()})

    async def metrics(_request: Request) -> JSONResponse:
        return JSONResponse(controller.report())

    async def reload_runtime(_request: Request) -> JSONResponse:
        changed = controller.force_reload()
        return JSONResponse({"reloaded": changed, "optimization": controller.report()})

    async def repair_source(request: Request) -> JSONResponse:
        try:
            body = await request.json()
            result = repair_and_upload(
                patch=str(body.get("patch", "")),
                branch=str(body.get("branch", "")),
                commit_message=str(body.get("commitMessage", "")),
                run_tests=bool(body.get("runTests", True)),
            )
            return JSONResponse(result, status_code=201)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, RuntimeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        except Exception:
            return JSONResponse({"error": "source repair failed"}, status_code=500)

    app.routes.extend([
        Route("/healthz", healthz, methods=["GET"]),
        Route("/metrics", metrics, methods=["GET"]),
        Route("/admin/reload", reload_runtime, methods=["POST"]),
        Route("/admin/source/repair", repair_source, methods=["POST"]),
    ])
    app.add_middleware(ApiKeyAndMetricsMiddleware, controller=controller, mcp_path=path)
    return app


app = build_app()
