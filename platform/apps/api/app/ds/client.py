"""Safe, read-only DolphinScheduler API capability discovery."""

from __future__ import annotations

import ipaddress
import time
import threading
from collections import deque
from dataclasses import dataclass, field
from urllib.parse import quote, urlsplit

import httpx


class DSClientError(Exception):
    def __init__(self, code: str, message: str, status_code: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def _trusted_intranet_host(host: str) -> bool:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host == "localhost" or host.endswith(".localhost")
    ranges = (
        (ipaddress.ip_network("10.0.0.0/8"), ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("169.254.0.0/16"), ipaddress.ip_network("172.16.0.0/12"), ipaddress.ip_network("192.168.0.0/16"))
        if address.version == 4 else
        (ipaddress.ip_network("::1/128"), ipaddress.ip_network("fc00::/7"), ipaddress.ip_network("fe80::/10"))
    )
    return any(address in network for network in ranges)


@dataclass(frozen=True)
class DSSettings:
    api_url: str
    access_token: str = field(repr=False)

    @classmethod
    def from_environment(cls) -> DSSettings | None:
        import os

        api_url = os.getenv("DS_API_URL", "").strip()
        access_token = os.getenv("DS_ACCESS_TOKEN", "").strip()
        if not api_url and not access_token:
            return None
        if not api_url or not access_token:
            raise DSClientError("incomplete_configuration", "DS_API_URL 和 DS_ACCESS_TOKEN 必须同时配置")
        return cls(api_url=api_url, access_token=access_token)


def _validate_base_url(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username or parsed.password:
        raise DSClientError("invalid_base_url", "DS API 地址必须是有效的 HTTP(S) URL，且不能包含用户凭据")
    if parsed.query or parsed.fragment:
        raise DSClientError("invalid_base_url", "DS API 地址不能包含查询参数或片段")
    if parsed.scheme == "http":
        host = parsed.hostname.lower()
        if not _trusted_intranet_host(host):
            raise DSClientError("https_required", "DS API 公网连接必须使用 HTTPS；内网地址允许 HTTP")
    return value.rstrip("/")


class DolphinSchedulerClient:
    """Discover an instance's OpenAPI document without exposing credentials."""

    def __init__(self, settings: DSSettings, transport: httpx.AsyncBaseTransport | None = None):
        self.base_url = _validate_base_url(settings.api_url)
        self._token = settings.access_token
        self._transport = transport
        self._openapi: dict | None = None
        self._request_times: deque[float] = deque()
        self._budget_lock = threading.Lock()

    def _claim_request(self) -> None:
        """Apply a per-client cap of 60 outbound calls per rolling minute."""
        now = time.monotonic()
        with self._budget_lock:
            while self._request_times and now - self._request_times[0] >= 60:
                self._request_times.popleft()
            if len(self._request_times) >= 60:
                raise DSClientError("rate_limited", "DS API 本地请求频率已达上限，请稍后重试")
            self._request_times.append(now)

    async def discover_capabilities(self) -> dict:
        document = await self._get_openapi()
        operations = []
        methods = {"get", "post", "put", "patch", "delete", "head", "options", "trace"}
        for path, path_item in document["paths"].items():
            if not isinstance(path_item, dict):
                continue
            for method, operation in path_item.items():
                if method.lower() not in methods or not isinstance(operation, dict):
                    continue
                operations.append({
                    "operationId": operation.get("operationId"),
                    "method": method.upper(),
                    "path": path,
                    "summary": operation.get("summary", ""),
                    "tags": operation.get("tags", []),
                    "parameters": _safe_parameters(operation.get("parameters", [])),
                    "responses": _safe_responses(operation.get("responses", {})),
                    "risk": _operation_risk(method.upper(), path, operation.get("operationId")),
                })
        operations.sort(key=lambda item: (item["path"], item["method"]))
        return {
            "version": str(document["info"].get("version", "unknown")),
            "title": str(document["info"].get("title", "DolphinScheduler")),
            "operationCount": len(operations),
            "operations": operations,
        }

    async def _get_openapi(self) -> dict:
        if self._openapi is not None:
            return self._openapi
        self._claim_request()
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(8.0, connect=3.0),
                follow_redirects=False,
                transport=self._transport,
                headers={"token": self._token, "accept": "application/json"},
            ) as client:
                response = await client.get(f"{self.base_url}/v3/api-docs")
        except httpx.TimeoutException as exc:
            raise DSClientError("timeout", "读取 DS OpenAPI 超时") from exc
        except httpx.HTTPError as exc:
            raise _network_error(exc) from exc

        if 300 <= response.status_code < 400:
            raise DSClientError("redirect_rejected", "DS OpenAPI 返回重定向，已拒绝转发 Access Token", response.status_code)
        if response.status_code in {401, 403}:
            raise DSClientError("authentication_failed", "DS API 认证失败或当前 Token 无权读取 OpenAPI", response.status_code)
        if not response.is_success:
            raise DSClientError("upstream_error", f"DS OpenAPI 返回 HTTP {response.status_code}", response.status_code)
        try:
            document = response.json()
        except ValueError as exc:
            raise DSClientError("invalid_openapi", "DS OpenAPI 响应不是有效 JSON") from exc
        if not isinstance(document, dict) or not isinstance(document.get("info"), dict) or not isinstance(document.get("paths"), dict):
            raise DSClientError("invalid_openapi", "DS OpenAPI 缺少 info 或 paths 字段")
        self._openapi = document
        return document

    async def get_workflow_definition(self, project_code: str, definition_code: str) -> dict:
        path = f"/projects/{quote(project_code, safe='')}/process-definition/{quote(definition_code, safe='')}"
        return await self._get_read_operation("queryProcessDefinitionByCode", "/projects/{projectCode}/process-definition/{code}", path, {})

    async def list_workflow_instances(self, project_code: str, definition_code: str, page_no: int, page_size: int) -> dict:
        path = f"/projects/{quote(project_code, safe='')}/process-instances"
        return await self._get_read_operation("queryProcessInstanceList", "/projects/{projectCode}/process-instances", path, {
            "processDefineCode": definition_code, "pageNo": page_no, "pageSize": page_size,
        })

    async def get_workflow_instance(self, project_code: str, definition_code: str, instance_id: str) -> dict:
        path = f"/projects/{quote(project_code, safe='')}/process-instances/{quote(instance_id, safe='')}"
        payload = await self._get_read_operation("queryProcessInstanceById", "/projects/{projectCode}/process-instances/{id}", path, {})
        data = payload.get("data", payload) if isinstance(payload, dict) else payload
        if isinstance(data, dict) and str(data.get("processDefinitionCode", "")) != definition_code:
            raise DSClientError("identity_mismatch", "DS 返回的实例不属于指定工作流")
        return payload

    async def list_instance_tasks(self, project_code: str, definition_code: str, instance_id: str) -> dict:
        await self.get_workflow_instance(project_code, definition_code, instance_id)
        path = f"/projects/{quote(project_code, safe='')}/process-instances/{quote(instance_id, safe='')}/tasks"
        return await self._get_read_operation("queryTaskListByProcessId", "/projects/{projectCode}/process-instances/{id}/tasks", path, {})

    async def list_schedules(self, project_code: str, process_definition_id: str, page_no: int, page_size: int, definition_code: str | None = None) -> dict:
        path = f"/projects/{quote(project_code, safe='')}/schedules"
        query = {"processDefinitionId": process_definition_id, "pageNo": page_no, "pageSize": page_size}
        if definition_code is not None:
            query["processDefinitionCode"] = definition_code
        return await self._get_read_operation("queryScheduleListPaging", "/projects/{projectCode}/schedules", path, query)

    async def get_task_log(self, task_instance_id: str, skip_line_num: int, limit: int) -> dict:
        return await self._get_read_operation("queryLog_1", "/log/detail", "/log/detail", {
            "taskInstanceId": task_instance_id, "skipLineNum": skip_line_num, "limit": limit,
        })

    async def _get_read_operation(self, operation_id: str, path_template: str, path: str, query: dict) -> dict:
        document = await self._get_openapi()
        operation = document["paths"].get(path_template, {}).get("get")
        if not isinstance(operation, dict) or operation.get("operationId") != operation_id:
            raise DSClientError("operation_unavailable", f"目标 DS 未声明预期只读接口 {operation_id}")
        declared = {
            item.get("name") for item in operation.get("parameters", [])
            if isinstance(item, dict) and (item.get("in") == "query" or (operation_id == "queryScheduleListPaging" and item.get("name") == "processDefinitionId" and item.get("in") is None))
        }
        if not set(query).issubset(declared):
            raise DSClientError("contract_mismatch", f"目标 DS 接口 {operation_id} 的参数契约与已审核契约不一致")
        required = {
            item.get("name") for item in operation.get("parameters", [])
            if isinstance(item, dict) and item.get("required") is True
            and (item.get("in") == "query" or (operation_id == "queryScheduleListPaging" and item.get("name") == "processDefinitionId" and item.get("in") is None))
        }
        if not required.issubset(query):
            raise DSClientError("contract_mismatch", f"目标 DS 接口 {operation_id} 的必需查询参数与已审核契约不一致")
        self._claim_request()
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(12.0, connect=3.0),
                follow_redirects=False,
                transport=self._transport,
                headers={"token": self._token, "accept": "application/json"},
            ) as client:
                response = await client.get(f"{self.base_url}{path}", params=query)
        except httpx.TimeoutException as exc:
            raise DSClientError("timeout", "读取 DS API 超时") from exc
        except httpx.HTTPError as exc:
            raise _network_error(exc) from exc
        if 300 <= response.status_code < 400:
            raise DSClientError("redirect_rejected", "DS API 返回重定向，已拒绝转发 Access Token", response.status_code)
        if response.status_code in {401, 403}:
            raise DSClientError("authentication_failed", "DS API 认证失败或当前 Token 无权读取该对象", response.status_code)
        if not response.is_success:
            raise DSClientError("upstream_error", f"DS API 返回 HTTP {response.status_code}", response.status_code)
        try:
            payload = response.json()
        except ValueError as exc:
            raise DSClientError("invalid_response", "DS API 响应不是有效 JSON") from exc
        if isinstance(payload, dict) and "code" in payload and str(payload["code"]) != "0":
            raise DSClientError("business_error", f"DS API 返回业务错误码 {payload['code']}")
        if not isinstance(payload, (dict, list)):
            raise DSClientError("invalid_response", "DS API 响应结构无法识别")
        return payload


# Only operations explicitly reviewed in the bundled DS 3.2.0 safety map receive
# a risk label. Runtime tool calls still require exact operationId/path matching.
_READ_ONLY_OPERATIONS = {
    ("GET", "/projects/{projectCode}/process-definition/{code}", "queryProcessDefinitionByCode"),
    ("GET", "/projects/{projectCode}/process-instances", "queryProcessInstanceList"),
    ("GET", "/projects/{projectCode}/process-instances/{id}", "queryProcessInstanceById"),
    ("GET", "/projects/{projectCode}/process-instances/{id}/tasks", "queryTaskListByProcessId"),
    ("GET", "/projects/{projectCode}/schedules", "queryScheduleListPaging"),
    ("GET", "/log/detail", "queryLog_1"),
}


def _operation_risk(method: str, path: str, operation_id: str | None) -> str:
    return "read_only_reviewed" if (method, path, operation_id) in _READ_ONLY_OPERATIONS else "unclassified"


def _network_error(exc: httpx.HTTPError) -> DSClientError:
    tls_markers = ("ssl", "tls", "certificate", "cert verify")
    current: BaseException | None = exc
    is_tls = False
    while current is not None:
        if any(marker in str(current).lower() for marker in tls_markers):
            is_tls = True
            break
        current = current.__cause__ or current.__context__
    code = "tls_failed" if is_tls else "connection_failed"
    message = "DS TLS 证书校验失败" if is_tls else f"连接 DS API 失败：{type(exc).__name__}"
    return DSClientError(code, message)


def _safe_parameters(parameters: object) -> list[dict]:
    """Expose parameter contracts, never defaults, examples, or values."""
    safe = []
    if not isinstance(parameters, list):
        return safe
    for parameter in parameters:
        if not isinstance(parameter, dict) or not isinstance(parameter.get("name"), str):
            continue
        schema = parameter.get("schema", {})
        item = {"name": parameter["name"], "in": parameter.get("in", "unknown"), "required": bool(parameter.get("required", False))}
        if isinstance(schema, dict) and isinstance(schema.get("type"), str):
            item["type"] = schema["type"]
        if isinstance(schema, dict) and isinstance(schema.get("format"), str):
            item["format"] = schema["format"]
        if isinstance(schema, dict) and isinstance(schema.get("enum"), list):
            item["enum"] = [value for value in schema["enum"] if isinstance(value, (str, int, float, bool))][:32]
        safe.append(item)
    return safe


def _safe_responses(responses: object) -> dict[str, dict]:
    """Keep response status and schema references; omit samples and descriptions."""
    safe: dict[str, dict] = {}
    if not isinstance(responses, dict):
        return safe
    for status, response in responses.items():
        if not isinstance(response, dict):
            continue
        content = response.get("content", {})
        media: dict[str, dict] = {}
        if isinstance(content, dict):
            for content_type, entry in content.items():
                if not isinstance(entry, dict):
                    continue
                schema = entry.get("schema", {})
                detail = {}
                if isinstance(schema, dict):
                    for key in ("$ref", "type", "format"):
                        if isinstance(schema.get(key), str):
                            detail[key] = schema[key]
                media[str(content_type)[:80]] = detail
        safe[str(status)[:12]] = {"content": media}
    return safe
