import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.ds.jobs import (
    JobConflict, create_change_set, create_job, stage_expired_executions,
    record_tool_call, transition_job,
)
from app.models import AgentJob, ToolCall, now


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


def test_unverified_change_blocked_and_audit_stores_digest(session):
    job, _ = create_job(session, kind="preview", idempotency_key="a1b2c3d4e5f6g7h8", request={})
    change = create_change_set(session, job, baseline_digest="base", proposed_digest="diff",
                               diff_summary=[], structural_issues=[], task_types_verified=False)
    assert change.status == "blocked"
    call = record_tool_call(session, job_id=job.id, tool_name="ds.read", operation_id=None,
                            request={"token": "not-stored"}, outcome="success")
    assert call.request_digest and "not-stored" not in str(vars(call))


def test_stale_dispatch_is_not_replayed(session):
    from datetime import timedelta
    job, _ = create_job(session, kind="deploy", idempotency_key="stale-dispatch-test", request={})
    for state in ("planning", "executing"):
        transition_job(session, job, status=state, stage=state, expected_revision=job.revision)
    call = record_tool_call(session, job_id=job.id, tool_name="ds.deploy", operation_id=None,
                            request={}, outcome="dispatched")
    job.updated_at = now() - timedelta(hours=1)
    assert stage_expired_executions(session) == 1
    assert job.status == call.outcome == "reconcile_required"
    assert stage_expired_executions(session) == 0
    assert session.query(AgentJob).count() == session.query(ToolCall).count() == 1
