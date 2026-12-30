"""add review_run and review_decision

Revision ID: 0015_review
Revises: 0014_provision_op
Create Date: 2026-12-29

What Claude decided about each thing that needed a look, and the passes it made. Guarded on
the inspector for the same reason as the earlier additive migrations.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015_review"
down_revision: str | None = "0014_provision_op"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    have = set(sa.inspect(op.get_bind()).get_table_names())
    if "review_run" not in have:
        op.create_table(
            "review_run",
            sa.Column("id", sa.String(32), primary_key=True),
            sa.Column("trigger", sa.String(16), nullable=False, server_default="panel"),
            sa.Column("reviewer", sa.String(64), nullable=False, server_default=""),
            sa.Column("status", sa.String(16), nullable=False, server_default="running"),
            sa.Column("items_total", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("items_done", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("error", sa.Text(), nullable=False, server_default=""),
            sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_review_run_created_at", "review_run", ["created_at"])
    if "review_decision" not in have:
        op.create_table(
            "review_decision",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("run_id", sa.String(32), nullable=True),
            sa.Column("item_key", sa.String(192), nullable=False),
            sa.Column("item_digest", sa.String(40), nullable=False, server_default=""),
            sa.Column("item_kind", sa.String(32), nullable=False, server_default=""),
            sa.Column("item_level", sa.String(8), nullable=False, server_default=""),
            sa.Column("item_title", sa.Text(), nullable=False, server_default=""),
            sa.Column("item_detail", sa.Text(), nullable=False, server_default=""),
            sa.Column("product_id", sa.String(128), nullable=True),
            sa.Column("vendor_id", sa.String(128), nullable=True),
            sa.Column("job_id", sa.String(64), nullable=True),
            sa.Column("verdict", sa.String(32), nullable=False),
            sa.Column("action_label", sa.String(128), nullable=False, server_default=""),
            sa.Column("phrase", sa.String(128), nullable=False, server_default=""),
            sa.Column("confidence", sa.String(8), nullable=False, server_default=""),
            sa.Column("finding", sa.Text(), nullable=False, server_default=""),
            sa.Column("reasoning", sa.Text(), nullable=False, server_default=""),
            sa.Column("next_step", sa.Text(), nullable=False, server_default=""),
            sa.Column("reviewer", sa.String(64), nullable=False, server_default=""),
            sa.Column("source", sa.String(16), nullable=False, server_default="panel"),
            sa.Column("status", sa.String(16), nullable=False, server_default="suggested"),
            sa.Column("outcome", sa.Text(), nullable=False, server_default=""),
            sa.Column("settled_by", sa.String(16), nullable=False, server_default=""),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        )
        for column in ("run_id", "item_key", "product_id", "status", "created_at"):
            op.create_index(f"ix_review_decision_{column}", "review_decision", [column])


def downgrade() -> None:
    for column in ("run_id", "item_key", "product_id", "status", "created_at"):
        op.drop_index(f"ix_review_decision_{column}", table_name="review_decision")
    op.drop_table("review_decision")
    op.drop_index("ix_review_run_created_at", table_name="review_run")
    op.drop_table("review_run")
