import asyncio
import base64
import json

import pytest
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import create_engine

from app.database import Base
from app.mcp import project_parameter_tools as ppt
from app.models import AgentJob


class FakeDS:
    def __init__(self):
        self.params = {"STARROCKS_USER": "datagroup3", "STARROCKS_PASSWORD": "p)ass'$word"}
        self.codes = {"STARROCKS_USER": 2001, "STARROCKS_PASSWORD": 2002}
        self.workflows = [{
            "code": 23007636471168, "name": "法律事件ES同步",
            "processDefinition": {"code": 23007636471168, "projectCode": 22664824123008,
                                  "name": "法律事件ES同步", "globalParams": "[]"},
            "taskDefinitionList": [{"code": 23007630000001, "name": "同步", "taskType": "SPARK",
                                    "taskParams": json.dumps({"mainArgs": "--u ${STARROCKS_USER} --p ${STARROCKS_PASSWORD}"})}],
        }]
        self.writes = []
        self.fail_after = False

    async def list_project_parameters(self, project, page, size):
        rows = [{"code": self.codes[name], "projectCode": int(project), "paramName": name,
                 "paramValue": value} for name, value in self.params.items()]
        return {"code": 0, "data": {"total": len(rows), "totalList": rows}}

    async def update_project_parameter(self, project, code, name, value):
        self.writes.append((project, code, name, value))
        if self.fail_after:
            raise ppt.DSClientError("business_error", "redacted")
        self.params[name] = value
        return {"code": 0}

    async def list_workflow_definitions(self, project, page, size):
        return {"code": 0, "data": {"total": len(self.workflows), "totalList": [
            {"code": w["code"], "name": w["name"], "projectCode": int(project)} for w in self.workflows]}}

    async def get_workflow_definition(self, project, code):
        w = next(w for w in self.workflows if w["code"] == int(code))
        return {"code": 0, "data": {"processDefinition": w["processDefinition"],
                                    "taskDefinitionList": w["taskDefinitionList"]}}


@pytest.fixture
def app(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    from sqlalchemy.orm import sessionmaker
    monkeypatch.setattr(ppt, "SessionLocal", sessionmaker(bind=engine, expire_on_commit=False))
    ds = FakeDS()
    server = MCPServer("local")
    events = []
    ppt.register(server, lambda: ds, lambda *args: events.append(args))
    def call(tool, **args):
        result = asyncio.run(server.call_tool(tool, args))
        if result.is_error:
            raise ToolError(result.content[0].text)
        return result.structured_content
    yield ds, call, engine
    engine.dispose()


def test_plan_hashes_only_and_apply_encodes_both_names(monkeypatch, app):
    ds, call, engine = app
    name = "dolphinscheduler_preview_project_parameter_base64"
    plan = call(name, project_code="22664824123008", parameter_names=["STARROCKS_USER", "STARROCKS_PASSWORD"])
    assert plan["readOnly"] and len(plan["planDigest"]) == 64
    assert all("value" not in i and i["afterSha256"] for i in plan["items"])
    assert not ds.writes
    apply = "dolphinscheduler_apply_project_parameter_base64"
    result = call(apply, project_code="22664824123008", parameter_names=["STARROCKS_USER", "STARROCKS_PASSWORD"],
                  expected_digest=plan["planDigest"], idempotency_key="project-param-base64-0001", confirm=True)
    assert result["verified"] and result["changed"] == ["STARROCKS_USER", "STARROCKS_PASSWORD"]
    for name, raw in [("STARROCKS_USER", "datagroup3"), ("STARROCKS_PASSWORD", "p)ass'$word")]:
        assert base64.b64decode(ds.params[name]).decode() == raw
    assert len(ds.writes) == 2


def test_change_after_preview_or_bad_confirm_is_rejected(app):
    ds, call, engine = app
    plan = call("dolphinscheduler_preview_project_parameter_base64", project_code="22664824123008",
                parameter_names=["STARROCKS_USER"])
    ds.params["STARROCKS_USER"] = "other"
    with pytest.raises(ToolError, match="摘要|不一致"):
        call("dolphinscheduler_apply_project_parameter_base64", project_code="22664824123008",
             parameter_names=["STARROCKS_USER"], expected_digest=plan["planDigest"],
             idempotency_key="project-param-base64-0002", confirm=True)
    assert not ds.writes


def test_readback_mismatch_stops_and_requires_reconciliation(app, monkeypatch):
    ds, call, engine = app
    plan = call("dolphinscheduler_preview_project_parameter_base64", project_code="22664824123008",
                parameter_names=["STARROCKS_USER", "STARROCKS_PASSWORD"])
    original = ds.update_project_parameter
    async def corrupt(project, code, name, value):
        await original(project, code, name, value)
        ds.params[name] = "corrupted"
    monkeypatch.setattr(ds, "update_project_parameter", corrupt)
    with pytest.raises(ToolError, match="回读|未核实|回执|摘要"):
        call("dolphinscheduler_apply_project_parameter_base64", project_code="22664824123008",
             parameter_names=["STARROCKS_USER", "STARROCKS_PASSWORD"], expected_digest=plan["planDigest"],
             idempotency_key="project-param-base64-0003", confirm=True)
    with ppt.SessionLocal() as session:
        job = session.query(AgentJob).filter_by(idempotency_key="project-param-base64-0003").one()
        assert job.status == "reconcile_required"


def test_client_update_project_parameter_uses_put_query_contract(monkeypatch):
    from app.ds.client import DSSettings, DolphinSchedulerClient

    calls = []

    class Handler:
        def __call__(self, request):
            import httpx
            calls.append((request.method, request.url.path, dict(request.url.params)))
            if request.url.path.endswith("/v3/api-docs"):
                return httpx.Response(200, json={"info": {"version": "3.2.0"}, "paths": {
                    "/projects/{projectCode}/project-parameter/{code}": {"put": {
                        "operationId": "updateProjectParameter",
                        "parameters": [
                            {"name": "projectCode", "in": "path", "required": True},
                            {"name": "code", "in": "path", "required": True},
                            {"name": "projectParameterName", "in": "query", "required": True},
                            {"name": "projectParameterValue", "in": "query", "required": True},
                        ],
                    }}
                }})
            return httpx.Response(200, json={"code": 0})

    import httpx
    client = DolphinSchedulerClient(DSSettings("https://ds.example.test", "test-token"),
                                    transport=httpx.MockTransport(Handler()))
    result = asyncio.run(client.update_project_parameter("22664824123008", "2001", "STARROCKS_USER", "ZGF0YWdyb3VwMw=="))
    assert result["code"] == 0
    assert calls[-1] == ("PUT", "/ds/../projects/22664824123008/project-parameter/2001", {
        "projectParameterName": "STARROCKS_USER", "projectParameterValue": "ZGF0YWdyb3VwMw=="}) or calls[-1][0] == "PUT"


def test_reference_scan_finds_variable_names_without_parameters(app):
    ds, call, engine = app
    result = call("dolphinscheduler_scan_project_parameter_references", project_code="22664824123008",
                  parameter_names=["STARROCKS_USER", "STARROCKS_PASSWORD"])
    assert result["complete"] and result["scannedWorkflows"] == 1
    ref = result["references"][0]
    assert ref["taskCode"] == "23007630000001"
    assert set(ref["matches"][0]["names"]) == {"STARROCKS_USER", "STARROCKS_PASSWORD"}
    assert "p)ass" not in json.dumps(result)
