from datetime import timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.ds import router
from app.ds.jobs import create_change_set, create_job, request_approval, transition_job
from app.models import AgentJob, Approval, ChangeSet, now


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(router, "SessionLocal", factory)
    monkeypatch.setenv("DS_APPROVAL_API_KEY", "approval-test-key")
    monkeypatch.setenv("DS_APPROVER_IDS", "alice,bob")
    with factory() as session:
        job, _ = create_job(session, kind="workflow_update", idempotency_key="approval-router-key-01",
                            request={"digest": "proposal"}, provider_id="mcp", project_code="12", workflow_code="44")
        transition_job(session, job, status="planning", stage="preview", expected_revision=1)
        change = create_change_set(session, job, baseline_digest="base", proposed_digest="proposal",
                                   diff_summary=[{"path": "/safe"}], structural_issues=[], task_types_verified=True)
        approval = request_approval(session, job, change, requested_by="mcp-agent")
        session.commit()
        ids = job.id, approval.id
    yield ids, factory
    engine.dispose()


def test_approval_endpoint_requires_separate_key_and_allowlisted_reviewer(db):
    (job_id, approval_id), _ = db
    with pytest.raises(HTTPException) as missing:
        router.decide_job_approval(job_id, approval_id,
                                   router.ApprovalDecisionIn(decision="approved", approver_id="alice"), approval_key="")
    assert missing.value.status_code == 401
    with pytest.raises(HTTPException) as denied:
        router.decide_job_approval(job_id, approval_id,
                                   router.ApprovalDecisionIn(decision="approved", approver_id="outsider"),
                                   approval_key="approval-test-key")
    assert denied.value.status_code == 403
    with pytest.raises(HTTPException) as self_approval:
        router.decide_job_approval(job_id, approval_id,
                                   router.ApprovalDecisionIn(decision="approved", approver_id="mcp-agent"),
                                   approval_key="approval-test-key")
    assert self_approval.value.status_code == 403


def test_pending_approval_is_digest_bound_and_decision_is_atomic(db):
    (job_id, approval_id), factory = db
    pending = router.list_pending_approvals(limit=10, approval_key="approval-test-key", approver_id="alice")
    assert pending["items"][0]["changeDigest"] == "proposal"
    assert pending["items"][0]["approvalId"] == approval_id
    assert "diff" not in pending["items"][0]
    result = router.decide_job_approval(job_id, approval_id,
        router.ApprovalDecisionIn(decision="approved", approver_id="alice"), approval_key="approval-test-key")
    assert result["approvalStatus"] == "approved" and result["jobStatus"] == "approval_required"
    with factory() as session:
        assert session.scalar(select(Approval).where(Approval.id == approval_id)).decided_by == "alice"
        assert session.scalar(select(ChangeSet)).status == "approved"
    with pytest.raises(HTTPException) as replay:
        router.decide_job_approval(job_id, approval_id,
            router.ApprovalDecisionIn(decision="approved", approver_id="bob"), approval_key="approval-test-key")
    assert replay.value.status_code == 409


def test_expired_recovery_and_operator_reconcile_are_local_only(db):
    (job_id, _), factory = db
    with factory() as session:
        job = session.get(AgentJob, job_id)
        transition_job(session, job, status="executing", stage="dispatched", expected_revision=job.revision)
        job.updated_at = now() - timedelta(hours=1)
        session.commit()
    assert router.recover_expired_jobs(older_than_seconds=60, approval_key="approval-test-key",
                                       approver_id="alice")["recovered"] == 1
    with factory() as session:
        assert session.get(AgentJob, job_id).status == "reconcile_required"
    result = router.resolve_reconcile_job(job_id,
        router.ReconcileDecisionIn(outcome="succeeded", project_code="12", remote_object_id="44",
                                   evidence="DS instance readback confirms success", operator_id="alice"), approval_key="approval-test-key")
    assert result["status"] == "succeeded"
    with factory() as session:
        assert session.get(AgentJob, job_id).stage == "operator_reconciled"


def test_reconcile_requires_operator_key_and_reconcile_state(db):
    (job_id, _), _ = db
    body = router.ReconcileDecisionIn(outcome="failed", project_code="12", remote_object_id="44",
                                evidence="verified remote state", operator_id="alice")
    with pytest.raises(HTTPException) as missing:
        router.resolve_reconcile_job(job_id, body, approval_key="")
    assert missing.value.status_code == 401
    with pytest.raises(HTTPException) as state:
        router.resolve_reconcile_job(job_id, body, approval_key="approval-test-key")
    assert state.value.status_code == 409


def test_reject_and_expired_approval_terminate_only_the_bound_job(db):
    (job_id, approval_id), factory = db
    result = router.decide_job_approval(job_id, approval_id,
        router.ApprovalDecisionIn(decision="rejected", approver_id="alice"), approval_key="approval-test-key")
    assert result["jobStatus"] == "failed"
    with factory() as session:
        job = session.get(AgentJob, job_id)
        assert job.stage == "approval_rejected"

    with factory() as session:
        job, _ = create_job(session, kind="workflow_update", idempotency_key="approval-expired-key-01",
                            request={"digest": "old"}, provider_id="mcp", project_code="12", workflow_code="45")
        transition_job(session, job, status="planning", stage="preview", expected_revision=1)
        change = create_change_set(session, job, baseline_digest="base", proposed_digest="old",
                                   diff_summary=[], structural_issues=[], task_types_verified=True)
        approval = request_approval(session, job, change, requested_by="mcp-agent")
        approval.expires_at = now() - timedelta(seconds=1)
        session.commit()
        old_job_id, old_approval_id = job.id, approval.id
    with pytest.raises(HTTPException) as expired:
        router.decide_job_approval(old_job_id, old_approval_id,
            router.ApprovalDecisionIn(decision="approved", approver_id="alice"), approval_key="approval-test-key")
    assert expired.value.status_code == 409
    with factory() as session:
        assert session.get(AgentJob, old_job_id).status == "failed"
        assert session.get(Approval, old_approval_id).status == "expired"


def test_stale_digest_does_not_mutate_or_revoke_job(db):
    (job_id, approval_id), factory = db
    with factory() as session:
        session.get(ChangeSet, session.get(Approval, approval_id).change_set_id).proposed_digest = "changed"
        session.commit()
    with pytest.raises(HTTPException) as stale:
        router.decide_job_approval(job_id, approval_id,
            router.ApprovalDecisionIn(decision="approved", approver_id="alice"), approval_key="approval-test-key")
    assert stale.value.status_code == 409
    with factory() as session:
        assert session.get(Approval, approval_id).status == "stale"
        assert session.get(AgentJob, job_id).status == "failed"
        assert session.get(AgentJob, job_id).stage == "approval_stale"
