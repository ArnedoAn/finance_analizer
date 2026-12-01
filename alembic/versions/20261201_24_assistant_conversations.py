"""Assistant conversations kept on the server: the conversation and its visible messages (sealed text).

Revision ID: 20261201_24
Revises: 20261201_23
"""
import sqlalchemy as sa
from alembic import op

revision = "20261201_24"
down_revision = "20261201_23"
branch_labels = None
depends_on = None


def upgrade():
    timestamp = sa.DateTime(timezone=True)
    op.create_table(
        "assistant_conversations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("client_ref", sa.String(64), unique=True),
        sa.Column("archived", sa.Boolean(), nullable=False),
        sa.Column("created_at", timestamp, nullable=False),
        sa.Column("updated_at", timestamp, nullable=False),
    )
    op.create_index("ix_assistant_conversations_archived", "assistant_conversations", ["archived"])
    op.create_index("ix_assistant_conversations_updated_at", "assistant_conversations", ["updated_at"])
    op.create_table(
        "assistant_messages",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("conversation_id", sa.Integer(), sa.ForeignKey("assistant_conversations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("role", sa.String(10), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("client_ref", sa.String(64), nullable=False),
        sa.Column("meta", sa.JSON()),
        sa.Column("created_at", timestamp, nullable=False),
        sa.UniqueConstraint("conversation_id", "seq", name="uq_assistant_messages_seq"),
        sa.UniqueConstraint("conversation_id", "client_ref", name="uq_assistant_messages_ref"),
    )
    op.create_index("ix_assistant_messages_conversation_id", "assistant_messages", ["conversation_id"])


def downgrade():
    raise RuntimeError("Forward-only migration; restore a pre-upgrade backup")
