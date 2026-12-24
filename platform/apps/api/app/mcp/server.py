"""Read-only MCP surface for the configured DolphinScheduler instance.

Run as a local stdio server with ``uv run --project apps/api python -m app.mcp.server``.
The transport is intentionally not an unauthenticated network listener.
"""

from __future__ import annotations

import json
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from app.ds.client import DSClientError, DSSettings, DolphinSchedulerClient
from app.ds.definition_diff import preview_definition_change
from app.ds.deployment import Deployment, Schedule, Step, TaskParamsUpdate
from app.ds.policy import PolicyService, PolicySettings
from app.database import Base, SessionLocal, engine
from app.ds.jobs import JobConflict, create_change_set, create_job, record_tool_call, transition_job
from app.models import AgentJob, AuditEvent


server = MCPServer(
    "DolphinScheduler Agent",
    title="DolphinScheduler Agent Tools",
    instructions="Only query explicitly selected DS objects. Results are summaries from DS APIs; unknown or incomplete data must remain unknown.",
    version="0.1.0",
)
_cached_client: DolphinSchedulerClient | None = None
_cached_settings: tuple[str, str] | None = None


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


class TaskSummary(BaseModel):
    code: str | int | None = None
    name: str | None = None
    version: int | str | None = None
    taskType: str | None = None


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


class InstanceSummary(BaseModel):
    id: str | int | None = None
    name: str | None = None
    processDefinitionCode: str | int | None = None
    state: str | None = None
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


class ProjectCreateResponse(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    name: str
    created: bool
    verified: bool
    status: str


class ProjectCreatePolicyStatus(BaseModel):
    projectCreateEnabled: bool
    writeEnabled: bool
    approvalRequired: bool
    projectCreateContractReviewed: bool
    reason: str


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
    global _cached_client, _cached_settings
    try:
        settings = DSSettings.from_environment()
    except DSClientError as exc:
        raise ToolError(f"DS 配置无效：{exc.message}") from exc
    if settings is None:
        raise ToolError("尚未配置服务端 DS_API_URL 和 DS_ACCESS_TOKEN。")
    try:
        current = (settings.api_url, settings.access_token)
        if _cached_client is None or current != _cached_settings:
            _cached_client = DolphinSchedulerClient(settings)
            _cached_settings = current
        return _cached_client
    except DSClientError as exc:
        raise ToolError(f"DS 地址校验失败：{exc.message}") from exc


def _require_numeric_id(value: str, name: str, max_value: int = 2**63 - 1) -> None:
    if not value.isdecimal() or int(value) < 1 or int(value) > max_value:
        raise ToolError(f"{name} 必须是目标 DS OpenAPI 范围内的正整数 ID。")


def _data(payload: Any) -> Any:
    return payload.get("data", payload) if isinstance(payload, dict) else payload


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
        raw_code = item.get("code")
        code = _catalog_code(raw_code, "工作流任务")
        if code in task_codes:
            raise ToolError("DS 工作流任务列表含重复任务编码。")
        task_codes.add(code)
        task_type = item.get("taskType")
        if not isinstance(task_type, str) or not task_type.strip():
            raise ToolError("DS 工作流任务缺少任务类型。")
        tasks.append({key: item[key] for key in ("code", "name", "version", "taskType") if key in item})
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
    if total is None:
        return None, False, True
    if row_count > total:
        raise ToolError("DS 分页响应记录数超过服务端 total，已拒绝返回。")
    has_more = page_no * page_size < total
    return total, not has_more, has_more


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
            "id", "name", "processDefinitionCode", "state", "runTimes", "startTime", "endTime", "scheduleTime", "commandType", "host"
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


def _validated_task_rows(payload: Any) -> list[dict[str, Any]]:
    data = _data(payload)
    rows = data if isinstance(data, list) else data.get("taskList", data.get("totalList")) if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise ToolError("DS 任务实例响应结构无法识别。")
    result = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ToolError("DS 任务实例响应含无法识别记录，已拒绝返回。")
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
    rows = _validated_task_rows(payload)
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
    excerpt = "\n".join(scrubbed)[:10000]
    return TaskLogSummary.model_validate({"source": "dolphinscheduler", "taskInstanceId": task_instance_id, "skipLineNum": skip_line_num, "limit": limit, "nextSkipLineNum": skip_line_num + min(len(lines), limit), "complete": len(lines) < limit, "trust": "untrusted_external_text", "excerpt": excerpt})


def _record_tool_audit(tool_name: str, outcome: str) -> None:
    # MCP is commonly launched as a separate process. Create the local schema if
    # the API service has not been started yet; record only tool/outcome metadata.
    Base.metadata.create_all(engine)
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
    Base.metadata.create_all(engine)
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
async def dolphinscheduler_discover_capabilities() -> CapabilitiesResponse:
    """Discover the configured DS version and API operation inventory. Operations are not automatically authorized tools."""
    try:
        result = CapabilitiesResponse.model_validate({"status": "verified", **await _client().discover_capabilities()})
        _record_tool_audit("dolphinscheduler_discover_capabilities", "success")
        return result
    except DSClientError as exc:
        _record_tool_audit("dolphinscheduler_discover_capabilities", f"error:{exc.code}")
        raise ToolError(f"DS 能力发现失败（{exc.code}）：{exc.message}") from exc


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_list_projects(page_no: int = 1, page_size: int = 20) -> ProjectPage:
    """Read one page of projects visible to the current DS Access Token user; DS ACL remains authoritative."""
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
async def dolphinscheduler_list_workflow_definitions(project_code: str, page_no: int = 1, page_size: int = 20) -> WorkflowDefinitionPage:
    """Read one page of workflow definitions in a project visible to the current DS Access Token user."""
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
    """Read a DS workflow's identity, task type names and dependency edges without returning task parameters or scripts."""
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


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_list_workflow_instances(
    project_code: str,
    definition_code: str,
    page_no: int = 1,
    page_size: int = 20,
) -> WorkflowInstancePage:
    """Read one bounded page of DS workflow instances. Use complete/hasMore before making claims about full history."""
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
async def dolphinscheduler_get_instance_tasks(project_code: str, definition_code: str, instance_id: str) -> InstanceTasksResponse:
    """Read task-level states for a DS workflow instance; never returns logs or task parameters."""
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
    """Read a bounded page of schedules. Does not predict next-fire times or call preview/trigger operations."""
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
    """Verify project/workflow/instance/task ownership before reading bounded untrusted log text."""
    if not task_instance_id.strip() or skip_line_num < 0 or limit < 1 or limit > 2000:
        raise ToolError("日志分页参数无效：目标 ID 必填，skip_line_num 不小于 0，limit 范围为 1–2000。")
    _require_numeric_id(project_code, "project_code")
    _require_numeric_id(definition_code, "definition_code")
    _require_numeric_id(instance_id, "instance_id", 2**31 - 1)
    _require_numeric_id(task_instance_id, "task_instance_id", 2**31 - 1)
    try:
        client = _client()
        task_payload = await client.list_instance_tasks(project_code, definition_code, instance_id)
        rows = _validated_task_rows(task_payload)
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
    complete = False
    for page_no in range(1, 21):
        payload = await client.list_projects(page_no, 50)
        page = _project_page(payload, page_no, 50)
        matches.extend(item for item in page.items if item.name == name)
        if page.complete and not page.hasMore:
            complete = True
            break
        if not page.hasMore:
            break
    return matches, complete


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_preview_workflow_change(project_code: str, definition_code: str, proposed_definition: dict[str, Any], idempotency_key: str) -> WorkflowChangePreview:
    """Compare a proposal with DS by exact workflow identity; task parameters are summarized and writes remain disabled."""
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


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_get_write_policy_status() -> ProjectCreatePolicyStatus:
    """Read local default-deny write policy status; this tool does not connect to DS."""
    settings = PolicySettings.from_environment()
    enabled = (
        settings.write_enabled
        and "project.create" in settings.allowed_actions
        and bool(settings.allowed_project_create_names)
        and settings.project_create_contract_reviewed
    )
    reason = "项目创建策略已配置；每次请求仍要求名称白名单匹配和人工确认短语。" if enabled else "项目创建默认关闭；需配置写总开关、project.create 动作和项目名称白名单。"
    _record_tool_audit("dolphinscheduler_get_write_policy_status", "success")
    return ProjectCreatePolicyStatus(
        projectCreateEnabled=enabled,
        writeEnabled=settings.write_enabled,
        approvalRequired=settings.approval_required,
        projectCreateContractReviewed=settings.project_create_contract_reviewed,
        reason=reason,
    )


@server.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
async def dolphinscheduler_create_project(
    name: str,
    confirmation: str,
    idempotency_key: str,
    description: str = "",
) -> ProjectCreateResponse:
    """Create one allowlisted DS project. Default-deny policy and exact name confirmation are required."""
    clean_name = name.strip()
    clean_description = description.strip()
    if not clean_name or len(clean_name) > 120:
        raise ToolError("项目名称必须为 1–120 个字符。")
    if len(idempotency_key) < 16 or len(idempotency_key) > 128:
        raise ToolError("idempotency_key 长度必须在 16–128 字符之间。")
    policy = PolicyService(PolicySettings.from_environment()).evaluate_project_create(
        name=clean_name,
        operation_id="createProject",
        confirmation=confirmation,
    )
    if policy.outcome != "allowed":
        _record_tool_audit("dolphinscheduler_create_project", f"blocked:{policy.outcome}")
        raise ToolError(policy.reason)

    try:
        client = _client()
        capabilities = await client.discover_capabilities()
        operation = next((
            item for item in capabilities.get("operations", [])
            if item.get("method") == "POST" and item.get("path") == "/projects" and item.get("operationId") == "createProject"
        ), None)
        if operation is None:
            raise ToolError("目标 DS 未通过 POST /projects createProject 契约核验。")

        Base.metadata.create_all(engine)
        request = {"name": clean_name, "description": clean_description}
        with SessionLocal() as session:
            job, created_job = create_job(
                session, kind="project_create", idempotency_key=idempotency_key,
                request=request, provider_id="mcp",
            )
            if not created_job:
                if job.status == "succeeded" and job.project_code:
                    existing_code = str(job.project_code)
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
        raise ToolError(f"steps 不符合支持的 SHELL/SQL/SUB_PROCESS 步骤契约（{_validation_error_summary(exc)}）") from exc
    if not parsed:
        raise ToolError("steps 不能为空")
    return parsed


def _deployment_for(tool_name: str, project: str, code: str, name: str, version: str, key: str) -> Deployment:
    policy = PolicySettings.from_environment()
    if not policy.write_enabled:
        raise ToolError("DS 写操作总开关关闭")
    try:
        client = _client()
    except DSClientError as exc:
        raise ToolError(f"DS 配置无效：{exc.message}") from exc
    return Deployment(client, SessionLocal, policy, tool_name, project, code, name, version, key)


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
) -> WorkflowUpdateResponse:
    """更新 OFFLINE 工作流中的已验证 SQL/SHELL/SUB_PROCESS taskParams 字段；保留其他任务、DAG、全局参数及调度。"""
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
async def dolphinscheduler_release_workflow(
    project_code: str,
    definition_code: str,
    workflow_name: str,
    idempotency_key: str,
    workflow_version: str = "",
    creation_key: str = "",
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


if __name__ == "__main__":
    server.run(transport="stdio")
