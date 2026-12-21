"""Attach connector module references to existing connection instances."""
from alembic import op
from sqlalchemy import Column, String, inspect, text

revision = "0002_connection_module"
down_revision = "0001_local_platform"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    columns = {column["name"] for column in inspect(bind).get_columns("connections")}
    if "module_id" not in columns:
        op.add_column("connections", Column("module_id", String(120), nullable=True))
    # Existing module references are preserved; only known legacy kinds are mapped.
    mappings = {
        "hive": "hive.connector",
        "pgsql": "postgresql.connector",
        "postgresql": "postgresql.connector",
        "starrocks": "starrocks.connector",
        "dolphinscheduler": "dolphinscheduler.connector",
        "elasticsearch": "elasticsearch.connector",
    }
    for connection_kind, module_id in mappings.items():
        bind.execute(text("UPDATE connections SET module_id = :module_id WHERE module_id IS NULL AND lower(trim(connection_type)) = :kind"), {"module_id": module_id, "kind": connection_kind})
    indexes = {index["name"] for index in inspect(bind).get_indexes("connections")}
    if "ix_connections_module_id" not in indexes:
        op.create_index("ix_connections_module_id", "connections", ["module_id"])


def downgrade():
    bind = op.get_bind()
    indexes = {index["name"] for index in inspect(bind).get_indexes("connections")}
    if "ix_connections_module_id" in indexes:
        op.drop_index("ix_connections_module_id", table_name="connections")
    columns = {column["name"] for column in inspect(bind).get_columns("connections")}
    if "module_id" in columns:
        op.drop_column("connections", "module_id")
