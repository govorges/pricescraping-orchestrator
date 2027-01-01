"""add job.source / api_calls / options and api_usage

Revision ID: 0016_api_runs
Revises: 0015_review
Create Date: 2026-12-30

Runs the orchestrator carries out itself by asking a vendor's API: ``job.source`` tells them
from a worker's runs, ``job.api_calls`` and ``job.options`` record what a queue message
would otherwise carry, and ``api_usage`` counts requests per vendor per day against the
vendor's limit. Guarded on the inspector for the same reason as the earlier additive
migrations.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016_api_runs"
down_revision: str | None = "0015_review"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    columns = {c["name"] for c in inspector.get_columns("job")}
    indexes = {ix["name"] for ix in inspector.get_indexes("job")}
    with op.batch_alter_table("job") as batch_op:
        if "source" not in columns:
            batch_op.add_column(sa.Column("source", sa.String(16), nullable=False, server_default="worker"))
        if "api_calls" not in columns:
            batch_op.add_column(sa.Column("api_calls", sa.Integer(), nullable=True))
        if "options" not in columns:
            batch_op.add_column(sa.Column("options", sa.JSON(), nullable=True))
    if "ix_job_source" not in indexes:
        op.create_index("ix_job_source", "job", ["source"])
    if "api_usage" not in set(inspector.get_table_names()):
        op.create_table(
            "api_usage",
            sa.Column("vendor_id", sa.String(128), primary_key=True),
            sa.Column("day", sa.Date(), primary_key=True),
            sa.Column("calls", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("spent", sa.Boolean(), nullable=False, server_default="0"),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )


def downgrade() -> None:
    op.drop_table("api_usage")
    op.drop_index("ix_job_source", table_name="job")
    with op.batch_alter_table("job") as batch_op:
        batch_op.drop_column("options")
        batch_op.drop_column("api_calls")
        batch_op.drop_column("source")
