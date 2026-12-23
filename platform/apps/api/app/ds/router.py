from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import select

from app.database import SessionLocal
from app.models import AgentJob, Approval, AuditEvent, ChangeSet, ToolCall
from app.ds.jobs import JobConflict, request_cancel
from app.ds.client import DSClientError, DSSettings, DolphinSchedulerClient
from app.ds.policy import PolicySettings

router = APIRouter(prefix="/api/v1/ds", tags=["dolphinscheduler"])


@router.get("/capabilities")
async def discover_ds_capabilities():
    """Read the configured DS OpenAPI document; never return the Access Token."""
    try:
        settings = DSSettings.from_environment()
        if settings is None:
            return {"status": "not_configured", "version": None, "operationCount": 0, "operations": []}
        capabilities = await DolphinSchedulerClient(settings).discover_capabilities()
        return {"status": "verified", **capabilities}
    except DSClientError as exc:
        status = 502 if exc.status_code is None else 502
        raise HTTPException(status_code=status, detail={"code": exc.code, "message": exc.message}) from exc


@router.get("/workbench-status")
async def ds_workbench_status():
    """Return API connection state and named MCP surface for the Agent workbench."""
    tools = [
        {"name": "dolphinscheduler_list_projects", "access": "read_only"},
        {"name": "dolphinscheduler_list_workflow_definitions", "access": "read_only"},
        {"name": "dolphinscheduler_discover_capabilities", "access": "read_only"},
        {"name": "dolphinscheduler_get_workflow_summary", "access": "read_only"},
        {"name": "dolphinscheduler_list_workflow_instances", "access": "read_only"},
        {"name": "dolphinscheduler_get_instance_tasks", "access": "read_only"},
        {"name": "dolphinscheduler_list_schedules", "access": "read_only"},
        {"name": "dolphinscheduler_get_task_log", "access": "read_only"},
        {"name": "dolphinscheduler_preview_workflow_change", "access": "preview_only"},
        {"name": "dolphinscheduler_get_write_policy_status", "access": "read_only_local_policy"},
        {"name": "dolphinscheduler_create_project", "access": "write_default_deny"},
        {"name": "dolphinscheduler_create_workflow_offline", "access": "write_default_deny"},
        {"name": "dolphinscheduler_save_workflow_offline", "access": "write_default_deny"},
        {"name": "dolphinscheduler_update_workflow_offline", "access": "write_default_deny"},
        {"name": "dolphinscheduler_delete_workflow_offline", "access": "write_default_deny"},
        {"name": "dolphinscheduler_release_workflow", "access": "write_default_deny"},
        {"name": "dolphinscheduler_set_schedule_state", "access": "write_default_deny"},
    ]
    policy = PolicySettings.from_environment()
    policy_status = {
        "writeEnabled": policy.write_enabled,
        "allowedActionCount": len(policy.allowed_actions),
        "writeProjectScopeConfigured": bool(policy.allowed_projects),
        "workflowScopeConfigured": bool(policy.allowed_workflows),
        "approvalRequired": policy.approval_required,
        "projectCreateNameAllowlistConfigured": bool(policy.allowed_project_create_names),
    }
    try:
        settings = DSSettings.from_environment()
        if settings is None:
            return {"status": "not_configured", "version": None, "policy": policy_status, "tools": tools, "message": "服务端 DS_API_URL / DS_ACCESS_TOKEN 未配置"}
        capabilities = await DolphinSchedulerClient(settings).discover_capabilities()
        return {"status": "openapi_reachable", "version": capabilities["version"], "policy": policy_status, "tools": tools, "message": None}
    except DSClientError as exc:
        return {"status": "error", "version": None, "policy": policy_status, "tools": tools, "message": exc.message, "errorCode": exc.code}


@router.get("/audit")
def list_ds_tool_audit(limit: int = Query(default=50, ge=1, le=200)):
    """Read bounded local records of named DS MCP tool calls; no task content or credentials are stored."""
    with SessionLocal() as session:
        events = session.scalars(
            select(AuditEvent)
            .where(AuditEvent.object_type == "ds_mcp_tool")
            .order_by(AuditEvent.created_at.desc())
            .limit(limit)
        ).all()
        return {"items": [{"id": event.id, "tool": event.action, "outcome": event.detail, "createdAt": event.created_at.isoformat()} for event in events]}


def _job_summary(job: AgentJob) -> dict:
    return {
        "id": job.id, "kind": job.kind, "status": job.status, "stage": job.stage,
        "providerId": job.provider_id, "projectCode": job.project_code, "workflowCode": job.workflow_code,
        "dsInstanceId": job.ds_instance_id, "cancelRequested": job.cancel_requested,
        "revision": job.revision, "createdAt": job.created_at.isoformat(), "updatedAt": job.updated_at.isoformat(),
    }


@router.get("/jobs")
def list_agent_jobs(limit: int = Query(default=50, ge=1, le=200)):
    """List durable Agent work only; DS run status remains authoritative in the native DS UI/API."""
    with SessionLocal() as session:
        jobs = session.scalars(select(AgentJob).order_by(AgentJob.created_at.desc()).limit(limit)).all()
        return {"items": [_job_summary(job) for job in jobs]}


@router.get("/jobs/{job_id}")
def get_agent_job(job_id: str):
    with SessionLocal() as session:
        job = session.get(AgentJob, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail={"code": "job_not_found", "message": "Agent 作业不存在"})
        changes = session.scalars(select(ChangeSet).where(ChangeSet.job_id == job_id).order_by(ChangeSet.created_at.desc())).all()
        approvals = session.scalars(select(Approval).where(Approval.job_id == job_id).order_by(Approval.created_at.desc())).all()
        calls = session.scalars(select(ToolCall).where(ToolCall.job_id == job_id).order_by(ToolCall.started_at.desc())).all()
        return {
            **_job_summary(job),
            "changes": [{"id": item.id, "baselineDigest": item.baseline_digest, "proposedDigest": item.proposed_digest, "status": item.status, "diff": item.diff_summary, "structuralIssues": item.structural_issues, "taskTypesVerified": item.task_types_verified} for item in changes],
            "approvals": [{"id": item.id, "changeSetId": item.change_set_id, "changeDigest": item.change_digest, "status": item.status, "expiresAt": item.expires_at.isoformat(), "decidedAt": item.decided_at.isoformat() if item.decided_at else None} for item in approvals],
            "toolCalls": [{"id": item.id, "tool": item.tool_name, "operationId": item.operation_id, "outcome": item.outcome, "dsObjectId": item.ds_object_id, "errorCode": item.error_code, "startedAt": item.started_at.isoformat(), "finishedAt": item.finished_at.isoformat() if item.finished_at else None} for item in calls],
        }


@router.post("/jobs/{job_id}/cancel")
def cancel_agent_job(job_id: str):
    with SessionLocal() as session:
        job = session.get(AgentJob, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail={"code": "job_not_found", "message": "Agent 作业不存在"})
        try:
            request_cancel(job)
        except JobConflict as exc:
            raise HTTPException(status_code=409, detail={"code": "job_not_cancellable", "message": str(exc)}) from exc
        session.commit()
        return _job_summary(job)
