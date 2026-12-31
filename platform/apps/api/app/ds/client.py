"""Safe, read-only DolphinScheduler API capability discovery."""

from __future__ import annotations

import ipaddress
import re
import time
import threading
from collections import deque
from dataclasses import dataclass, field
from urllib.parse import quote, urlsplit

import httpx

from app.ds.transport import outbound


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

        from app.mcp.ds_context import get_request_ds_config

        request_config = get_request_ds_config()
        request_url = request_config.api_url if request_config else None
        request_token = request_config.access_token if request_config else None
        if bool(request_url) != bool(request_token):
            raise DSClientError("incomplete_request_configuration", "x-ds-api-url 和 x-ds-access-token 必须同时提供")
        if request_url and request_token:
            api_url, access_token = request_url, request_token
        else:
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
    """Call explicitly reviewed DS operations without exposing credentials."""

    def __init__(self, settings: DSSettings, transport: httpx.AsyncBaseTransport | None = None):
        self.base_url = _validate_base_url(settings.api_url)
        self._token = settings.access_token
        self._transport = transport
        self._openapi: dict | None = None
        self._openapi_at: float | None = None
        self._request_times: deque[float] = deque()
        self._budget_lock = threading.Lock()

    def remaining_requests(self) -> int:
        """Snapshot only. The rolling cap remains enforced on each operation."""
        with self._budget_lock:
            cutoff = time.monotonic() - 60
            return 60 - sum(stamp > cutoff for stamp in self._request_times)

    def request_budget(self) -> dict:
        with self._budget_lock:
            now = time.monotonic()
            active = [stamp for stamp in self._request_times if now - stamp < 60]
            retry = max(1, int(61 - (now - active[0]))) if len(active) >= 60 else 0
            return {"remaining": 60 - len(active), "windowSeconds": 60, "limit": 60,
                    "retryAfterSeconds": retry, "openapiCacheSeconds": 300,
                    "openapiAgeSeconds": int(now - self._openapi_at) if self._openapi_at is not None else None}

    def invalidate_openapi(self) -> None:
        self._openapi = None
        self._openapi_at = None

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
        if self._openapi is not None and (self._openapi_at is None or time.monotonic() - self._openapi_at < 300):
            return self._openapi
        self._claim_request()
        try:
            async with outbound(self,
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
        if response.status_code == 401:
            raise DSClientError("authentication_failed", f"DS API 拒绝请求：Access Token 未认证或已失效（HTTP {response.status_code}）", response.status_code)
        if response.status_code == 403:
            raise DSClientError("permission_denied", f"DS API 拒绝请求：当前 Token 用户无权读取 OpenAPI（HTTP {response.status_code}）", response.status_code)
        if not response.is_success:
            raise DSClientError("upstream_error", f"DS OpenAPI 返回 HTTP {response.status_code}", response.status_code)
        try:
            document = response.json()
        except ValueError as exc:
            raise DSClientError("invalid_openapi", "DS OpenAPI 响应不是有效 JSON") from exc
        if not isinstance(document, dict) or not isinstance(document.get("info"), dict) or not isinstance(document.get("paths"), dict):
            raise DSClientError("invalid_openapi", "DS OpenAPI 缺少 info 或 paths 字段")
        self._openapi = document
        self._openapi_at = time.monotonic()
        return document

    async def list_data_sources(self, page_no: int, page_size: int, search_val: str = "") -> dict:
        # DS 3.2.0 DataSourceController.queryDataSourceListPaging exposes a
        # token-scoped, paginated catalog. Do not read connectionParams.
        document = await self._get_openapi()
        if document.get("info", {}).get("version") != "3.2.0":
            raise DSClientError("contract_mismatch", "数据源目录查询只验证过 DolphinScheduler 3.2.0")
        query = {"pageNo": page_no, "pageSize": page_size}
        if search_val:
            query["searchVal"] = search_val
        return await self._get_read_operation(
            "queryDataSourceListPaging", "/datasources", "/datasources", query,
        )

    async def list_environments(self) -> dict:
        path = "/environment/query-environment-list"
        return await self._get_read_operation("queryAllEnvironmentList", path, path, {})

    async def list_queues(self) -> dict:
        return await self._get_read_operation("queryList", "/queues/list", "/queues/list", {})

    async def test_data_source(self, source_id: int) -> dict:
        if type(source_id) is not int or not 1 <= source_id < 2**31:
            raise DSClientError("invalid_target", "数据源 ID 无效")
        return await self._get_read_operation("connectionTest", "/datasources/{id}/connect-test",
                                              f"/datasources/{source_id}/connect-test", {})

    async def list_tenants(self) -> dict:
        return await self._get_read_operation("queryTenantlist", "/tenants/list", "/tenants/list", {})

    async def list_worker_groups(self) -> dict:
        return await self._get_read_operation("queryAllWorkerGroups", "/worker-groups/all", "/worker-groups/all", {})

    async def list_projects(self, page_no: int, page_size: int) -> dict:
        # DS 3.2.0 的 OpenAPI 将 GET /projects 标记为 operationId
        # queryProjectListPaging_1。GET /v2/projects 使用无后缀的
        # queryProjectListPaging；两者是不同路由和契约，不能互作回退接口。
        return await self._get_read_operation("queryProjectListPaging_1", "/projects", "/projects", {
            "pageNo": page_no, "pageSize": page_size,
        })

    async def list_workflow_definitions(self, project_code: str, page_no: int, page_size: int) -> dict:
        path = f"/projects/{quote(project_code, safe='')}/process-definition"
        return await self._get_read_operation("queryProcessDefinitionListPaging", "/projects/{projectCode}/process-definition", path, {
            "pageNo": page_no, "pageSize": page_size,
        })

    async def get_workflow_definition(self, project_code: str, definition_code: str) -> dict:
        path = f"/projects/{quote(project_code, safe='')}/process-definition/{quote(definition_code, safe='')}"
        return await self._get_read_operation("queryProcessDefinitionByCode", "/projects/{projectCode}/process-definition/{code}", path, {})

    async def get_task_definition(self, project_code: str, task_code: str) -> dict:
        path = f"/projects/{quote(project_code, safe='')}/task-definition/{quote(task_code, safe='')}"
        return await self._get_read_operation("queryTaskDefinitionDetail",
                                              "/projects/{projectCode}/task-definition/{code}", path, {})

    async def get_workflow_tasks(self, project_code: str, definition_code: str) -> dict:
        path = (f"/projects/{quote(project_code, safe='')}/process-definition/"
                f"{quote(definition_code, safe='')}/tasks")
        return await self._get_read_operation("getNodeListByDefinitionCode",
                                              "/projects/{projectCode}/process-definition/{code}/tasks", path, {})

    async def list_workflow_versions(self, project_code: str, definition_code: str, page_no: int, page_size: int) -> dict:
        path = f"/projects/{quote(project_code, safe='')}/process-definition/{quote(definition_code, safe='')}/versions"
        return await self._get_read_operation("queryProcessDefinitionVersions",
                                              "/projects/{projectCode}/process-definition/{code}/versions", path,
                                              {"pageNo": page_no, "pageSize": page_size})

    async def list_task_versions(self, project_code: str, task_code: str, page_no: int, page_size: int) -> dict:
        path = f"/projects/{quote(project_code, safe='')}/task-definition/{quote(task_code, safe='')}/versions"
        return await self._get_read_operation("queryTaskDefinitionVersions",
                                              "/projects/{projectCode}/task-definition/{code}/versions", path,
                                              {"pageNo": page_no, "pageSize": page_size})

    async def switch_workflow_version(self, project_code: str, definition_code: str, version: int) -> dict:
        """Switch a definition to historical version. This GET is a write operation."""
        spec = await self._get_openapi()
        template = "/projects/{projectCode}/process-definition/{code}/versions/{version}"
        operation = spec.get("paths", {}).get(template, {}).get("get", {})
        if (spec["info"].get("version") != "3.2.0" or
                operation.get("operationId") != "switchProcessDefinitionVersion" or
                operation.get("requestBody")):
            raise DSClientError("contract_mismatch", "DS 3.2.0 历史版本切换契约不匹配")
        if (not project_code.isdecimal() or not definition_code.isdecimal() or
                type(version) is not int or version < 1):
            raise DSClientError("invalid_target", "工作流或历史版本编号无效")
        path = template.format(projectCode=quote(project_code, safe=""),
                               code=quote(definition_code, safe=""), version=version)
        self._claim_request()
        try:
            async with outbound(self, transport=self._transport, follow_redirects=False,
                                         timeout=15, headers={"token": self._token, "accept": "application/json"}) as client:
                response = await client.get(self.base_url + path)
        except httpx.TimeoutException as exc:
            raise DSClientError("outcome_unknown", "历史版本切换超时；先回读定义版本，不要重试") from exc
        except httpx.HTTPError as exc:
            raise _network_error(exc) from exc
        if 300 <= response.status_code < 400:
            raise DSClientError("redirect_rejected", "DS API 返回重定向，拒绝转发 Token", response.status_code)
        if response.status_code == 401:
            raise DSClientError("authentication_failed", "DS Token 未认证或已失效", 401)
        if response.status_code == 403:
            raise DSClientError("permission_denied", "当前 DS 用户无历史版本切换权限", 403)
        if not response.is_success:
            raise DSClientError("upstream_rejected", f"DS 拒绝历史版本切换（HTTP {response.status_code}）", response.status_code)
        try:
            payload = response.json()
        except ValueError as exc:
            raise DSClientError("invalid_response", "历史版本切换响应无效") from exc
        if not isinstance(payload, dict) or str(payload.get("code")) != "0" or payload.get("success") is False:
            code = payload.get("code") if isinstance(payload, dict) else None
            safe_code = str(code) if isinstance(code, (str, int)) and re.fullmatch(r"-?[0-9]{1,12}", str(code)) else "missing"
            raise DSClientError("business_error", f"历史版本切换返回业务码 {safe_code}")
        return payload

    async def list_instances_by_trigger(self, project_code: str, trigger_code: str) -> dict:
        path = f"/projects/{quote(project_code, safe='')}/process-instances/trigger"
        return await self._get_read_operation("queryProcessInstancesByTriggerCode",
                                              "/projects/{projectCode}/process-instances/trigger", path,
                                              {"triggerCode": trigger_code})

    async def list_project_parameters(self, project_code: str, page_no: int, page_size: int) -> dict:
        path = f"/projects/{quote(project_code, safe='')}/project-parameter"
        return await self._get_read_operation("queryProjectParameterListPaging",
                                              "/projects/{projectCode}/project-parameter",
                                              path, {"pageNo": page_no, "pageSize": page_size})

    async def update_project_parameter(self, project_code: str, code: str, name: str, value: str) -> dict:
        """Update one project parameter under the DS 3.2.0 query contract."""
        if (not isinstance(value, str) or not value or not isinstance(name, str) or not name
                or not isinstance(code, str) or not code.isdecimal() or not project_code.isdecimal()):
            raise DSClientError("invalid_request", "项目参数更新参数无效")
        fields = {"projectParameterName": name, "projectParameterValue": value}
        return await self.deploy_operation("updateProjectParameter", project_code, code, fields)

    async def list_resources(self, full_name: str, tenant_code: str, resource_type: str,
                             page_no: int, page_size: int, search: str = "") -> dict:
        query = {"fullName": full_name, "tenantCode": tenant_code, "type": resource_type,
                 "pageNo": page_no, "pageSize": page_size}
        if search:
            query["searchVal"] = search
        return await self._get_read_operation("queryResourceListPaging", "/resources", "/resources", query)

    async def get_resource(self, full_name: str, resource_type: str) -> dict:
        return await self._get_read_operation("queryResourceList", "/resources/list", "/resources/list",
                                              {"type": resource_type, "fullName": full_name})

    async def download_archive_resource(self, full_name: str, size: int) -> bytes:
        """Local archive only, after an exact tenant/path lookup. Do not expose as an MCP tool."""
        if type(size) is not int or not 0 < size <= 16 * 1024 * 1024:
            raise DSClientError('invalid_size', '资源长度未核实或超过单文件限制')
        doc = await self._get_openapi()
        path = '/resources/download'
        op = doc['paths'].get(path, {}).get('get', {})
        params = op.get('parameters', [])
        if (doc['info'].get('version') != '3.2.0' or op.get('operationId') != 'downloadResource'
                or not any(p.get('name') == 'fullName' and p.get('in') == 'query' for p in params)
                or any(p.get('required') and p.get('name') != 'fullName' for p in params)):
            raise DSClientError('contract_mismatch', '下载契约不符')
        self._claim_request()
        content = bytearray()
        async with outbound(self, transport=self._transport, follow_redirects=False, timeout=30,
                            headers={'token': self._token, 'accept-encoding': 'identity'}) as client:
            async with client.stream('GET', self.base_url + path, params={'fullName': full_name}) as response:
                headers = response.headers
                if (response.status_code != 200 or headers.get('content-disposition', '').split(';')[0].strip().lower() != 'attachment'
                        or headers.get('content-encoding', 'identity').lower() != 'identity'
                        or 'content-range' in headers or headers.get('content-length', str(size)) != str(size)
                        or headers.get('content-type', '').lower().startswith(('text/', 'application/json'))):
                    raise DSClientError('invalid_response', '下载回执无法核实')
                async for chunk in response.aiter_bytes():
                    if len(content) + len(chunk) > size:
                        raise DSClientError('invalid_size', '下载内容超过声明大小')
                    content.extend(chunk)
        if len(content) != size:
            raise DSClientError('invalid_size', '下载内容不完整')
        return bytes(content)

    async def view_resource(self, full_name: str, tenant_code: str, skip_line_num: int, limit: int) -> dict:
        return await self._get_read_operation("viewResource", "/resources/view", "/resources/view",
                                              {"fullName": full_name, "tenantCode": tenant_code,
                                               "skipLineNum": skip_line_num, "limit": limit})

    async def list_workflow_instances(self, project_code: str, definition_code: str, page_no: int, page_size: int) -> dict:
        path = f"/projects/{quote(project_code, safe='')}/process-instances"
        return await self._get_read_operation("queryProcessInstanceList", "/projects/{projectCode}/process-instances", path, {
            "processDefineCode": definition_code, "pageNo": page_no, "pageSize": page_size,
        })

    async def list_workflow_instances_in_range(self, project_code: str, definition_code: str,
                                               page_no: int, page_size: int,
                                               start_date: str, end_date: str) -> dict:
        """DS 3.2 filters start_time inclusively. The caller checks the precise UTC interval."""
        doc = await self._get_openapi()
        template = "/projects/{projectCode}/process-instances"
        operation = doc['paths'].get(template, {}).get('get', {})
        declared = {p.get('name') for p in operation.get('parameters', [])
                    if isinstance(p, dict) and p.get('in') == 'query'}
        if doc['info'].get('version') != '3.2.0' or not {'startDate', 'endDate'} <= declared:
            return await self.list_workflow_instances(project_code, definition_code, page_no, page_size)
        return await self._get_read_operation('queryProcessInstanceList', template,
            template.format(projectCode=quote(project_code, safe='')), {
                'processDefineCode': definition_code, 'pageNo': page_no, 'pageSize': page_size,
                'startDate': start_date, 'endDate': end_date,
            })

    async def get_workflow_instance(self, project_code: str, definition_code: str, instance_id: str) -> dict:
        path = f"/projects/{quote(project_code, safe='')}/process-instances/{quote(instance_id, safe='')}"
        payload = await self._get_read_operation("queryProcessInstanceById", "/projects/{projectCode}/process-instances/{id}", path, {})
        data = payload.get("data", payload) if isinstance(payload, dict) else payload
        if not isinstance(data, dict) or str(data.get("processDefinitionCode", "")) != definition_code:
            raise DSClientError("identity_mismatch", "DS 返回的实例身份不属于指定工作流或响应结构无法识别")
        if data.get("projectCode") is not None and str(data.get("projectCode")) != project_code:
            raise DSClientError("identity_mismatch", "DS 返回的实例项目身份不匹配")
        if data.get("id") is not None and str(data.get("id")) != instance_id:
            raise DSClientError("identity_mismatch", "DS 返回的实例 ID 不匹配")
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

    async def check_deployment_contract(self, operation_id: str, fields: set[str]) -> None:
        method, template = _DEPLOYMENT_OPERATIONS[operation_id]
        spec = await self._get_openapi()
        op = spec["paths"].get(template, {}).get(method, {})
        if spec["info"].get("version") != "3.2.0" or op.get("operationId") != operation_id or op.get("requestBody"):
            raise DSClientError("contract_mismatch", f"DS 3.2.0 接口不匹配 {operation_id}")
        params = op.get("parameters", [])
        declared = {p["name"] for p in params if p.get("in") == "query"}
        required = {p["name"] for p in params if p.get("required") and p.get("in") != "path"}
        # DS 3.2.0 在 release 接口文档中列出了缺少 'in' 字段的虚假 'name' 参数。
        if operation_id == "releaseProcessDefinition" and any(p.get("name") == "name" and not p.get("in") for p in params):
            required.discard("name")
        if not required <= fields <= declared:
            raise DSClientError("contract_mismatch", f"DS 参数不匹配 {operation_id}")

    async def deploy_operation(self, operation_id: str, project: str, target: str, fields: dict) -> dict:
        await self.check_deployment_contract(operation_id, set(fields))
        method, template = _DEPLOYMENT_OPERATIONS[operation_id]
        if not project.isdecimal() or (target and not target.isdecimal()):
            raise DSClientError("invalid_target", "项目或对象编号无效")
        path = template.format(projectCode=project, code=target, id=target)
        self._claim_request()
        try:
            async with outbound(self, transport=self._transport, follow_redirects=False,
                                         timeout=15, headers={"token": self._token}) as client:
                # DS 3.2 从请求参数绑定定义字段。创建和更新时将两个较大的 JSON 数组放入
                # form body，避免触发 URI 长度限制或写入代理访问日志。
                if operation_id in {"createProcessDefinition", "updateProcessDefinition"}:
                    body_keys = {"taskRelationJson", "taskDefinitionJson"}
                    query = {key: value for key, value in fields.items() if key not in body_keys}
                    body = {key: value for key, value in fields.items() if key in body_keys}
                    response = await client.request(method, self.base_url + path, params=query,
                                                    data=body, headers={"content-type": "application/x-www-form-urlencoded"})
                elif operation_id == "updateTaskDefinition_1":
                    response = await client.request(method, self.base_url + path, data=fields)
                elif operation_id == "startProcessInstance":
                    # 启动参数可能包含大清单，不能放入 URL 或代理访问日志。
                    response = await client.request(method, self.base_url + path, data=fields)
                elif operation_id in {"onlineCreateResource", "updateResourceContent"}:
                    body_keys = {"content"}
                    query = {key: value for key, value in fields.items() if key not in body_keys}
                    body = {key: value for key, value in fields.items() if key in body_keys}
                    response = await client.request(method, self.base_url + path, params=query,
                                                    data=body, headers={"content-type": "application/x-www-form-urlencoded"})
                else:
                    response = await client.request(method, self.base_url + path, params=fields)
            if response.status_code in (401, 403):
                raise DSClientError("permission_denied", f"DS 拒绝 {operation_id} (HTTP {response.status_code})")
            response.raise_for_status()
            body = response.json()
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise DSClientError("upstream_rejected", f"DS 拒绝 {operation_id}（HTTP {status}）", status) from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise DSClientError("outcome_unknown", f"{operation_id} 结果未知，需要回读") from exc
        if not isinstance(body, dict):
            raise DSClientError("invalid_response", f"DS {operation_id} 响应不是对象")
        if str(body.get("code")) != "0" or body.get("success") is False:
            raw_code = body.get("code")
            safe_code = str(raw_code) if re.fullmatch(r"-?[0-9]{1,12}", str(raw_code)) else "missing"
            detail = ""
            raw_message = body.get("msg", body.get("message"))
            if isinstance(raw_message, str):
                match = re.search(r"request parameter ['\"]?([A-Za-z][A-Za-z0-9_]*)['\"]? is not valid", raw_message, re.I)
                if not match:
                    match = re.search(r"请求参数\[([A-Za-z][A-Za-z0-9_]*)\]无效", raw_message)
                if match and match.group(1) in fields:
                    detail = f"，无效参数 {match.group(1)}"
            raise DSClientError("business_error", f"DS 未确认成功 {operation_id}（业务码 {safe_code}{detail}）")
        return body

    async def create_project(self, name: str, description: str = "") -> dict:
        """Create one DS project only under the exact reviewed 3.2.0 operation contract."""
        document = await self._get_openapi()
        operation = document.get("paths", {}).get("/projects", {}).get("post")
        if not isinstance(operation, dict) or operation.get("operationId") != "createProject":
            raise DSClientError("operation_unavailable", "目标 DS 未声明预期项目创建接口 createProject")
        if operation.get("requestBody"):
            raise DSClientError("contract_mismatch", "项目创建接口变为 requestBody 契约，当前客户端拒绝猜测参数映射")
        parameters = [
            item for item in operation.get("parameters", [])
            if isinstance(item, dict) and item.get("in") == "query" and isinstance(item.get("name"), str)
        ]
        declared = {item["name"] for item in parameters}
        if "name" not in declared:
            raise DSClientError("contract_mismatch", "createProject 未声明 name 查询参数")
        query = {"name": name}
        if "description" in declared:
            query["description"] = description
        required = {item["name"] for item in parameters if item.get("required") is True}
        if not required.issubset(query):
            raise DSClientError("contract_mismatch", "createProject 存在当前客户端未支持的必需参数")
        self._claim_request()
        try:
            async with outbound(self,
                timeout=httpx.Timeout(12.0, connect=3.0),
                follow_redirects=False,
                transport=self._transport,
                headers={"token": self._token, "accept": "application/json"},
            ) as client:
                response = await client.post(f"{self.base_url}/projects", params=query)
        except httpx.TimeoutException as exc:
            raise DSClientError("outcome_unknown", "DS 项目创建请求超时；先按名称回读项目列表，不要重试") from exc
        except httpx.HTTPError as exc:
            raise _network_error(exc) from exc
        if 300 <= response.status_code < 400:
            raise DSClientError("redirect_rejected", "DS API 返回重定向，已拒绝转发 Access Token", response.status_code)
        if response.status_code == 401:
            raise DSClientError("authentication_failed", f"DS API 拒绝请求：Access Token 未认证或已失效（HTTP {response.status_code}）", response.status_code)
        if response.status_code == 403:
            raise DSClientError("permission_denied", f"DS API 拒绝请求：当前 Token 用户无权创建项目（HTTP {response.status_code}）", response.status_code)
        if not response.is_success:
            raise DSClientError("upstream_error", f"DS 项目创建返回 HTTP {response.status_code}", response.status_code)
        try:
            payload = response.json()
        except ValueError as exc:
            raise DSClientError("invalid_response", "DS 项目创建响应不是有效 JSON") from exc
        if not isinstance(payload, dict):
            raise DSClientError("invalid_response", "DS 项目创建响应结构无法识别")
        if "code" in payload and str(payload["code"]) != "0":
            raise DSClientError("business_error", f"DS 项目创建返回业务错误码 {payload['code']}")
        return payload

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
            async with outbound(self,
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
        if response.status_code == 401:
            raise DSClientError("authentication_failed", f"DS API 拒绝请求：Access Token 未认证或已失效（HTTP {response.status_code}）", response.status_code)
        if response.status_code == 403:
            raise DSClientError("permission_denied", f"DS API 拒绝请求：当前 Token 用户无权读取该对象（HTTP {response.status_code}）", response.status_code)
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


# 仅为随包 DS 3.2.0 安全接口表中明确审查过的操作标记风险等级。
# 运行时工具调用仍必须精确匹配 operationId 和路径。
_PROJECT = "/projects/{projectCode}"
_DEPLOYMENT_OPERATIONS = {
    "genTaskCodeList": ("get", _PROJECT + "/task-definition/gen-task-codes"),
    "createProcessDefinition": ("post", _PROJECT + "/process-definition"),
    "updateProcessDefinition": ("put", _PROJECT + "/process-definition/{code}"),
    "switchProcessDefinitionVersion": ("get", _PROJECT + "/process-definition/{code}/versions/{version}"),
    "updateTaskDefinition_1": ("put", _PROJECT + "/task-definition/{code}"),
    "deleteProcessDefinitionByCode": ("delete", _PROJECT + "/process-definition/{code}"),
    "createDirectory": ("post", "/resources/directory"),
    "onlineCreateResource": ("post", "/resources/online-create"),
    "updateResourceContent": ("put", "/resources/update-content"),
    "deleteResource": ("delete", "/resources"),
    "updateProjectParameter": ("put", _PROJECT + "/project-parameter/{code}"),
    "startProcessInstance": ("post", _PROJECT + "/executors/start-process-instance"),
    "execute_1": ("post", _PROJECT + "/executors/execute"),
    "releaseProcessDefinition": ("post", _PROJECT + "/process-definition/{code}/release"),
    "createSchedule_1": ("post", _PROJECT + "/schedules"),
    "updateSchedule_1": ("put", _PROJECT + "/schedules/{id}"),
    "offlineSchedule": ("post", _PROJECT + "/schedules/{id}/offline"),
    "publishScheduleOnline": ("post", _PROJECT + "/schedules/{id}/online"),
}

_READ_ONLY_OPERATIONS = {
    ("GET", "/projects/{projectCode}/process-instances/trigger", "queryProcessInstancesByTriggerCode"),
    ("GET", "/environment/query-environment-list", "queryAllEnvironmentList"),
    ("GET", "/queues/list", "queryList"),
    ("GET", "/datasources/{id}/connect-test", "connectionTest"),
    ("GET", "/tenants/list", "queryTenantlist"),
    ("GET", "/worker-groups/all", "queryAllWorkerGroups"),
    ("GET", "/datasources", "queryDataSourceListPaging"),
    ("GET", "/projects", "queryProjectListPaging_1"),
    ("GET", "/projects/{projectCode}/process-definition", "queryProcessDefinitionListPaging"),
    ("GET", "/projects/{projectCode}/process-definition/{code}", "queryProcessDefinitionByCode"),
    ("GET", "/projects/{projectCode}/task-definition/{code}", "queryTaskDefinitionDetail"),
    ("GET", "/projects/{projectCode}/process-definition/{code}/tasks", "getNodeListByDefinitionCode"),
    ("GET", "/projects/{projectCode}/process-definition/{code}/versions", "queryProcessDefinitionVersions"),
    ("GET", "/projects/{projectCode}/task-definition/{code}/versions", "queryTaskDefinitionVersions"),
    ("GET", "/resources", "queryResourceListPaging"),
    ("GET", "/projects/{projectCode}/project-parameter", "queryProjectParameterListPaging"),
    ("GET", "/resources/list", "queryResourceList"),
    ("GET", "/resources/view", "viewResource"),
    ("GET", "/projects/{projectCode}/process-instances", "queryProcessInstanceList"),
    ("GET", "/projects/{projectCode}/process-instances/{id}", "queryProcessInstanceById"),
    ("GET", "/projects/{projectCode}/process-instances/{id}/tasks", "queryTaskListByProcessId"),
    ("GET", "/projects/{projectCode}/schedules", "queryScheduleListPaging"),
    ("GET", "/log/detail", "queryLog_1"),
}


def _operation_risk(method: str, path: str, operation_id: str | None) -> str:
    if (method, path, operation_id) in _READ_ONLY_OPERATIONS:
        return "read_only_reviewed"
    return "unclassified"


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
