import asyncio
import json
from copy import deepcopy

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.ds.client import DSClientError
from app.ds.policy import PolicySettings
from app.mcp import server
from app.models import AgentJob


class FakeDS:
    def __init__(self):
        self.docs = {}
        self.calls = []
        self.reject = False
        self.updated_resources = ""
        self.schedule = {}

    async def check_deployment_contract(self, operation, fields):
        assert operation in {"updateTaskDefinition_1", "genTaskCodeList", "createProcessDefinition", "updateProcessDefinition",
                             "deleteProcessDefinitionByCode", "releaseProcessDefinition"}

    async def get_task_definition(self, project, code):
        assert code == "101"
        return {"data": dict(self.docs["44"]["taskDefinitionList"][0], projectCode=12)}

    async def list_workflow_definitions(self, project, page, size):
        rows = [doc["processDefinition"] for doc in self.docs.values()]
        return {"data": {"total": len(rows), "totalList": deepcopy(rows)}}

    async def get_workflow_definition(self, project, code):
        if code not in self.docs:
            raise DSClientError("missing", "missing")
        return {"data": deepcopy(self.docs[code])}

    async def list_workflow_instances(self, *args):
        return {"data": {"total": 0, "totalList": []}}

    async def list_schedules(self, project, identity, page, size, code):
        rows = [self.schedule[code]] if code in self.schedule else []
        return {"data": {"total": len(rows), "totalList": deepcopy(rows)}}

    async def deploy_operation(self, operation, project, target, fields):
        self.calls.append(operation)
        if operation == "genTaskCodeList":
            return {"data": list(range(101, 101 + fields["genNum"]))}
        if operation == "deleteProcessDefinitionByCode":
            del self.docs[target]
            return {"data": None}
        if operation == "releaseProcessDefinition":
            self.docs[target]["processDefinition"]["releaseState"] = fields["releaseState"]
            return {"data": None}
        if self.reject:
            raise DSClientError("business_error", "request rejected")
        if operation == "updateTaskDefinition_1":
            assert target == "101" and set(fields) == {"taskDefinitionJsonObj"}
            task = json.loads(fields["taskDefinitionJsonObj"])
            assert task["version"] == 1 and task["taskType"] == "SUB_PROCESS"
            task["version"] += 1
            task["resourceIds"] = self.updated_resources
            task["taskParams"] = json.loads(task["taskParams"])
            doc = self.docs["44"]
            doc["taskDefinitionList"][0] = task
            doc["processDefinition"]["version"] += 1
            doc["processTaskRelationList"][0].update(postTaskVersion=2, processDefinitionVersion=2)
            return {"data": 101}
        code = target or "44"
        tasks = json.loads(fields["taskDefinitionJson"])
        edges = json.loads(fields["taskRelationJson"])
        for t in tasks:
            # DS 3.2 transformTask dereferences getIsCache().getCode().
            assert t.get("isCache") == "NO"
            assert t["taskExecuteType"] == "BATCH"
            t["taskParams"] = json.loads(t["taskParams"])
            t["version"] = t.get("version", 0) + 1
        for edge in edges:
            assert edge["conditionType"] == "NONE"
            edge["processDefinitionVersion"] = 2 if target else 1
            edge["postTaskVersion"] = tasks[0]["version"] if target else 1
        root = {k: v for k, v in fields.items() if k not in {"taskDefinitionJson", "taskRelationJson"}}
        root.update(id=5, projectCode=project, code=int(code), version=2 if target else 1,
                    releaseState="OFFLINE")
        self.docs[code] = dict(processDefinition=root, taskDefinitionList=tasks, processTaskRelationList=edges)
        return {"data": root}


@pytest.fixture
def ds(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    server.Base.metadata.create_all(engine)
    monkeypatch.setattr(server, "SessionLocal", sessionmaker(bind=engine, expire_on_commit=False))
    monkeypatch.setattr(server, "_record_tool_audit", lambda *_: None)
    fake = FakeDS()
    monkeypatch.setattr(server, "_client", lambda: fake)
    policy = PolicySettings(write_enabled=True, allowed_projects=frozenset({"12"}),
                            allowed_workflows=frozenset({"44"}), production_projects=frozenset(),
                            allowed_actions=frozenset({"definition.create", "definition.update",
                                                       "definition.release", "definition.delete"}),
                            allowed_workflow_create_names=frozenset({"demo"}), approval_required=False)
    monkeypatch.setattr(PolicySettings, "from_environment", classmethod(lambda cls: policy))
    yield fake
    engine.dispose()


def call(op, **extra):
    return asyncio.run(getattr(server, "dolphinscheduler_" + op)(
        project_code="12", workflow_name="demo", idempotency_key="deployment-test-" + op, **extra))


def test_create_and_replay(ds):
    params = [{"prop": "run_date", "value": "$[yyyyMMdd]", "direct": "IN", "type": "VARCHAR"}]
    steps = [dict(id="s", name="start", dependencies=[], command="true"),
             dict(id="q", name="sql", dependencies=["s"], task_type="SQL", environment_code=123,
                  fail_retry_times=3, fail_retry_interval=4, description="query",
                  task_params=dict(type="STARROCKS", datasource=1, sqlType="0", sql="SELECT 1"))]
    for _ in range(2):
        result = call("create_workflow_offline", steps=steps, global_params=params, description="test", timeout=5)
        assert result.verified
    doc = ds.docs["44"]
    assert json.loads(doc["processDefinition"]["globalParams"]) == params
    assert doc["processDefinition"]["timeout"] == 5
    assert doc["processDefinition"]["description"] == "test"
    sql = doc["taskDefinitionList"][1]
    assert (sql["environmentCode"], sql["failRetryTimes"], sql["failRetryInterval"]) == (123, 3, 4)
    assert sql["description"] == "query"
    assert ds.calls == ["genTaskCodeList", "createProcessDefinition"]


def test_release_new_workflow_requires_verified_creation(ds, monkeypatch):
    policy = server.PolicySettings.from_environment()
    from dataclasses import replace
    monkeypatch.setattr(PolicySettings, "from_environment", classmethod(
        lambda cls: replace(policy, allowed_workflows=frozenset())))
    call("create_workflow_offline", steps=[dict(id="a", name="task", dependencies=[], command="true")])
    with pytest.raises(ToolError, match="授权范围"):
        call("release_workflow", definition_code="44", creation_key="unrelated")
    assert call("release_workflow", definition_code="44",
                creation_key="deployment-test-create_workflow_offline").releaseState == "ONLINE"


def test_create_subprocess_and_missing_target(ds):
    steps = [dict(id="s", name="sub", dependencies=[], task_type="SUB_PROCESS",
                  task_params={"processDefinitionCode": 22})]
    with pytest.raises(ToolError, match="目标工作流"):
        call("create_workflow_offline", steps=steps)
    assert not ds.calls
    ds.docs["22"] = {"processDefinition": dict(name="child", code=22, projectCode=12)}
    assert call("create_workflow_offline", steps=steps).verified


def parent(ds):
    ds.docs["22"] = {"processDefinition": dict(name="child", code=22, projectCode=12),
                     "taskDefinitionList": []}
    ds.docs["44"] = dict(
        processDefinition=dict(id=5, code=44, projectCode=12, name="demo", version=1,
                               releaseState="OFFLINE", locations="[]", globalParams="[]",
                               description="", timeout=0, executionType="PARALLEL"),
        taskDefinitionList=[dict(code=101, version=1, name="sub", taskType="SUB_PROCESS",
                                 taskParams={"processDefinitionCode": 33}, taskExecuteType="BATCH", isCache="NO")],
        processTaskRelationList=[dict(preTaskCode=0, preTaskVersion=0, postTaskCode=101,
                                      postTaskVersion=1, conditionType="NONE", conditionParams={})])


def update():
    return call("update_workflow_offline", definition_code="44", workflow_version="1",
                task_updates=[dict(task_code="101", task_type="SUB_PROCESS", patch={"processDefinitionCode": 22})])


def test_change_subprocess_preserves_schedule(ds):
    parent(ds)
    ds.schedule["44"] = dict(id=7, processDefinitionCode=44, processDefinitionId=None, releaseState="OFFLINE")
    assert update().verified
    assert ds.docs["44"]["taskDefinitionList"][0]["taskParams"]["processDefinitionCode"] == 22
    assert ds.calls == ["updateTaskDefinition_1"]


def test_real_resource_drift_still_blocks_acceptance(ds):
    parent(ds)
    ds.updated_resources = "901"
    with pytest.raises(ToolError, match="执行配置"):
        update()


def test_shared_task_blocks_single_node_write(ds):
    parent(ds)
    ds.docs["22"]["taskDefinitionList"] = [dict(code=101)]
    with pytest.raises(ToolError, match="唯一"):
        update()
    assert not ds.calls


def test_stale_task_blocks_single_node_write(ds):
    parent(ds)
    async def stale(project, code):
        return {"data": dict(ds.docs["44"]["taskDefinitionList"][0], projectCode=12, version=2)}
    ds.get_task_definition = stale
    with pytest.raises(ToolError, match="任务详情"):
        update()
    assert not ds.calls


def test_failed_update_requires_readback(ds):
    parent(ds)
    ds.reject = True
    with pytest.raises(ToolError, match="business_error.*定义未变"):
        update()
    with server.SessionLocal() as s:
        assert s.scalar(select(AgentJob)).status == "reconcile_required"
    assert ds.calls == ["updateTaskDefinition_1"]


def test_delete_checks_references(ds):
    parent(ds)
    ds.docs["22"]["taskDefinitionList"] = [dict(taskType="SUB_PROCESS", taskParams={"processDefinitionCode": 44})]
    with pytest.raises(ToolError, match="引用"):
        call("delete_workflow_offline", definition_code="44")
    assert not ds.calls
    ds.docs["22"]["taskDefinitionList"] = []
    assert call("delete_workflow_offline", definition_code="44").verified
    assert ds.calls == ["deleteProcessDefinitionByCode"]
