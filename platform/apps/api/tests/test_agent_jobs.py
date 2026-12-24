import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.ds.jobs import (
    JobConflict, approved_for_change, create_change_set, create_job, decide_approval,
    record_tool_call, request_approval, request_cancel, transition_job,
)
from app.models import AgentJob, Approval, ChangeSet, ToolCall


@pytest.fixture
def session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as db:
        yield db
    Base.metadata.drop_all(engine)
    engine.dispose()


def test_job_idempotency_and_revision_checked_state_transitions(session):
    job, created = create_job(session, kind="preview", idempotency_key="0123456789abcdef", request={"project": "12"})
    assert created is True
    same, created_again = create_job(session, kind="preview", idempotency_key="0123456789abcdef", request={"project": "12"})
    assert same.id == job.id and created_again is False
    with pytest.raises(JobConflict, match="不同请求"):
        create_job(session, kind="preview", idempotency_key="0123456789abcdef", request={"project": "99"})
    updated = transition_job(session, job, status="planning", stage="read_baseline", expected_revision=1)
    assert updated.revision == 2
    with pytest.raises(JobConflict, match="已被更新"):
        transition_job(session, job, status="failed", stage="failed", expected_revision=1)


def test_approval_is_bound_to_change_digest_and_expiry(session):
    job, _ = create_job(session, kind="deploy", idempotency_key="fedcba9876543210", request={"workflow": "44"})
    transition_job(session, job, status="planning", stage="preview", expected_revision=1)
    change = create_change_set(session, job, baseline_digest="base", proposed_digest="diff", diff_summary=[{"path": "/name"}], structural_issues=[], task_types_verified=True)
    approval = request_approval(session, job, change, requested_by="human")
    assert job.status == "approval_required" and change.status == "approval_pending"
    decide_approval(session, approval, decision="approved", decided_by="human", note="Reviewed change")
    assert approved_for_change(session, approval.id, change) is approval
    change.proposed_digest = "new-diff"
    assert approved_for_change(session, approval.id, change) is None


def test_unverified_changes_cannot_be_approved_and_cancel_is_persistable(session):
    job, _ = create_job(session, kind="preview", idempotency_key="a1b2c3d4e5f6g7h8", request={})
    change = create_change_set(session, job, baseline_digest="base", proposed_digest="diff", diff_summary=[], structural_issues=[], task_types_verified=False)
    with pytest.raises(JobConflict, match="不能申请审批"):
        request_approval(session, job, change)
    request_cancel(job)
    assert job.cancel_requested is True
    tool_call = record_tool_call(session, job_id=job.id, tool_name="ds.read", operation_id="queryProcessDefinitionByCode", request={"token": "not-stored"}, outcome="success")
    assert tool_call.request_digest and "not-stored" not in repr(tool_call)


def test_rejected_approval_terminates_job_and_blocks_dispatch(session):
    job, _ = create_job(session, kind="deploy", idempotency_key="rejected-key-0123456789", request={"workflow": "44"})
    transition_job(session, job, status="planning", stage="preview", expected_revision=1)
    change = create_change_set(session, job, baseline_digest="base", proposed_digest="diff", diff_summary=[],
                               structural_issues=[], task_types_verified=True)
    approval = request_approval(session, job, change, requested_by="human")
    decide_approval(session, approval, decision="rejected", decided_by="human", note="no")
    assert job.status == "failed" and job.stage == "approval_rejected"
    with pytest.raises(JobConflict):
        transition_job(session, job, status="executing", stage="deploy", expected_revision=job.revision)


def test_expired_approval_terminates_job_and_prevents_dispatch(session):
    from datetime import timedelta
    from app.models import now
    job, _ = create_job(session, kind="deploy", idempotency_key="expired-key-0123456789", request={"workflow": "44"})
    transition_job(session, job, status="planning", stage="preview", expected_revision=1)
    change = create_change_set(session, job, baseline_digest="base", proposed_digest="diff", diff_summary=[],
                               structural_issues=[], task_types_verified=True)
    approval = request_approval(session, job, change, requested_by="human")
    approval.expires_at = now() - timedelta(seconds=1)
    with pytest.raises(JobConflict, match="过期"):
        decide_approval(session, approval, decision="approved", decided_by="human")
    assert approval.status == "expired"
    assert job.status == "failed" and job.stage == "approval_expired"
    with pytest.raises(JobConflict):
        transition_job(session, job, status="executing", stage="deploy", expected_revision=job.revision)
