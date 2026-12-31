"""Durable, idempotent DolphinScheduler MCP job transitions."""

from __future__ import annotations

from datetime import timedelta
from hashlib import sha256
import json
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AgentJob, ChangeSet, ToolCall, now


class JobConflict(ValueError):
    pass


TRANSITIONS = {
    "queued": {"planning", "cancelled", "failed"},
    "planning": {"executing", "succeeded", "failed", "cancelled"},
    "executing": {"succeeded", "failed", "reconcile_required", "cancelled"},
    "reconcile_required": {"planning", "succeeded", "failed"},
}


def request_digest(payload: Any) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return sha256(canonical.encode("utf-8")).hexdigest()


def create_job(
    session: Session,
    *,
    kind: str,
    idempotency_key: str,
    request: Any,
    provider_id: str | None = None,
    project_code: str | None = None,
    workflow_code: str | None = None,
) -> tuple[AgentJob, bool]:
    if len(idempotency_key) < 16:
        raise JobConflict("幂等键至少需要 16 个字符")
    digest = request_digest(request)
    current = session.scalar(select(AgentJob).where(AgentJob.idempotency_key == idempotency_key))
    if current:
        if current.request_digest != digest:
            raise JobConflict("同一幂等键不能用于不同请求")
        return current, False
    job = AgentJob(
        id=str(uuid4()), kind=kind, status="queued", stage="created", provider_id=provider_id,
        project_code=project_code, workflow_code=workflow_code, request_digest=digest,
        idempotency_key=idempotency_key, revision=1,
    )
    session.add(job)
    session.flush()
    return job, True


def transition_job(session: Session, job: AgentJob, *, status: str, stage: str, expected_revision: int) -> AgentJob:
    if job.revision != expected_revision:
        raise JobConflict("Agent 作业已被更新，请刷新后重试")
    if status not in TRANSITIONS.get(job.status, set()):
        raise JobConflict(f"不允许作业状态从 {job.status} 转换为 {status}")
    job.status = status
    job.stage = stage
    job.revision += 1
    job.updated_at = now()
    session.flush()
    return job


def create_change_set(
    session: Session,
    job: AgentJob,
    *,
    baseline_digest: str,
    proposed_digest: str,
    diff_summary: list[dict],
    structural_issues: list[str],
    task_types_verified: bool,
) -> ChangeSet:
    if not baseline_digest or not proposed_digest:
        raise JobConflict("变更集必须绑定基线和提案摘要")
    change = ChangeSet(
        id=str(uuid4()), job_id=job.id, baseline_digest=baseline_digest, proposed_digest=proposed_digest,
        status="blocked" if structural_issues or not task_types_verified else "preview",
        diff_summary=diff_summary, structural_issues=structural_issues, task_types_verified=task_types_verified,
    )
    session.add(change)
    session.flush()
    return change


def record_tool_call(
    session: Session,
    *,
    job_id: str,
    tool_name: str,
    operation_id: str | None,
    request: Any,
    outcome: str,
    ds_object_id: str | None = None,
    error_code: str | None = None,
) -> ToolCall:
    call = ToolCall(
        id=str(uuid4()), job_id=job_id, tool_name=tool_name, operation_id=operation_id,
        request_digest=request_digest(request), outcome=outcome, ds_object_id=ds_object_id,
        error_code=error_code, started_at=now(), finished_at=now(),
    )
    session.add(call)
    session.flush()
    return call


def stage_expired_executions(session: Session, *, older_than_seconds: int = 900) -> int:
    """Reconcile expired in-flight local jobs; never retry or dispatch a DS write."""
    if type(older_than_seconds) is not int or older_than_seconds < 1:
        raise JobConflict("older_than_seconds 必须为正整数")
    cutoff = now() - timedelta(seconds=older_than_seconds)
    jobs = session.scalars(select(AgentJob).where(
        AgentJob.status == "executing", AgentJob.updated_at <= cutoff)).all()
    recovered = 0
    for job in jobs:
        calls = session.scalars(select(ToolCall).where(
            ToolCall.job_id == job.id, ToolCall.outcome == "dispatched")).all()
        for call in calls:
            call.outcome = "reconcile_required"
            call.finished_at = now()
            call.error_code = call.error_code or "stale_execution_unknown"
        transition_job(session, job, status="reconcile_required", stage="readback_required",
                       expected_revision=job.revision)
        recovered += 1
    return recovered
