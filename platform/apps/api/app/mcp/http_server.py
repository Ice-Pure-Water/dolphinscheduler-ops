"""提供经 API Key 认证且支持运行时配置热加载的 DS MCP Streamable HTTP 入口。

默认 MCP 入口仍为 stdio。本模块用于远程兼容 MCP 客户端部署，必须配置
DS_MCP_HTTP_API_KEY 或运行时 JSON 配置文件，且不会自动修改 DS 写入策略。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import sys
import time
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator
from typing import Any

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.background import BackgroundTask
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from app.mcp.ds_context import parse_request_ds_config, reset_request_ds_config, set_request_ds_config
from app.mcp.runtime import MAX_REQUEST_BODY_SIZE, RuntimeController
from app.mcp.server import server
from app.mcp.version_info import LOADED_COMMIT
from app.mcp.source_repair import repair_and_upload


UPDATE_GATE_TIMEOUT = 3.0


@asynccontextmanager
async def _admission(controller: RuntimeController) -> AsyncIterator[bool]:
    try:
        async with asyncio.timeout(UPDATE_GATE_TIMEOUT):
            await controller.update_gate.acquire()
    except TimeoutError:
        yield False
        return
    try:
        yield True
    finally:
        controller.update_gate.release()


def _busy() -> JSONResponse:
    return JSONResponse({"error": "MCP 正在检查更新，请稍后重试。", "reason": "update_busy"},
                        status_code=503, headers={"Retry-After": "2"})


async def _restart_after_response(controller: RuntimeController) -> None:
    # Both paths drain under the gate before updating. Once restart_pending
    # is set no more protected operations can enter the active set.
    command = [sys.executable, *sys.orig_argv[1:]]
    if os.getenv("DS_MCP_DEPLOY_MODE") == "http":
        command = [
            sys.executable, "-m", "uvicorn", "app.mcp.http_server:app",
            "--host", os.getenv("DS_MCP_HTTP_HOST", "0.0.0.0"),
            "--port", os.getenv("DS_MCP_HTTP_PORT", "8790"),
        ]
    try:
        os.execvpe(sys.executable, command, os.environ.copy())
    except OSError:
        controller.restart_failed()


class ApiKeyAndMetricsMiddleware(BaseHTTPMiddleware):
    def __init__(self, app: Any, *, controller: RuntimeController, mcp_path: str) -> None:
        super().__init__(app)
        self.controller = controller
        self.mcp_path = mcp_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Cover the whole response, including SSE disconnects and cancelled handlers.
        try:
            await super().__call__(scope, receive, send)
        finally:
            if scope.pop("ds_mcp_counted", False):
                self.controller.finish_request()

    async def dispatch(self, request: Request, call_next: Any) -> Response:
        config = self.controller.config
        path = "/" + request.url.path.strip("/")
        mcp_path = "/" + self.mcp_path.strip("/")
        webhook = path == "/admin/github/push"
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
        if webhook:
            length_header = request.headers.get("content-length")
            if length_header is not None and (not length_header.isdecimal() or int(length_header) > 1024 * 1024):
                return JSONResponse({"error": "GitHub webhook payload exceeds 1 MiB."}, status_code=413)
            if length_header is None and len(await request.body()) > 1024 * 1024:
                return JSONResponse({"error": "GitHub webhook payload exceeds 1 MiB."}, status_code=413)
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

        # The webhook verifies its own signature and acquires the gate in its
        # handler. Counting it would make it wait for itself to finish.
        if webhook or not protected:
            return await call_next(request)

        # Authenticated probes must not wait for Git or count towards draining.
        if path in {"/healthz", "/metrics"}:
            pending_restart = self.controller.restart_pending()
        else:
            async with _admission(self.controller) as admitted:
                if not admitted:
                    self.controller.record(UPDATE_GATE_TIMEOUT * 1000, 503)
                    return _busy()
                if not self.controller.restart_pending() and self.controller.github_update_due():
                    await self.controller.update_when_idle()
                pending_restart = self.controller.restart_pending()
                if not pending_restart:
                    self.controller.begin_request()
                    request.scope["ds_mcp_counted"] = True

        if pending_restart:
            response = JSONResponse(
                {"error": "MCP 已更新到 GitHub main，服务正在重启；请重试本次请求。"},
                status_code=503,
                headers={"Retry-After": "2"},
            )
            if not self.controller.update_gate.locked() and self.controller.claim_restart():
                response.background = BackgroundTask(_restart_after_response, self.controller)
            return response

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
    controller.loaded_tools = {tool.name for tool in server._tool_manager.list_tools()}
    controller.loaded_commit = LOADED_COMMIT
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
        return JSONResponse({**controller.report(), "tools": server.tool_metrics()})

    async def github_push(request: Request) -> JSONResponse:
        secret = os.getenv("DS_MCP_GITHUB_WEBHOOK_SECRET", "")
        if not secret:
            return JSONResponse({"error": "GitHub webhook is not configured."}, status_code=503)
        body = await request.body()
        if len(body) > 1024 * 1024:
            return JSONResponse({"error": "GitHub webhook payload exceeds 1 MiB."}, status_code=413)
        supplied = request.headers.get("x-hub-signature-256", "")
        expected = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(supplied.encode(), expected.encode()):
            return JSONResponse({"error": "Invalid GitHub webhook signature."}, status_code=401)
        if request.headers.get("x-github-event") != "push":
            return JSONResponse({"accepted": False, "reason": "unsupported_event"}, status_code=202)
        try:
            payload = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return JSONResponse({"error": "Invalid GitHub webhook JSON."}, status_code=400)
        repository = payload.get("repository") if isinstance(payload, dict) else None
        if (not isinstance(payload, dict)
                or payload.get("ref") != "refs/heads/main"
                or not isinstance(repository, dict)
                or repository.get("full_name") != "Ice-Pure-Water/dolphinscheduler-ops"):
            return JSONResponse({"accepted": True, "updated": False, "reason": "not_target_main"}, status_code=202)

        async with _admission(controller) as admitted:
            if not admitted:
                return _busy()
            if controller.restart_pending():
                return JSONResponse({"accepted": True, "reason": "restart_pending"}, status_code=202)
            changed = await controller.update_when_idle(force=True)
            status = controller.report()["githubUpdate"]
        if status["status"] == "deferred":
            return JSONResponse({"accepted": True, "updated": False, "reason": "deferred",
                                 "githubUpdate": status}, status_code=202)
        if status.get("status") in {"check_failed", "restart_failed"}:
            return JSONResponse({"accepted": False, "githubUpdate": status}, status_code=503)
        response = JSONResponse({"accepted": True, "updated": changed, "githubUpdate": status}, status_code=202)
        if controller.claim_restart():
            response.background = BackgroundTask(_restart_after_response, controller)
        return response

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
        Route("/admin/github/push", github_push, methods=["POST"]),
        Route("/admin/source/repair", repair_source, methods=["POST"]),
    ])
    app.add_middleware(ApiKeyAndMetricsMiddleware, controller=controller, mcp_path=path)
    return app


app = build_app()
