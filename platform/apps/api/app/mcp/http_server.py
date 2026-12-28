"""提供经 API Key 认证且支持运行时配置热加载的 DS MCP Streamable HTTP 入口。

默认 MCP 入口仍为 stdio。本模块用于远程 Data Loop 部署，必须配置
DS_MCP_HTTP_API_KEY 或运行时 JSON 配置文件，且不会自动修改 DS 写入策略。
"""

from __future__ import annotations

import hmac
import os
import time
from typing import Any

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from app.mcp.ds_context import parse_request_ds_config, reset_request_ds_config, set_request_ds_config
from app.mcp.runtime import MAX_REQUEST_BODY_SIZE, RuntimeController
from app.mcp.server import server
from app.mcp.source_repair import repair_and_upload


class ApiKeyAndMetricsMiddleware(BaseHTTPMiddleware):
    def __init__(self, app: Any, *, controller: RuntimeController, mcp_path: str) -> None:
        super().__init__(app)
        self.controller = controller
        self.mcp_path = mcp_path

    async def dispatch(self, request: Request, call_next: Any) -> Response:
        config = self.controller.config
        path = "/" + request.url.path.strip("/")
        mcp_path = "/" + self.mcp_path.strip("/")
        protected = path in {mcp_path, "/healthz", "/metrics", "/admin/reload", "/admin/source/repair"} or path.startswith(mcp_path + "/")
        if protected:
            supplied = request.headers.get("x-api-key", "")
            if not supplied:
                authorization = request.headers.get("authorization", "")
                if authorization.lower().startswith("bearer "):
                    supplied = authorization[7:].strip()
            if not supplied:
                supplied = request.query_params.get("key", "") or request.query_params.get("api_key", "")
            valid = bool(supplied) and hmac.compare_digest(supplied.encode("utf-8"), config.api_key.encode("utf-8"))
            if not valid:
                return JSONResponse({"error": "未授权：请提供有效的 MCP API Key。"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
        if path == mcp_path or path.startswith(mcp_path + "/"):
            length_header = request.headers.get("content-length")
            if length_header is not None:
                if not length_header.isdecimal() or int(length_header) > config.max_request_body_size:
                    self.controller.record(1.0, 413)
                    return JSONResponse({"error": "请求正文超过允许的大小上限。"}, status_code=413)
            elif request.method.upper() in {"POST", "PUT", "PATCH"}:
                body = await request.body()
                if len(body) > config.max_request_body_size:
                    self.controller.record(1.0, 413)
                    return JSONResponse({"error": "请求正文超过允许的大小上限。"}, status_code=413)
        try:
            request_config = parse_request_ds_config(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        context_token = set_request_ds_config(request_config)
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            self.controller.record((time.perf_counter() - started) * 1000, 500)
            raise
        finally:
            reset_request_ds_config(context_token)
        self.controller.record((time.perf_counter() - started) * 1000, response.status_code)
        return response


def build_app() -> Any:
    path = os.getenv("DS_MCP_HTTP_PATH", "/mcp").strip() or "/mcp"
    controller = RuntimeController()
    if not controller.config.api_key:
        raise RuntimeError("必须配置 DS_MCP_HTTP_API_KEY 或 DS_MCP_RUNTIME_CONFIG_FILE.apiKey。")

    app = server.streamable_http_app(
        streamable_http_path=path,
        stateless_http=True,
        host=os.getenv("DS_MCP_HTTP_HOST", "0.0.0.0"),
        # 每个请求都按当前运行时配置执行限制；SDK 上限提供硬性保护，
        # 同时限制未声明 Content-Length 的分块请求体大小。
        max_request_body_size=MAX_REQUEST_BODY_SIZE,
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
            if not isinstance(body, dict):
                raise ValueError("源码修复请求必须是 JSON 对象")
            for field in ("patch", "branch", "commitMessage"):
                if not isinstance(body.get(field, ""), str):
                    raise ValueError(f"{field} 必须是字符串")
            result = repair_and_upload(
                patch=body.get("patch", ""),
                branch=body.get("branch", ""),
                commit_message=body.get("commitMessage", ""),
                run_tests=True,
            )
            return JSONResponse(result, status_code=201)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, RuntimeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        except Exception:
            return JSONResponse({"error": "源码修复处理失败。"}, status_code=500)

    app.routes.extend([
        Route("/healthz", healthz, methods=["GET"]),
        Route("/metrics", metrics, methods=["GET"]),
        Route("/admin/reload", reload_runtime, methods=["POST"]),
        Route("/admin/source/repair", repair_source, methods=["POST"]),
    ])
    app.add_middleware(ApiKeyAndMetricsMiddleware, controller=controller, mcp_path=path)
    return app


app = build_app()
