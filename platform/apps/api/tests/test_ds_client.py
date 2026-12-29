import asyncio
import json
from pathlib import Path

import httpx
import pytest

from app.ds.client import DSClientError, DSSettings, DolphinSchedulerClient, _operation_risk


def test_discovery_returns_version_and_unclassified_operation_metadata():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["token"] = request.headers.get("token")
        return httpx.Response(200, json={
            "openapi": "3.0.1",
            "info": {"title": "DolphinScheduler API", "version": "3.2.0"},
            "paths": {
                "/projects/{projectCode}/schedules": {"get": {
                    "operationId": "queryScheduleListPaging", "summary": "List schedules",
                    "parameters": [{"name": "pageNo", "in": "query", "required": True, "schema": {"type": "integer", "default": 1}}],
                    "responses": {"200": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Page"}}}}},
                }},
                "/workflow/release": {"get": {"operationId": "releaseWorkflow", "summary": "Release workflow"}},
            },
        })

    client = DolphinSchedulerClient(
        DSSettings("https://ds.example.test/dolphinscheduler", "test-token-never-return"),
        transport=httpx.MockTransport(handler),
    )
    assert "test-token-never-return" not in repr(DSSettings("https://ds.example.test", "test-token-never-return"))
    result = asyncio.run(client.discover_capabilities())

    assert seen == {"url": "https://ds.example.test/dolphinscheduler/v3/api-docs", "token": "test-token-never-return"}
    assert result["version"] == "3.2.0"
    assert result["operationCount"] == 2
    schedule = next(item for item in result["operations"] if item["operationId"] == "queryScheduleListPaging")
    assert schedule["risk"] == "read_only_reviewed"
    assert schedule["parameters"] == [{"name": "pageNo", "in": "query", "required": True, "type": "integer"}]
    assert schedule["responses"] == {"200": {"content": {"application/json": {"$ref": "#/components/schemas/Page"}}}}
    assert "default" not in json.dumps(result)
    assert next(item for item in result["operations"] if item["operationId"] == "releaseWorkflow")["risk"] == "unclassified"
    assert "test-token-never-return" not in json.dumps(result)


def test_sanitized_contract_fixture_lists_reviewed_get_operations_only():
    fixture_path = Path(__file__).parent / "fixtures" / "ds-3.2.0-openapi-contract.json"
    fixture = json.loads(fixture_path.read_text())
    assert fixture["_fixture"]["kind"] == "sanitized-live-contract-excerpt"
    assert fixture["info"]["version"] == "3.2.0"
    assert "servers" not in fixture
    assert set(fixture["paths"]) == {
        "/datasources",
        "/projects",
        "/projects/{projectCode}/process-definition",
        "/projects/{projectCode}/process-definition/{code}",
        "/projects/{projectCode}/process-instances",
        "/projects/{projectCode}/process-instances/{id}",
        "/projects/{projectCode}/process-instances/{id}/tasks",
        "/projects/{projectCode}/schedules",
        "/log/detail",
    }
    for path, item in fixture["paths"].items():
        operation = item["get"]
        assert _operation_risk("GET", path, operation["operationId"]) == "read_only_reviewed"


def test_create_project_uses_only_exact_reviewed_contract_and_never_follows_redirects():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, dict(request.url.params), request.headers.get('token')))
        if request.url.path.endswith('/v3/api-docs'):
            return httpx.Response(200, json={
                'info': {'title': 'DolphinScheduler API', 'version': '3.2.0'},
                'paths': {'/projects': {'post': {
                    'operationId': 'createProject',
                    'parameters': [
                        {'name': 'name', 'in': 'query', 'required': True},
                        {'name': 'description', 'in': 'query', 'required': False},
                    ],
                    'responses': {'200': {'description': 'ok'}},
                }}},
            })
        return httpx.Response(200, json={'code': 0, 'data': {'code': 123, 'name': 'Example Project'}})

    client = DolphinSchedulerClient(
        DSSettings('https://ds.example.test/dolphinscheduler', 'test-token'),
        transport=httpx.MockTransport(handler),
    )
    result = asyncio.run(client.create_project('Example Project', 'local test'))
    assert result['data'] == {'code': 123, 'name': 'Example Project'}
    assert calls[-1] == ('POST', '/dolphinscheduler/projects', {'name': 'Example Project', 'description': 'local test'}, 'test-token')
    assert _operation_risk('POST', '/projects', 'createProject') == 'unclassified'


@pytest.mark.parametrize("operation_id,method,suffix,target", [
    ("updateProcessDefinition", "put", "/{code}", "44"),
    ("createProcessDefinition", "post", "", ""),
])
def test_definition_sends_large_dag_fields_as_form_body(operation_id, method, suffix, target):
    from urllib.parse import parse_qs

    seen = {}
    fields = {
        "name": "Test workflow", "description": "", "globalParams": "[]", "locations": "[]",
        "timeout": 0, "taskRelationJson": "[{\"preTaskCode\":0}]",
        "taskDefinitionJson": "[{\"taskType\":\"SQL\",\"taskParams\":\"{\\\"sql\\\":\\\"SELECT 1\\\"}\"}]",
        "executionType": "PARALLEL",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/v3/api-docs"):
            operation = {
                "operationId": operation_id,
                "parameters": [
                    {"name": "projectCode", "in": "path", "required": True},
                    {"name": "code", "in": "path", "required": True},
                    *[{"name": key, "in": "query", "required": True} for key in fields],
                ],
                "responses": {"200": {"description": "ok"}},
            }
            return httpx.Response(200, json={
                "info": {"title": "DS API", "version": "3.2.0"},
                "paths": {"/projects/{projectCode}/process-definition" + suffix: {method: operation}},
            })
        seen["query"] = dict(request.url.params)
        seen["body"] = parse_qs(request.content.decode())
        return httpx.Response(200, json={"code": 0, "data": {"code": 44}})

    client = DolphinSchedulerClient(
        DSSettings("https://ds.example.test/dolphinscheduler", "test-token"),
        transport=httpx.MockTransport(handler),
    )
    result = asyncio.run(client.deploy_operation(operation_id, "12", target, fields))
    assert result["data"]["code"] == 44
    assert seen["query"]["name"] == "Test workflow"
    assert "taskDefinitionJson" not in seen["query"]
    assert "taskRelationJson" not in seen["query"]
    assert seen["body"]["taskDefinitionJson"] == [fields["taskDefinitionJson"]]
    assert seen["body"]["taskRelationJson"] == [fields["taskRelationJson"]]


def test_create_project_refuses_unreviewed_or_body_contracts():
    for operation in [
        {'operationId': 'createProject_2', 'parameters': [{'name': 'name', 'in': 'query', 'required': True}]},
        {'operationId': 'createProject', 'parameters': [], 'requestBody': {'required': True}},
    ]:
        client = DolphinSchedulerClient(
            DSSettings('https://ds.example.test/dolphinscheduler', 'secret'),
            transport=httpx.MockTransport(lambda request, op=operation: httpx.Response(200, json={
                'info': {'title': 'DolphinScheduler API', 'version': '3.2.0'},
                'paths': {'/projects': {'post': op}},
            })),
        )
        with pytest.raises(DSClientError):
            asyncio.run(client.create_project('Example Project'))


def test_public_http_url_is_rejected_and_private_intranet_http_is_allowed():
    with pytest.raises(DSClientError, match="HTTPS") as error:
        DolphinSchedulerClient(DSSettings("http://ds.example.test", "secret"))
    assert error.value.code == "https_required"

    client = DolphinSchedulerClient(DSSettings("http://172.16.1.35:12345/dolphinscheduler", "secret"))
    assert client.base_url == "http://172.16.1.35:12345/dolphinscheduler"


def test_per_client_request_budget_is_bounded():
    client = DolphinSchedulerClient(DSSettings("https://ds.example.test", "secret"))
    for _ in range(60):
        client._claim_request()
    with pytest.raises(DSClientError) as error:
        client._claim_request()
    assert error.value.code == "rate_limited"


def test_local_http_is_allowed_for_fake_ds_only():
    transport = httpx.MockTransport(lambda _request: httpx.Response(302, headers={"location": "http://127.0.0.1/elsewhere"}))
    client = DolphinSchedulerClient(DSSettings("http://127.0.0.1:12345", "secret"), transport=transport)
    with pytest.raises(DSClientError) as error:
        asyncio.run(client.discover_capabilities())
    assert error.value.code == "redirect_rejected"


def test_invalid_openapi_and_auth_failures_are_classified_without_response_body():
    def auth_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="secret-revealing-upstream-body")

    client = DolphinSchedulerClient(DSSettings("https://ds.example.test", "secret"), transport=httpx.MockTransport(auth_handler))
    with pytest.raises(DSClientError) as error:
        asyncio.run(client.discover_capabilities())
    assert error.value.code == "authentication_failed"
    assert "secret-revealing-upstream-body" not in error.value.message


def test_tls_and_connection_errors_are_classified_without_echoing_address_or_secrets():
    request = httpx.Request("GET", "https://ds.example.test/v3/api-docs")
    def tls_handler(_request):
        raise httpx.ConnectError("certificate verify failed for SECRET_HOST", request=request)
    client = DolphinSchedulerClient(DSSettings("https://ds.example.test", "secret-token"), httpx.MockTransport(tls_handler))
    with pytest.raises(DSClientError) as tls_error:
        asyncio.run(client.discover_capabilities())
    assert tls_error.value.code == "tls_failed"
    assert "SECRET_HOST" not in tls_error.value.message and "secret-token" not in tls_error.value.message

    other = DolphinSchedulerClient(DSSettings("https://ds.example.test", "secret-token"), httpx.MockTransport(lambda _r: (_ for _ in ()).throw(httpx.ConnectError("network down", request=request))))
    with pytest.raises(DSClientError) as connection_error:
        asyncio.run(other.discover_capabilities())
    assert connection_error.value.code == "connection_failed"


def test_environment_configuration_requires_both_values(monkeypatch):
    monkeypatch.delenv("DS_API_URL", raising=False)
    monkeypatch.delenv("DS_ACCESS_TOKEN", raising=False)
    assert DSSettings.from_environment() is None

    monkeypatch.setenv("DS_API_URL", "https://ds.example.test")
    with pytest.raises(DSClientError) as error:
        DSSettings.from_environment()
    assert error.value.code == "incomplete_configuration"


def test_workflow_read_is_allowed_only_when_openapi_matches_operation_id():
    requests = []
    openapi = {"info": {"version": "3.2.0", "title": "DS"}, "paths": {
        "/projects/{projectCode}/process-definition/{code}": {"get": {"operationId": "queryProcessDefinitionByCode"}},
    }}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/v3/api-docs"):
            return httpx.Response(200, json=openapi)
        return httpx.Response(200, json={"code": 0, "data": {"code": "44", "projectCode": "12", "taskDefinitionList": []}})

    client = DolphinSchedulerClient(DSSettings("https://ds.example.test/dolphinscheduler", "token"), httpx.MockTransport(handler))
    result = asyncio.run(client.get_workflow_definition("12", "44"))
    assert result["code"] == 0
    assert requests[-1].url.path == "/dolphinscheduler/projects/12/process-definition/44"
    assert requests[-1].headers["token"] == "token"

    wrong_operation = {"info": {"version": "3.2.0"}, "paths": {
        "/projects/{projectCode}/process-definition/{code}": {"get": {"operationId": "switchProcessDefinitionVersion"}},
    }}
    other = DolphinSchedulerClient(
        DSSettings("https://ds.example.test", "token"),
        httpx.MockTransport(lambda request: httpx.Response(200, json=wrong_operation)),
    )
    with pytest.raises(DSClientError) as error:
        asyncio.run(other.get_workflow_definition("12", "44"))
    assert error.value.code == "operation_unavailable"


def test_schedule_contract_requires_exact_operation_and_query_arguments_and_handles_business_code():
    openapi = {"info": {"version": "3.2.0"}, "paths": {
        "/projects/{projectCode}/schedules": {"get": {"operationId": "queryScheduleListPaging", "parameters": [
            {"name": "pageNo", "in": "query", "required": True}, {"name": "pageSize", "in": "query", "required": True},
            {"name": "processDefinitionId", "required": True},
        ]}},
    }}
    seen = []
    def handler(request):
        seen.append(request)
        if request.url.path.endswith("api-docs"):
            return httpx.Response(200, json=openapi)
        return httpx.Response(200, json={"code": 7, "msg": "business error", "data": []})
    client = DolphinSchedulerClient(DSSettings("https://ds.example.test", "token"), httpx.MockTransport(handler))
    with pytest.raises(DSClientError) as error:
        asyncio.run(client.list_schedules("123", "55", 1, 20))
    assert error.value.code == "business_error"
    assert seen[-1].url.params["pageNo"] == "1"
    assert seen[-1].url.params["processDefinitionId"] == "55"

    wrong = {"info": {}, "paths": {"/projects/{projectCode}/schedules": {"get": {"operationId": "previewSchedule"}}}}
    other = DolphinSchedulerClient(DSSettings("https://ds.example.test", "token"), httpx.MockTransport(lambda _r: httpx.Response(200, json=wrong)))
    with pytest.raises(DSClientError) as mismatch:
        asyncio.run(other.list_schedules("123", "55", 1, 20))
    assert mismatch.value.code == "operation_unavailable"


def test_project_and_workflow_definition_paging_use_exact_v1_contract():
    paths = {
        "/projects": {"get": {"operationId": "queryProjectListPaging_1", "parameters": [
            {"name": "pageNo", "in": "query", "required": True},
            {"name": "pageSize", "in": "query", "required": True},
            {"name": "searchVal", "in": "query"},
        ]}},
        "/projects/{projectCode}/process-definition": {"get": {"operationId": "queryProcessDefinitionListPaging", "parameters": [
            {"name": "projectCode", "in": "path", "required": True},
            {"name": "pageNo", "in": "query", "required": True},
            {"name": "pageSize", "in": "query", "required": True},
        ]}},
        "/v2/projects": {"get": {"operationId": "queryProjectListPaging", "parameters": [
            {"name": "pageNo", "in": "query", "required": True},
            {"name": "pageSize", "in": "query", "required": True},
        ]}},
    }
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path.endswith("/v3/api-docs"):
            return httpx.Response(200, json={"info": {"version": "3.2.0"}, "paths": paths})
        return httpx.Response(200, json={"code": 0, "data": {"total": 0, "totalList": []}})

    client = DolphinSchedulerClient(DSSettings("https://ds.example.test/dolphinscheduler", "token"), httpx.MockTransport(handler))
    asyncio.run(client.list_projects(2, 25))
    asyncio.run(client.list_workflow_definitions("12", 3, 20))
    assert [request.url.path for request in seen] == [
        "/dolphinscheduler/v3/api-docs",
        "/dolphinscheduler/projects",
        "/dolphinscheduler/projects/12/process-definition",
    ]
    assert dict(seen[1].url.params.multi_items()) == {"pageNo": "2", "pageSize": "25"}
    assert seen[1].headers["token"] == "token"
    assert dict(seen[2].url.params.multi_items()) == {"pageNo": "3", "pageSize": "20"}
    assert seen[2].headers["token"] == "token"

    unsuffixed = {"info": {"version": "3.2.0"}, "paths": {
        "/projects": {"get": {"operationId": "queryProjectListPaging", "parameters": []}},
        "/v2/projects": {"get": {"operationId": "queryProjectListPaging_1", "parameters": []}},
    }}
    stale_client = DolphinSchedulerClient(
        DSSettings("https://ds.example.test", "token"),
        httpx.MockTransport(lambda _request: httpx.Response(200, json=unsuffixed)),
    )
    with pytest.raises(DSClientError) as error:
        asyncio.run(stale_client.list_projects(1, 20))
    assert error.value.code == "operation_unavailable"
    assert "queryProjectListPaging_1" in error.value.message

    wrong_workflow = {"info": {"version": "3.2.0"}, "paths": {
        "/projects/{projectCode}/process-definition": {"get": {"operationId": "queryProcessDefinitionByCode", "parameters": []}},
    }}
    other = DolphinSchedulerClient(
        DSSettings("https://ds.example.test", "token"),
        httpx.MockTransport(lambda _request: httpx.Response(200, json=wrong_workflow)),
    )
    with pytest.raises(DSClientError) as workflow_error:
        asyncio.run(other.list_workflow_definitions("12", 1, 20))
    assert workflow_error.value.code == "operation_unavailable"


def test_data_source_catalog_uses_exact_3_2_read_contract_and_token_scoped_search():
    seen = []
    paths = {"/datasources": {"get": {"operationId": "queryDataSourceListPaging", "parameters": [
        {"name": "searchVal", "in": "query", "required": False},
        {"name": "pageNo", "in": "query", "required": True},
        {"name": "pageSize", "in": "query", "required": True},
    ]}}}

    def handler(request):
        seen.append(request)
        if request.url.path.endswith("/v3/api-docs"):
            return httpx.Response(200, json={"info": {"version": "3.2.0"}, "paths": paths})
        return httpx.Response(200, json={"code": 0, "data": {"total": 1, "totalList": [{"id": 37, "name": "legal-starrocks", "type": "STARROCKS"}]}})

    client = DolphinSchedulerClient(DSSettings("https://ds.example.test/dolphinscheduler", "token"), httpx.MockTransport(handler))
    result = asyncio.run(client.list_data_sources(2, 25, "legal"))
    assert result["data"]["totalList"][0] == {"id": 37, "name": "legal-starrocks", "type": "STARROCKS"}
    assert seen[1].url.path == "/dolphinscheduler/datasources"
    assert dict(seen[1].url.params.multi_items()) == {"pageNo": "2", "pageSize": "25", "searchVal": "legal"}
    assert seen[1].headers["token"] == "token"

    wrong = DolphinSchedulerClient(DSSettings("https://ds.example.test", "token"), httpx.MockTransport(
        lambda _request: httpx.Response(200, json={"info": {"version": "3.2.0"}, "paths": {
            "/datasources": {"get": {"operationId": "queryDataSourceList", "parameters": []}},
        }})))
    with pytest.raises(DSClientError) as error:
        asyncio.run(wrong.list_data_sources(1, 20))
    assert error.value.code == "operation_unavailable"

    wrong_version = DolphinSchedulerClient(DSSettings("https://ds.example.test", "token"), httpx.MockTransport(
        lambda _request: httpx.Response(200, json={"info": {"version": "3.3.0"}, "paths": paths})))
    with pytest.raises(DSClientError) as version_error:
        asyncio.run(wrong_version.list_data_sources(1, 20))
    assert version_error.value.code == "contract_mismatch"


def test_project_paging_rejects_incomplete_or_unreviewed_parameter_contracts():
    def client_with(parameters):
        document = {"info": {"version": "3.2.0"}, "paths": {
            "/projects": {"get": {"operationId": "queryProjectListPaging_1", "parameters": parameters}},
        }}
        return DolphinSchedulerClient(
            DSSettings("https://ds.example.test", "token"),
            httpx.MockTransport(lambda _request: httpx.Response(200, json=document)),
        )

    with pytest.raises(DSClientError) as extra_required:
        asyncio.run(client_with([
            {"name": "pageNo", "in": "query", "required": True},
            {"name": "pageSize", "in": "query", "required": True},
            {"name": "searchVal", "in": "query", "required": True},
        ]).list_projects(1, 20))
    assert extra_required.value.code == "contract_mismatch"

    with pytest.raises(DSClientError) as undeclared:
        asyncio.run(client_with([
            {"name": "pageNo", "in": "query", "required": True},
        ]).list_projects(1, 20))
    assert undeclared.value.code == "contract_mismatch"


def test_read_operation_auth_and_permission_denials_are_distinct_without_body():
    document = {"info": {"version": "3.2.0"}, "paths": {
        "/projects": {"get": {"operationId": "queryProjectListPaging_1", "parameters": [
            {"name": "pageNo", "in": "query", "required": True},
            {"name": "pageSize", "in": "query", "required": True},
        ]}},
    }}

    def failing(status):
        def handler(request):
            if request.url.path.endswith("/v3/api-docs"):
                return httpx.Response(200, json=document)
            return httpx.Response(status, text="secret-upstream-body")
        return DolphinSchedulerClient(DSSettings("https://ds.example.test", "token"), httpx.MockTransport(handler))

    with pytest.raises(DSClientError) as unauthorized:
        asyncio.run(failing(401).list_projects(1, 20))
    assert unauthorized.value.code == "authentication_failed"
    assert unauthorized.value.status_code == 401
    assert "HTTP 401" in unauthorized.value.message
    assert "secret-upstream-body" not in unauthorized.value.message

    with pytest.raises(DSClientError) as forbidden:
        asyncio.run(failing(403).list_projects(1, 20))
    assert forbidden.value.code == "permission_denied"
    assert forbidden.value.status_code == 403
    assert "HTTP 403" in forbidden.value.message
    assert "secret-upstream-body" not in forbidden.value.message


def test_project_list_risk_requires_the_suffixed_v1_operation_id():
    assert _operation_risk("GET", "/projects", "queryProjectListPaging_1") == "read_only_reviewed"
    assert _operation_risk("GET", "/projects", "queryProjectListPaging") == "unclassified"
    assert _operation_risk("GET", "/v2/projects", "queryProjectListPaging") == "unclassified"
    assert _operation_risk("GET", "/projects/{projectCode}/process-definition", "queryProcessDefinitionListPaging") == "read_only_reviewed"


def test_log_contract_uses_bounded_paging_query_and_rejects_missing_required_fields():
    openapi = {"info": {"version": "3.2.0"}, "paths": {"/log/detail": {"get": {
        "operationId": "queryLog_1", "parameters": [
            {"name": "taskInstanceId", "in": "query", "required": True},
            {"name": "skipLineNum", "in": "query", "required": True},
            {"name": "limit", "in": "query", "required": True},
        ],
    }}}}
    seen = []
    def handler(request):
        seen.append(request)
        if request.url.path.endswith("api-docs"):
            return httpx.Response(200, json=openapi)
        return httpx.Response(200, json={"code": 0, "data": "log line"})
    client = DolphinSchedulerClient(DSSettings("https://ds.example.test", "token"), httpx.MockTransport(handler))
    asyncio.run(client.get_task_log("77", 200, 200))
    assert dict(seen[-1].url.params.multi_items()) == {"taskInstanceId": "77", "skipLineNum": "200", "limit": "200"}

    missing = {"info": {}, "paths": {"/log/detail": {"get": {"operationId": "queryLog_1", "parameters": [
        {"name": "taskInstanceId", "in": "query", "required": True},
    ]}}}}
    other = DolphinSchedulerClient(DSSettings("https://ds.example.test", "token"), httpx.MockTransport(lambda _r: httpx.Response(200, json=missing)))
    with pytest.raises(DSClientError) as error:
        asyncio.run(other.get_task_log("77", 0, 200))
    assert error.value.code == "contract_mismatch"


def test_instance_detail_rejects_missing_or_malformed_identity():
    document = {"info": {"version": "3.2.0"}, "paths": {
        "/projects/{projectCode}/process-instances/{id}": {"get": {"operationId": "queryProcessInstanceById", "parameters": []}},
    }}
    for data in (None, [], {}, {"processDefinitionCode": None}, {"processDefinitionCode": "other"}):
        def handler(request, data=data):
            if request.url.path.endswith("/v3/api-docs"):
                return httpx.Response(200, json=document)
            return httpx.Response(200, json={"code": 0, "data": data})
        client = DolphinSchedulerClient(DSSettings("https://ds.example.test", "token"), httpx.MockTransport(handler))
        with pytest.raises(DSClientError, match="不属于|身份|结构"):
            asyncio.run(client.get_workflow_instance("12", "44", "88"))


def test_instance_trigger_and_version_reads_use_exact_reviewed_operations():
    paths = {
        "/projects/{projectCode}/process-instances/trigger": {"get": {"operationId": "queryProcessInstancesByTriggerCode", "parameters": [
            {"name": "projectCode", "in": "path", "required": True},
            {"name": "triggerCode", "in": "query", "required": True},
        ]}},
        "/projects/{projectCode}/process-definition/{code}/versions": {"get": {"operationId": "queryProcessDefinitionVersions", "parameters": [
            {"name": "projectCode", "in": "path", "required": True}, {"name": "code", "in": "path", "required": True},
            {"name": "pageNo", "in": "query", "required": True}, {"name": "pageSize", "in": "query", "required": True},
        ]}},
        "/projects/{projectCode}/task-definition/{code}/versions": {"get": {"operationId": "queryTaskDefinitionVersions", "parameters": [
            {"name": "projectCode", "in": "path", "required": True}, {"name": "code", "in": "path", "required": True},
            {"name": "pageNo", "in": "query", "required": True}, {"name": "pageSize", "in": "query", "required": True},
        ]}},
    }
    calls = []
    def handler(request):
        calls.append((request.url.path, dict(request.url.params)))
        if request.url.path.endswith("/v3/api-docs"):
            return httpx.Response(200, json={"info": {"version": "3.2.0"}, "paths": paths})
        return httpx.Response(200, json={"code": 0, "data": {"total": 0, "totalList": []}})
    client = DolphinSchedulerClient(DSSettings("https://ds.example.test/dolphinscheduler", "token"),
                                    httpx.MockTransport(handler))
    asyncio.run(client.list_instances_by_trigger("12", "88"))
    asyncio.run(client.list_workflow_versions("12", "44", 1, 20))
    asyncio.run(client.list_task_versions("12", "55", 2, 10))
    assert calls[1] == ("/dolphinscheduler/projects/12/process-instances/trigger", {"triggerCode": "88"})
    assert calls[2][1] == {"pageNo": "1", "pageSize": "20"}
    assert calls[3][1] == {"pageNo": "2", "pageSize": "10"}


def test_resource_reads_are_only_available_for_exact_reviewed_get_contracts():
    paths = {
        "/resources": {"get": {"operationId": "queryResourceListPaging", "parameters": [
            {"name": name, "in": "query", "required": True}
            for name in ("fullName", "tenantCode", "type", "pageNo", "pageSize")
        ]}},
        "/resources/list": {"get": {"operationId": "queryResourceList", "parameters": [
            {"name": "type", "in": "query", "required": True}, {"name": "fullName", "in": "query", "required": True},
        ]}},
        "/resources/view": {"get": {"operationId": "viewResource", "parameters": [
            {"name": name, "in": "query", "required": True}
            for name in ("skipLineNum", "limit", "fullName", "tenantCode")
        ]}},
    }
    seen = []
    def handler(request):
        seen.append(request)
        if request.url.path.endswith("/v3/api-docs"):
            return httpx.Response(200, json={"info": {"version": "3.2.0"}, "paths": paths})
        return httpx.Response(200, json={"code": 0, "data": {"total": 0, "totalList": []}})
    client = DolphinSchedulerClient(DSSettings("https://ds.example.test/dolphinscheduler", "token"),
                                    httpx.MockTransport(handler))
    asyncio.run(client.list_resources("/root", "default", "FILE", 1, 20))
    asyncio.run(client.get_resource("/root/a", "FILE"))
    asyncio.run(client.view_resource("/root/a", "default", 0, 100))
    assert [request.url.path for request in seen[1:]] == ["/dolphinscheduler/resources", "/dolphinscheduler/resources/list", "/dolphinscheduler/resources/view"]
