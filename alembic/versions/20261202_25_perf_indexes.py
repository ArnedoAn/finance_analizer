"""Performance indexes for hot inbox, proposal, assistant run, and alert queries.

Revision ID: 20261202_25
Revises: 20261201_24
"""
import sqlalchemy as sa
from alembic import op

revision = "20261202_25"
down_revision = "20261201_24"
branch_labels = None
depends_on = None


def upgrade():
    op.create_index("ix_inbox_status_occurred_id", "inbox_items", ["status", "occurred_at", "id"])
    op.create_index("ix_inbox_created_at", "inbox_items", ["created_at"])
    op.create_index("ix_inbox_source_created", "inbox_items", ["source", "created_at"])
    op.create_index("ix_inbox_firefly_tx_id", "inbox_items", ["firefly_transaction_id"])
    op.create_index("ix_inbox_merchant", "inbox_items", ["merchant"])
    op.create_index("ix_proposals_batch_status", "proposals", ["batch_id", "status"])
    op.create_index("ix_assistant_runs_batch_status", "assistant_runs", ["batch_id", "status"])
    if op.get_bind().dialect.name == "postgresql":
        op.create_index("ix_inbox_lower_merchant", "inbox_items", [sa.text("lower(merchant)")])
        op.create_index(
            "ix_alerts_unacked_id",
            "alerts",
            ["id"],
            postgresql_where=sa.text("acked_at IS NULL"),
        )


def downgrade():
    raise RuntimeError("Forward-only migration; restore a pre-upgrade backup")
