"""add query_object.target_price

Revision ID: 0013_query_target_price
Revises: 0012_query_dynamic_band
Create Date: 2026-12-29

A price to be told about: a listing newly at or below it raises a ``target`` anomaly and an alert.
Empty by default. Guarded on the inspector for the same reason as the earlier additive migrations.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013_query_target_price"
down_revision: str | None = "0012_query_dynamic_band"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("query_object")}
    if "target_price" not in columns:
        with op.batch_alter_table("query_object") as batch_op:
            batch_op.add_column(sa.Column("target_price", sa.Float(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("query_object") as batch_op:
        batch_op.drop_column("target_price")
