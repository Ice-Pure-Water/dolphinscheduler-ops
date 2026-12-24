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
        self.instances = {}

    async def check_deployment_contract(self, operation, fields):
        assert operation in {"updateTaskDefinition_1", "genTaskCodeList", "createProcessDefinition", "updateProcessDefinition",
                             "deleteProcessDefinitionByCode", "releaseProcessDefinition", "switchProcessDefinitionVersion",
                             "startProcessInstance", "execute_1"}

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

    async def list_workflow_versions(self, project, code, page, size):
        return {"data": {"total": 2, "totalList": [dict(code=int(code), version=1), dict(code=int(code), version=2)]}}

    async def switch_workflow_version(self, project, code, version):
        self.calls.append("switchProcessDefinitionVersion")
        doc = self.docs[str(code)]
        doc["processDefinition"]["version"] = version
        for relation in doc.get("processTaskRelationList", []):
            relation["processDefinitionVersion"] = version
        return {"code": 0, "data": {"code": int(code), "version": version}}

    async def list_workflow_instances(self, project, code, page, size):
        rows = [dict(i) for i in self.instances.values() if str(i["processDefinitionCode"]) == str(code)]
        return {"data": {"total": len(rows), "totalList": rows}}

    async def list_instances_by_trigger(self, project, trigger):
        rows = [dict(i) for i in self.instances.values() if str(i.get("triggerCode")) == str(trigger)]
        return {"data": rows}

    async def get_workflow_instance(self, project, code, instance):
        row = self.instances.get(str(instance))
        return {"data": dict(row)} if row else {"data": {}}

    async def list_schedules(self, project, identity, page, size, code):
        rows = [self.schedule[code]] if code in self.schedule else []
        return {"data": {"total": len(rows), "totalList": deepcopy(rows)}}

    async def deploy_operation(self, operation, project, target, fields):
        self.calls.append(operation)
        if operation == "genTaskCodeList":
            return {"data": list(range(101, 101 + fields["genNum"]))}
        if operation == "startProcessInstance":
            assert fields["execType"] in {"START_PROCESS", "COMPLEMENT_DATA"}
            assert fields["version"] == self.docs[str(fields["processDefinitionCode"])]["processDefinition"]["version"]
            self.instances["9001"] = {"id": 9001, "processDefinitionCode": int(target) if target else fields["processDefinitionCode"],
                                       "state": "RUNNING_EXECUTION", "triggerCode": 77, "projectCode": int(project)}
            return {"data": {"triggerCode": 77}}
        if operation == "execute_1":
            row = self.instances[target]
            state = {"PAUSE": "PAUSE", "STOP": "STOP", "RECOVER_SUSPENDED_PROCESS": "RUNNING_EXECUTION",
                     "REPEAT_RUNNING": "RUNNING_EXECUTION", "START_FAILURE_TASK_PROCESS": "RUNNING_EXECUTION"}[fields["executeType"]]
            row["state"] = state
            return {"data": None}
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
        code = target or ("44" if fields["name"] == "demo" else "77")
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
                                                       "definition.release", "definition.delete",
                                                       "workflow.start", "workflow.backfill",
                                                       "instance.pause", "instance.stop", "instance.resume",
                                                       "instance.rerun", "definition.rollback"}),
                            allowed_workflow_create_names=frozenset({"demo", "demo-copy"}), approval_required=False)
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
    ds.docs["22"]["taskDefinitionList"] = [dict(code=101, taskType="SQL")]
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


def test_offline_verification_and_idempotent_replay(ds):
    steps = [dict(id="n", name="start", dependencies=[], command="true")]
    assert call("create_workflow_offline", steps=steps).created
    assert call("save_workflow_offline", definition_code="44", steps=steps).verified
    assert not call("create_workflow_offline", steps=steps).created
    ds.docs["44"]["processDefinition"]["releaseState"] = "ONLINE"
    for op, kwargs in [("save_workflow_offline", {"definition_code": "44"}), ("create_workflow_offline", {})]:
        with pytest.raises(ToolError, match="OFFLINE"):
            call(op, steps=steps, **kwargs)


def test_delete_rejects_history_and_shared_tasks(ds):
    parent(ds)
    async def instances(*args):
        return {"data": {"total": 1, "totalList": [dict(id=17, processDefinitionCode=44, state="SUCCESS")]}}
    original = ds.list_workflow_instances
    ds.list_workflow_instances = instances
    with pytest.raises(ToolError, match="历史"):
        call("delete_workflow_offline", definition_code="44")
    ds.list_workflow_instances = original
    ds.docs["22"]["taskDefinitionList"] = [dict(code=101, taskType="SQL")]
    with pytest.raises(ToolError, match="共享"):
        call("delete_workflow_offline", definition_code="44")
    assert not ds.calls


def test_delete_rechecks_references_immediately_before_write(ds):
    parent(ds)
    original = ds.list_workflow_definitions
    scans = 0
    async def changing(*args):
        nonlocal scans
        scans += 1
        if scans == 2:
            ds.docs["22"]["taskDefinitionList"] = [
                dict(code=201, taskType="SUB_PROCESS", taskParams={"processDefinitionCode": 44})]
        return await original(*args)
    ds.list_workflow_definitions = changing
    with pytest.raises(ToolError, match="引用"):
        call("delete_workflow_offline", definition_code="44")
    assert not ds.calls


@pytest.mark.parametrize("failure", [False, True])
def test_schedule_disable_has_terminal_audit(ds, monkeypatch, failure):
    from dataclasses import replace
    from app.models import ToolCall
    policy = PolicySettings.from_environment()
    monkeypatch.setattr(PolicySettings, "from_environment", classmethod(
        lambda cls: replace(policy, allowed_actions=frozenset({"schedule.offline"}))))
    parent(ds)
    ds.docs["44"]["processDefinition"]["releaseState"] = "ONLINE"
    ds.schedule["44"] = dict(id=9, processDefinitionCode=44, releaseState="ONLINE")
    async def contract(op, fields):
        assert op == "offlineSchedule"
    async def deploy(op, project, target, fields):
        assert target == "9"
        if failure:
            raise DSClientError("outcome_unknown", "untrusted message")
        ds.schedule["44"]["releaseState"] = "OFFLINE"
        return {"data": None}
    ds.check_deployment_contract = contract
    ds.deploy_operation = deploy
    if failure:
        with pytest.raises(ToolError, match="outcome_unknown"):
            call("set_schedule_state", definition_code="44", enabled=False)
    else:
        assert call("set_schedule_state", definition_code="44", enabled=False).verified
    with server.SessionLocal() as session:
        job = session.scalar(select(AgentJob))
        audit = session.scalar(select(ToolCall))
        assert job.status == ("reconcile_required" if failure else "succeeded")
        assert audit.outcome == ("reconcile_required" if failure else "verified")
        assert audit.finished_at is not None
        assert audit.error_code == ("outcome_unknown" if failure else None)


def test_approval_is_bound_to_live_definition(ds, monkeypatch):
    from dataclasses import replace
    from app.ds.jobs import decide_approval
    from app.models import Approval
    parent(ds)
    policy = PolicySettings.from_environment()
    monkeypatch.setattr(PolicySettings, "from_environment", classmethod(
        lambda cls: replace(policy, approval_required=True)))
    with pytest.raises(ToolError, match="审批"):
        call("release_workflow", definition_code="44")
    with server.SessionLocal() as session:
        decide_approval(session, session.scalar(select(Approval)), decision="approved", decided_by="reviewer")
        session.commit()
    ds.docs["44"]["taskDefinitionList"][0]["taskParams"]["processDefinitionCode"] = 23
    with pytest.raises(ToolError, match="基线"):
        call("release_workflow", definition_code="44")
    assert not ds.calls


def test_no_replay_after_unknown_create(ds):
    steps = [dict(id="s", name="job", command="true", dependencies=[])]
    original = ds.deploy_operation
    async def uncertain(op, *args):
        data = await original(op, *args)
        if op == "createProcessDefinition":
            raise DSClientError("outcome_unknown", "lost response")
        return data
    ds.deploy_operation = uncertain
    with pytest.raises(ToolError, match="outcome_unknown"):
        call("create_workflow_offline", steps=steps)
    with server.SessionLocal() as session:
        job = session.scalar(select(AgentJob))
        assert job.status == "reconcile_required" and job.workflow_code == "44"
    with pytest.raises(ToolError):
        call("create_workflow_offline", steps=steps)
    assert ds.calls == ["genTaskCodeList", "createProcessDefinition"]


def test_reject_dependency_cycle(ds):
    parent(ds)
    ds.docs["22"]["taskDefinitionList"] = [
        dict(code=331, taskType="SUB_PROCESS", taskParams={"processDefinitionCode": 44})]
    with pytest.raises(ToolError, match="循环"):
        update()
    assert ds.calls == []


def test_step_error_does_not_include_supplied_content(ds):
    with pytest.raises(ToolError) as exc:
        call("create_workflow_offline", steps=[dict(id="x", name="n", dependencies=[], command="true",
                                                   custom="SENSITIVE_SENTINEL")])
    assert "SENSITIVE_SENTINEL" not in str(exc.value)

def test_rejected_approval_is_terminal_and_does_not_dispatch(ds, monkeypatch):
    from dataclasses import replace
    from app.ds.jobs import decide_approval
    from app.models import Approval
    parent(ds)
    policy = PolicySettings.from_environment()
    monkeypatch.setattr(PolicySettings, "from_environment", classmethod(
        lambda cls: replace(policy, approval_required=True)))
    with pytest.raises(ToolError, match="审批"):
        call("release_workflow", definition_code="44")
    with server.SessionLocal() as session:
        decide_approval(session, session.scalar(select(Approval)), decision="rejected",
                        decided_by="reviewer", note="not approved")
        session.commit()
    with pytest.raises(ToolError, match="未决作业"):
        call("release_workflow", definition_code="44")
    with server.SessionLocal() as session:
        assert session.scalar(select(AgentJob)).status == "failed"
    assert ds.calls == []


def test_reconcile_required_job_blocks_same_key_and_different_request(ds):
    parent(ds)
    ds.reject = True
    with pytest.raises(ToolError, match="business_error"):
        update()
    with pytest.raises(ToolError, match="同名|不同请求|未决|禁止"):
        update()
    assert ds.calls == ["updateTaskDefinition_1"]


def test_dispatch_error_records_error_code_without_raw_message(ds):
    from app.models import ToolCall
    parent(ds)
    ds.reject = True
    with pytest.raises(ToolError) as exc:
        update()
    assert "SENSITIVE" not in str(exc.value)
    with server.SessionLocal() as session:
        call_row = session.scalar(select(ToolCall))
        assert call_row.outcome == "reconcile_required"
        assert call_row.error_code == "business_error"
        assert call_row.finished_at is not None


def test_rollback_requires_offline_version_contract_and_readback(ds):
    parent(ds)
    ds.docs["44"]["processDefinition"]["version"] = 2
    ds.docs["44"]["processTaskRelationList"][0]["processDefinitionVersion"] = 2
    result = asyncio.run(server.dolphinscheduler_rollback_workflow_version(
        project_code="12", definition_code="44", workflow_name="demo", target_version=1,
        workflow_version="2", idempotency_key="rollback-version-key-01"))
    assert result.verified and result.version == "1" and result.releaseState == "OFFLINE"
    assert ds.calls == ["switchProcessDefinitionVersion"]
    with pytest.raises(ToolError, match="不同于当前"):
        asyncio.run(server.dolphinscheduler_rollback_workflow_version(
            project_code="12", definition_code="44", workflow_name="demo", target_version=1,
            workflow_version="1", idempotency_key="rollback-version-key-02"))


def test_start_and_backfill_require_offline_gate_and_trigger_readback(ds):
    parent(ds)
    ds.docs["44"]["processDefinition"]["releaseState"] = "ONLINE"
    started = call("start_workflow", definition_code="44", worker_group="default", tenant_code="default")
    assert started.accepted and started.verified and started.triggerCode == "77"
    assert started.instanceIds == ["9001"]
    assert ds.calls[-1] == "startProcessInstance"
    ds.instances.clear()
    with pytest.raises(ToolError, match="有序且不超过 30 天"):
        call("backfill_workflow", definition_code="44", start_time="2026-01-01 00:00:00",
             end_time="2026-02-01 00:00:01")
    backfill = call("backfill_workflow", definition_code="44", start_time="2026-01-01 00:00:00",
                    end_time="2026-01-02 00:00:00")
    assert backfill.backfill and backfill.instanceIds == ["9001"]


def test_instance_action_is_state_checked_and_verified(ds):
    parent(ds)
    ds.instances["9001"] = {"id": 9001, "processDefinitionCode": 44,
                             "state": "RUNNING_EXECUTION", "projectCode": 12}
    paused = call("instance_action", definition_code="44", instance_id="9001", action="pause")
    assert paused.accepted and paused.transitionConfirmed and paused.stateAfter == "PAUSE"
    with pytest.raises(ToolError, match="不兼容"):
        call("instance_action", definition_code="44", instance_id="9001", action="pause")
    assert ds.calls == ["execute_1"]


def test_clone_workflow_preserves_supported_nodes_and_layout(ds):
    ds.docs["33"] = {
        "processDefinition": dict(id=6, code=33, projectCode=12, name="source", version=4,
                                   releaseState="ONLINE", description="source flow", globalParams="[]",
                                   timeout=0, executionType="PARALLEL", locations=json.dumps([
                                       dict(taskCode=11, x=100, y=200), dict(taskCode=12, x=600, y=200)])),
        "taskDefinitionList": [
            dict(code=11, name="sql", taskType="SQL", description="SQL node", workerGroup="default",
                 environmentCode=123, failRetryTimes=3, failRetryInterval=4, flag="YES", isCache="NO",
                 taskPriority="MEDIUM", taskExecuteType="BATCH", timeoutFlag="CLOSE",
                 timeoutNotifyStrategy="WARN", timeout=0, delayTime=0, taskGroupId=0, taskGroupPriority=0,
                 cpuQuota=-1, memoryMax=-1, resourceIds=None,
                 taskParams=dict(type="STARROCKS", datasource=34, sqlType="1", sql="INSERT INTO t SELECT 1",
                                 localParams=[], preStatements=[], postStatements=[], resourceList=[], displayRows=10)),
            dict(code=12, name="shell", taskType="SHELL", description="shell node", workerGroup="default",
                 environmentCode=-1, failRetryTimes=0, failRetryInterval=1, flag="YES", isCache="NO",
                 taskPriority="MEDIUM", taskExecuteType="BATCH", timeoutFlag="CLOSE",
                 timeoutNotifyStrategy="WARN", timeout=0, delayTime=0, taskGroupId=0, taskGroupPriority=0,
                 cpuQuota=-1, memoryMax=-1, resourceIds=None,
                 taskParams=dict(rawScript="echo safe", localParams=[], resourceList=[])),
        ],
        "processTaskRelationList": [
            dict(preTaskCode=0, preTaskVersion=0, postTaskCode=11, postTaskVersion=1,
                 processDefinitionVersion=4, conditionType="NONE", conditionParams={}),
            dict(preTaskCode=11, preTaskVersion=1, postTaskCode=12, postTaskVersion=1,
                 processDefinitionVersion=4, conditionType="NONE", conditionParams={}),
        ],
    }
    result = asyncio.run(server.dolphinscheduler_clone_workflow_offline(
        project_code="12", source_definition_code="33", workflow_name="demo-copy",
        idempotency_key="clone-source-workflow-01"))
    assert result.verified and result.releaseState == "OFFLINE" and result.sourceVersion == "4"
    clone = ds.docs[result.definitionCode]
    assert [task["name"] for task in clone["taskDefinitionList"]] == ["sql", "shell"]
    assert [location["x"] for location in json.loads(clone["processDefinition"]["locations"])] == [100, 600]
    assert clone["taskDefinitionList"][0]["taskParams"]["sql"] == "INSERT INTO t SELECT 1"


def test_clone_refuses_unverified_task_types_and_resource_references(ds):
    ds.docs["33"] = {
        "processDefinition": dict(id=6, code=33, projectCode=12, name="source", version=1,
                                   releaseState="OFFLINE", globalParams="[]", locations="[]"),
        "taskDefinitionList": [dict(code=11, name="switch", taskType="SWITCH", taskParams={})],
        "processTaskRelationList": [],
    }
    with pytest.raises(ToolError, match="未适配"):
        asyncio.run(server.dolphinscheduler_clone_workflow_offline(
            project_code="12", source_definition_code="33", workflow_name="demo-copy",
            idempotency_key="clone-unsupported-type-01"))
    assert not ds.calls

    source = ds.docs["33"]
    source["taskDefinitionList"] = [dict(code=11, name="sql", taskType="SQL", description="", workerGroup="default",
        environmentCode=-1, failRetryTimes=0, failRetryInterval=1, flag="YES", isCache="NO", taskPriority="MEDIUM",
        taskExecuteType="BATCH", timeoutFlag="CLOSE", timeoutNotifyStrategy="WARN", timeout=0, delayTime=0,
        taskGroupId=0, taskGroupPriority=0, cpuQuota=-1, memoryMax=-1, resourceIds=None,
        taskParams=dict(type="STARROCKS", datasource=34, sqlType="1", sql="SELECT 1", localParams=[],
                        preStatements=[], postStatements=[], resourceList=[1], displayRows=10))]
    source["processDefinition"]["locations"] = json.dumps([dict(taskCode=11, x=0, y=0)])
    source["processTaskRelationList"] = [dict(preTaskCode=0, preTaskVersion=0, postTaskCode=11,
                                                postTaskVersion=1, conditionType="NONE", conditionParams={})]
    with pytest.raises(ToolError, match="资源引用"):
        asyncio.run(server.dolphinscheduler_clone_workflow_offline(
            project_code="12", source_definition_code="33", workflow_name="demo-copy",
            idempotency_key="clone-resources-00001"))
    assert not ds.calls
