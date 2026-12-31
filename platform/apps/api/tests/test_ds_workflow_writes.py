import asyncio
import json
from copy import deepcopy
from hashlib import sha256
from typing import Any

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
        self.task_detail_50043 = False
        self.start_fields = []
        self.submitted_sql = []

    async def check_deployment_contract(self, operation, fields):
        assert operation in {"updateTaskDefinition_1", "genTaskCodeList", "createProcessDefinition", "updateProcessDefinition",
                             "deleteProcessDefinitionByCode", "releaseProcessDefinition", "switchProcessDefinitionVersion",
                             "startProcessInstance", "execute_1"}

    async def get_task_definition(self, project, code):
        if self.task_detail_50043:
            raise DSClientError("business_error", "DS API 返回业务错误码 50043")
        assert code == "101"
        task = dict(self.docs["44"]["taskDefinitionList"][0])
        if not str(task.get("code", "")).startswith("101"):
            return {"data": task}
        return {"data": dict(task, projectCode=12, taskParams=json.dumps(task["taskParams"], ensure_ascii=False))}

    async def get_workflow_tasks(self, project, definition):
        assert definition == "44"
        rows = deepcopy(self.docs["44"]["taskDefinitionList"])
        return {"data": [dict(row, projectCode=int(project)) for row in rows]}

    async def list_projects(self, page, size):
        return {"data": {"total": 1, "totalList": [dict(code=12)]}}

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
        rows = json.loads(fields.get('taskDefinitionJson', '[]'))
        if 'taskDefinitionJsonObj' in fields:
            rows.append(json.loads(fields['taskDefinitionJsonObj']))
        for row in rows:
            if row.get('taskType') == 'SQL':
                self.submitted_sql.append(json.loads(row['taskParams']))
        if operation == "genTaskCodeList":
            reserved = set()
            for doc in self.docs.values():
                reserved.update(str(t.get("code")) for t in doc.get("taskDefinitionList", []))
            start = 101
            codes = []
            while len(codes) < fields["genNum"]:
                if str(start) not in reserved:
                    codes.append(start)
                start += 1
            return {"data": codes}
        if operation == "startProcessInstance":
            self.start_fields.append(deepcopy(fields))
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
            assert target.isdecimal() and set(fields) == {"taskDefinitionJsonObj"}
            task = json.loads(fields["taskDefinitionJsonObj"])
            assert task["version"] == 1 and task["taskType"] in {
                "SUB_PROCESS", "SHELL", "SPARK", "SWITCH", "DEPENDENT", "SQL"}
            task["version"] += 1
            task["resourceIds"] = self.updated_resources
            task["taskParams"] = json.loads(task["taskParams"])
            doc = self.docs["44"]
            idx = next(i for i, t in enumerate(doc["taskDefinitionList"]) if str(t["code"]) == target)
            doc["taskDefinitionList"][idx] = task
            doc["processDefinition"]["version"] += 1
            for rel in doc["processTaskRelationList"]:
                rel["processDefinitionVersion"] = 2
                if str(rel.get("postTaskCode")) == target:
                    rel["postTaskVersion"] = 2
                if str(rel.get("preTaskCode")) == target:
                    rel["preTaskVersion"] = 2
            return {"data": 101}
        code = target or ("44" if fields["name"] == "demo" else "77")
        incoming = json.loads(fields["taskDefinitionJson"])
        edges = json.loads(fields["taskRelationJson"])
        existing = self.docs.get(code, {}).get("taskDefinitionList", [])
        tasks_by_code = {str(t.get("code")): deepcopy(t) for t in existing}
        for t in incoming:
            # DS 3.2 transformTask dereferences getIsCache().getCode().
            assert t.get("isCache") == "NO"
            assert t["taskExecuteType"] == "BATCH"
            t["taskParams"] = json.loads(t["taskParams"])
            old = tasks_by_code.get(str(t.get("code")))
            if old is None:
                t["version"] = 1
            elif (old.get("taskParams") != t.get("taskParams")
                  or old.get("description") != t.get("description")
                  or old.get("name") != t.get("name")
                  or old.get("taskType") != t.get("taskType")):
                t["version"] = int(old.get("version", 0)) + 1
            else:
                t["version"] = old.get("version", 1)
            tasks_by_code[str(t.get("code"))] = t
        ordered = incoming
        assert {str(t["code"]) for t in ordered} == {str(edge["postTaskCode"]) for edge in edges}
        for edge in edges:
            assert edge["conditionType"] == "NONE"
            edge["processDefinitionVersion"] = 2 if code in self.docs else 1
            post = next((t for t in ordered if str(t.get("code")) == str(edge.get("postTaskCode"))), None)
            pre = next((t for t in ordered if str(t.get("code")) == str(edge.get("preTaskCode"))), None)
            edge["postTaskVersion"] = post["version"] if post else 1
            edge["preTaskVersion"] = pre["version"] if pre and edge.get("preTaskCode") else 0
        root = {k: v for k, v in fields.items() if k not in {"taskDefinitionJson", "taskRelationJson"}}
        root.update(id=5, projectCode=project, code=int(code), version=2 if target else 1,
                    releaseState="OFFLINE")
        self.docs[code] = dict(processDefinition=root, taskDefinitionList=ordered, processTaskRelationList=edges)
        return {"data": root}


@pytest.fixture
def ds(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    server.Base.metadata.create_all(engine)
    monkeypatch.setattr(server, "SessionLocal", sessionmaker(bind=engine, expire_on_commit=False))
    monkeypatch.setattr(server, "_record_tool_audit", lambda *_: None)
    fake = FakeDS()
    monkeypatch.setattr(server, "_client", lambda: fake)
    policy = PolicySettings()
    monkeypatch.setattr(PolicySettings, "from_environment", classmethod(lambda cls: policy))
    yield fake
    engine.dispose()


def call(op, **extra):
    return asyncio.run(getattr(server, "dolphinscheduler_" + op)(
        project_code="12", workflow_name="demo", idempotency_key="deployment-test-" + op, **extra))


def test_offline_preserves_schedule_and_blocks_unsafe_states(ds):
    call("create_workflow_offline", steps=[dict(id="a", name="task", dependencies=[], command="true")])
    call("release_workflow", definition_code="44")
    ds.calls.clear()
    ds.schedule["44"] = dict(id=8, processDefinitionCode=44, releaseState="ONLINE")
    args = dict(definition_code="44", workflow_version="1")
    with pytest.raises(ToolError, match="调度"):
        call("offline_workflow", **args)
    ds.schedule["44"]["releaseState"] = "OFFLINE"
    with pytest.raises(ToolError, match="版本"):
        call("offline_workflow", definition_code="44", workflow_version="2")
    ds.instances["11"] = dict(id=11, processDefinitionCode=44, state="READY_PAUSE")
    with pytest.raises(ToolError, match="活动实例"):
        call("offline_workflow", **args)
    ds.instances["11"]["state"] = "PAUSE"
    with pytest.raises(ToolError, match="活动实例"):
        call("offline_workflow", **args)
    assert ds.calls == []
    ds.instances.clear()
    for _ in range(2):
        result = call("offline_workflow", **args)
        assert result.verified and result.releaseState == "OFFLINE"
    assert ds.calls == ["releaseProcessDefinition"]
    assert ds.schedule["44"]["releaseState"] == "OFFLINE"


def test_offline_pinned_pause_checks_instance_tasks_without_local_allowlists(ds, monkeypatch):
    call("create_workflow_offline", steps=[dict(id="a", name="task", dependencies=[], command="true")])
    call("release_workflow", definition_code="44")
    ds.calls.clear()
    ds.instances["11"] = dict(id=11, processDefinitionCode=44, state="PAUSE", runTimes=1)
    args = dict(definition_code="44", workflow_version="1", paused_instance_id="11")
    tasks = [dict(id=55, state="RUNNING_EXECUTION", processInstanceId=11)]

    async def list_tasks(project, code, instance):
        assert (project, code, instance) == ("12", "44", "11")
        return {"data": {"taskList": tasks}}

    monkeypatch.setattr(ds, "list_instance_tasks", list_tasks, raising=False)
    with pytest.raises(ToolError, match="任务"):
        call("offline_workflow", **args)
    tasks[0]["state"] = "PAUSE"
    assert call("offline_workflow", **args).releaseState == "OFFLINE"
    assert ds.calls == ["releaseProcessDefinition"]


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


def test_release_new_workflow_requires_verified_creation(ds):
    call("create_workflow_offline", steps=[dict(id="a", name="task", dependencies=[], command="true")])
    with pytest.raises(ToolError, match="验收的同项目工作流创建作业"):
        call("release_workflow", definition_code="44", creation_key="unrelated")
    assert call("release_workflow", definition_code="44",
                creation_key="deployment-test-create_workflow_offline").releaseState == "ONLINE"


def test_create_subprocess_and_missing_target(ds):
    steps = [dict(id="s", name="sub", dependencies=[], task_type="SUB_PROCESS",
                  task_params={"processDefinitionCode": 22})]
    with pytest.raises(ToolError, match="目标工作流"):
        call("create_workflow_offline", steps=steps)
    assert not ds.calls
    ds.docs["22"] = {"processDefinition": dict(name="child", code=22, projectCode=12, releaseState="ONLINE"),
                     "taskDefinitionList": [dict(code=201, taskType="SQL")]}
    assert call("create_workflow_offline", steps=steps).verified


def parent(ds):
    ds.docs["22"] = {"processDefinition": dict(name="child", code=22, projectCode=12, releaseState="ONLINE"),
                     "taskDefinitionList": [dict(code=201, taskType="SQL")]}
    ds.docs["44"] = dict(
        processDefinition=dict(id=5, code=44, projectCode=12, name="demo", version=1,
                               releaseState="OFFLINE", locations="[]", globalParams="[]",
                               description="", timeout=0, executionType="PARALLEL"),
        taskDefinitionList=[dict(code=101, version=1, name="sub", taskType="SUB_PROCESS",
                                 taskParams={"processDefinitionCode": 33}, taskExecuteType="BATCH", isCache="NO",
                                 projectCode=12, workerGroup="default", environmentCode=-1, timeoutFlag="CLOSE",
                                 timeoutNotifyStrategy="WARN", timeout=0, delayTime=0, failRetryTimes=0,
                                 failRetryInterval=0, flag="YES", taskPriority="MEDIUM", taskGroupId=0,
                                 taskGroupPriority=0, cpuQuota=-1, memoryMax=-1, description="")],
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


def test_pin_subprocess_to_existing_workflow_version(ds):
    parent(ds)
    ds.docs["22"]["processDefinition"].update(version=2, releaseState="ONLINE")
    ds.docs["44"]["taskDefinitionList"][0]["taskParams"] = {"processDefinitionCode": 22}
    result = call("update_workflow_offline", definition_code="44", workflow_version="1",
                  task_updates=[dict(task_code="101", task_type="SUB_PROCESS",
                                     patch={"processDefinitionVersion": 2})])
    params = ds.docs["44"]["taskDefinitionList"][0]["taskParams"]
    assert result.verified and result.version == "2"
    assert params == {"processDefinitionCode": 22, "processDefinitionVersion": 2}
    assert ds.calls == ["updateTaskDefinition_1"]


def test_subprocess_version_update_rejects_missing_target_version_before_write(ds):
    parent(ds)
    ds.docs["22"]["processDefinition"].update(version=3, releaseState="ONLINE")
    ds.docs["44"]["taskDefinitionList"][0]["taskParams"] = {"processDefinitionCode": 22}
    with pytest.raises(ToolError, match="目标版本不在完整版本历史"):
        call("update_workflow_offline", definition_code="44", workflow_version="1",
             task_updates=[dict(task_code="101", task_type="SUB_PROCESS",
                                patch={"processDefinitionVersion": 3})])
    assert ds.calls == []


def test_shell_update_uses_workflow_tasks_when_task_detail_returns_50043(ds):
    call("create_workflow_offline", steps=[dict(id="s", name="parse", dependencies=[], command="old-script")])
    ds.task_detail_50043 = True
    ds.calls.clear()
    updated = call("update_workflow_offline", definition_code="44", workflow_version="1",
                   task_updates=[dict(task_code="101", task_type="SHELL", patch={"rawScript": "new-script"})])
    assert updated.verified and updated.version == "2" and updated.updatedTaskCodes == ["101"]
    assert ds.calls == ["updateTaskDefinition_1"]
    task = ds.docs["44"]["taskDefinitionList"][0]
    assert task["version"] == 2 and task["taskParams"]["rawScript"] == "new-script"


def test_recreate_task_code_replaces_broken_shell_node_without_touching_others(ds):
    call("create_workflow_offline", steps=[
        dict(id="parse", name="parse", dependencies=[], command="old-script",
             description="parse"),
        dict(id="check", name="check", dependencies=["parse"], command="check-script")])
    old_code = str(ds.docs["44"]["taskDefinitionList"][0]["code"])
    ds.task_detail_50043 = True
    ds.schedule["44"] = dict(id=7, processDefinitionCode=44, releaseState="OFFLINE")
    ds.calls.clear()
    updated = call("update_workflow_offline", definition_code="44", workflow_version="1",
                   task_updates=[dict(task_code=old_code, task_type="SHELL", recreate_task_code=True,
                                      patch={"rawScript": "new-script"})],
                   paused_instance_id="")
    assert updated.verified and updated.version == "2"
    assert updated.updatedTaskCodes != [old_code]
    assert ds.calls == ["genTaskCodeList", "updateProcessDefinition"]
    doc = ds.docs["44"]
    codes = sorted(str(t["code"]) for t in doc["taskDefinitionList"])
    assert old_code not in codes and len(codes) == 2
    new_code = updated.updatedTaskCodes[0]
    new_task = next(t for t in doc["taskDefinitionList"] if str(t["code"]) == new_code)
    assert new_task["taskParams"]["rawScript"] == "new-script"
    other = next(t for t in doc["taskDefinitionList"] if str(t["code"]) != new_code)
    assert other["taskParams"]["rawScript"] == "check-script"
    assert doc["processDefinition"]["version"] == 2
    locations = json.loads(doc["processDefinition"]["locations"])
    assert {str(x["taskCode"]) for x in locations} == set(codes)
    assert any(str(edge["preTaskCode"]) == new_code and str(edge["postTaskCode"]) == str(other["code"])
               for edge in doc["processTaskRelationList"])


def test_spark_main_args_update_uses_single_task_endpoint_and_preserves_other_params(ds):
    parent(ds)
    original_params = {
        "mainClass": "com.zgg.sync.SyncApplication",
        "deployMode": "cluster",
        "mainArgs": "--starrocks-pass unsafe)secret",
        "mainJar": {"resourceName": "hdfs:///sync.jar"},
        "driverCores": 4,
        "driverMemory": "8G",
        "numExecutors": 32,
        "executorCores": 4,
        "executorMemory": "12G",
        "appName": "data_legal_event_sync",
        "programType": "JAVA",
        "resourceList": [],
        "sqlExecutionType": "SCRIPT",
        "localParams": [],
        "futurePluginField": {"preserve": True},
    }
    ds.docs["44"]["taskDefinitionList"][0].update(taskType="SPARK", taskParams=original_params)
    ds.calls.clear()

    safe_args = (
        "--config-uri ${sync_config_uri} --connection-config-uri ${connection_config_uri} "
        "--sync-scope ${sync_scope} --batch-date=${batch_date} --app-number=${app_number} "
        "--stage ${stage} --limit ${limit} --run-id ${system.workflow.instance.id}"
    )
    updated = call("update_workflow_offline", definition_code="44", workflow_version="1",
                   task_updates=[dict(task_code="101", task_type="SPARK", patch={"mainArgs": safe_args})])

    task = ds.docs["44"]["taskDefinitionList"][0]
    assert updated.verified and updated.version == "2" and updated.updatedTaskCodes == ["101"]
    assert ds.calls == ["updateTaskDefinition_1"]
    assert task["taskParams"]["mainArgs"] == safe_args
    for key, value in original_params.items():
        if key != "mainArgs":
            assert task["taskParams"][key] == value


def test_spark_contract_rejects_invalid_required_parameter_types(ds):
    from app.ds.deployment import validate_task_params

    with pytest.raises(ToolError, match="应为 string"):
        validate_task_params("SPARK", {"mainClass": "Main", "deployMode": "cluster", "mainArgs": 7})


def test_spark_update_rejects_unreviewed_patch_before_write(ds):
    parent(ds)
    ds.docs["44"]["taskDefinitionList"][0].update(
        taskType="SPARK", taskParams={"mainClass": "Main", "deployMode": "cluster", "mainArgs": "old"})
    with pytest.raises(ToolError, match="包含未允许字段"):
        call("update_workflow_offline", definition_code="44", workflow_version="1",
             task_updates=[dict(task_code="101", task_type="SPARK", patch={"deployMode": "client"})])
    assert not ds.calls


def test_shell_update_uses_single_task_endpoint_and_verifies_readback(ds):
    call("create_workflow_offline", steps=[dict(id="s", name="parse", dependencies=[], command="old-script")])
    ds.calls.clear()
    updated = call("update_workflow_offline", definition_code="44", workflow_version="1",
                   task_updates=[dict(task_code="101", task_type="SHELL", patch={"rawScript": "new-script"})])
    assert updated.verified and updated.version == "2" and updated.updatedTaskCodes == ["101"]
    assert ds.calls == ["updateTaskDefinition_1"]
    task = ds.docs["44"]["taskDefinitionList"][0]
    assert task["version"] == 2 and task["taskParams"]["rawScript"] == "new-script"
    assert task["taskParams"]["localParams"] == [] and task["taskParams"]["resourceList"] == []
    assert ds.docs["44"]["processDefinition"]["version"] == 2


@pytest.mark.parametrize("new_code", ["102", "999"])
def test_switch_only_repairs_dangling_targets(ds, new_code):
    parent(ds)
    doc = ds.docs["44"]
    node = doc["taskDefinitionList"][0]
    node.update(taskType="SWITCH", taskParams={"localParams": [], "switchResult": {
        "nextNode": [103], "dependTaskList": [{"condition": "x == 0", "nextNode": ["777"]}]}})
    for code in (102, 103):
        doc["taskDefinitionList"].append(dict(node, code=code, taskType="SHELL",
                                              taskParams={"rawScript": "true"}))
        doc["processTaskRelationList"].append(dict(preTaskCode=101, preTaskVersion=1,
            postTaskCode=code, postTaskVersion=1, conditionType="NONE", conditionParams={}))
    args = dict(definition_code="44", workflow_version="1", task_updates=[dict(
        task_code="101", task_type="SWITCH", patch={"remapTargets": {"777": new_code}})])
    if new_code == "999":
        with pytest.raises(ToolError, match="SWITCH"):
            call("update_workflow_offline", **args)
        assert not ds.calls
        return
    assert call("update_workflow_offline", **args).verified
    switch = doc["taskDefinitionList"][0]["taskParams"]["switchResult"]
    assert switch == {"nextNode": [103], "dependTaskList": [{"condition": "x == 0", "nextNode": ["102"]}]}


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
    ds.docs["22"]["taskDefinitionList"] = [dict(code=201, taskType="SUB_PROCESS", taskParams={"processDefinitionCode": 44})]
    with pytest.raises(ToolError, match="引用"):
        call("delete_workflow_offline", definition_code="44")
    assert not ds.calls
    ds.docs["22"]["taskDefinitionList"] = [dict(code=201, taskType="SQL")]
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
    from app.models import ToolCall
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


def test_start_waits_for_trigger_without_second_submission(ds, monkeypatch):
    parent(ds)
    ds.docs["44"]["processDefinition"]["releaseState"] = "ONLINE"
    lookup = ds.list_instances_by_trigger
    reads = []

    async def delayed(project, trigger):
        reads.append(trigger)
        if len(reads) == 1:
            return {"data": []}
        return await lookup(project, trigger)

    monkeypatch.setattr(ds, "list_instances_by_trigger", delayed)
    result = call("start_workflow", definition_code="44")
    assert result.instanceIds == ["9001"] and result.verified
    assert reads == ["77", "77"]
    assert ds.calls == ["startProcessInstance"]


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


def task_only_workflow(ds):
    parent(ds)
    doc = ds.docs["44"]
    doc["processDefinition"]["releaseState"] = "ONLINE"
    doc["processDefinition"]["globalParams"] = json.dumps([
        {"prop": "run_date", "value": "$[yyyyMMdd]", "direct": "IN", "type": "VARCHAR"}
    ])
    task = doc["taskDefinitionList"][0]
    task.update(taskType="SQL", taskParams={"type": "STARROCKS", "datasource": 34,
               "sqlType": "1", "sql": "INSERT INTO dws SELECT 1", "localParams": [],
               "preStatements": [], "postStatements": [], "resourceList": [], "displayRows": 10})


def two_node_workflow(ds):
    task_only_workflow(ds)
    doc = ds.docs["44"]
    dws = deepcopy(doc["taskDefinitionList"][0])
    hive = deepcopy(dws)
    hive.update(code=100, name="hive-sync")
    dws.update(code=101, name="dws")
    doc["taskDefinitionList"] = [hive, dws]
    doc["processTaskRelationList"] = [
        dict(preTaskCode=0, preTaskVersion=0, postTaskCode=100, postTaskVersion=1,
             conditionType="NONE", conditionParams={}),
        dict(preTaskCode=100, preTaskVersion=1, postTaskCode=101, postTaskVersion=1,
             conditionType="NONE", conditionParams={}),
    ]


def test_full_workflow_start_uses_empty_run_date_and_keeps_hive_in_dag(ds):
    two_node_workflow(ds)
    result = call("start_workflow", definition_code="44", execution_mode="FULL")
    fields = ds.start_fields[-1]
    assert result.accepted and result.verified and result.executionMode == "FULL"
    assert "startNodeList" not in fields and "taskDependType" not in fields
    assert json.loads(fields["startParams"]) == {"run_date": ""}
    assert [task["name"] for task in ds.docs["44"]["taskDefinitionList"]] == ["hive-sync", "dws"]


def test_incremental_workflow_start_uses_default_or_explicit_date(ds):
    two_node_workflow(ds)
    implicit = call("start_workflow", definition_code="44", execution_mode="INCREMENTAL")
    assert implicit.executionMode == "INCREMENTAL"
    assert "startParams" not in ds.start_fields[-1]
    ds.instances.clear()
    explicit = asyncio.run(server.dolphinscheduler_start_workflow(
        project_code="12", definition_code="44", workflow_name="demo",
        idempotency_key="workflow-incremental-20261229", execution_mode="INCREMENTAL",
        run_date="20261229"))
    assert explicit.executionMode == "INCREMENTAL"
    assert json.loads(ds.start_fields[-1]["startParams"]) == {"run_date": "20261229"}
    assert "startNodeList" not in ds.start_fields[-1]


def test_task_only_full_start_uses_empty_run_date_and_does_not_start_upstream(ds):
    task_only_workflow(ds)
    result = call("start_workflow_task", definition_code="44", task_code="101", execution_mode="FULL")
    fields = ds.start_fields[-1]
    assert result.accepted and result.verified and result.executionMode == "FULL"
    assert result.startTaskCode == "101" and result.instanceIds == ["9001"]
    assert fields["startNodeList"] == "101" and fields["taskDependType"] == "TASK_POST"
    assert json.loads(fields["startParams"]) == {"run_date": ""}
    assert "24146480790784" not in str(fields)


def test_task_only_incremental_start_uses_default_or_explicit_run_date(ds):
    task_only_workflow(ds)
    implicit = call("start_workflow_task", definition_code="44", task_code="101")
    assert implicit.executionMode == "INCREMENTAL"
    assert "startParams" not in ds.start_fields[-1]
    ds.instances.clear()
    explicit = asyncio.run(server.dolphinscheduler_start_workflow_task(
        project_code="12", definition_code="44", workflow_name="demo", task_code="101",
        idempotency_key="task-only-incremental-20261229", run_date="20261229"))
    assert explicit.executionMode == "INCREMENTAL"
    assert json.loads(ds.start_fields[-1]["startParams"]) == {"run_date": "20261229"}


def test_task_only_full_rejects_non_empty_date_and_non_leaf_nodes(ds):
    task_only_workflow(ds)
    with pytest.raises(ToolError, match="FULL 模式不接受 run_date"):
        call("start_workflow_task", definition_code="44", task_code="101", execution_mode="FULL",
             run_date="20261230")
    assert not ds.calls
    doc = ds.docs["44"]
    doc["taskDefinitionList"].append(dict(doc["taskDefinitionList"][0], code=102, name="downstream"))
    doc["processTaskRelationList"].append(dict(preTaskCode=101, preTaskVersion=1, postTaskCode=102,
                                                postTaskVersion=1, conditionType="NONE", conditionParams={}))
    with pytest.raises(ToolError, match="叶子节点"):
        call("start_workflow_task", definition_code="44", task_code="101", execution_mode="FULL")
    assert not ds.calls


@pytest.mark.parametrize("state", ["SUCCESS", "RUNNING_EXECUTION"])
def test_restart_with_upstream_outputs(ds, monkeypatch, state):
    call("create_workflow_offline", steps=[
        dict(id="s", name="source", dependencies=[], command="source"),
        dict(id="p", name="parse", dependencies=["s"], command="parse"),
        dict(id="w", name="write", dependencies=["p"], command="write")])
    doc = ds.docs["44"]
    doc["processDefinition"]["releaseState"] = "ONLINE"
    doc["taskDefinitionList"][0]["taskParams"]["localParams"] = [
        {"prop": "file_count", "direct": "OUT", "type": "VARCHAR"}]
    ds.instances["11"] = dict(id=11, state="PAUSE", processDefinitionCode=44, runTimes=1)
    async def tasks(project, code, instance):
        return {"data": {"taskList": [
            dict(id=1, processInstanceId=11, name="source", taskType="SHELL", state=state,
                 varPool=json.dumps([{"prop": "file_count", "value": "17"}])),
            dict(id=2, processInstanceId=11, name="parse", taskType="SHELL", state="SUCCESS"),
            dict(id=3, processInstanceId=11, name="write", taskType="SHELL", state="PAUSE")]}}
    monkeypatch.setattr(ds, "list_instance_tasks", tasks, raising=False)
    original = ds.deploy_operation
    async def submit(op, project, target, fields):
        assert fields["taskDependType"] == "TASK_POST" and fields["startNodeList"] == "102"
        assert json.loads(fields["startParams"]) == {"file_count": "17"}
        return await original(op, project, target, fields)
    ds.deploy_operation = submit
    ds.calls.clear()
    args = dict(definition_code="44", workflow_version="1", paused_instance_id="11",
                start_task_code="102", replay_outputs={"file_count": "1"})
    if state == "SUCCESS":
        preview = call("start_workflow", preview_only=True, **args)
        assert not preview.accepted and not ds.calls
        assert call("start_workflow", expected_replay_digest=preview.replayDigest, **args).verified
        assert ds.calls == ["startProcessInstance"]
    else:
        with pytest.raises(ToolError, match="任务"):
            call("start_workflow", **args)
        assert not ds.calls


def test_instance_action_is_state_checked_and_verified(ds):
    parent(ds)
    ds.instances["9001"] = {"id": 9001, "processDefinitionCode": 44,
                             "state": "RUNNING_EXECUTION", "projectCode": 12}
    paused = call("instance_action", definition_code="44", instance_id="9001", action="pause")
    assert paused.accepted and paused.transitionConfirmed and paused.stateAfter == "PAUSE"
    with pytest.raises(ToolError, match="不兼容"):
        call("instance_action", definition_code="44", instance_id="9001", action="pause")
    with pytest.raises(ToolError, match="不兼容"):
        call("instance_action", definition_code="44", instance_id="9001", action="stop")
    ds.instances["9001"]["state"] = "READY_PAUSE"
    stopped = asyncio.run(server.dolphinscheduler_instance_action(
        project_code="12", definition_code="44", workflow_name="demo", instance_id="9001",
        action="stop", idempotency_key="instance-action-stop-key-01"))
    assert stopped.accepted and stopped.transitionConfirmed and stopped.stateAfter == "STOP"
    assert ds.calls == ["execute_1", "execute_1"]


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


def pinned_step(version=2):
    return dict(id='s', name='sub', dependencies=[], task_type='SUB_PROCESS',
                task_params={'processDefinitionCode': 22, 'processDefinitionVersion': version})


@pytest.mark.parametrize('state,version', [('OFFLINE', 2), ('ONLINE', 1), ('ONLINE', True)])
def test_creation_rejects_wrong_pin_before_allocating_codes(ds, state, version):
    ds.docs['22'] = {'processDefinition': dict(code=22, projectCode=12, version=version, releaseState=state)}
    with pytest.raises(ToolError, match='ONLINE'):
        call('create_workflow_offline', steps=[pinned_step()])
    assert not ds.calls


@pytest.mark.parametrize('row', [{'code': 22, 'projectCode': 13, 'version': 2}, {'code': 23, 'version': 2},
                                 {'version': 2}])
def test_creation_rejects_wrong_version_history_identity(ds, row):
    ds.docs['22'] = {'processDefinition': dict(code=22, projectCode=12, version=2, releaseState='ONLINE')}

    async def versions(*args):
        return {'data': {'total': 1, 'totalList': [row]}}

    ds.list_workflow_versions = versions
    with pytest.raises(ToolError, match='历史身份'):
        call('create_workflow_offline', steps=[pinned_step()])
    assert not ds.calls


def test_pinned_creation_and_readback(ds):
    ds.docs['22'] = {'processDefinition': dict(code=22, name='child', projectCode=12, version=2, releaseState='ONLINE'),
                     'taskDefinitionList': [dict(code=201, taskType='SQL')]}
    assert call('create_workflow_offline', steps=[pinned_step()]).verified
    assert ds.docs['44']['taskDefinitionList'][0]['taskParams'] == pinned_step()['task_params']


@pytest.mark.parametrize('replace', [False, True])
def test_switch_target_needs_explicit_repin_even_if_same_version_exists(ds, replace):
    parent(ds)
    ds.docs['22']['processDefinition'].update(version=2, releaseState='ONLINE')
    ds.docs['44']['taskDefinitionList'][0]['taskParams']['processDefinitionVersion'] = 2
    with pytest.raises(ToolError, match='显式指定'):
        call('update_workflow_offline', definition_code='44', workflow_version='1', task_updates=[
            dict(task_code='101', task_type='SUB_PROCESS', recreate_task_code=replace,
                 patch={'processDefinitionCode': 22})])
    assert not ds.calls


@pytest.mark.parametrize('replace', [False, True])
def test_target_and_version_can_change_together(ds, replace):
    parent(ds)
    ds.task_detail_50043 = True
    ds.docs['22']['processDefinition'].update(version=2, releaseState='ONLINE')
    ds.docs['44']['processDefinition']['locations'] = '[{"taskCode":101,"x":100,"y":100}]'
    ds.docs['44']['taskDefinitionList'][0]['taskParams']['processDefinitionVersion'] = 7
    result = call('update_workflow_offline', definition_code='44', workflow_version='1', task_updates=[
        dict(task_code='101', task_type='SUB_PROCESS', recreate_task_code=replace, patch=pinned_step()['task_params'])])
    assert result.verified
    assert ds.docs['44']['taskDefinitionList'][0]['taskParams'] == pinned_step()['task_params']
    assert ds.calls == (['genTaskCodeList', 'updateProcessDefinition'] if replace else ['updateTaskDefinition_1'])


@pytest.mark.parametrize('replace', [False, True])
def test_recheck_pinned_target_before_dispatch(ds, replace):
    parent(ds)
    child = ds.docs['22']['processDefinition']
    child.update(version=2, releaseState='ONLINE')
    ds.docs['44']['processDefinition']['locations'] = '[{"taskCode":101}]'
    check = ds.check_deployment_contract

    async def changed(op, fields):
        await check(op, fields)
        if op != 'genTaskCodeList':
            child['version'] = 3

    ds.check_deployment_contract = changed
    with pytest.raises(ToolError, match='ONLINE'):
        call('update_workflow_offline', definition_code='44', workflow_version='1', task_updates=[
            dict(task_code='101', task_type='SUB_PROCESS', recreate_task_code=replace, patch=pinned_step()['task_params'])])
    assert ds.calls == (['genTaskCodeList'] if replace else [])


def test_preview_validates_subprocess_pins_without_writing(ds):
    from app.ds.deployment import verify_subprocess_bindings
    parent(ds)
    ds.docs['22']['processDefinition'].update(version=2, releaseState='ONLINE')
    current = ds.docs['44']
    current['taskDefinitionList'][0]['taskParams']['processDefinitionVersion'] = 7
    proposed = deepcopy(current)
    task = proposed['taskDefinitionList'][0]
    task['taskParams'] = json.dumps({'processDefinitionCode': 22})
    with pytest.raises(ToolError, match='隐式解除'):
        asyncio.run(verify_subprocess_bindings(ds, '12', '44', current, proposed))
    task['taskParams'] = pinned_step(7)['task_params']
    with pytest.raises(ToolError, match='ONLINE'):
        asyncio.run(verify_subprocess_bindings(ds, '12', '44', current, proposed))
    task['taskParams'] = json.dumps(pinned_step()['task_params'])
    asyncio.run(verify_subprocess_bindings(ds, '12', '44', current, proposed))
    assert not ds.calls


def test_native_python_and_spark_create_offline(ds):
    steps = [dict(id='p', name='prepare', dependencies=[], task_type='PYTHON',
                  task_params={'rawScript': 'print(123)', 'resourceList': [], 'localParams': []}),
             dict(id='s', name='run', dependencies=['p'], task_type='SPARK',
                  task_params={'programType': 'JAVA', 'deployMode': 'cluster', 'mainClass': 'demo.Main',
                               'mainArgs': '', 'mainJar': {'resourceName': '/demo/main.jar'}, 'driverMemory': '2g'})]
    for _ in range(2):
        assert call('create_workflow_offline', steps=steps).releaseState == 'OFFLINE'
    assert ds.calls == ['genTaskCodeList', 'createProcessDefinition']
    assert [r['taskType'] for r in ds.docs['44']['taskDefinitionList']] == ['PYTHON', 'SPARK']


@pytest.mark.parametrize('patch', [{'mainJar': {}}, {'programType': 'SQL'}, {'driverCores': -1},
                                   {'driverMemory': 'bad'}, {'unreviewed': True}, {'mainClass': ''}])
def test_spark_contract_rejects_before_code_generation(ds, patch):
    params = {'programType': 'JAVA', 'deployMode': 'cluster', 'mainClass': 'demo.Main',
              'mainArgs': '', 'mainJar': {'resourceName': '/demo/main.jar'}, **patch}
    with pytest.raises(ToolError, match='SPARK'):
        call('create_workflow_offline', steps=[dict(id='s', name='spark', dependencies=[],
                                                    task_type='SPARK', task_params=params)])
    assert not ds.calls


def test_dependent_create_and_edit_checks_target(ds):
    ds.docs['22'] = {'processDefinition': {'projectCode': 12, 'code': 22, 'releaseState': 'ONLINE', 'name': 'other'},
                     'taskDefinitionList': [{'code': 9, 'taskType': 'SQL'}]}
    item = dict(projectCode=12, definitionCode=22, depTaskCode=9, cycle='day', dateValue='today')
    params = dict(relation='AND', dependTaskList=[dict(relation='AND', dependItemList=[item])])
    steps = [dict(id='d', task_type='DEPENDENT', name='dependency', dependencies=[], task_params={'dependence': params})]
    assert call('create_workflow_offline', steps=steps).verified
    stored = ds.docs['44']['taskDefinitionList'][0]['taskParams']
    assert json.loads(stored['dependence'])['dependTaskList'] == params['dependTaskList']
    item['dateValue'] = 'last1Days'
    assert call('update_workflow_offline', definition_code='44', workflow_version='1',
                task_updates=[dict(task_code='101', task_type='DEPENDENT', patch={'dependence': params})]).verified
    assert ds.calls[-1] == 'updateTaskDefinition_1'


def test_create_refuses_dependent_drift_before_dispatch(ds, monkeypatch):
    async def read(project, code):
        state = 'OFFLINE' if ds.calls else 'ONLINE'
        return {'data': {'processDefinition': dict(projectCode=12, code=22, releaseState=state),
                         'taskDefinitionList': [{'code': 9, 'taskType': 'SQL'}]}}
    monkeypatch.setattr(ds, 'get_workflow_definition', read)
    item = dict(projectCode=12, definitionCode=22, depTaskCode=9, cycle='day', dateValue='today')
    params = dict(relation='AND', dependTaskList=[dict(relation='AND', dependItemList=[item])])
    with pytest.raises(ToolError, match='未上线'):
        call('create_workflow_offline', steps=[dict(id='d', name='d', dependencies=[], task_type='DEPENDENT',
                                                   task_params={'dependence': params})])
    assert ds.calls == ['genTaskCodeList']


def test_switch_branch_edit_roundtrip(ds):
    params = dict(nextNode='b', dependTaskList=[dict(condition='${a} == 1', nextNode='a')])
    steps = [dict(id='s', name='switch', dependencies=[], task_type='SWITCH', task_params={'switchResult': params}),
             dict(id='a', name='yes', dependencies=['s'], command='true'),
             dict(id='b', name='no', dependencies=['s'], command='true')]
    assert call('create_workflow_offline', steps=steps).verified
    patch = dict(nextNode=[102], dependTaskList=[dict(condition='${a} == 2', nextNode=[103])])
    assert call('update_workflow_offline', definition_code='44', workflow_version='1',
                task_updates=[dict(task_code='101', task_type='SWITCH', patch={'switchResult': patch})]).verified
    stored = ds.docs['44']['taskDefinitionList'][0]['taskParams']
    assert json.loads(stored['switchResult']) == patch


def test_spark_resource_patch_preserves_jar(ds):
    parent(ds)
    jar = {'resourceName': '/demo/test.jar'}
    params = dict(mainClass='demo.Main', mainJar=jar, programType='JAVA', deployMode='cluster', mainArgs='')
    ds.docs['44']['taskDefinitionList'][0].update(taskType='SPARK', taskParams=params)
    patch = dict(driverCores=4, driverMemory='4G', numExecutors=5, executorCores=2, executorMemory='8g')
    assert call('update_workflow_offline', definition_code='44', workflow_version='1',
                task_updates=[dict(task_code='101', task_type='SPARK', patch=patch)]).verified
    assert ds.docs['44']['taskDefinitionList'][0]['taskParams'] == {**params, **patch}


def test_delete_rejects_dependent_reference(ds):
    call('create_workflow_offline', steps=[dict(id='a', name='task', dependencies=[], command='true')])
    ds.calls.clear()
    item = dict(projectCode=12, definitionCode=44, depTaskCode=0, cycle='day', dateValue='today')
    dependence = dict(relation='AND', dependTaskList=[dict(relation='OR', dependItemList=[item])])
    ds.docs['22'] = {'processDefinition': {'projectCode': 12, 'code': 22, 'name': 'other'},
                     'taskDefinitionList': [{'code': 9, 'taskType': 'DEPENDENT',
                                             'taskParams': {'dependence': json.dumps(dependence)}}]}
    with pytest.raises(ToolError, match='DEPENDENT 引用'):
        call('delete_workflow_offline', definition_code='44', workflow_version='1')
    assert not ds.calls


@pytest.mark.parametrize('issue', ['cycle', 'offline', 'version', 'history'])
def test_deep_subprocess_check_before_write(ds, issue):
    parent(ds)
    params = {'processDefinitionCode': 33}
    if issue in ('version', 'history'):
        params['processDefinitionVersion'] = 3
    ds.docs['22']['taskDefinitionList'] = [dict(code=201, taskType='SUB_PROCESS', taskParams=params)]
    ds.docs['33'] = dict(processDefinition=dict(code=33, projectCode=12, version=3 if issue == 'history' else 1,
                                                releaseState='OFFLINE' if issue == 'offline' else 'ONLINE'),
                         taskDefinitionList=[dict(code=301, taskType='SQL')])
    if issue == 'cycle':
        ds.docs['33']['taskDefinitionList'][0].update(taskType='SUB_PROCESS', taskParams={'processDefinitionCode': 22})
    with pytest.raises(ToolError, match={'cycle': '循环', 'offline': 'ONLINE', 'version': 'ONLINE', 'history': '版本历史'}[issue]):
        update()
    with pytest.raises(ToolError):
        call('create_workflow_offline', steps=[dict(id='child', name='child', dependencies=[], task_type='SUB_PROCESS',
                                                   task_params={'processDefinitionCode': 22})])
    assert not ds.calls


@pytest.mark.parametrize('issue', ['DEPENDENT', 'SUB_PROCESS', 'shared', 'partial', 'drift', 'denied'])
def test_delete_checks_all_visible_projects(ds, issue):
    parent(ds)
    original = ds.list_workflow_definitions
    scans = 0

    async def projects(page, size):
        nonlocal scans
        scans += 1
        return dict(data=dict(total=3 if issue == 'partial' else 2, totalList=[dict(code=12), dict(code=13)]))

    async def workflows(project, page, size):
        if project == '12':
            return await original(project, page, size)
        if issue == 'denied':
            raise DSClientError('permission_denied', 'private')
        return dict(data=dict(total=1, totalList=[dict(code=88, projectCode=13)]))

    read = ds.get_workflow_definition

    async def detail(project, code):
        if project == '12':
            return await read(project, code)
        task = dict(code=101 if issue == 'shared' else 900, taskType='SQL')
        if issue == 'DEPENDENT':
            item = dict(projectCode=12, definitionCode=44, depTaskCode=101, cycle='day', dateValue='today')
            dep = dict(relation='AND', dependTaskList=[dict(relation='AND', dependItemList=[item])])
            task.update(taskType='DEPENDENT', taskParams={'dependence': dep})
        if issue == 'SUB_PROCESS' or (issue == 'drift' and scans == 2):
            task.update(taskType='SUB_PROCESS', taskParams=dict(projectCode=12, processDefinitionCode=44))
        return dict(data=dict(processDefinition=dict(code=88, projectCode=13), taskDefinitionList=[task]))

    ds.list_projects, ds.list_workflow_definitions, ds.get_workflow_definition = projects, workflows, detail
    with pytest.raises(ToolError, match='引用|共享任务|分页不完整'):
        call('delete_workflow_offline', definition_code='44')
    assert not ds.calls
    assert scans == (2 if issue == 'drift' else 1)


SQL_ARRAY_FIELDS = ('localParams', 'resourceList', 'preStatements', 'postStatements')


def sql_step(**params: Any) -> dict[str, Any]:
    values = {'sql': ' SELECT "不公开" ', 'type': 'STARROCKS', 'datasource': 34, 'sqlType': '1'}
    return dict(id='sql', name='query', task_type='SQL', dependencies=[], task_params={**values, **params})


def test_sql_create_save_and_summary(ds: FakeDS) -> None:
    step = sql_step(localParams=None, resourceList=None)
    assert call('create_workflow_offline', steps=[step]).verified
    expected = {**step['task_params'], **{key: [] for key in SQL_ARRAY_FIELDS}}
    assert ds.submitted_sql == [expected]
    assert call('save_workflow_offline', definition_code='44', steps=[step]).verified
    task = ds.docs['44']['taskDefinitionList'][0]
    for as_text in (True, False):
        task['taskParams'] = json.dumps(expected) if as_text else expected
        result = asyncio.run(server.dolphinscheduler_get_workflow_summary('12', '44'))
        row = result.model_dump()['tasks'][0]
        assert row['missingSqlArrays'] == []
        values = [expected['sql'], '1', '34', 'STARROCKS']
        assert row['sqlInputSha256'] == sha256(json.dumps(values, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
        assert '不公开' not in result.model_dump_json()
        assert 'taskParams' not in row and 'configSha256' in row
    task['taskParams'] = dict(expected, localParams=None)
    del task['taskParams']['postStatements']
    summary = asyncio.run(server.dolphinscheduler_get_workflow_summary('12', '44'))
    assert summary.tasks[0].missingSqlArrays == ['localParams', 'postStatements']
    assert summary.tasks[0].sqlInputSha256 == row['sqlInputSha256']
    with pytest.raises(ToolError, match='回读不一致'):
        call('save_workflow_offline', definition_code='44', steps=[step])
    assert ds.calls == ['genTaskCodeList', 'createProcessDefinition']
    wire = asyncio.run(server.server.call_tool('dolphinscheduler_get_workflow_summary', {
        'project_code': '12', 'definition_code': '44'}))
    payload = json.loads(wire.content[0].text)
    assert '不公开' not in str(payload)
    assert payload['tasks'][0]['missingSqlArrays'] == ['localParams', 'postStatements']
    assert payload['tasks'][0]['sqlInputSha256'] == row['sqlInputSha256']


@pytest.mark.parametrize('bad', [*({field: {}} for field in SQL_ARRAY_FIELDS),
                                 {'localParams': [None]}, {'resourceList': [False]},
                                 {'preStatements': [1]}, {'postStatements': [None]}])
def test_invalid_sql_arrays_never_reach_ds(ds: FakeDS, bad: dict[str, Any]) -> None:
    with pytest.raises(ToolError):
        call('create_workflow_offline', steps=[sql_step(**bad)])
    assert not ds.calls


def test_sql_update_preserves_existing_arrays_and_repairs_absent_values(ds: FakeDS) -> None:
    step = sql_step(localParams=[{'prop': 'x', 'value': 'private_marker', 'direct': 'IN', 'type': 'VARCHAR'}],
                    preStatements=['SET x = 1'], postStatements=['SET x = 2'], resourceList=[{'id': 3}])
    call('create_workflow_offline', steps=[step])
    assert ds.submitted_sql[0] == step['task_params']
    task = ds.docs['44']['taskDefinitionList'][0]
    del task['taskParams']['postStatements']
    task['resourceIds'] = ds.updated_resources = '3'
    summary = asyncio.run(server.dolphinscheduler_get_workflow_summary('12', '44'))
    assert 'private_marker' not in summary.model_dump_json()
    assert 'SET x' not in summary.model_dump_json()
    patch = {key: [] for key in SQL_ARRAY_FIELDS}
    result = call('update_workflow_offline', definition_code='44', workflow_version='1',
                  task_updates=[dict(task_code='101', task_type='SQL', patch=patch)])
    assert result.verified and result.version == '2' and result.updatedTaskCodes == ['101']
    assert ds.calls[-1] == 'updateTaskDefinition_1'
    assert ds.submitted_sql[-1] == {**step['task_params'], 'postStatements': []}


def test_sql_batch_update_normalizes_legacy_tasks_after_patch_merge(ds: FakeDS) -> None:
    two_node_workflow(ds)
    doc = ds.docs['44']
    doc['processDefinition']['releaseState'] = 'OFFLINE'
    for task in doc['taskDefinitionList']:
        task['taskParams'] = sql_step()['task_params']
    result = call('update_workflow_offline', definition_code='44', workflow_version='1', task_updates=[
        dict(task_code='100', task_type='SQL', patch={'sql': 'SELECT 2'}),
        dict(task_code='101', task_type='SQL', patch={'sql': sql_step()['task_params']['sql']}),
    ])
    assert result.verified and result.updatedTaskCodes == ['100', '101']
    assert ds.calls == ['updateProcessDefinition']
    assert len(ds.submitted_sql) == 2
    assert all(params[key] == [] for params in ds.submitted_sql for key in SQL_ARRAY_FIELDS)
    assert ds.submitted_sql[0]['sql'] == 'SELECT 2'


@pytest.mark.parametrize('operation', ['createProcessDefinition', 'updateTaskDefinition_1'])
def test_sql_readback_cannot_invent_missing_defaults(ds: FakeDS, operation: str) -> None:
    submit = ds.deploy_operation

    async def drop_field(op: str, project: str, target: str, fields: dict[str, Any]) -> dict[str, Any]:
        result = await submit(op, project, target, fields)
        if op == operation:
            del ds.docs['44']['taskDefinitionList'][0]['taskParams']['localParams']
        return result

    ds.deploy_operation = drop_field
    if operation == 'createProcessDefinition':
        with pytest.raises(ToolError, match='回读不一致'):
            call('create_workflow_offline', steps=[sql_step()])
    else:
        call('create_workflow_offline', steps=[sql_step()])
        with pytest.raises(ToolError, match='回读不一致'):
            call('update_workflow_offline', definition_code='44', workflow_version='1',
                 task_updates=[dict(task_code='101', task_type='SQL', patch={'sql': 'SELECT 2'})])


def test_sql_invalid_patch_or_legacy_array_cannot_be_silently_erased(ds: FakeDS) -> None:
    call('create_workflow_offline', steps=[sql_step()])
    ds.calls.clear()
    for patch in [{'localParams': False}, {'preStatements': ''}, {'resourceList': [None]}]:
        with pytest.raises(ToolError):
            call('update_workflow_offline', definition_code='44', workflow_version='1',
                 task_updates=[dict(task_code='101', task_type='SQL', patch=patch)])
    task = ds.docs['44']['taskDefinitionList'][0]
    task['taskParams']['postStatements'] = 'invalid'
    with pytest.raises(ToolError, match='postStatements'):
        call('update_workflow_offline', definition_code='44', workflow_version='1',
             task_updates=[dict(task_code='101', task_type='SQL', patch={'postStatements': []})])
    assert not ds.calls
