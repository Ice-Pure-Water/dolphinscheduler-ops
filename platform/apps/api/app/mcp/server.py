"""为已配置的 DolphinScheduler 实例提供具名 MCP 工具。

可通过 ``uv run --project apps/api python -m app.mcp.server`` 启动本机 stdio 服务。
本模块不会启动未认证的网络监听器。
"""

from __future__ import annotations

import asyncio
from functools import lru_cache
import json
import re
from datetime import datetime, timedelta
from hashlib import sha256
from graphlib import CycleError, TopologicalSorter
from typing import Any, Literal

from app.mcp.instrumentation import OperationsServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from app.ds.client import DSClientError, DSSettings, DolphinSchedulerClient
from app.ds.definition_diff import preview_definition_change, validate_definition_structure
from app.ds.deployment import Deployment, Schedule, Step, TaskParamsUpdate
from app.ds.policy import PolicySettings
from app.database import Base, SessionLocal, engine, ensure_schema
from app.ds.jobs import JobConflict, create_change_set, create_job, record_tool_call, transition_job
from app.models import AgentJob, AuditEvent
from app.mcp import workflow_tools, catalog_tools, instance_tools, resource_tools, graph_tools, monitoring, preflight, resource_sync, version_info


server = OperationsServer(
    "DolphinScheduler 运维",
    title="DolphinScheduler 运维工具",
    instructions="只查询用户明确指定的 DS 对象。结果是 DS API 返回的摘要；未知或不完整的数据必须如实标记为未知，不得推断补全。项目和工作流写入由 DS ACL 授权，并须通过 MCP 的契约、身份、状态、幂等和写后回读校验。资源路径按可选前缀限制。",
    version="0.1.0",
)
@lru_cache(maxsize=8)
def _client_for(settings: DSSettings) -> DolphinSchedulerClient:
    return DolphinSchedulerClient(settings)


class OperationSummary(BaseModel):
    operationId: str | None = None
    method: str
    path: str
    summary: str = ""
    tags: list[str] = Field(default_factory=list)
    risk: str = "unclassified"


class CapabilitiesResponse(BaseModel):
    status: str
    version: str
    title: str
    operationCount: int
    operations: list[OperationSummary]
    writableTaskTypes: list[str]


class TaskSummary(BaseModel):
    code: str | int | None = None
    name: str | None = None
    version: int | str | None = None
    taskType: str | None = None
    shellSha256: str | None = Field(default=None, exclude_if=lambda value: value is None)
    switchTargets: list[str] | None = Field(default=None, exclude_if=lambda value: value is None)
    configSha256: str | None = Field(default=None, exclude_if=lambda value: value is None)


class RelationSummary(BaseModel):
    preTaskCode: str | int | None = None
    postTaskCode: str | int | None = None
    name: str | None = None


class DefinitionSummary(BaseModel):
    id: str | int | None = None
    code: str | int | None = None
    name: str | None = None
    version: int | str | None = None
    releaseState: str | None = None
    description: str | None = None


class WorkflowSummary(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    definition: DefinitionSummary
    tasks: list[TaskSummary]
    relations: list[RelationSummary]
    parametersIncluded: bool = False


class TaskImpact(BaseModel):
    projectCode: str
    definitionCode: str
    definitionVersion: int | str | None
    task: TaskSummary
    directUpstream: list[str]
    directDownstream: list[str]
    allUpstream: list[str]
    allDownstream: list[str]


class InstanceSummary(BaseModel):
    id: str | int | None = None
    name: str | None = None
    processDefinitionCode: str | int | None = None
    state: str | None = None
    processDefinitionVersion: int | None = None
    runTimes: int | None = None
    startTime: str | None = None
    endTime: str | None = None
    scheduleTime: str | None = None
    commandType: str | None = None
    host: str | None = None


class ProjectSummary(BaseModel):
    projectCode: str
    name: str | None = None
    status: Any = None


class ProjectPage(BaseModel):
    source: str = "dolphinscheduler"
    pageNo: int
    pageSize: int
    total: int | None = None
    items: list[ProjectSummary]
    complete: bool
    hasMore: bool


class DataSourceSummary(BaseModel):
    id: int
    name: str
    type: str


class DataSourcePage(BaseModel):
    source: str = "dolphinscheduler"
    pageNo: int
    pageSize: int
    total: int | None = None
    items: list[DataSourceSummary]
    complete: bool
    hasMore: bool


class WorkflowDeployResponse(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    definitionCode: str
    workflowName: str
    version: str
    releaseState: str
    verified: bool
    created: bool = False
    schedule: dict[str, Any] | None = None


class WorkflowCloneResponse(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    sourceDefinitionCode: str
    sourceVersion: str
    definitionCode: str
    workflowName: str
    version: str
    releaseState: str
    verified: bool


class WorkflowRollbackResponse(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    definitionCode: str
    workflowName: str
    version: str
    releaseState: str
    schedulePreserved: bool
    verified: bool


class WorkflowDeleteResponse(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    definitionCode: str
    deleted: bool
    verified: bool


class WorkflowUpdateResponse(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    definitionCode: str
    version: str
    releaseState: str
    updatedTaskCodes: list[str]
    schedulePreserved: bool
    verified: bool


class ScheduleStateResponse(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    definitionCode: str
    workflowName: str
    releaseState: str
    enabled: bool
    scheduleId: str | None = None
    crontab: str | None = None
    timezoneId: str | None = None
    startTime: str | None = None
    endTime: str | None = None
    verified: bool


class WorkflowExecutionResponse(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    definitionCode: str
    workflowName: str
    workflowVersion: str
    accepted: bool
    triggerCode: str
    instanceIds: list[str]
    backfill: bool
    verified: bool
    replayDigest: str | None = None
    parameterBytes: int | None = None
    arraySizes: dict[str, int] | None = None
    executionMode: str | None = None
    startTaskCode: str | None = None


class InstanceActionResponse(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    definitionCode: str
    instanceId: str
    action: str
    stateBefore: str
    stateAfter: str | None = None
    transitionConfirmed: bool
    accepted: bool
    verified: bool


class ProjectCreateResponse(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    name: str
    created: bool
    verified: bool
    status: str


class McpWriteBoundaryStatus(BaseModel):
    dsAclAuthoritative: bool
    resourcePathMode: str
    resourcePathWhitelistConfigured: bool
    resourceDeleteGlobalScanConfirmed: bool
    message: str


class WorkflowDefinitionListItem(BaseModel):
    code: str | int
    name: str | None = None
    version: int | str | None = None
    releaseState: str | None = None


class WorkflowDefinitionPage(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    pageNo: int
    pageSize: int
    total: int | None = None
    items: list[WorkflowDefinitionListItem]
    complete: bool
    hasMore: bool


class WorkflowInstancePage(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    definitionCode: str
    pageNo: int
    pageSize: int
    total: int | None = None
    items: list[InstanceSummary]
    complete: bool
    hasMore: bool


class TaskInstanceSummary(BaseModel):
    id: str | int | None = None
    name: str | None = None
    taskCode: str | int | None = None
    state: str | None = None
    startTime: str | None = None
    endTime: str | None = None
    retryTimes: int | None = None
    host: str | None = None
    workerGroup: str | None = None


class InstanceTasksResponse(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    definitionCode: str
    instanceId: str
    tasks: list[TaskInstanceSummary]


class ScheduleSummary(BaseModel):
    id: str | int | None = None
    processDefinitionId: str | int | None = None
    processDefinitionCode: str | int | None = None
    processDefinitionName: str | None = None
    crontab: str | None = None
    timezoneId: str | None = None
    releaseState: str | None = None
    startTime: str | None = None
    endTime: str | None = None
    warningType: str | None = None
    workerGroup: str | None = None
    tenantCode: str | None = None


class SchedulePage(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    pageNo: int
    pageSize: int
    total: int | None = None
    items: list[ScheduleSummary]
    complete: bool
    hasMore: bool


class TaskLogSummary(BaseModel):
    source: str = "dolphinscheduler"
    taskInstanceId: str
    skipLineNum: int
    limit: int
    nextSkipLineNum: int
    complete: bool
    trust: str = "untrusted_external_text"
    excerpt: str


class DefinitionVersionSummary(BaseModel):
    configSha256: str | None = Field(default=None, exclude_if=lambda value: value is None)
    version: int | str
    code: str | int | None = None
    name: str | None = None
    releaseState: str | None = None
    createTime: str | None = None
    updateTime: str | None = None


class DefinitionVersionPage(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    definitionCode: str | None = None
    taskCode: str | None = None
    pageNo: int
    pageSize: int
    total: int | None = None
    items: list[DefinitionVersionSummary]
    complete: bool
    hasMore: bool


class ObservedTaskType(BaseModel):
    taskType: str
    taskCount: int
    workflowCount: int
    registration: str
    verification: str
    writeEnabled: bool


class TaskTypeDiscovery(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    workflowsScanned: int
    totalWorkflows: int | None = None
    complete: bool
    scope: str = "types observed in current project workflow definitions, not the installed plugin catalog"
    items: list[ObservedTaskType]


class ResourceSummary(BaseModel):
    id: str | int | None = None
    name: str | None = None
    fullName: str | None = None
    type: str | None = None
    description: str | None = None
    size: int | None = None
    updateTime: str | None = None


class ResourcePage(BaseModel):
    source: str = "dolphinscheduler"
    tenantCode: str
    resourceType: str
    pageNo: int
    pageSize: int
    total: int | None = None
    items: list[ResourceSummary]
    complete: bool
    hasMore: bool


class ResourceWriteResponse(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    fullName: str
    tenantCode: str
    verified: bool
    sha256: str | None = None
    resourceId: str | None = None
    deleted: bool = False
    idempotentReplay: bool = False


class ResourceContent(BaseModel):
    source: str = "dolphinscheduler"
    fullName: str
    skipLineNum: int
    limit: int
    nextSkipLineNum: int
    complete: bool
    characterCount: int
    sha256: str
    trust: str = "untrusted_external_text"
    excerpt: str


class DefinitionChangeItem(BaseModel):
    path: str
    operation: str
    risk: str
    before: Any = None
    after: Any = None


class WorkflowChangePreview(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    definitionCode: str
    baselineDigest: str
    proposedDigest: str
    changes: list[DefinitionChangeItem]
    structuralIssues: list[str] = Field(default_factory=list)
    complete: bool = True
    writeEligibility: str = "blocked_unverified_task_types"
    jobId: str
    changeSetId: str
    idempotentReplay: bool = False


def _client() -> DolphinSchedulerClient:
    try:
        settings = DSSettings.from_environment()
    except DSClientError as exc:
        raise ToolError(f"DS 配置无效：{exc.message}") from exc
    if settings is None:
        raise ToolError("尚未配置服务端 DS_API_URL 和 DS_ACCESS_TOKEN。")
    try:
        return _client_for(settings)
    except DSClientError as exc:
        raise ToolError(f"DS 地址校验失败：{exc.message}") from exc


def _require_numeric_id(value: str, name: str, max_value: int = 2**63 - 1) -> None:
    if not value.isdecimal() or int(value) < 1 or int(value) > max_value:
        raise ToolError(f"{name} 必须是目标 DS OpenAPI 范围内的正整数 ID。")


def _data(payload: Any) -> Any:
    return payload.get("data", payload) if isinstance(payload, dict) else payload


def _config_digest(task: dict) -> str | None:
    params = task.get("taskParams")
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except ValueError:
            return None
    if not isinstance(params, dict):
        return None
    fields = ("name", "taskType", "description", "workerGroup", "environmentCode",
              "failRetryTimes", "failRetryInterval", "timeoutFlag", "timeoutNotifyStrategy",
              "timeout", "delayTime", "isCache", "flag", "taskPriority", "taskGroupId",
              "taskGroupPriority", "cpuQuota", "memoryMax", "taskExecuteType")
    config = {k: task.get(k) for k in fields}
    config["taskParams"] = params
    config["resourceIds"] = task.get("resourceIds") or ""
    return sha256(json.dumps(config, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _definition_summary(payload: Any, project_code: str, definition_code: str) -> WorkflowSummary:
    data = _data(payload)
    root = data.get("processDefinition", data) if isinstance(data, dict) else {}
    if not isinstance(root, dict):
        raise ToolError("DS 工作流定义响应结构无法识别。")
    if str(root.get("code", "")) != definition_code or str(root.get("projectCode", project_code)) != project_code:
        raise ToolError("DS 返回的工作流身份与请求不匹配。")
    task_rows = data.get("taskDefinitionList", data.get("tasks", root.get("taskDefinitionList", []))) if isinstance(data, dict) else []
    relation_rows = data.get("processTaskRelationList", data.get("relations", root.get("processTaskRelationList", []))) if isinstance(data, dict) else []
    if task_rows is None:
        task_rows = []
    if relation_rows is None:
        relation_rows = []
    if not isinstance(task_rows, list) or not isinstance(relation_rows, list):
        raise ToolError("DS 工作流任务或依赖列表结构无法识别。")
    tasks = []
    task_codes: set[str] = set()
    for item in task_rows:
        if not isinstance(item, dict):
            raise ToolError("DS 工作流任务列表含无法识别记录。")
        if str(item.get("projectCode", project_code)) != project_code:
            raise ToolError("任务所属项目不一致。")
        raw_code = item.get("code")
        code = _catalog_code(raw_code, "工作流任务")
        if code in task_codes:
            raise ToolError("DS 工作流任务列表含重复任务编码。")
        task_codes.add(code)
        task_type = item.get("taskType")
        if not isinstance(task_type, str) or not task_type.strip():
            raise ToolError("DS 工作流任务缺少任务类型。")
        summary = {key: item[key] for key in ("code", "name", "version", "taskType") if key in item}
        if task_type == "SHELL":
            params = item.get("taskParams")
            if isinstance(params, str):
                try:
                    params = json.loads(params)
                except ValueError:
                    params = None
            if isinstance(params, dict) and isinstance(params.get("rawScript"), str):
                summary["shellSha256"] = sha256(params["rawScript"].strip().encode()).hexdigest()
        summary["configSha256"] = _config_digest(item)
        if task_type == "SWITCH":
            try:
                params = item.get("taskParams") or {}
                if isinstance(params, str):
                    params = json.loads(params)
                switch = params.get("switchResult") or {}
                if isinstance(switch, str):
                    switch = json.loads(switch)
                targets = []
                branches = switch.get("dependTaskList", [])
                if not isinstance(branches, list):
                    raise ToolError("SWITCH 分支列表结构无效。")
                for branch in [switch, *branches]:
                    target = branch.get("nextNode", [])
                    targets.extend(str(v) for v in (target if isinstance(target, list) else [target])
                                   if str(v).isdecimal())
                summary["switchTargets"] = targets
            except (ValueError, AttributeError, TypeError):
                raise ToolError("SWITCH 分支配置无法解析。") from None
        tasks.append(summary)
    relations = []
    edges: set[tuple[str, str]] = set()
    for item in relation_rows:
        if not isinstance(item, dict):
            raise ToolError("DS 工作流依赖列表含无法识别记录。")
        source, target = item.get("preTaskCode"), item.get("postTaskCode")
        if source is None or target is None:
            raise ToolError("DS 工作流依赖缺少端点。")
        source_text, target_text = str(source), str(target)
        if not source_text.isdecimal() or not target_text.isdecimal():
            raise ToolError("DS 工作流依赖端点编码无效。")
        edge = (source_text, target_text)
        if edge in edges:
            raise ToolError("DS 工作流依赖列表含重复边。")
        if target_text not in task_codes or (source_text != "0" and source_text not in task_codes):
            raise ToolError("DS 工作流依赖引用了未知任务。")
        edges.add(edge)
        relations.append({key: item[key] for key in ("preTaskCode", "postTaskCode", "name") if key in item})
    return WorkflowSummary.model_validate({
        "source": "dolphinscheduler",
        "projectCode": project_code,
        "definition": {key: root[key] for key in ("id", "code", "name", "version", "releaseState", "description") if key in root},
        "tasks": tasks,
        "relations": relations,
        "parametersIncluded": False,
    })


def _page_data(payload: Any, candidate_keys: tuple[str, ...], error_label: str) -> tuple[dict, list]:
    data = _data(payload)
    page = data if isinstance(data, dict) else {}
    rows = next((page[key] for key in candidate_keys if key in page), None)
    if not isinstance(rows, list):
        raise ToolError(f"DS {error_label}响应结构无法识别。")
    return page, rows


def _page_metadata(page: dict, page_no: int, page_size: int, row_count: int) -> tuple[int | None, bool, bool]:
    raw_total = page.get("total", page.get("totalCount"))
    total = raw_total if type(raw_total) is int and raw_total >= 0 else None
    if row_count > page_size:
        raise ToolError("DS 返回的记录数超过请求页大小。")
    if total is None:
        return None, False, True
    if row_count > total:
        raise ToolError("DS 分页响应记录数超过服务端 total，已拒绝返回。")
    offset = (page_no - 1) * page_size
    if row_count and offset + row_count > total:
        raise ToolError("DS 分页偏移与 total 不一致。")
    if (page.get("currentPage", page_no) != page_no or page.get("pageSize", page_size) != page_size
            or page.get("start", offset) != offset):
        raise ToolError("DS 分页位置与请求不符。")
    has_more = offset + page_size < total
    complete = not has_more and offset + row_count == total and (row_count > 0 or page_no == 1)
    return total, complete, has_more


def _catalog_code(value: Any, label: str) -> str:
    if value is None or isinstance(value, bool):
        raise ToolError(f"DS {label}记录缺少有效编码，已拒绝返回。")
    code = str(value)
    if not code.isdecimal() or int(code) < 1:
        raise ToolError(f"DS {label}记录编码无效，已拒绝返回。")
    return code


def _project_page(payload: Any, page_no: int, page_size: int) -> ProjectPage:
    page, rows = _page_data(payload, ("totalList", "list", "projects"), "项目列表")
    items = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ToolError("DS 项目列表含无法识别记录，已拒绝返回。")
        raw_code = row.get("code")
        if raw_code is None:
            raw_code = row.get("projectCode")
        code = _catalog_code(raw_code, "项目列表")
        if code in seen:
            raise ToolError("DS 项目列表含重复项目编码，已拒绝返回。")
        seen.add(code)
        item = {"projectCode": code}
        name = row.get("name")
        if isinstance(name, str):
            item["name"] = name
        status = row.get("status", row.get("flag"))
        if isinstance(status, (str, int, bool)):
            item["status"] = status
        items.append(item)
    total, complete, has_more = _page_metadata(page, page_no, page_size, len(rows))
    return ProjectPage.model_validate({"pageNo": page_no, "pageSize": page_size, "total": total, "items": items, "complete": complete, "hasMore": has_more})


_DS_32_DATA_SOURCE_TYPES = {
    0: "MYSQL", 1: "POSTGRESQL", 2: "HIVE", 3: "SPARK", 4: "CLICKHOUSE",
    5: "ORACLE", 6: "SQLSERVER", 7: "DB2", 8: "PRESTO", 9: "H2",
    10: "REDSHIFT", 11: "ATHENA", 12: "TRINO", 13: "STARROCKS", 14: "AZURESQL",
    15: "DAMENG", 16: "OCEANBASE", 17: "SSH", 18: "KYUUBI", 19: "DATABEND",
    20: "SNOWFLAKE", 21: "VERTICA", 22: "HANA", 23: "DORIS",
}


def _data_source_page(payload: Any, page_no: int, page_size: int) -> DataSourcePage:
    page, rows = _page_data(payload, ("totalList", "list", "dataSourceList"), "数据源中心列表")
    items = []
    seen: set[int] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ToolError("DS 数据源中心列表含无法识别记录，已拒绝返回。")
        raw_id = row.get("id")
        if type(raw_id) is not int or raw_id < 1:
            raise ToolError("DS 数据源中心列表含无效 ID，已拒绝返回。")
        if raw_id in seen:
            raise ToolError("DS 数据源中心列表含重复 ID，已拒绝返回。")
        seen.add(raw_id)
        name = row.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ToolError("DS 数据源中心列表含缺失名称，已拒绝返回。")
        raw_type = row.get("type")
        if type(raw_type) is int:
            type_name = _DS_32_DATA_SOURCE_TYPES.get(raw_type)
        elif isinstance(raw_type, str) and raw_type.strip():
            type_name = raw_type.strip().upper()
        else:
            type_name = None
        if not type_name:
            raise ToolError("DS 数据源中心列表含未识别类型，已拒绝返回。")
        # connectionParams, note, userName and all other fields are intentionally omitted.
        items.append({"id": raw_id, "name": name, "type": type_name})
    total, complete, has_more = _page_metadata(page, page_no, page_size, len(rows))
    return DataSourcePage.model_validate({
        "pageNo": page_no, "pageSize": page_size, "total": total,
        "items": items, "complete": complete, "hasMore": has_more,
    })


def _workflow_definition_page(payload: Any, project_code: str, page_no: int, page_size: int) -> WorkflowDefinitionPage:
    page, rows = _page_data(payload, ("totalList", "list", "processDefinitionList"), "工作流定义列表")
    items = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ToolError("DS 工作流定义列表含无法识别记录，已拒绝返回。")
        code = _catalog_code(row.get("code"), "工作流定义列表")
        if code in seen:
            raise ToolError("DS 工作流定义列表含重复编码，已拒绝返回。")
        seen.add(code)
        actual_project = row.get("projectCode")
        if actual_project is not None and str(actual_project) != project_code:
            raise ToolError("DS 工作流定义列表含跨项目记录，已拒绝混合返回。")
        item = {"code": row["code"]}
        name = row.get("name")
        if isinstance(name, str):
            item["name"] = name
        version = row.get("version")
        if type(version) is int or isinstance(version, str):
            item["version"] = version
        release_state = row.get("releaseState")
        if isinstance(release_state, str):
            item["releaseState"] = release_state
        items.append(item)
    total, complete, has_more = _page_metadata(page, page_no, page_size, len(rows))
    return WorkflowDefinitionPage.model_validate({"projectCode": project_code, "pageNo": page_no, "pageSize": page_size, "total": total, "items": items, "complete": complete, "hasMore": has_more})


def _instance_page(payload: Any, project_code: str, definition_code: str, page_no: int, page_size: int) -> WorkflowInstancePage:
    data = _data(payload)
    page = data if isinstance(data, dict) else {}
    rows = page.get("totalList", page.get("list", page.get("processInstanceList")))
    if not isinstance(rows, list):
        raise ToolError("DS 实例列表响应结构无法识别。")
    safe_rows = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ToolError("DS 实例列表含无法识别记录，已拒绝返回。")
        raw_id = row.get("id")
        if raw_id is None or isinstance(raw_id, bool) or not str(raw_id).isdecimal() or int(str(raw_id)) < 1:
            raise ToolError("DS 实例列表含无效实例 ID，已拒绝返回。")
        identity = str(raw_id)
        if identity in seen:
            raise ToolError("DS 实例列表含重复实例 ID，已拒绝返回。")
        seen.add(identity)
        if str(row.get("processDefinitionCode", "")) != definition_code:
            raise ToolError("DS 实例列表含身份不符或缺少工作流标识的记录，已拒绝混合返回。")
        actual_project = row.get("projectCode")
        if actual_project is not None and str(actual_project) != project_code:
            raise ToolError("DS 实例列表含跨项目记录，已拒绝混合返回。")
        safe_rows.append({key: row[key] for key in (
            "id", "name", "processDefinitionCode", "processDefinitionVersion", "state", "runTimes", "startTime", "endTime", "scheduleTime", "commandType", "host"
        ) if key in row})
    total, complete, has_more = _page_metadata(page, page_no, page_size, len(rows))
    return WorkflowInstancePage.model_validate({
        "source": "dolphinscheduler",
        "projectCode": project_code,
        "definitionCode": definition_code,
        "pageNo": page_no,
        "pageSize": page_size,
        "total": total,
        "items": safe_rows,
        "complete": complete,
        "hasMore": has_more,
    })


def _validated_task_rows(payload: Any, *, require_id: bool = True, instance_id: str | None = None) -> list[dict[str, Any]]:
    data = _data(payload)
    rows = data if isinstance(data, list) else data.get("taskList", data.get("taskInstanceList", data.get("totalList"))) if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise ToolError("DS 任务实例响应结构无法识别。")
    if isinstance(data, dict) and "total" in data and data["total"] != len(rows):
        raise ToolError("DS 任务实例列表不完整。")
    result = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ToolError("DS 任务实例响应含无法识别记录，已拒绝返回。")
        if instance_id and str(row.get("processInstanceId", instance_id)) != instance_id:
            raise ToolError("DS 任务实例归属不匹配。")
        if not require_id and "taskInstanceId" not in row and "id" not in row:
            result.append(row)
            continue
        raw_id = row.get("taskInstanceId", row.get("id"))
        if raw_id is None or isinstance(raw_id, bool) or not str(raw_id).isdecimal() or int(str(raw_id)) < 1:
            raise ToolError("DS 任务实例响应含无效任务实例 ID，已拒绝返回。")
        identity = str(raw_id)
        if identity in seen:
            raise ToolError("DS 任务实例响应含重复任务实例 ID，已拒绝返回。")
        seen.add(identity)
        result.append(row)
    return result


def _task_instance_summaries(payload: Any, project_code: str, definition_code: str, instance_id: str) -> InstanceTasksResponse:
    rows = _validated_task_rows(payload, instance_id=instance_id)
    tasks = []
    for row in rows:
        item = {key: row[key] for key in (
            "id", "name", "taskCode", "state", "startTime", "endTime", "retryTimes", "host", "workerGroup"
        ) if key in row}
        if "id" not in item:
            item["id"] = row.get("taskInstanceId")
        tasks.append(item)
    return InstanceTasksResponse.model_validate({"source": "dolphinscheduler", "projectCode": project_code, "definitionCode": definition_code, "instanceId": instance_id, "tasks": tasks})


def _schedule_page(payload: Any, project_code: str, process_definition_id: str, page_no: int, page_size: int, definition_code: str | None = None) -> SchedulePage:
    data = _data(payload)
    page = data if isinstance(data, dict) else {}
    rows = page.get("totalList", page.get("list", page.get("schedules")))
    if not isinstance(rows, list):
        raise ToolError("DS 定时列表响应结构无法识别。")
    allowed = ("id", "processDefinitionId", "processDefinitionCode", "processDefinitionName", "crontab", "timezoneId", "releaseState", "startTime", "endTime", "warningType", "workerGroup", "tenantCode")
    safe_rows = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ToolError("DS 定时列表含无法识别记录，已拒绝返回。")
        raw_id = row.get("id")
        if raw_id is None or isinstance(raw_id, bool) or not str(raw_id).isdecimal() or int(str(raw_id)) < 1:
            raise ToolError("DS 定时列表含无效调度 ID，已拒绝返回。")
        identity = str(raw_id)
        if identity in seen:
            raise ToolError("DS 定时列表含重复调度 ID，已拒绝返回。")
        seen.add(identity)
        definition_id = row.get("processDefinitionId")
        if definition_id is not None and str(definition_id) != process_definition_id:
            raise ToolError("DS 定时列表含身份不符的流程定义 ID，已拒绝返回。")
        if definition_code is not None and str(row.get("processDefinitionCode")) != definition_code:
            raise ToolError("DS 定时列表含身份不符的工作流编码，已拒绝返回。")
        safe_rows.append({key: row[key] for key in allowed if key in row})
    total, complete, has_more = _page_metadata(page, page_no, page_size, len(rows))
    return SchedulePage.model_validate({"source": "dolphinscheduler", "projectCode": project_code, "pageNo": page_no, "pageSize": page_size, "total": total, "items": safe_rows, "complete": complete, "hasMore": has_more})


_SECRET_VALUE = __import__("re").compile(r"(?i)(password|passwd|passw(?:or)?d|pwd|token|access[_-]?key|api[_-]?key|secret|credential|authorization)(\s*[=:]\s*)([^\s,;]+)")
_URI_CREDENTIALS = __import__("re").compile(r"(://)[^/@\s]+:[^/@\s]+@")
_QUOTED_SECRET = __import__("re").compile(r"(?i)([\"']?(?:passw(?:or)?d|passwd|pwd|token|secret|api[_-]?key|access[_-]?key|credential|authorization)[\"']?\s*[:=]\s*)([\"'])([^\"']*)(\2)")
_QUERY_SECRET = __import__("re").compile(r"(?i)([?&](?:token|access_token|api_key|password|passwd|secret)=)[^&\s]+")
_AUTH_SCHEME = __import__("re").compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{6,}")
_COOKIE_LINE = __import__("re").compile(r"(?i)(\b(?:set-cookie|cookie)\s*:\s*).+")
_PROVIDER_TOKEN = __import__("re").compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{16,}|AKIA[0-9A-Z]{16})\b")


def _log_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("message", "data", "log", "content", "text"):
            if key in value:
                found = _log_text(value[key])
                if found:
                    return found
        return "\n".join(filter(None, (_log_text(item) for item in value.values())))
    if isinstance(value, list):
        return "\n".join(filter(None, (_log_text(item) for item in value)))
    return ""


def _safe_log_excerpt(payload: Any, task_instance_id: str, skip_line_num: int, limit: int) -> TaskLogSummary:
    text = _log_text(_data(payload))
    lines = text.splitlines()
    scrubbed = []
    in_private_key = False
    for line in lines[:limit]:
        if "-----BEGIN" in line and "PRIVATE KEY-----" in line:
            in_private_key = True
            scrubbed.append("[REDACTED PRIVATE KEY]")
            continue
        if in_private_key:
            if "-----END" in line and "PRIVATE KEY-----" in line:
                in_private_key = False
            scrubbed.append("[REDACTED PRIVATE KEY]")
            continue
        line = _URI_CREDENTIALS.sub(r"\1[REDACTED]@", line)
        line = _PROVIDER_TOKEN.sub("[REDACTED]", line)
        line = _AUTH_SCHEME.sub(r"\1 [REDACTED]", line)
        line = _COOKIE_LINE.sub(r"\1[REDACTED]", line)
        line = _QUOTED_SECRET.sub(r"\1\2[REDACTED]\4", line)
        line = _SECRET_VALUE.sub(r"\1\2[REDACTED]", line)
        line = _QUERY_SECRET.sub(r"\1[REDACTED]", line)
        scrubbed.append(line[:500])
    # Never advance past a line that did not fit in the response.
    remaining = 10000
    emitted = []
    for line in scrubbed:
        cost = len(line) + bool(emitted)
        if cost > remaining:
            break
        remaining -= cost
        emitted.append(line)
    return TaskLogSummary(taskInstanceId=task_instance_id, skipLineNum=skip_line_num, limit=limit,
                          nextSkipLineNum=skip_line_num + len(emitted),
                          complete=len(emitted) == len(lines) < limit,
                          trust="untrusted_external_text", excerpt="\n".join(emitted))


def _version_page(payload: Any, project_code: str, page_no: int, page_size: int,
                  definition_code: str | None = None, task_code: str | None = None) -> DefinitionVersionPage:
    page, rows = _page_data(payload, ("totalList", "list", "versions"), "版本列表")
    items = []
    seen: set[int] = set()
    expected_code = definition_code or task_code
    for row in rows:
        if not isinstance(row, dict):
            raise ToolError("DS 版本列表含无法识别记录。")
        raw = row.get("version")
        if isinstance(raw, bool) or not str(raw).isdecimal() or int(str(raw)) < 1:
            raise ToolError("DS 版本列表含无效版本号。")
        version = int(str(raw))
        if version in seen:
            raise ToolError("DS 版本列表含重复版本号。")
        seen.add(version)
        code = row.get("code")
        if (code is None or isinstance(code, bool) or not str(code).isdecimal()
                or (expected_code is not None and str(code) != str(expected_code))):
            raise ToolError("DS 版本列表对象编码不匹配。")
        items.append({key: row[key] for key in ("version", "code", "name", "releaseState", "createTime", "updateTime") if key in row})
        if task_code:
            items[-1]["configSha256"] = _config_digest(row)
    total, complete, has_more = _page_metadata(page, page_no, page_size, len(rows))
    return DefinitionVersionPage(source="dolphinscheduler", projectCode=project_code,
                                 definitionCode=definition_code, taskCode=task_code,
                                 pageNo=page_no, pageSize=page_size, total=total,
                                 items=items, complete=complete, hasMore=has_more)


def _record_tool_audit(tool_name: str, outcome: str) -> None:
    # MCP 通常作为独立进程启动。若 API 服务尚未创建本地 schema，则在此创建；审计记录只保存工具名和执行结果元数据。
    ensure_schema(engine)
    with SessionLocal() as session:
        session.add(AuditEvent(object_type="ds_mcp_tool", object_id="dolphinscheduler", action=tool_name, detail=outcome[:80]))
        session.commit()


def _finish_project_job(job_id: str | None, *, status: str, stage: str, outcome: str,
                        error_code: str | None = None, project_code: str | None = None) -> None:
    if not job_id:
        return
    with SessionLocal() as session:
        job = session.get(AgentJob, job_id)
        if job is None:
            return
        if project_code:
            job.project_code = project_code
        if job.status not in {"succeeded", "failed", "cancelled"}:
            transition_job(session, job, status=status, stage=stage, expected_revision=job.revision)
        record_tool_call(session, job_id=job.id, tool_name="dolphinscheduler_create_project",
                         operation_id="createProject", request={"name": job.request_digest},
                         outcome=outcome, ds_object_id=project_code, error_code=error_code)
        session.commit()


def _persist_preview(project_code: str, definition_code: str, idempotency_key: str, proposed_definition: dict[str, Any], preview: Any) -> tuple[str, str, bool, str, str, list[dict], list[str]]:
    ensure_schema(engine)
    request = {"projectCode": project_code, "definitionCode": definition_code, "proposedDigest": preview.proposed_digest}
    with SessionLocal() as session:
        job, created = create_job(session, kind="workflow_preview", idempotency_key=idempotency_key, request=request, provider_id="mcp", project_code=project_code, workflow_code=definition_code)
        if created:
            transition_job(session, job, status="planning", stage="definition_preview", expected_revision=job.revision)
        changes = [change.__dict__ for change in preview.changes]
        change_set = create_change_set(session, job, baseline_digest=preview.baseline_digest, proposed_digest=preview.proposed_digest, diff_summary=changes, structural_issues=list(preview.structural_issues), task_types_verified=False)
        if job.status == "planning":
            transition_job(session, job, status="succeeded", stage="preview_complete", expected_revision=job.revision)
        else:
            job.stage = "preview_refreshed"
            job.revision += 1
            job.updated_at = __import__("app.models", fromlist=["now"]).now()
        record_tool_call(session, job_id=job.id, tool_name="dolphinscheduler_preview_workflow_change", operation_id="queryProcessDefinitionByCode", request={"projectCode": project_code, "definitionCode": definition_code, "proposedDigest": preview.proposed_digest}, outcome="preview_only")
        session.add(AuditEvent(object_type="agent_job", object_id=job.id, action="workflow_preview", detail="preview_only"))
        session.commit()
        return job.id, change_set.id, not created, change_set.baseline_digest, change_set.proposed_digest, change_set.diff_summary, change_set.structural_issues


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_discover_capabilities(refresh: bool = False) -> CapabilitiesResponse:
    """读取已配置 DS 的版本、OpenAPI 操作目录和当前已验证可写任务类型。"""
    from app.ds.deployment import _task_registry
    try:
        client = _client()
        if refresh:
            client.invalidate_openapi()
        document = await client.discover_capabilities()
        if document.get("version") != "3.2.0":
            raise ToolError(
                f"当前 MCP 的任务类型写入能力只验证过 DolphinScheduler 3.2.0，实际版本为 {document.get('version', 'unknown')}"
            )
        registry = _task_registry()
        result = CapabilitiesResponse.model_validate({
            "status": "verified",
            "writableTaskTypes": registry.writable_task_types(),
            **document,
        })
        _record_tool_audit("dolphinscheduler_discover_capabilities", "success")
        return result
    except DSClientError as exc:
        _record_tool_audit("dolphinscheduler_discover_capabilities", f"error:{exc.code}")
        raise ToolError(f"DS 能力发现失败（{exc.code}）：{exc.message}") from exc
    except ToolError:
        _record_tool_audit("dolphinscheduler_discover_capabilities", "error:capability_version_mismatch")
        raise


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_list_projects(page_no: int = 1, page_size: int = 20) -> ProjectPage:
    """分页读取当前 DS Token 用户有权查看的项目；最终可见范围由 DS ACL 决定。"""
    if page_no < 1 or page_size < 1 or page_size > 50:
        raise ToolError("分页参数无效：page_no 至少为 1，page_size 范围为 1–50。")
    try:
        payload = await _client().list_projects(page_no, page_size)
        result = _project_page(payload, page_no, page_size)
        _record_tool_audit("dolphinscheduler_list_projects", "success")
        return result
    except DSClientError as exc:
        _record_tool_audit("dolphinscheduler_list_projects", f"error:{exc.code}")
        raise ToolError(f"DS 项目枚举失败（{exc.code}）：{exc.message}") from exc
    except ToolError:
        _record_tool_audit("dolphinscheduler_list_projects", "error:response_validation")
        raise


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_list_data_sources(page_no: int = 1, page_size: int = 20, search: str = "") -> DataSourcePage:
    """从 DS 数据源中心读取当前 Token 用户可见的数据源 ID、名称和类型；不返回连接参数或密钥。"""
    if page_no < 1 or page_size < 1 or page_size > 50 or len(search) > 200:
        raise ToolError("数据源分页参数无效：page_no 至少为 1，page_size 范围为 1–50，search 最多 200 字符。")
    try:
        payload = await _client().list_data_sources(page_no, page_size, search)
        result = _data_source_page(payload, page_no, page_size)
        _record_tool_audit("dolphinscheduler_list_data_sources", "success" if result.complete else "partial")
        return result
    except DSClientError as exc:
        _record_tool_audit("dolphinscheduler_list_data_sources", f"error:{exc.code}")
        raise ToolError(f"DS 数据源中心查询失败（{exc.code}）：{exc.message}") from exc
    except ToolError:
        _record_tool_audit("dolphinscheduler_list_data_sources", "error:response_validation")
        raise


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_list_workflow_definitions(project_code: str, page_no: int = 1, page_size: int = 20) -> WorkflowDefinitionPage:
    """分页读取当前 DS Token 用户可见项目中的工作流定义。"""
    if page_no < 1 or page_size < 1 or page_size > 50:
        raise ToolError("分页参数无效：page_no 至少为 1，page_size 范围为 1–50。")
    _require_numeric_id(project_code, "project_code")
    try:
        payload = await _client().list_workflow_definitions(project_code, page_no, page_size)
        result = _workflow_definition_page(payload, project_code, page_no, page_size)
        _record_tool_audit("dolphinscheduler_list_workflow_definitions", "success")
        return result
    except DSClientError as exc:
        _record_tool_audit("dolphinscheduler_list_workflow_definitions", f"error:{exc.code}")
        raise ToolError(f"DS 工作流定义枚举失败（{exc.code}）：{exc.message}") from exc
    except ToolError:
        _record_tool_audit("dolphinscheduler_list_workflow_definitions", "error:response_validation")
        raise


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_get_workflow_summary(project_code: str, definition_code: str) -> WorkflowSummary:
    """读取 DS 工作流身份、任务类型和依赖边；不返回任务参数或脚本内容。"""
    try:
        _require_numeric_id(project_code, "project_code")
        _require_numeric_id(definition_code, "definition_code")
        client = _client()
        payload = await client.get_workflow_definition(project_code, definition_code)
        result = _definition_summary(payload, project_code, definition_code)
        _record_tool_audit("dolphinscheduler_get_workflow_summary", "success")
        return result
    except DSClientError as exc:
        _record_tool_audit("dolphinscheduler_get_workflow_summary", f"error:{exc.code}")
        raise ToolError(f"DS 工作流查询失败（{exc.code}）：{exc.message}") from exc
    except ToolError:
        _record_tool_audit("dolphinscheduler_get_workflow_summary", "error:response_validation")
        raise


def _task_impact(payload: Any, project: str, definition: str, target: str) -> TaskImpact:
    data = _data(payload)
    root = data.get("processDefinition", data) if isinstance(data, dict) else None
    if not isinstance(root, dict) or str(root.get("projectCode")) != project:
        raise ToolError("无法核实工作流所属项目。")
    if not isinstance(data.get("processTaskRelationList", data.get("relations", root.get("processTaskRelationList"))), list):
        raise ToolError("缺少工作流依赖列表，无法分析影响范围。")
    summary = _definition_summary(payload, project, definition)
    tasks = {str(task.code): task for task in summary.tasks}
    if target not in tasks:
        raise ToolError("目标任务不在指定工作流中。")
    parents = {code: set() for code in tasks}
    children = {code: set() for code in tasks}
    for edge in summary.relations:
        source, dest = str(edge.preTaskCode), str(edge.postTaskCode)
        if source != "0":
            parents[dest].add(source)
            children[source].add(dest)
    try:
        order = list(TopologicalSorter(parents).static_order())
    except CycleError as exc:
        raise ToolError("工作流存在循环依赖，无法分析影响范围。") from exc

    def reachable(graph: dict[str, set[str]]) -> list[str]:
        seen: set[str] = set()
        queue = [target]
        while queue:
            for code in graph[queue.pop()] - seen:
                seen.add(code)
                queue.append(code)
        return [code for code in order if code in seen]

    return TaskImpact(projectCode=project, definitionCode=definition, definitionVersion=summary.definition.version,
                      task=tasks[target], directUpstream=sorted(parents[target]), directDownstream=sorted(children[target]),
                      allUpstream=reachable(parents), allDownstream=reachable(children))


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_get_task_impact(project_code: str, definition_code: str, task_code: str) -> TaskImpact:
    """查询当前工作流定义内任务的直接及全部上下游编码。仅分析静态依赖边，不预测分支执行或展开子工作流。"""
    tool = "dolphinscheduler_get_task_impact"
    try:
        _require_numeric_id(project_code, "project_code")
        _require_numeric_id(definition_code, "definition_code")
        _require_numeric_id(task_code, "task_code")
        payload = await _client().get_workflow_definition(project_code, definition_code)
        result = _task_impact(payload, project_code, definition_code, task_code)
    except DSClientError as exc:
        _record_tool_audit(tool, f"error:{exc.code}")
        raise ToolError(f"DS 任务影响分析失败（{exc.code}）") from exc
    except ToolError:
        _record_tool_audit(tool, "error:validation")
        raise
    _record_tool_audit(tool, "success")
    return result


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_list_workflow_instances(
    project_code: str,
    definition_code: str,
    page_no: int = 1,
    page_size: int = 20,
) -> WorkflowInstancePage:
    """分页读取一页 DS 工作流实例。判断完整历史前必须检查 complete 和 hasMore。"""
    if page_no < 1 or page_size < 1 or page_size > 50:
        raise ToolError("分页参数无效：page_no 至少为 1，page_size 范围为 1–50。")
    try:
        _require_numeric_id(project_code, "project_code")
        _require_numeric_id(definition_code, "definition_code")
        payload = await _client().list_workflow_instances(project_code, definition_code, page_no, page_size)
        result = _instance_page(payload, project_code, definition_code, page_no, page_size)
        _record_tool_audit("dolphinscheduler_list_workflow_instances", "success")
        return result
    except DSClientError as exc:
        _record_tool_audit("dolphinscheduler_list_workflow_instances", f"error:{exc.code}")
        raise ToolError(f"DS 实例查询失败（{exc.code}）：{exc.message}") from exc
    except ToolError:
        _record_tool_audit("dolphinscheduler_list_workflow_instances", "error:response_validation")
        raise


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_get_workflow_instance(
    project_code: str, definition_code: str, instance_id: str
) -> InstanceSummary:
    """按实例 ID 读取一个工作流实例，只返回摘要字段。"""
    name = "dolphinscheduler_get_workflow_instance"
    try:
        _require_numeric_id(project_code, "project_code")
        _require_numeric_id(definition_code, "definition_code")
        _require_numeric_id(instance_id, "instance_id", 2**31 - 1)
        row = _data(await _client().get_workflow_instance(project_code, definition_code, instance_id))
        if str(row.get("id")) != instance_id:
            raise ToolError("DS 实例响应缺少匹配的实例 ID。")
        result = InstanceSummary.model_validate(row)
        _record_tool_audit(name, "success")
        return result
    except DSClientError as exc:
        _record_tool_audit(name, f"error:{exc.code}")
        raise ToolError(f"DS 工作流实例查询失败（{exc.code}）") from exc
    except (ToolError, ValueError):
        _record_tool_audit(name, "error:response_validation")
        raise


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_get_instance_tasks(project_code: str, definition_code: str, instance_id: str) -> InstanceTasksResponse:
    """读取指定工作流实例的任务状态；不返回日志或任务参数。"""
    try:
        _require_numeric_id(project_code, "project_code")
        _require_numeric_id(definition_code, "definition_code")
        _require_numeric_id(instance_id, "instance_id", 2**31 - 1)
        payload = await _client().list_instance_tasks(project_code, definition_code, instance_id)
        result = _task_instance_summaries(payload, project_code, definition_code, instance_id)
        _record_tool_audit("dolphinscheduler_get_instance_tasks", "success")
        return result
    except DSClientError as exc:
        _record_tool_audit("dolphinscheduler_get_instance_tasks", f"error:{exc.code}")
        raise ToolError(f"DS 任务实例查询失败（{exc.code}）：{exc.message}") from exc
    except ToolError:
        _record_tool_audit("dolphinscheduler_get_instance_tasks", "error:response_validation")
        raise


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_list_schedules(project_code: str, process_definition_id: str, page_no: int = 1, page_size: int = 20, definition_code: str | None = None) -> SchedulePage:
    """分页读取工作流定时配置；不预测下次触发时间，也不调用预览或触发操作。"""
    if page_no < 1 or page_size < 1 or page_size > 50:
        raise ToolError("分页参数无效：page_no 至少为 1，page_size 范围为 1–50。")
    try:
        _require_numeric_id(project_code, "project_code")
        _require_numeric_id(process_definition_id, "process_definition_id", 2**31 - 1)
        if definition_code is not None:
            _require_numeric_id(definition_code, "definition_code")
        payload = await _client().list_schedules(project_code, process_definition_id, page_no, page_size, definition_code)
        result = _schedule_page(payload, project_code, process_definition_id, page_no, page_size, definition_code)
        _record_tool_audit("dolphinscheduler_list_schedules", "success")
        return result
    except DSClientError as exc:
        _record_tool_audit("dolphinscheduler_list_schedules", f"error:{exc.code}")
        raise ToolError(f"DS 定时查询失败（{exc.code}）：{exc.message}") from exc
    except ToolError:
        _record_tool_audit("dolphinscheduler_list_schedules", "error:response_validation")
        raise


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_get_task_log(project_code: str, definition_code: str, instance_id: str, task_instance_id: str, skip_line_num: int = 0, limit: int = 200) -> TaskLogSummary:
    """读取有限长度的日志文本前，先核对项目、工作流、实例和任务归属；日志内容按不可信输入处理。"""
    if not task_instance_id.strip() or skip_line_num < 0 or limit < 1 or limit > 2000:
        raise ToolError("日志分页参数无效：目标 ID 必填，skip_line_num 不小于 0，limit 范围为 1–2000。")
    _require_numeric_id(project_code, "project_code")
    _require_numeric_id(definition_code, "definition_code")
    _require_numeric_id(instance_id, "instance_id", 2**31 - 1)
    _require_numeric_id(task_instance_id, "task_instance_id", 2**31 - 1)
    try:
        client = _client()
        task_payload = await client.list_instance_tasks(project_code, definition_code, instance_id)
        rows = _validated_task_rows(task_payload, instance_id=instance_id)
        if not any(str(row.get("taskInstanceId", row.get("id", ""))) == task_instance_id for row in rows):
            raise ToolError("目标 Task Instance 未在指定项目、工作流和实例下核实，已拒绝读取日志。")
        payload = await client.get_task_log(task_instance_id, skip_line_num, limit)
        result = _safe_log_excerpt(payload, task_instance_id, skip_line_num, limit)
        _record_tool_audit("dolphinscheduler_get_task_log", "success")
        return result
    except DSClientError as exc:
        _record_tool_audit("dolphinscheduler_get_task_log", f"error:{exc.code}")
        raise ToolError(f"DS 日志查询失败（{exc.code}）：{exc.message}") from exc
    except ToolError:
        _record_tool_audit("dolphinscheduler_get_task_log", "error:response_validation")
        raise


async def _find_project_by_name(client: DolphinSchedulerClient, name: str) -> tuple[list[ProjectSummary], bool]:
    matches: list[ProjectSummary] = []
    seen: set[str] = set()
    total = None
    for page_no in range(1, 21):
        payload = await client.list_projects(page_no, 50)
        page = _project_page(payload, page_no, 50)
        if page.total is None or (total is not None and page.total != total):
            return matches, False
        total = page.total
        if len(page.items) != min(50, total - len(seen)):
            return matches, False
        for item in page.items:
            if item.projectCode in seen or not item.name or not item.name.strip():
                return matches, False
            seen.add(item.projectCode)
            if item.name == name:
                matches.append(item)
        if page.complete and not page.hasMore:
            return matches, len(seen) == total
    return matches, False


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_preview_workflow_change(project_code: str, definition_code: str, proposed_definition: dict[str, Any], idempotency_key: str) -> WorkflowChangePreview:
    """按精确工作流身份比较变更方案与 DS 当前定义；任务参数仅生成摘要，本工具不会写入 DS。"""
    _require_numeric_id(project_code, "project_code")
    _require_numeric_id(definition_code, "definition_code")
    if len(idempotency_key) < 16 or len(idempotency_key) > 128:
        raise ToolError("idempotency_key 长度必须在 16–128 字符之间。")
    encoded = __import__("json").dumps(proposed_definition, ensure_ascii=False, default=str)
    if len(encoded) > 1_000_000:
        raise ToolError("变更预览内容超过 1 MB 上限。")
    try:
        payload = await _client().get_workflow_definition(project_code, definition_code)
        data = _data(payload)
        if not isinstance(data, dict):
            raise ToolError("DS 工作流响应结构无法识别。")
        root = data.get("processDefinition", data)
        if not isinstance(root, dict):
            raise ToolError("DS 工作流定义结构无法识别。")
        current = dict(root)
        for field in ("taskDefinitionList", "processTaskRelationList", "locations"):
            if field in data:
                current[field] = data[field]
        preview = preview_definition_change(current, proposed_definition)
        from app.ds.deployment import verify_subprocess_bindings
        await verify_subprocess_bindings(_client(), project_code, definition_code, current, proposed_definition)
        if len(preview.changes) > 1000:
            raise ToolError("差异超过 1000 项，拒绝生成不完整预览。")
        job_id, change_id, replay, baseline_digest, proposed_digest, stored_changes, structural_issues = _persist_preview(project_code, definition_code, idempotency_key, proposed_definition, preview)
        result = WorkflowChangePreview.model_validate({
            "projectCode": project_code,
            "definitionCode": definition_code,
            "baselineDigest": baseline_digest,
            "proposedDigest": proposed_digest,
            "changes": stored_changes,
            "structuralIssues": structural_issues,
            "complete": preview.complete,
            "writeEligibility": "blocked_invalid_definition" if structural_issues else "blocked_unverified_task_types",
            "jobId": job_id,
            "changeSetId": change_id,
            "idempotentReplay": replay,
        })
        _record_tool_audit("dolphinscheduler_preview_workflow_change", "preview_only")
        return result
    except (DSClientError, ValueError, JobConflict) as exc:
        code = exc.code if isinstance(exc, DSClientError) else "invalid_definition"
        message = exc.message if isinstance(exc, DSClientError) else str(exc)
        _record_tool_audit("dolphinscheduler_preview_workflow_change", f"error:{code}")
        raise ToolError(f"DS 变更预览失败（{code}）：{message}") from exc


def _mcp_policy() -> PolicySettings:
    return PolicySettings.for_mcp()


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_get_write_boundary() -> McpWriteBoundaryStatus:
    """读取 MCP 执行边界；DS 项目和工作流授权由当前 DS Token 用户 ACL 决定。"""
    settings = _mcp_policy()
    _record_tool_audit("dolphinscheduler_get_write_boundary", "success")
    return McpWriteBoundaryStatus(
        dsAclAuthoritative=True,
        resourcePathMode="prefix_allowlist" if settings.allowed_resource_prefixes else "ds_acl_global",
        resourcePathWhitelistConfigured=bool(settings.allowed_resource_prefixes),
        resourceDeleteGlobalScanConfirmed=settings.resource_delete_global_scan_confirmed,
        message="项目、工作流和动作不使用 MCP allowlist；写操作仍执行 DS API 契约、目标身份、状态、幂等、审计和写后回读校验。",
    )


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_list_workflow_versions(project_code: str, definition_code: str,
                                                  page_no: int = 1, page_size: int = 20) -> DefinitionVersionPage:
    """分页读取指定工作流定义的版本记录。"""
    if page_no < 1 or page_size < 1 or page_size > 50:
        raise ToolError("版本分页参数无效。")
    _require_numeric_id(project_code, "project_code")
    _require_numeric_id(definition_code, "definition_code")
    try:
        payload = await _client().list_workflow_versions(project_code, definition_code, page_no, page_size)
        result = _version_page(payload, project_code, page_no, page_size, definition_code=definition_code)
        _record_tool_audit("dolphinscheduler_list_workflow_versions", "success")
        return result
    except DSClientError as exc:
        _record_tool_audit("dolphinscheduler_list_workflow_versions", f"error:{exc.code}")
        raise ToolError(f"DS 工作流版本查询失败（{exc.code}）") from exc
    except ToolError:
        _record_tool_audit("dolphinscheduler_list_workflow_versions", "error:response_validation")
        raise


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_list_task_versions(project_code: str, task_code: str,
                                              page_no: int = 1, page_size: int = 20) -> DefinitionVersionPage:
    """分页读取指定任务定义的版本记录。"""
    if page_no < 1 or page_size < 1 or page_size > 50:
        raise ToolError("版本分页参数无效。")
    _require_numeric_id(project_code, "project_code")
    _require_numeric_id(task_code, "task_code")
    try:
        payload = await _client().list_task_versions(project_code, task_code, page_no, page_size)
        result = _version_page(payload, project_code, page_no, page_size, task_code=task_code)
        _record_tool_audit("dolphinscheduler_list_task_versions", "success")
        return result
    except DSClientError as exc:
        _record_tool_audit("dolphinscheduler_list_task_versions", f"error:{exc.code}")
        raise ToolError(f"DS 任务版本查询失败（{exc.code}）") from exc
    except ToolError:
        _record_tool_audit("dolphinscheduler_list_task_versions", "error:response_validation")
        raise


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_discover_task_types(project_code: str, page_no: int = 1,
                                               page_size: int = 20) -> TaskTypeDiscovery:
    """观察指定项目内已保存工作流的任务类型分布，并标明本地注册和验证状态。"""
    if page_no < 1 or page_size < 1 or page_size > 50:
        raise ToolError("任务类型观察分页参数无效。")
    _require_numeric_id(project_code, "project_code")
    from app.ds.deployment import _task_registry
    counts: dict[str, dict[str, Any]] = {}
    try:
        page = _workflow_definition_page(await _client().list_workflow_definitions(
            project_code, page_no, page_size), project_code, page_no, page_size)
        for workflow in page.items:
            detail = await _client().get_workflow_definition(project_code, str(workflow.code))
            data = _data(detail)
            root = data.get("processDefinition") or {}
            if str(root.get("code")) != str(workflow.code) or str(root.get("projectCode")) != project_code:
                raise ToolError("任务类型观察遇到工作流身份不一致。")
            rows = data.get("taskDefinitionList")
            if not isinstance(rows, list):
                raise ToolError("任务类型观察遇到不完整任务列表。")
            types = set()
            for task in rows:
                if not isinstance(task, dict) or not task.get("code"):
                    raise ToolError("任务类型观察遇到无效任务记录。")
                kind = task.get("taskType")
                if not isinstance(kind, str) or not kind.strip():
                    raise ToolError("任务类型观察遇到缺失 taskType。")
                item = counts.setdefault(kind, {"taskCount": 0, "workflows": set()})
                item["taskCount"] += 1
                types.add(kind)
            for kind in types:
                counts[kind]["workflows"].add(str(workflow.code))
        registry = _task_registry()
        items = []
        for kind, count in sorted(counts.items()):
            view = registry.inspect({"taskType": kind})
            items.append(ObservedTaskType(taskType=kind, taskCount=count["taskCount"],
                                          workflowCount=len(count["workflows"]),
                                          registration=view.registration, verification=view.verification,
                                          writeEnabled=view.write_enabled))
        result = TaskTypeDiscovery(projectCode=project_code, workflowsScanned=len(page.items),
                                   totalWorkflows=page.total, complete=page.complete, items=items)
        _record_tool_audit("dolphinscheduler_discover_task_types", "success" if page.complete else "partial")
        return result
    except DSClientError as exc:
        _record_tool_audit("dolphinscheduler_discover_task_types", f"error:{exc.code}")
        raise ToolError(f"DS 任务类型观察失败（{exc.code}）") from exc
    except ToolError:
        _record_tool_audit("dolphinscheduler_discover_task_types", "error:response_validation")
        raise


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_list_resources(full_name: str, tenant_code: str, resource_type: str = "FILE",
                                          page_no: int = 1, page_size: int = 20, search: str = "") -> ResourcePage:
    """按资源根路径、租户和类型分页列出资源；不会读取资源正文。"""
    if (not full_name or len(full_name) > 1024 or not tenant_code.strip()
            or resource_type not in {"FILE", "UDF", "ALL"} or page_no < 1 or page_size < 1 or page_size > 50
            or ".." in full_name.split("/") or "\\\\" in full_name):
        raise ToolError("资源路径、tenant、类型或分页参数无效。")
    try:
        response = await _client().list_resources(full_name, tenant_code.strip(), resource_type, page_no, page_size, search)
        page, rows = _page_data(response, ("totalList", "list"), "资源列表")
        items = []
        seen: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                raise ToolError("DS 资源列表含无法识别记录。")
            path = row.get("fullName")
            if not isinstance(path, str) or not path or ".." in path.split("/"):
                raise ToolError("DS 资源路径无效。")
            if path in seen:
                raise ToolError("DS 资源列表含重复路径。")
            seen.add(path)
            items.append({k: row[k] for k in ("id", "name", "fullName", "type", "description", "size", "updateTime") if k in row})
        total, complete, has_more = _page_metadata(page, page_no, page_size, len(rows))
        result = ResourcePage(tenantCode=tenant_code.strip(), resourceType=resource_type, pageNo=page_no,
                              pageSize=page_size, total=total, items=items, complete=complete, hasMore=has_more)
        _record_tool_audit("dolphinscheduler_list_resources", "success" if complete else "partial")
        return result
    except DSClientError as exc:
        _record_tool_audit("dolphinscheduler_list_resources", f"error:{exc.code}")
        raise ToolError(f"DS 资源列表查询失败（{exc.code}）") from exc
    except ToolError:
        _record_tool_audit("dolphinscheduler_list_resources", "error:response_validation")
        raise


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_view_resource(full_name: str, tenant_code: str, skip_line_num: int = 0,
                                         limit: int = 200) -> ResourceContent:
    """读取指定文本资源的有限行数，返回脱敏摘要、哈希和分页信息。"""
    if not full_name or len(full_name) > 1024 or ".." in full_name.split("/") or "\\\\" in full_name:
        raise ToolError("资源路径无效。")
    if not tenant_code.strip() or skip_line_num < 0 or limit < 1 or limit > 2000:
        raise ToolError("资源查看分页参数无效。")
    try:
        payload = await _client().view_resource(full_name, tenant_code.strip(), skip_line_num, limit)
        text = _log_text(_data(payload))
        safe = _safe_log_excerpt({"data": text}, "resource", skip_line_num, limit)
        result = ResourceContent(fullName=full_name, skipLineNum=skip_line_num, limit=limit,
                                 nextSkipLineNum=safe.nextSkipLineNum, complete=safe.complete,
                                 characterCount=len(text), sha256=sha256(text.encode()).hexdigest(), excerpt=safe.excerpt)
        _record_tool_audit("dolphinscheduler_view_resource", "success")
        return result
    except DSClientError as exc:
        _record_tool_audit("dolphinscheduler_view_resource", f"error:{exc.code}")
        raise ToolError(f"DS 资源读取失败（{exc.code}）") from exc
    except ToolError:
        _record_tool_audit("dolphinscheduler_view_resource", "error:response_validation")
        raise


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_diagnose_instance(project_code: str, definition_code: str,
                                             instance_id: str) -> dict[str, Any]:
    """对已核实身份的单个工作流实例执行只读状态诊断，并返回有限任务摘要。"""
    for value, label in ((project_code, "project_code"), (definition_code, "definition_code"),
                         (instance_id, "instance_id")):
        _require_numeric_id(value, label)
    try:
        payload = await _client().get_workflow_instance(project_code, definition_code, instance_id)
        data = _data(payload)
        row = data.get("processInstance") or data
        if (str(row.get("id", row.get("processInstanceId", ""))) != instance_id
                or str(row.get("processDefinitionCode", row.get("processDefinition", definition_code))) != definition_code):
            raise ToolError("DS 实例回读身份不一致。")
        state = str(row.get("state", row.get("executionStatus", "UNKNOWN")))
        tasks_payload = await _client().list_instance_tasks(project_code, definition_code, instance_id)
        tasks = _validated_task_rows(tasks_payload, require_id=False, instance_id=instance_id)
        failed = [{"name": str(t.get("name", ""))[:200], "state": str(t.get("state", ""))[:80],
                   "retryTimes": t.get("retryTimes"), "taskInstanceId": t.get("taskInstanceId", t.get("id"))}
                  for t in tasks if str(t.get("state", "")).upper() in {"FAILURE", "FAILED"}]
        diagnosis = "no_failed_tasks_observed" if tasks and all(t.get("state") for t in tasks) else "unverified"
        return {"projectCode": project_code, "definitionCode": definition_code, "instanceId": instance_id,
                "state": state, "taskCount": len(tasks), "failedTasks": failed,
                "diagnosis": "failed_tasks_present" if failed else diagnosis,
                "readOnly": True}
    except DSClientError as exc:
        raise ToolError(f"DS 实例诊断失败（{exc.code}）") from exc


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_validate_business_result(validator_name: str, context: dict[str, Any]) -> dict[str, Any]:
    """运行服务端显式注册的业务验证器；未注册时始终返回 unverified。"""
    if not validator_name or len(validator_name) > 120 or not isinstance(context, dict):
        raise ToolError("验证器名称或上下文无效。")
    from app.ds.validators import validate
    try:
        result = validate(validator_name, context)
    except Exception as exc:
        raise ToolError(f"业务验证器执行失败（{type(exc).__name__}）") from exc
    return {"status": result.status, "validator": result.validator,
            "summary": result.summary[:1000], "evidence": result.evidence}


@server.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
async def dolphinscheduler_start_workflow(
    project_code: str,
    definition_code: str,
    workflow_name: str,
    idempotency_key: str,
    workflow_version: str = "",
    start_params: dict[str, str] | None = None,
    worker_group: str = "default",
    tenant_code: str = "default",
    paused_instance_id: str = "",
    start_task_code: str = "",
    replay_outputs: dict[str, str] | None = None,
    preview_only: bool = False,
    expected_replay_digest: str = "",
    execution_mode: Literal["INCREMENTAL", "FULL"] | None = None,
    run_date: str | None = None,
) -> WorkflowExecutionResponse:
    """启动 ONLINE 全工作流；可用 INCREMENTAL 默认或 FULL 传空 run_date。接续模式按已核实上游输出运行。"""
    project_code, definition_code, workflow_name = project_code.strip(), definition_code.strip(), workflow_name.strip()
    if not project_code.isdecimal() or not definition_code.isdecimal() or not workflow_name:
        raise ToolError("project_code、definition_code 与 workflow_name 必填")
    if len(idempotency_key) < 16 or len(idempotency_key) > 128:
        raise ToolError("idempotency_key 长度必须在 16–128 字符之间")
    if execution_mode is None:
        if run_date is not None:
            raise ToolError("run_date 必须和 execution_mode 一起传入")
    else:
        if start_params is not None or paused_instance_id or start_task_code or replay_outputs or preview_only:
            raise ToolError("execution_mode 不能与手工参数、接续执行或预览混用")
        if execution_mode == "FULL":
            if run_date not in (None, ""):
                raise ToolError("FULL 模式不接受 run_date；全量以空值运行")
            start_params = {"run_date": ""}
        elif run_date is not None:
            if not re.fullmatch(r"[0-9]{8}", run_date):
                raise ToolError("INCREMENTAL run_date 必须是 yyyyMMdd")
            start_params = {"run_date": run_date}
    deployment = _deployment_for("start_workflow", project_code, definition_code, workflow_name,
                                 workflow_version, idempotency_key)
    deployment.pin_pause(paused_instance_id)
    try:
        result = await deployment.start_workflow(start_params=start_params, worker_group=worker_group.strip(),
                                                 start_task_code=start_task_code, replay_outputs=replay_outputs,
                                                 preview_only=preview_only, expected_replay_digest=expected_replay_digest,
                                                 tenant_code=tenant_code.strip())
    except DSClientError as exc:
        deployment.finish(False)
        _record_tool_audit("dolphinscheduler_start_workflow", f"error:{exc.code}")
        raise ToolError(f"DS 工作流启动失败（{exc.code}），请按 trigger 回读后核对") from exc
    except (ToolError, ValueError, KeyError, TypeError):
        deployment.finish(False)
        _record_tool_audit("dolphinscheduler_start_workflow", "error:dispatch_or_readback")
        raise
    if preview_only:
        _record_tool_audit("dolphinscheduler_start_workflow", "preview_only")
        return WorkflowExecutionResponse(projectCode=project_code, definitionCode=definition_code,
            workflowName=workflow_name, workflowVersion=str(result["version"]), accepted=False,
            triggerCode="", instanceIds=[], backfill=False, verified=False, replayDigest=result["replayDigest"],
            parameterBytes=result["parameterBytes"], arraySizes=result["arraySizes"],
            executionMode=execution_mode)
    _record_tool_audit("dolphinscheduler_start_workflow", "accepted_verified")
    return WorkflowExecutionResponse(projectCode=project_code, definitionCode=definition_code,
                                     workflowName=workflow_name, workflowVersion=str(result["version"]),
                                     accepted=True, triggerCode=result["triggerCode"],
                                     instanceIds=result["instanceIds"], backfill=False, verified=True,
                                     executionMode=execution_mode)


@server.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
async def dolphinscheduler_start_workflow_task(
    project_code: str,
    definition_code: str,
    workflow_name: str,
    task_code: str,
    idempotency_key: str,
    execution_mode: Literal["INCREMENTAL", "FULL"] = "INCREMENTAL",
    run_date: str | None = None,
    workflow_version: str = "",
    worker_group: str = "default",
    tenant_code: str = "default",
) -> WorkflowExecutionResponse:
    """从指定叶子 SQL/SHELL 节点开始，只运行该节点。INCREMENTAL 默认使用工作流 run_date；FULL 显式传空 run_date。"""
    project_code, definition_code, workflow_name, task_code = (
        project_code.strip(), definition_code.strip(), workflow_name.strip(), task_code.strip())
    if not project_code.isdecimal() or not definition_code.isdecimal() or not workflow_name:
        raise ToolError("project_code、definition_code 与 workflow_name 必填")
    if not task_code.isdecimal():
        raise ToolError("task_code 必须为数字")
    if len(idempotency_key) < 16 or len(idempotency_key) > 128:
        raise ToolError("idempotency_key 长度必须在 16–128 字符之间")
    if execution_mode == "INCREMENTAL" and run_date is not None and not re.fullmatch(r"[0-9]{8}", run_date):
        raise ToolError("INCREMENTAL run_date 必须是 yyyyMMdd")
    if execution_mode == "FULL" and run_date not in (None, ""):
        raise ToolError("FULL 模式不接受 run_date；全量以空值运行")
    deployment = _deployment_for("start_workflow_task", project_code, definition_code, workflow_name,
                                 workflow_version, idempotency_key)
    try:
        result = await deployment.start_workflow(task_only_code=task_code, execution_mode=execution_mode,
                                                 run_date=run_date, worker_group=worker_group.strip(),
                                                 tenant_code=tenant_code.strip())
    except DSClientError as exc:
        deployment.finish(False)
        _record_tool_audit("dolphinscheduler_start_workflow_task", f"error:{exc.code}")
        raise ToolError(f"DS 任务级工作流启动失败（{exc.code}），请按 trigger 回读后核对") from exc
    except (ToolError, ValueError, KeyError, TypeError):
        deployment.finish(False)
        _record_tool_audit("dolphinscheduler_start_workflow_task", "error:dispatch_or_readback")
        raise
    _record_tool_audit("dolphinscheduler_start_workflow_task", "accepted_verified")
    return WorkflowExecutionResponse(
        projectCode=project_code, definitionCode=definition_code, workflowName=workflow_name,
        workflowVersion=str(result["version"]), accepted=True, triggerCode=result["triggerCode"],
        instanceIds=result["instanceIds"], backfill=False, verified=True,
        executionMode=result.get("executionMode"), startTaskCode=result.get("startTaskCode"))


@server.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
async def dolphinscheduler_backfill_workflow(
    project_code: str,
    definition_code: str,
    workflow_name: str,
    start_time: str,
    end_time: str,
    idempotency_key: str,
    workflow_version: str = "",
    start_params: dict[str, str] | None = None,
    worker_group: str = "default",
    tenant_code: str = "default",
) -> WorkflowExecutionResponse:
    """对明确指定且最长 30 天的时间窗补数；只有触发记录回读核实后才报告已受理。"""
    project_code, definition_code, workflow_name = project_code.strip(), definition_code.strip(), workflow_name.strip()
    if not project_code.isdecimal() or not definition_code.isdecimal() or not workflow_name:
        raise ToolError("project_code、definition_code 与 workflow_name 必填")
    if len(idempotency_key) < 16 or len(idempotency_key) > 128:
        raise ToolError("idempotency_key 长度必须在 16–128 字符之间")
    deployment = _deployment_for("backfill_workflow", project_code, definition_code, workflow_name,
                                 workflow_version, idempotency_key)
    try:
        result = await deployment.start_workflow(start_params=start_params, worker_group=worker_group.strip(),
                                                 tenant_code=tenant_code.strip(), backfill_start=start_time,
                                                 backfill_end=end_time)
    except DSClientError as exc:
        deployment.finish(False)
        _record_tool_audit("dolphinscheduler_backfill_workflow", f"error:{exc.code}")
        raise ToolError(f"DS 工作流补数失败（{exc.code}），请按 trigger 回读后核对") from exc
    except (ToolError, ValueError, KeyError, TypeError):
        deployment.finish(False)
        _record_tool_audit("dolphinscheduler_backfill_workflow", "error:dispatch_or_readback")
        raise
    _record_tool_audit("dolphinscheduler_backfill_workflow", "accepted_verified")
    return WorkflowExecutionResponse(projectCode=project_code, definitionCode=definition_code,
                                     workflowName=workflow_name, workflowVersion=str(result["version"]),
                                     accepted=True, triggerCode=result["triggerCode"],
                                     instanceIds=result["instanceIds"], backfill=True, verified=True)


@server.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
async def dolphinscheduler_instance_action(
    project_code: str,
    definition_code: str,
    workflow_name: str,
    instance_id: str,
    action: str,
    idempotency_key: str,
    workflow_version: str = "",
) -> InstanceActionResponse:
    """对指定实例执行一次经状态校验的暂停、停止、恢复、重跑或失败节点重试，并回读同一实例。"""
    project_code, definition_code, workflow_name, instance_id = (
        project_code.strip(), definition_code.strip(), workflow_name.strip(), instance_id.strip())
    if not project_code.isdecimal() or not definition_code.isdecimal() or not instance_id.isdecimal() or not workflow_name:
        raise ToolError("项目、工作流、实例和 workflow_name 必须匹配有效 DS 标识")
    if len(idempotency_key) < 16 or len(idempotency_key) > 128:
        raise ToolError("idempotency_key 长度必须在 16–128 字符之间")
    deployment = _deployment_for("instance_action", project_code, definition_code, workflow_name,
                                 workflow_version, idempotency_key)
    try:
        result = await deployment.instance_action(instance_id, action)
    except DSClientError as exc:
        deployment.finish(False)
        _record_tool_audit("dolphinscheduler_instance_action", f"error:{exc.code}")
        raise ToolError(f"DS 实例动作失败（{exc.code}），请回读实例状态") from exc
    except (ToolError, ValueError, KeyError, TypeError):
        deployment.finish(False)
        _record_tool_audit("dolphinscheduler_instance_action", "error:dispatch_or_readback")
        raise
    _record_tool_audit("dolphinscheduler_instance_action", "accepted_verified")
    return InstanceActionResponse(projectCode=project_code, definitionCode=definition_code,
                                  instanceId=instance_id, action=action,
                                  stateBefore=result["stateBefore"], stateAfter=result["stateAfter"],
                                  transitionConfirmed=result["transitionConfirmed"], accepted=True, verified=True)


@server.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
async def dolphinscheduler_rollback_workflow_version(
    project_code: str,
    definition_code: str,
    workflow_name: str,
    target_version: int,
    idempotency_key: str,
    workflow_version: str = "",
) -> WorkflowRollbackResponse:
    """将一个 OFFLINE 工作流切换到已核验的历史版本。尽管 DS 3.2 将接口定义为 GET，此操作仍会写入 DS。"""
    project_code, definition_code, workflow_name = project_code.strip(), definition_code.strip(), workflow_name.strip()
    _require_numeric_id(project_code, "project_code")
    _require_numeric_id(definition_code, "definition_code")
    if type(target_version) is not int or target_version < 1 or len(idempotency_key) < 16 or len(idempotency_key) > 128:
        raise ToolError("历史版本或幂等键无效")
    deployment = _deployment_for("rollback_workflow_version", project_code, definition_code, workflow_name,
                                 workflow_version, idempotency_key)
    try:
        result = await deployment.rollback_workflow_version(target_version)
        root = result["definition"]
        _record_tool_audit("dolphinscheduler_rollback_workflow_version", "success_verified")
        return WorkflowRollbackResponse(projectCode=project_code, definitionCode=definition_code,
                                        workflowName=workflow_name, version=str(root["version"]),
                                        releaseState=root["releaseState"], schedulePreserved=True, verified=True)
    except DSClientError as exc:
        deployment.finish(False)
        _record_tool_audit("dolphinscheduler_rollback_workflow_version", f"error:{exc.code}")
        raise ToolError(f"DS 历史版本切换失败（{exc.code}），请回读当前版本与调度") from exc
    except (ToolError, ValueError, KeyError, TypeError):
        deployment.finish(False)
        _record_tool_audit("dolphinscheduler_rollback_workflow_version", "error:readback_required")
        raise


@server.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
async def dolphinscheduler_write_resource_text(
    project_code: str,
    full_name: str,
    tenant_code: str,
    content: str,
    idempotency_key: str,
    update: bool = False,
    expected_sha256: str | None = None,
) -> ResourceWriteResponse:
    """在可选资源路径前缀范围内创建或更新文本资源；未配置前缀时由 DS ACL 决定范围。"""
    from app.ds.resources import ResourceDeployment
    project_code, full_name, tenant_code = project_code.strip(), full_name.strip(), tenant_code.strip()
    _require_numeric_id(project_code, "project_code")
    if len(idempotency_key) < 16 or len(idempotency_key) > 128:
        raise ToolError("idempotency_key 长度必须在 16–128 字符之间")
    policy = _mcp_policy()
    try:
        client = _client()
        resource = ResourceDeployment(client, SessionLocal, policy, project_code, tenant_code,
                                      full_name, idempotency_key)
        resource.validate_target()
        result = await resource.write_text(content, update=update, expected_sha256=expected_sha256)
        _record_tool_audit("dolphinscheduler_write_resource_text", "success_verified")
        return ResourceWriteResponse(projectCode=project_code, fullName=full_name, tenantCode=tenant_code,
                                     verified=True, sha256=result.get("sha256"),
                                     resourceId=result.get("resourceId"),
                                     idempotentReplay=bool(result.get("idempotentReplay")))
    except PermissionError as exc:
        _record_tool_audit("dolphinscheduler_write_resource_text", "blocked:resource_policy_or_approval")
        raise ToolError(str(exc)) from exc
    except DSClientError as exc:
        _record_tool_audit("dolphinscheduler_write_resource_text", f"error:{exc.code}")
        raise ToolError(f"DS 资源写入失败（{exc.code}），请回读资源") from exc
    except (ValueError, KeyError, TypeError) as exc:
        _record_tool_audit("dolphinscheduler_write_resource_text", "error:resource_validation")
        raise ToolError(f"资源写入校验失败：{exc}") from exc


@server.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
async def dolphinscheduler_delete_resource(
    project_code: str,
    full_name: str,
    tenant_code: str,
    idempotency_key: str,
) -> ResourceWriteResponse:
    """删除已核实无引用的文本资源；路径受可选前缀和 DS ACL 共同约束。"""
    from app.ds.resources import ResourceDeployment
    project_code, full_name, tenant_code = project_code.strip(), full_name.strip(), tenant_code.strip()
    _require_numeric_id(project_code, "project_code")
    if len(idempotency_key) < 16 or len(idempotency_key) > 128:
        raise ToolError("idempotency_key 长度必须在 16–128 字符之间")
    policy = _mcp_policy()
    try:
        client = _client()
        resource = ResourceDeployment(client, SessionLocal, policy, project_code, tenant_code,
                                      full_name, idempotency_key)
        resource.validate_target()
        result = await resource.delete()
        _record_tool_audit("dolphinscheduler_delete_resource", "success_verified")
        return ResourceWriteResponse(projectCode=project_code, fullName=full_name, tenantCode=tenant_code,
                                     verified=True, deleted=True,
                                     idempotentReplay=bool(result.get("idempotentReplay")))
    except PermissionError as exc:
        _record_tool_audit("dolphinscheduler_delete_resource", "blocked:resource_policy_or_approval")
        raise ToolError(str(exc)) from exc
    except DSClientError as exc:
        _record_tool_audit("dolphinscheduler_delete_resource", f"error:{exc.code}")
        raise ToolError(f"DS 资源删除失败（{exc.code}），请回读资源") from exc
    except (ValueError, KeyError, TypeError) as exc:
        _record_tool_audit("dolphinscheduler_delete_resource", "error:resource_validation")
        raise ToolError(f"资源删除校验失败：{exc}") from exc


@server.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
async def dolphinscheduler_create_project(
    name: str,
    idempotency_key: str,
    description: str = "",
) -> ProjectCreateResponse:
    """按 DS Token 用户权限创建项目，并通过 DS 项目列表回读确认结果。"""
    clean_name = name.strip()
    clean_description = description.strip()
    if not clean_name or len(clean_name) > 120:
        raise ToolError("项目名称必须为 1–120 个字符。")
    if len(idempotency_key) < 16 or len(idempotency_key) > 128:
        raise ToolError("idempotency_key 长度必须在 16–128 字符之间。")
    try:
        client = _client()
        capabilities = await client.discover_capabilities()
        operation = next((
            item for item in capabilities.get("operations", [])
            if item.get("method") == "POST" and item.get("path") == "/projects" and item.get("operationId") == "createProject"
        ), None)
        if operation is None:
            raise ToolError("目标 DS 未通过 POST /projects createProject 契约核验。")

        ensure_schema(engine)
        request = {"name": clean_name, "description": clean_description}
        with SessionLocal() as session:
            job, created_job = create_job(
                session, kind="project_create", idempotency_key=idempotency_key,
                request=request, provider_id="mcp",
            )
            if not created_job:
                if job.status == "succeeded" and job.project_code:
                    existing_code = str(job.project_code)
                    # Release the database connection before reading the current account's catalog.
                    session.close()
                    matches, complete = await _find_project_by_name(client, clean_name)
                    if not complete or len(matches) != 1 or matches[0].projectCode != existing_code:
                        _record_tool_audit("dolphinscheduler_create_project", "error:replay_unverified")
                        raise ToolError("当前账号无法唯一核实原项目，请核对项目目录；未重发创建请求。")
                    _record_tool_audit("dolphinscheduler_create_project", "idempotent_replay")
                    return ProjectCreateResponse(projectCode=existing_code, name=clean_name, created=False, verified=True, status="idempotent_replay")
                raise ToolError("该项目创建幂等键已有未决作业；先回读作业和项目列表，不要重发创建。")
            transition_job(session, job, status="planning", stage="project_name_preflight", expected_revision=job.revision)
            session.commit()
            job_id = job.id

        try:
            matches, complete = await _find_project_by_name(client, clean_name)
        except DSClientError as exc:
            _finish_project_job(job_id, status="failed", stage="project_preflight_failed",
                                outcome="failed", error_code=exc.code)
            _record_tool_audit("dolphinscheduler_create_project", f"error:{exc.code}")
            raise ToolError(f"DS 项目预检失败（{exc.code}）：{exc.message}") from exc
        except ToolError:
            _finish_project_job(job_id, status="failed", stage="project_preflight_failed",
                                outcome="failed", error_code="preflight_validation")
            _record_tool_audit("dolphinscheduler_create_project", "error:preflight_validation")
            raise
        if not complete:
            _finish_project_job(job_id, status="failed", stage="preflight_incomplete",
                                outcome="failed", error_code="preflight_incomplete")
            _record_tool_audit("dolphinscheduler_create_project", "error:preflight_incomplete")
            raise ToolError("DS 项目列表分页未证明完整，拒绝创建以避免项目重名。")
        if len(matches) > 1:
            _finish_project_job(job_id, status="failed", stage="preflight_ambiguous",
                                outcome="failed", error_code="preflight_ambiguous")
            _record_tool_audit("dolphinscheduler_create_project", "error:preflight_ambiguous")
            raise ToolError("DS 中已有多个同名项目，无法唯一定位。")
        if matches:
            project = matches[0]
            with SessionLocal() as session:
                job = session.get(AgentJob, job_id)
                if job is None:
                    raise ToolError("项目创建作业记录丢失，未执行 DS 写操作。")
                job.project_code = project.projectCode
                transition_job(session, job, status="succeeded", stage="existing_project_reused", expected_revision=job.revision)
                record_tool_call(session, job_id=job.id, tool_name="dolphinscheduler_create_project", operation_id="createProject", request=request, outcome="already_exists", ds_object_id=project.projectCode)
                session.commit()
            _record_tool_audit("dolphinscheduler_create_project", "already_exists")
            return ProjectCreateResponse(projectCode=project.projectCode, name=clean_name, created=False, verified=True, status="already_exists")

        with SessionLocal() as session:
            job = session.get(AgentJob, job_id)
            if job is None:
                raise ToolError("项目创建作业记录丢失，未执行 DS 写操作。")
            transition_job(session, job, status="executing", stage="create_project", expected_revision=job.revision)
            session.commit()

        try:
            await client.create_project(clean_name, clean_description)
        except DSClientError as exc:
            if exc.code not in {"outcome_unknown", "connection_failed"}:
                _finish_project_job(job_id, status="failed", stage="project_create_rejected",
                                    outcome="failed", error_code=exc.code)
                raise
            try:
                matches, complete = await _find_project_by_name(client, clean_name)
            except (DSClientError, ToolError) as read_exc:
                read_code = read_exc.code if isinstance(read_exc, DSClientError) else "readback_validation"
                _finish_project_job(job_id, status="reconcile_required", stage="create_outcome_unknown",
                                    outcome="reconcile_required", error_code=read_code)
                raise ToolError("创建请求结果未知且回读失败；不要重试，请先人工检查。") from exc
            if complete and len(matches) == 1:
                project = matches[0]
                with SessionLocal() as session:
                    job = session.get(AgentJob, job_id)
                    if job is not None:
                        job.project_code = project.projectCode
                        transition_job(session, job, status="succeeded", stage="reconciled_by_name", expected_revision=job.revision)
                        record_tool_call(session, job_id=job.id, tool_name="dolphinscheduler_create_project", operation_id="createProject", request=request, outcome="reconciled", ds_object_id=project.projectCode, error_code=exc.code)
                        session.commit()
                _record_tool_audit("dolphinscheduler_create_project", "reconciled_after_unknown")
                return ProjectCreateResponse(projectCode=project.projectCode, name=clean_name, created=True, verified=True, status="reconciled")
            _finish_project_job(job_id, status="reconcile_required", stage="create_outcome_unknown",
                                outcome="reconcile_required", error_code=exc.code)
            raise ToolError("创建请求结果未知且 DS 项目列表无法确认；不要重试，请先人工检查。") from exc

        try:
            matches, complete = await _find_project_by_name(client, clean_name)
        except (DSClientError, ToolError) as read_exc:
            read_code = read_exc.code if isinstance(read_exc, DSClientError) else "readback_validation"
            _finish_project_job(job_id, status="reconcile_required", stage="project_readback_incomplete",
                                outcome="reconcile_required", error_code=read_code)
            raise ToolError("DS 已接受创建请求，但项目名称回读失败；不要重试，请先人工检查。") from read_exc
        if not complete or len(matches) != 1:
            _finish_project_job(job_id, status="reconcile_required", stage="project_readback_incomplete",
                                outcome="reconcile_required", error_code="readback_incomplete")
            raise ToolError("DS 已接受创建请求，但项目名称回读未能唯一确认；不要重试，请先人工检查。")

        project = matches[0]
        with SessionLocal() as session:
            job = session.get(AgentJob, job_id)
            if job is None:
                raise ToolError("项目已创建，但本地作业回执丢失；请按项目名称回读确认，不要重试。")
            job.project_code = project.projectCode
            transition_job(session, job, status="succeeded", stage="project_readback_verified", expected_revision=job.revision)
            record_tool_call(session, job_id=job.id, tool_name="dolphinscheduler_create_project", operation_id="createProject", request=request, outcome="success_verified", ds_object_id=project.projectCode)
            session.commit()
        _record_tool_audit("dolphinscheduler_create_project", "success_verified")
        return ProjectCreateResponse(projectCode=project.projectCode, name=clean_name, created=True, verified=True, status="created")
    except ToolError:
        raise
    except (DSClientError, JobConflict) as exc:
        code = exc.code if isinstance(exc, DSClientError) else "job_conflict"
        message = exc.message if isinstance(exc, DSClientError) else str(exc)
        if "job_id" in locals() and code != "job_conflict":
            _finish_project_job(job_id, status="reconcile_required", stage="create_outcome_unknown",
                                outcome="reconcile_required", error_code=code)
        _record_tool_audit("dolphinscheduler_create_project", f"error:{code}")
        raise ToolError(f"DS 项目创建失败（{code}）：{message}") from exc
    except Exception as exc:
        if "job_id" in locals() and "client" in locals():
            _finish_project_job(job_id, status="reconcile_required", stage="create_unexpected_error",
                                outcome="reconcile_required", error_code=type(exc).__name__[:80])
        _record_tool_audit("dolphinscheduler_create_project", f"error:{type(exc).__name__[:60]}")
        raise ToolError("DS 项目创建发生未预期错误；请按名称核对项目列表，禁止直接重试。") from exc




def _validation_error_summary(exc: Exception) -> str:
    if hasattr(exc, "errors"):
        locations = []
        for item in exc.errors():
            location = ".".join(str(part) for part in item.get("loc", ()))
            locations.append(f"{location}:{item.get('type', 'invalid')}")
        return "; ".join(locations[:5]) or "invalid_input"
    return "invalid_input"


def _parse_steps(steps: list[dict[str, Any]]) -> list[Step]:
    try:
        parsed = [Step.model_validate(item) for item in steps]
    except Exception as exc:
        raise ToolError(f"steps 不符合支持的 SHELL/SQL/SUB_PROCESS/PYTHON/SPARK 步骤契约（{_validation_error_summary(exc)}）") from exc
    if not parsed:
        raise ToolError("steps 不能为空")
    return parsed


def _deployment_for(tool_name: str, project: str, code: str, name: str, version: str, key: str) -> Deployment:
    try:
        client = _client()
    except DSClientError as exc:
        raise ToolError(f"DS 配置无效：{exc.message}") from exc
    return Deployment(client, SessionLocal, tool_name, project, code, name, version, key)


@server.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
async def dolphinscheduler_create_workflow_offline(
    project_code: str,
    workflow_name: str,
    steps: list[dict[str, Any]],
    idempotency_key: str,
    worker_group: str = "",
    description: str = "",
    global_params: list[dict[str, Any]] | None = None,
    timeout: int = 0,
    execution_type: str = "PARALLEL",
) -> WorkflowDeployResponse:
    """按步骤创建 OFFLINE 工作流；重复调用返回既有工作流验收结果，不覆盖。"""
    project_code = project_code.strip()
    workflow_name = workflow_name.strip()
    if not project_code.isdecimal() or not workflow_name:
        raise ToolError("project_code 与 workflow_name 必填")
    if len(idempotency_key) < 16 or len(idempotency_key) > 128:
        raise ToolError("idempotency_key 长度必须在 16–128 字符之间")
    steps_parsed = _parse_steps(steps)
    deployment = _deployment_for("create_workflow_offline", project_code, "", workflow_name, "", idempotency_key)
    try:
        root = await deployment.create(steps_parsed, worker_group.strip(), description=description,
                                       global_params=global_params, timeout=timeout, execution_type=execution_type)
    except DSClientError as exc:
        deployment.finish(False)
        _record_tool_audit("dolphinscheduler_create_workflow_offline", f"error:{exc.code}")
        raise ToolError(f"DS 工作流创建失败（{exc.code}）：{exc.message}") from exc
    except (ToolError, ValueError, KeyError, TypeError):
        deployment.finish(False)
        _record_tool_audit("dolphinscheduler_create_workflow_offline", "error:deployment_reconcile_required")
        raise
    _record_tool_audit("dolphinscheduler_create_workflow_offline", "success_verified")
    return WorkflowDeployResponse(source="dolphinscheduler", projectCode=project_code,
                                  definitionCode=root["definitionCode"], workflowName=workflow_name,
                                  version=root["version"], releaseState=root["releaseState"],
                                  verified=root["verified"], created=bool(root.get("created")) )


@server.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
async def dolphinscheduler_clone_workflow_offline(
    project_code: str,
    source_definition_code: str,
    workflow_name: str,
    idempotency_key: str,
    source_workflow_version: str = "",
    worker_group: str = "",
) -> WorkflowCloneResponse:
    """将当前可读取且仅含已支持任务类型的工作流克隆为新的 OFFLINE 定义。"""
    project_code, source_definition_code, workflow_name = (
        project_code.strip(), source_definition_code.strip(), workflow_name.strip())
    _require_numeric_id(project_code, "project_code")
    _require_numeric_id(source_definition_code, "source_definition_code")
    if not workflow_name or len(workflow_name) > 120 or len(idempotency_key) < 16 or len(idempotency_key) > 128:
        raise ToolError("目标名称或幂等键长度无效")
    if workflow_name == source_definition_code:
        raise ToolError("新工作流名称无效")
    try:
        source = _data(await _client().get_workflow_definition(project_code, source_definition_code))
        root = source.get("processDefinition") or {}
        if (str(root.get("code")) != source_definition_code or
                str(root.get("projectCode")) != project_code or
                (source_workflow_version and str(root.get("version")) != source_workflow_version)):
            raise ToolError("源工作流身份或版本不匹配")
        task_rows = source.get("taskDefinitionList")
        relation_rows = source.get("processTaskRelationList")
        if not isinstance(task_rows, list) or not isinstance(relation_rows, list) or not task_rows:
            raise ToolError("源工作流缺少完整任务或依赖")
        if validate_definition_structure(source):
            raise ToolError("源工作流 DAG 无效，拒绝克隆")
        tasks = {}
        workers = set()
        for task in task_rows:
            code = str(task.get("code"))
            kind = task.get("taskType")
            if kind not in {"SQL", "SHELL", "SUB_PROCESS"}:
                raise ToolError(f"源工作流含未适配任务类型 {kind}，拒绝克隆")
            params = task.get("taskParams")
            if isinstance(params, str):
                params = json.loads(params)
            if not isinstance(params, dict):
                raise ToolError("源工作流任务参数不是对象")
            from app.ds.deployment import validate_task_params
            params = validate_task_params(kind, params)
            if params.get("resourceList") or task.get("resourceIds") not in (None, ""):
                raise ToolError("源工作流含资源引用，当前克隆工具不会复制资源")
            defaults = {"flag": "YES", "isCache": "NO", "taskPriority": "MEDIUM",
                        "taskExecuteType": "BATCH", "timeoutFlag": "CLOSE",
                        "timeoutNotifyStrategy": "WARN", "timeout": 0, "delayTime": 0,
                        "taskGroupId": 0, "taskGroupPriority": 0, "cpuQuota": -1, "memoryMax": -1}
            if any(task.get(k) != v for k, v in defaults.items()):
                raise ToolError("源工作流含当前模板不能无损保留的任务执行配置")
            worker = task.get("workerGroup") or "default"
            workers.add(worker)
            tasks[code] = (task, params)
        if len(workers) != 1 or (worker_group and worker_group not in workers):
            raise ToolError("源任务 worker group 不一致或克隆参数不同")
        dependencies = {code: [] for code in tasks}
        for edge in relation_rows:
            source_code, target_code = str(edge.get("preTaskCode")), str(edge.get("postTaskCode"))
            condition = edge.get("conditionParams") or {}
            if isinstance(condition, str):
                condition = json.loads(condition)
            if (edge.get("conditionType") != "NONE" or condition not in ({}, None)
                    or target_code not in tasks or (source_code != "0" and source_code not in tasks)):
                raise ToolError("源工作流含未适配条件或关系")
            if source_code != "0":
                dependencies[target_code].append(source_code)
        try:
            order = list(TopologicalSorter(dependencies).static_order())
        except CycleError as exc:
            raise ToolError("源工作流 DAG 存在循环") from exc
        locations = root.get("locations") or "[]"
        if isinstance(locations, str):
            locations = json.loads(locations)
        if (not isinstance(locations, list) or len(locations) != len(tasks)
                or {str(p.get("taskCode")) for p in locations if isinstance(p, dict)} != set(tasks)):
            raise ToolError("源工作流坐标不完整")
        task_layout = {str(p["taskCode"]): {"x": p.get("x"), "y": p.get("y")} for p in locations}
        steps = []
        for code in order:
            task, params = tasks[code]
            options = {"id": code, "name": task["name"], "description": task.get("description") or "",
                       "dependencies": dependencies[code], "task_type": task["taskType"],
                       "environment_code": int(task.get("environmentCode", -1)),
                       "fail_retry_times": int(task.get("failRetryTimes", 0)),
                       "fail_retry_interval": int(task.get("failRetryInterval", 1))}
            if task["taskType"] == "SHELL":
                options["command"] = params["rawScript"]
            else:
                options["task_params"] = params
            steps.append(Step.model_validate(options))
        global_params = root.get("globalParams") or "[]"
        if isinstance(global_params, str):
            global_params = json.loads(global_params)
        deployment = _deployment_for("create_workflow_offline", project_code, "", workflow_name, "", idempotency_key)
        result = await deployment.create(steps, next(iter(workers)), description=root.get("description") or "",
                                         global_params=global_params, timeout=int(root.get("timeout") or 0),
                                         execution_type=root.get("executionType") or "PARALLEL", task_layout=task_layout)
        _record_tool_audit("dolphinscheduler_clone_workflow_offline", "success_verified")
        return WorkflowCloneResponse(projectCode=project_code, sourceDefinitionCode=source_definition_code,
                                     sourceVersion=str(root["version"]), definitionCode=result["definitionCode"],
                                     workflowName=workflow_name, version=result["version"],
                                     releaseState=result["releaseState"], verified=True)
    except DSClientError as exc:
        _record_tool_audit("dolphinscheduler_clone_workflow_offline", f"error:{exc.code}")
        raise ToolError(f"DS 工作流克隆失败（{exc.code}）") from exc
    except (ToolError, ValueError, KeyError, TypeError):
        _record_tool_audit("dolphinscheduler_clone_workflow_offline", "error:clone_preflight")
        raise


@server.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
async def dolphinscheduler_save_workflow_offline(
    project_code: str,
    definition_code: str,
    workflow_name: str,
    steps: list[dict[str, Any]],
    idempotency_key: str,
    workflow_version: str = "",
    worker_group: str = "",
    creation_key: str = "",
    description: str | None = None,
    global_params: list[dict[str, Any]] | None = None,
    timeout: int | None = None,
    execution_type: str | None = None,
) -> WorkflowDeployResponse:
    """核对既有 OFFLINE 工作流与本次步骤一致后保存；不一致或身份缺失时拒绝。"""
    project_code = project_code.strip()
    definition_code = definition_code.strip()
    workflow_name = workflow_name.strip()
    if not project_code.isdecimal() or not definition_code.isdecimal() or not workflow_name:
        raise ToolError("project_code、definition_code 与 workflow_name 必填")
    if len(idempotency_key) < 16 or len(idempotency_key) > 128:
        raise ToolError("idempotency_key 长度必须在 16–128 字符之间")
    steps_parsed = _parse_steps(steps)
    deployment = _deployment_for("save_workflow_offline", project_code, definition_code, workflow_name, workflow_version, idempotency_key)
    existing = await deployment.find()
    if not existing or existing != definition_code:
        raise ToolError("目标工作流不存在，拒绝保存；请先创建工作流或选择复用已有工作流")
    root, _ = await deployment.snapshot()
    if root.get("releaseState") != "OFFLINE":
        raise ToolError("工作流必须先置为 OFFLINE 才能保存")
    data = await deployment.definition()
    codes = {t["name"]: t["code"] for t in data["taskDefinitionList"]}
    if not codes:
        raise ToolError("工作流没有任务，拒绝保存")
    root = data["processDefinition"]
    if description is None:
        description = root.get("description") or ""
    if global_params is None:
        current = root.get("globalParams") or "[]"
        global_params = json.loads(current) if isinstance(current, str) else current
    if timeout is None:
        timeout = int(root.get("timeout") or 0)
    if execution_type is None:
        execution_type = root.get("executionType") or "PARALLEL"
    from app.ds.deployment import definition_fields, verify_definition
    fields = definition_fields(workflow_name, steps_parsed, [codes[s.name] for s in steps_parsed], worker_group.strip(),
                               description=description, global_params=global_params, timeout=timeout,
                               execution_type=execution_type)
    verify_definition(data, fields)
    _record_tool_audit("dolphinscheduler_save_workflow_offline", "success_verified")
    return WorkflowDeployResponse(source="dolphinscheduler", projectCode=project_code,
                                  definitionCode=definition_code, workflowName=workflow_name,
                                  version=str(root["version"]), releaseState=root["releaseState"],
                                  verified=True)


@server.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
async def dolphinscheduler_update_workflow_offline(
    project_code: str,
    definition_code: str,
    workflow_name: str,
    task_updates: list[dict[str, Any]],
    idempotency_key: str,
    workflow_version: str = "",
    paused_instance_id: str = "",
) -> WorkflowUpdateResponse:
    """更新 OFFLINE 工作流中的已验证 SQL/SHELL/SUB_PROCESS/PYTHON taskParams 字段及 SPARK.mainArgs；SUB_PROCESS 可绑定同项目当前 ONLINE 且存在于完整版本历史中的版本。保留其他任务、DAG、全局参数及调度。"""
    project_code = project_code.strip()
    definition_code = definition_code.strip()
    workflow_name = workflow_name.strip()
    if not project_code.isdecimal() or not definition_code.isdecimal() or not workflow_name:
        raise ToolError("project_code、definition_code 与 workflow_name 必填")
    if len(idempotency_key) < 16 or len(idempotency_key) > 128:
        raise ToolError("idempotency_key 长度必须在 16–128 字符之间")
    try:
        updates = [TaskParamsUpdate.model_validate(item) for item in task_updates]
    except Exception as exc:
        raise ToolError(f"task_updates 契约无效（{_validation_error_summary(exc)}）") from exc
    deployment = _deployment_for("update_workflow_offline", project_code, definition_code, workflow_name,
                                 workflow_version, idempotency_key)
    deployment.pin_pause(paused_instance_id)
    try:
        result = await deployment.update_task_params(updates)
    except DSClientError as exc:
        deployment.finish(False)
        raise ToolError(f"DS 工作流更新失败（{exc.code}），请回读定义和调度") from exc
    except (ToolError, ValueError, KeyError, TypeError):
        deployment.finish(False)
        raise
    root = result["definition"]
    _record_tool_audit("dolphinscheduler_update_workflow_offline", "success_verified")
    return WorkflowUpdateResponse(source="dolphinscheduler", projectCode=project_code,
                                  definitionCode=definition_code, version=str(root["version"]),
                                  releaseState=root["releaseState"],
                                  updatedTaskCodes=result["updatedTaskCodes"],
                                  schedulePreserved=result["schedulePreserved"], verified=True)


@server.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
async def dolphinscheduler_delete_workflow_offline(
    project_code: str,
    definition_code: str,
    workflow_name: str,
    idempotency_key: str,
    workflow_version: str = "",
    expected_instance_count: int = 0,
) -> WorkflowDeleteResponse:
    """删除无活动实例、无调度、且无子流程引用的 OFFLINE 工作流。"""
    project_code = project_code.strip()
    definition_code = definition_code.strip()
    workflow_name = workflow_name.strip()
    if not project_code.isdecimal() or not definition_code.isdecimal() or not workflow_name:
        raise ToolError("project_code、definition_code 与 workflow_name 必填")
    if len(idempotency_key) < 16 or len(idempotency_key) > 128:
        raise ToolError("idempotency_key 长度必须在 16–128 字符之间")
    if type(expected_instance_count) is not int or expected_instance_count < 0:
        raise ToolError("expected_instance_count 必须为非负整数")
    deployment = _deployment_for("delete_workflow_offline", project_code, definition_code, workflow_name,
                                 workflow_version, idempotency_key)
    try:
        result = await deployment.delete_workflow_offline(expected_instance_count)
    except DSClientError as exc:
        deployment.finish(False)
        raise ToolError(f"DS 工作流删除失败（{exc.code}），请回读工作流列表") from exc
    except (ToolError, ValueError, KeyError, TypeError):
        deployment.finish(False)
        raise
    _record_tool_audit("dolphinscheduler_delete_workflow_offline", "success_verified")
    return WorkflowDeleteResponse(source="dolphinscheduler", projectCode=project_code,
                                  definitionCode=definition_code, deleted=result["deleted"], verified=True)


@server.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
async def dolphinscheduler_offline_workflow(
    project_code: str,
    definition_code: str,
    workflow_name: str,
    workflow_version: str,
    idempotency_key: str,
    paused_instance_id: str = "",
) -> WorkflowDeployResponse:
    """下线指定版本的工作流。需先停用定时，调用即确认，保留版本、范围和任务状态校验。"""
    if not (project_code.isdecimal() and definition_code.isdecimal() and workflow_name.strip()
            and workflow_version.isdecimal() and 16 <= len(idempotency_key) <= 128):
        raise ToolError("缺少有效的项目、工作流、版本或幂等键")
    deployment = _deployment_for("offline_workflow", project_code, definition_code, workflow_name,
                                 workflow_version, idempotency_key)
    deployment.pin_pause(paused_instance_id)
    try:
        root = await deployment.offline()
    except DSClientError as exc:
        deployment.finish(False)
        raise ToolError(f"DS 工作流下线失败（{exc.code}），请回读定义和调度") from exc
    except (ToolError, ValueError, KeyError, TypeError):
        deployment.finish(False)
        raise
    _record_tool_audit("dolphinscheduler_offline_workflow", "success_verified")
    return WorkflowDeployResponse(source="dolphinscheduler", **root)


@server.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
async def dolphinscheduler_release_workflow(
    project_code: str,
    definition_code: str,
    workflow_name: str,
    idempotency_key: str,
    workflow_version: str = "",
    creation_key: str = "",
    paused_instance_id: str = "",
) -> WorkflowDeployResponse:
    """发布工作流为 ONLINE；重复调用按既有状态幂等返回。"""
    project_code = project_code.strip()
    definition_code = definition_code.strip()
    workflow_name = workflow_name.strip()
    if not project_code.isdecimal() or not definition_code.isdecimal() or not workflow_name:
        raise ToolError("project_code、definition_code 与 workflow_name 必填")
    if len(idempotency_key) < 16 or len(idempotency_key) > 128:
        raise ToolError("idempotency_key 长度必须在 16–128 字符之间")
    deployment = _deployment_for("release_workflow", project_code, definition_code, workflow_name, workflow_version, idempotency_key)
    deployment.pin_pause(paused_instance_id)
    try:
        root = await deployment.apply(None, "", "", creation_key)
    except DSClientError as exc:
        deployment.finish(False)
        raise ToolError(f"DS 工作流发布失败（{exc.code}），请回读定义和调度") from exc
    except (ToolError, ValueError, KeyError, TypeError):
        deployment.finish(False)
        raise
    _record_tool_audit("dolphinscheduler_release_workflow", "success_verified")
    return WorkflowDeployResponse(source="dolphinscheduler", projectCode=project_code,
                                  definitionCode=definition_code, workflowName=workflow_name,
                                  version=root["version"], releaseState=root["releaseState"], verified=True)


@server.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
async def dolphinscheduler_set_schedule_state(
    project_code: str,
    definition_code: str,
    workflow_name: str,
    enabled: bool,
    idempotency_key: str,
    crontab: str = "",
    timezone: str = "Asia/Shanghai",
    start_time: str = "",
    end_time: str = "",
    worker_group: str = "",
    tenant_code: str = "",
    workflow_version: str = "",
    creation_key: str = "",
    paused_instance_id: str = "",
) -> ScheduleStateResponse:
    """启用或停用工作流定时。启用时按现有告警/失败策略基线更新；写后回读验收。"""
    project_code = project_code.strip()
    definition_code = definition_code.strip()
    workflow_name = workflow_name.strip()
    if not project_code.isdecimal() or not definition_code.isdecimal() or not workflow_name:
        raise ToolError("project_code、definition_code 与 workflow_name 必填")
    if len(idempotency_key) < 16 or len(idempotency_key) > 128:
        raise ToolError("idempotency_key 长度必须在 16–128 字符之间")
    deployment = _deployment_for("set_schedule_state", project_code, definition_code, workflow_name, workflow_version, idempotency_key)
    deployment.pin_pause(paused_instance_id)
    if not enabled:
        try:
            root, row = await deployment.disable(worker_group.strip(), tenant_code.strip(), creation_key)
        except DSClientError as exc:
            deployment.finish(False)
            _record_tool_audit("dolphinscheduler_set_schedule_state", f"error:{exc.code}")
            raise ToolError(f"DS 调度停用失败（{exc.code}），请回读工作流与调度") from exc
        except (ToolError, ValueError, KeyError, TypeError):
            deployment.finish(False)
            _record_tool_audit("dolphinscheduler_set_schedule_state", "error:schedule_disable")
            raise
        _record_tool_audit("dolphinscheduler_set_schedule_state", "disabled_verified")
        return ScheduleStateResponse(source="dolphinscheduler", projectCode=project_code,
                                     definitionCode=definition_code, workflowName=workflow_name,
                                     releaseState=root["releaseState"], enabled=False,
                                     scheduleId=str(row.get("id")) if row else None, verified=True)
    if not crontab:
        raise ToolError("启用定时必须提供 crontab")
    schedule = Schedule(crontab=crontab, timezone=timezone, startTime=start_time or None, endTime=end_time or None)
    try:
        root = await deployment.apply(schedule, worker_group.strip(), tenant_code.strip(), creation_key)
    except DSClientError as exc:
        deployment.finish(False)
        _record_tool_audit("dolphinscheduler_set_schedule_state", f"error:{exc.code}")
        raise ToolError(f"DS 调度启用失败（{exc.code}），请回读工作流与调度") from exc
    except (ToolError, ValueError, KeyError, TypeError):
        deployment.finish(False)
        _record_tool_audit("dolphinscheduler_set_schedule_state", "error:schedule_enable")
        raise
    _record_tool_audit("dolphinscheduler_set_schedule_state", "enabled_verified")
    info = root.get("schedule") or {}
    return ScheduleStateResponse(source="dolphinscheduler", projectCode=project_code,
                                 definitionCode=definition_code, workflowName=workflow_name,
                                 releaseState=root["releaseState"], enabled=True,
                                 scheduleId=str(info.get("id")) if isinstance(info, dict) else None,
                                 crontab=info.get("crontab") if isinstance(info, dict) else None,
                                 timezoneId=info.get("timezoneId") if isinstance(info, dict) else None,
                                 startTime=info.get("startTime") if isinstance(info, dict) else None,
                                 endTime=info.get("endTime") if isinstance(info, dict) else None,
                                 verified=True)


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_get_mcp_version(limit: int = 10) -> dict[str, Any]:
    """查询加载时与磁盘上的 Git 提交、最近本地 HEAD 变更记录。无 Git 信息时返回未知，不访问网络。"""
    if not 1 <= limit <= 50:
        raise ToolError("limit 必须为 1–50。")
    return await asyncio.to_thread(version_info.version_info, limit)


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_preflight_workflow(
    project_code: str, workflow_name: str, steps: list[dict[str, Any]], tenant_code: str,
    worker_group: str = "default", resource_paths: list[str] | None = None,
) -> dict[str, Any]:
    """按创建步骤契约只读预检 DAG、租户、工作组、数据源、子流程与资源。通过不代表拥有写权限。"""
    _require_numeric_id(project_code, "project_code")
    result = await preflight.preflight(_client(), project_code, workflow_name, steps, tenant_code.strip(),
                                       worker_group.strip(), resource_paths or [], _data_source_page, _project_page)
    _record_tool_audit("dolphinscheduler_preflight_workflow", "passed" if result["ready"] else "needs_review")
    return result


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_batch_workflow_status(
    project_code: str, definition_codes: list[str], page_size: int = 5,
) -> dict[str, Any]:
    """批量获取同项目最多 20 个工作流的第一页实例状态和疑似重复调度。统计只覆盖实际返回的实例。"""
    _require_numeric_id(project_code, "project_code")
    if not 1 <= len(definition_codes) <= 20 or len(set(definition_codes)) != len(definition_codes) or not 1 <= page_size <= 20:
        raise ToolError("请提交 1–20 个不同工作流编码，page_size 为 1–20。")
    for code in definition_codes:
        _require_numeric_id(code, "definition_code")
    result = await monitoring.batch(_client(), project_code, definition_codes, page_size, _instance_page)
    _record_tool_audit("dolphinscheduler_batch_workflow_status", "success" if result["complete"] else "partial")
    return result


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_analyze_task_failure(
    project_code: str, definition_code: str, instance_id: str, task_instance_id: str,
    skip_line_num: int = 0, limit: int = 200,
) -> dict[str, Any]:
    """校验实例归属后在有限的脱敏日志中查找错误线索。仅给出可能原因和排查建议，不执行修复。"""
    log = await dolphinscheduler_get_task_log(project_code, definition_code, instance_id, task_instance_id,
                                              skip_line_num, limit)
    matches = monitoring.classify(log.excerpt, skip_line_num)
    _record_tool_audit("dolphinscheduler_analyze_task_failure", "signals_found" if matches else "unknown")
    return dict(taskInstanceId=task_instance_id, possibleCauses=matches, status="signals_found" if matches else "unknown",
                skipLineNum=skip_line_num, nextSkipLineNum=log.nextSkipLineNum, sampled=True, readOnly=True)


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_check_schedule_conflicts(
    project_code: str, definition_codes: list[str], start_utc: str, hours: int = 24,
) -> dict[str, Any]:
    """核对同项目 1–10 个工作流的在线调度，按整分钟 UTC 起点检查未来窗口内同秒触发及实例首页重复时间。"""
    _require_numeric_id(project_code, "project_code")
    if not 1 <= len(definition_codes) <= 10 or len(set(definition_codes)) != len(definition_codes) or not 1 <= hours <= 168:
        raise ToolError("请提供 1–10 个不同工作流编码，窗口为 1–168 小时。")
    for code in definition_codes:
        _require_numeric_id(code, "definition_code")
    try:
        start = datetime.fromisoformat(start_utc)
        if start.utcoffset() != timedelta(0) or start.second or start.microsecond or not 1970 <= start.year <= 2198:
            raise ValueError
    except ValueError:
        raise ToolError("请使用 UTC 整分钟起点，例如 2026-01-01T00:00:00Z。") from None
    client = _client()
    rows, owners, errors = [], {}, []
    for code in definition_codes:
        try:
            root = _data(await client.get_workflow_definition(project_code, code))["processDefinition"]
            if str(root["projectCode"]) != project_code or str(root["code"]) != code:
                raise ToolError("定义身份不符")
            identity = str(root["id"])
            _require_numeric_id(identity, "process_definition_id", 2**31 - 1)
            payload = await client.list_schedules(project_code, identity, 1, 20, code)
            page = _schedule_page(payload, project_code, identity, 1, 20, code)
            if len(rows) + len(page.items) > 20 or len(page.items) != page.total:
                raise ToolError("调度清单不完整")
            if any(str(row.get("projectCode", project_code)) != project_code
                   for row in _page_data(payload, ("totalList", "list", "schedules"), "调度")[1]):
                raise ToolError("调度项目身份不符")
            if any(str(r.id) in owners for r in page.items):
                raise ToolError("调度编码冲突")
            rows.extend(page.items)
            owners.update({str(r.id): code for r in page.items})
        except (DSClientError, ToolError, TypeError, ValueError, KeyError) as exc:
            errors.append(dict(definitionCode=code, error=exc.code if isinstance(exc, DSClientError) else "invalid_or_incomplete"))
    result = await asyncio.to_thread(monitoring.collisions, rows, start, hours)
    history = await monitoring.batch(client, project_code, definition_codes, 20, _instance_page)
    complete = not errors and not result["unverifiedScheduleIds"]
    _record_tool_audit("dolphinscheduler_check_schedule_conflicts", "success" if complete else "partial")
    return dict(**result, scheduleOwners=owners, errors=errors, scheduleScanComplete=complete,
                startUtc=start.isoformat(), endUtcExclusive=(start + timedelta(hours=hours)).isoformat(),
                history=[{k: v for k, v in item.items() if k != "items"} for item in history["workflows"]])


for tools in (graph_tools, resource_sync, resource_tools, instance_tools, catalog_tools, workflow_tools):
    tools.register(server, lambda: _client(), lambda name, outcome: _record_tool_audit(name, outcome))


if __name__ == "__main__":
    server.run(transport="stdio")
