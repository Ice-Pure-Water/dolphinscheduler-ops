"""Persist connector-specific authentication modes."""
from alembic import op
from sqlalchemy import Column, String, inspect, text

revision = "0003_connection_auth_mode"
down_revision = "0002_connection_module"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    columns = {column["name"] for column in inspect(bind).get_columns("connections")}
    if "auth_mode" not in columns:
        op.add_column("connections", Column("auth_mode", String(32), nullable=False, server_default="module"))
    bind.execute(text("UPDATE connections SET auth_mode = 'api_key' WHERE lower(trim(connection_type)) = 'dolphinscheduler' AND auth_mode = 'module'"))


def downgrade():
    bind = op.get_bind()
    columns = {column["name"] for column in inspect(bind).get_columns("connections")}
    if "auth_mode" in columns:
        op.drop_column("connections", "auth_mode")
