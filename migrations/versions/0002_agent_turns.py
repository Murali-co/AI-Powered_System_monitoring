"""Persist independent continuations for concurrently queued incident triggers."""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade():
    op.drop_constraint("agent_progress_pkey", "agent_progress", type_="primary")
    op.create_primary_key("agent_progress_pkey", "agent_progress", ["trigger"])
    op.create_index("ix_agent_progress_incident_id", "agent_progress", ["incident_id"])


def downgrade():
    op.execute("""
        DELETE FROM agent_progress AS older USING agent_progress AS newer
        WHERE older.incident_id = newer.incident_id AND older.trigger < newer.trigger
    """)
    op.drop_index("ix_agent_progress_incident_id", table_name="agent_progress")
    op.drop_constraint("agent_progress_pkey", "agent_progress", type_="primary")
    op.create_primary_key("agent_progress_pkey", "agent_progress", ["incident_id"])
