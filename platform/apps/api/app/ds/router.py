import hmac
import os
from hashlib import sha256
from typing import Literal

from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.database import SessionLocal
from app.models import AgentJob, Approval, AuditEvent, ChangeSet, ToolCall
from app.ds.jobs import JobConflict, decide_approval, request_cancel, stage_expired_executions
from app.ds.client import DSClientError, DSSettings, DolphinSchedulerClient
from app.ds.policy import PolicySettings

router = APIRouter(prefix="/api/v1/ds", tags=["dolphinscheduler"])


class ApprovalDecisionIn(BaseModel):
    decision: Literal["approved", "rejected"]
    approver_id: str = Field(min_length=1, max_length=120)


class ReconcileDecisionIn(BaseModel):
    outcome: Literal["succeeded", "failed"]
    project_code: str = Field(min_length=1, max_length=40)
    remote_object_id: str = Field(min_length=1, max_length=40)
    evidence: str = Field(min_length=8, max_length=2000)
    operator_id: str = Field(min_length=1, max_length=120)


def _require_approval_operator(key: str, approver_id: str) -> None:
    expected = os.getenv("DS_APPROVAL_API_KEY", "").strip()
    allowed = {item.strip() for item in os.getenv("DS_APPROVER_IDS", "").split(",") if item.strip()}
    if not expected or not key or not hmac.compare_digest(key.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail={"code": "approval_unauthorized", "message": "审批接口未认证"})
    if not allowed or approver_id not in allowed or approver_id == "mcp-agent":
        raise HTTPException(status_code=403, detail={"code": "approval_forbidden", "message": "审批人不在允许列表或不能由 Agent 自批"})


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
        {"name": "dolphinscheduler_list_data_sources", "access": "read_only"},
        {"name": "dolphinscheduler_discover_capabilities", "access": "read_only"},
        {"name": "dolphinscheduler_get_workflow_summary", "access": "read_only"},
        {"name": "dolphinscheduler_list_workflow_instances", "access": "read_only"},
        {"name": "dolphinscheduler_get_workflow_instance", "access": "read_only"},
        {"name": "dolphinscheduler_get_instance_tasks", "access": "read_only"},
        {"name": "dolphinscheduler_list_schedules", "access": "read_only"},
        {"name": "dolphinscheduler_get_task_log", "access": "read_only"},
        {"name": "dolphinscheduler_list_workflow_versions", "access": "read_only"},
        {"name": "dolphinscheduler_list_task_versions", "access": "read_only"},
        {"name": "dolphinscheduler_discover_task_types", "access": "read_only"},
        {"name": "dolphinscheduler_list_resources", "access": "read_only"},
        {"name": "dolphinscheduler_view_resource", "access": "read_only"},
        {"name": "dolphinscheduler_diagnose_instance", "access": "read_only"},
        {"name": "dolphinscheduler_validate_business_result", "access": "read_only"},
        {"name": "dolphinscheduler_preview_workflow_change", "access": "preview_only"},
        {"name": "dolphinscheduler_get_write_policy_status", "access": "read_only_local_policy"},
        {"name": "dolphinscheduler_create_project", "access": "write_default_deny"},
        {"name": "dolphinscheduler_create_workflow_offline", "access": "write_default_deny"},
        {"name": "dolphinscheduler_save_workflow_offline", "access": "write_default_deny"},
        {"name": "dolphinscheduler_update_workflow_offline", "access": "write_default_deny"},
        {"name": "dolphinscheduler_delete_workflow_offline", "access": "write_default_deny"},
        {"name": "dolphinscheduler_offline_workflow", "access": "write_default_deny"},
        {"name": "dolphinscheduler_release_workflow", "access": "write_default_deny"},
        {"name": "dolphinscheduler_set_schedule_state", "access": "write_default_deny"},
        {"name": "dolphinscheduler_start_workflow", "access": "write_default_deny"},
        {"name": "dolphinscheduler_backfill_workflow", "access": "write_default_deny"},
        {"name": "dolphinscheduler_instance_action", "access": "write_default_deny"},
        {"name": "dolphinscheduler_clone_workflow_offline", "access": "write_default_deny"},
        {"name": "dolphinscheduler_rollback_workflow_version", "access": "write_default_deny"},
        {"name": "dolphinscheduler_write_resource_text", "access": "write_default_deny"},
        {"name": "dolphinscheduler_delete_resource", "access": "write_default_deny"},
    ]
    policy = PolicySettings.for_mcp()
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


@router.get("/approvals/pending")
def list_pending_approvals(
    limit: int = Query(default=50, ge=1, le=200),
    approval_key: str = Header(default="", alias="x-ds-approval-key"),
    approver_id: str = Header(default="", alias="x-ds-approver-id"),
):
    _require_approval_operator(approval_key, approver_id)
    with SessionLocal() as session:
        rows = session.scalars(
            select(Approval).where(Approval.status == "pending")
            .order_by(Approval.created_at.asc()).limit(limit)
        ).all()
        result = []
        for approval in rows:
            job = session.get(AgentJob, approval.job_id)
            change = session.get(ChangeSet, approval.change_set_id)
            if not job or not change or job.status != "approval_required":
                continue
            result.append({"jobId": job.id, "jobKind": job.kind, "projectCode": job.project_code,
                           "workflowCode": job.workflow_code, "approvalId": approval.id, "changeSetId": change.id,
                           "changeDigest": change.proposed_digest, "baselineDigest": change.baseline_digest,
                           "requestedBy": approval.requested_by, "expiresAt": approval.expires_at.isoformat()})
        return {"items": result, "complete": len(rows) < limit}


@router.post("/jobs/{job_id}/approvals/{approval_id}/decision")
def decide_job_approval(
    job_id: str,
    approval_id: str,
    body: ApprovalDecisionIn,
    approval_key: str = Header(default="", alias="x-ds-approval-key"),
):
    _require_approval_operator(approval_key, body.approver_id)
    with SessionLocal() as session:
        job = session.get(AgentJob, job_id)
        approval = session.get(Approval, approval_id)
        if job is None or approval is None or approval.job_id != job_id:
            raise HTTPException(status_code=404, detail={"code": "approval_not_found", "message": "审批或作业不存在"})
        if job.status != "approval_required" or approval.status != "pending":
            raise HTTPException(status_code=409, detail={"code": "approval_not_pending", "message": "审批已处理或作业不在待审批状态"})
        if approval.requested_by and approval.requested_by == body.approver_id:
            raise HTTPException(status_code=403, detail={"code": "self_approval_forbidden", "message": "发起人不能审批自己的作业"})
        try:
            decide_approval(session, approval, decision=body.decision, decided_by=body.approver_id)
            session.commit()
        except JobConflict as exc:
            # decide_approval 可能先持久化已过期或过时的审批决定，再抛出异常。
            session.commit()
            raise HTTPException(status_code=409, detail={"code": "approval_conflict", "message": str(exc)}) from exc
        return {"jobId": job.id, "jobStatus": job.status, "approvalId": approval.id,
                "approvalStatus": approval.status, "decidedAt": approval.decided_at.isoformat() if approval.decided_at else None}


@router.post("/jobs/{job_id}/reconcile")
def resolve_reconcile_job(
    job_id: str,
    body: ReconcileDecisionIn,
    approval_key: str = Header(default="", alias="x-ds-approval-key"),
):
    _require_approval_operator(approval_key, body.operator_id)
    with SessionLocal() as session:
        job = session.get(AgentJob, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail={"code": "job_not_found", "message": "作业不存在"})
        if job.status != "reconcile_required":
            raise HTTPException(status_code=409, detail={"code": "job_not_reconcilable", "message": "作业不在待核对状态"})
        expected_object_id = job.ds_instance_id or job.workflow_code
        if (not job.project_code or body.project_code != job.project_code
                or not expected_object_id or body.remote_object_id != expected_object_id):
            raise HTTPException(status_code=409, detail={"code": "reconcile_target_mismatch", "message": "DS 核对对象与 Agent 作业目标不一致"})
        from app.ds.jobs import transition_job
        transition_job(session, job, status=body.outcome, stage="operator_reconciled", expected_revision=job.revision)
        session.add(AuditEvent(object_type="ds_job_reconcile", object_id=job.id, action=body.outcome,
                               detail=f"operator={body.operator_id}; evidence_sha256={sha256(body.evidence.encode()).hexdigest()}"))
        session.commit()
        return {"jobId": job.id, "status": job.status, "stage": job.stage}


@router.post("/admin/recover-expired")
def recover_expired_jobs(
    older_than_seconds: int = Query(default=900, ge=1, le=86400),
    approval_key: str = Header(default="", alias="x-ds-approval-key"),
    approver_id: str = Header(default="", alias="x-ds-approver-id"),
):
    _require_approval_operator(approval_key, approver_id)
    with SessionLocal() as session:
        recovered = stage_expired_executions(session, older_than_seconds=older_than_seconds)
        session.commit()
        return {"recovered": recovered, "newStatus": "reconcile_required" if recovered else None}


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
