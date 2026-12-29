"""add provision_op

Revision ID: 0014_provision_op
Revises: 0013_query_target_price
Create Date: 2026-12-29

A record of each long-running piece of work on worker capacity (adding workers, updating their
image) with its steps and image-pull progress, so the panel can show it while it happens and
afterwards. Guarded on the inspector for the same reason as the earlier additive migrations.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014_provision_op"
down_revision: str | None = "0013_query_target_price"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    if "provision_op" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "provision_op",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("node_id", sa.String(128), nullable=True),
        sa.Column("provider", sa.String(32), nullable=False, server_default=""),
        sa.Column("spec", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="running"),
        sa.Column("steps", sa.JSON(), nullable=False),
        sa.Column("pull", sa.JSON(), nullable=False),
        sa.Column("log", sa.JSON(), nullable=False),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_provision_op_created_at", "provision_op", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_provision_op_created_at", table_name="provision_op")
    op.drop_table("provision_op")
