"""Read-only MCP surface for the configured DolphinScheduler instance.

Run as a local stdio server with ``uv run --project apps/api python -m app.mcp.server``.
The transport is intentionally not an unauthenticated network listener.
"""

from __future__ import annotations

import os
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from app.ds.client import DSClientError, DSSettings, DolphinSchedulerClient
from app.ds.definition_diff import preview_definition_change
from app.database import Base, SessionLocal, engine
from app.ds.jobs import JobConflict, create_change_set, create_job, record_tool_call, transition_job
from app.models import AuditEvent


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


def _require_project_scope(project_code: str) -> None:
    allowed = {value.strip() for value in os.getenv("DS_ALLOWED_PROJECT_CODES", "").split(",") if value.strip()}
    if not allowed:
        raise ToolError("尚未配置 DS_ALLOWED_PROJECT_CODES 项目白名单，已拒绝读取项目数据。")
    if project_code not in allowed:
        raise ToolError("请求的 DS 项目不在服务端允许范围内。")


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
    tasks = []
    for item in task_rows if isinstance(task_rows, list) else []:
        if isinstance(item, dict):
            tasks.append({key: item[key] for key in ("code", "name", "version", "taskType") if key in item})
    relations = []
    for item in relation_rows if isinstance(relation_rows, list) else []:
        if isinstance(item, dict):
            relations.append({key: item[key] for key in ("preTaskCode", "postTaskCode", "name") if key in item})
    return WorkflowSummary.model_validate({
        "source": "dolphinscheduler",
        "projectCode": project_code,
        "definition": {key: root[key] for key in ("id", "code", "name", "version", "releaseState", "description") if key in root},
        "tasks": tasks,
        "relations": relations,
        "parametersIncluded": False,
    })


def _instance_page(payload: Any, project_code: str, definition_code: str, page_no: int, page_size: int) -> WorkflowInstancePage:
    data = _data(payload)
    page = data if isinstance(data, dict) else {}
    rows = page.get("totalList", page.get("list", page.get("processInstanceList", [])))
    if not isinstance(rows, list):
        raise ToolError("DS 实例列表响应结构无法识别。")
    safe_rows = []
    for row in rows:
        if not isinstance(row, dict) or str(row.get("processDefinitionCode", "")) != definition_code:
            raise ToolError("DS 实例列表含身份不符或缺少工作流标识的记录，已拒绝混合返回。")
        safe_rows.append({key: row[key] for key in (
            "id", "name", "processDefinitionCode", "state", "runTimes", "startTime", "endTime", "scheduleTime", "commandType", "host"
        ) if key in row})
    total = page.get("total", page.get("totalCount"))
    complete = isinstance(total, int) and page_no * page_size >= total
    return WorkflowInstancePage.model_validate({
        "source": "dolphinscheduler",
        "projectCode": project_code,
        "definitionCode": definition_code,
        "pageNo": page_no,
        "pageSize": page_size,
        "total": total,
        "items": safe_rows,
        "complete": complete,
        "hasMore": not complete,
    })


def _task_instance_summaries(payload: Any, project_code: str, definition_code: str, instance_id: str) -> InstanceTasksResponse:
    data = _data(payload)
    rows = data if isinstance(data, list) else data.get("taskList", data.get("totalList", [])) if isinstance(data, dict) else []
    if not isinstance(rows, list):
        raise ToolError("DS 任务实例响应结构无法识别。")
    tasks = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        tasks.append({key: row[key] for key in (
            "id", "name", "taskCode", "state", "startTime", "endTime", "retryTimes", "host", "workerGroup"
        ) if key in row})
    return InstanceTasksResponse.model_validate({"source": "dolphinscheduler", "projectCode": project_code, "definitionCode": definition_code, "instanceId": instance_id, "tasks": tasks})


def _schedule_page(payload: Any, project_code: str, page_no: int, page_size: int) -> SchedulePage:
    data = _data(payload)
    page = data if isinstance(data, dict) else {}
    rows = page.get("totalList", page.get("list", page.get("schedules", [])))
    if not isinstance(rows, list):
        raise ToolError("DS 定时列表响应结构无法识别。")
    allowed = ("id", "processDefinitionId", "processDefinitionCode", "processDefinitionName", "crontab", "timezoneId", "releaseState", "startTime", "endTime", "warningType", "workerGroup", "tenantCode")
    safe_rows = [{key: row[key] for key in allowed if key in row} for row in rows if isinstance(row, dict)]
    total = page.get("total", page.get("totalCount"))
    complete = isinstance(total, int) and page_no * page_size >= total
    return SchedulePage.model_validate({"source": "dolphinscheduler", "projectCode": project_code, "pageNo": page_no, "pageSize": page_size, "total": total, "items": safe_rows, "complete": complete, "hasMore": not complete})


_SECRET_VALUE = __import__("re").compile(r"(?i)(password|passwd|token|access[_-]?key|api[_-]?key|secret|credential)(\s*[=:]\s*)([^\s,;]+)")
_URI_CREDENTIALS = __import__("re").compile(r"(://)[^/@\s]+:[^/@\s]+@")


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
    for line in lines[:limit]:
        line = _URI_CREDENTIALS.sub(r"\1[REDACTED]@", line)
        line = _SECRET_VALUE.sub(r"\1\2[REDACTED]", line)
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
async def dolphinscheduler_get_workflow_summary(project_code: str, definition_code: str) -> WorkflowSummary:
    """Read a DS workflow's identity, task type names and dependency edges without returning task parameters or scripts."""
    try:
        _require_project_scope(project_code)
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
        _require_project_scope(project_code)
        _require_numeric_id(project_code, "project_code")
        _require_numeric_id(definition_code, "definition_code")
        payload = await _client().list_workflow_instances(project_code, definition_code, page_no, page_size)
        result = _instance_page(payload, project_code, definition_code, page_no, page_size)
        _record_tool_audit("dolphinscheduler_list_workflow_instances", "success")
        return result
    except DSClientError as exc:
        _record_tool_audit("dolphinscheduler_list_workflow_instances", f"error:{exc.code}")
        raise ToolError(f"DS 实例查询失败（{exc.code}）：{exc.message}") from exc


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_get_instance_tasks(project_code: str, definition_code: str, instance_id: str) -> InstanceTasksResponse:
    """Read task-level states for a DS workflow instance; never returns logs or task parameters."""
    try:
        _require_project_scope(project_code)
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


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_list_schedules(project_code: str, process_definition_id: str, page_no: int = 1, page_size: int = 20, definition_code: str | None = None) -> SchedulePage:
    """Read a bounded page of schedules. Does not predict next-fire times or call preview/trigger operations."""
    if page_no < 1 or page_size < 1 or page_size > 50:
        raise ToolError("分页参数无效：page_no 至少为 1，page_size 范围为 1–50。")
    try:
        _require_project_scope(project_code)
        _require_numeric_id(project_code, "project_code")
        _require_numeric_id(process_definition_id, "process_definition_id", 2**31 - 1)
        if definition_code is not None:
            _require_numeric_id(definition_code, "definition_code")
        payload = await _client().list_schedules(project_code, process_definition_id, page_no, page_size, definition_code)
        result = _schedule_page(payload, project_code, page_no, page_size)
        _record_tool_audit("dolphinscheduler_list_schedules", "success")
        return result
    except DSClientError as exc:
        _record_tool_audit("dolphinscheduler_list_schedules", f"error:{exc.code}")
        raise ToolError(f"DS 定时查询失败（{exc.code}）：{exc.message}") from exc


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_get_task_log(project_code: str, definition_code: str, instance_id: str, task_instance_id: str, skip_line_num: int = 0, limit: int = 200) -> TaskLogSummary:
    """Verify project/workflow/instance/task ownership before reading bounded untrusted log text."""
    if not task_instance_id.strip() or skip_line_num < 0 or limit < 1 or limit > 2000:
        raise ToolError("日志分页参数无效：目标 ID 必填，skip_line_num 不小于 0，limit 范围为 1–2000。")
    _require_project_scope(project_code)
    _require_numeric_id(project_code, "project_code")
    _require_numeric_id(definition_code, "definition_code")
    _require_numeric_id(instance_id, "instance_id", 2**31 - 1)
    _require_numeric_id(task_instance_id, "task_instance_id", 2**31 - 1)
    try:
        client = _client()
        task_payload = await client.list_instance_tasks(project_code, definition_code, instance_id)
        data = _data(task_payload)
        rows = data if isinstance(data, list) else data.get("taskList", data.get("totalList", [])) if isinstance(data, dict) else []
        if not isinstance(rows, list) or not any(
            isinstance(row, dict) and str(row.get("taskInstanceId", row.get("id", ""))) == task_instance_id
            for row in rows
        ):
            raise ToolError("目标 Task Instance 未在指定项目、工作流和实例下核实，已拒绝读取日志。")
        payload = await client.get_task_log(task_instance_id, skip_line_num, limit)
        result = _safe_log_excerpt(payload, task_instance_id, skip_line_num, limit)
        _record_tool_audit("dolphinscheduler_get_task_log", "success")
        return result
    except DSClientError as exc:
        _record_tool_audit("dolphinscheduler_get_task_log", f"error:{exc.code}")
        raise ToolError(f"DS 日志查询失败（{exc.code}）：{exc.message}") from exc


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def dolphinscheduler_preview_workflow_change(project_code: str, definition_code: str, proposed_definition: dict[str, Any], idempotency_key: str) -> WorkflowChangePreview:
    """Compare a proposal with DS by exact workflow identity; task parameters are summarized and writes remain disabled."""
    _require_project_scope(project_code)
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


if __name__ == "__main__":
    server.run(transport="stdio")
