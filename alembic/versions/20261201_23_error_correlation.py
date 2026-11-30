"""Correlation id on the server error buffer (the external_id of a failed Firefly write).

Revision ID: 20261201_23
Revises: 20261126_22
"""
import sqlalchemy as sa
from alembic import op

revision = "20261201_23"
down_revision = "20261126_22"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("server_errors") as batch:
        batch.add_column(sa.Column("correlation_id", sa.String(100)))
        batch.create_index("ix_server_errors_correlation_id", ["correlation_id"])


def downgrade():
    raise RuntimeError("Forward-only migration; restore a pre-upgrade backup")
