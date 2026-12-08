"""Add durable agent work, change, approval, and tool-call records."""
from alembic import op

from app.models import AgentJob, Approval, ChangeSet, ToolCall

revision = "0004_agent_jobs"
down_revision = "0003_connection_auth_mode"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    for model in (AgentJob, ChangeSet, Approval, ToolCall):
        model.__table__.create(bind=bind, checkfirst=True)


def downgrade():
    bind = op.get_bind()
    for model in (ToolCall, Approval, ChangeSet, AgentJob):
        model.__table__.drop(bind=bind, checkfirst=True)
