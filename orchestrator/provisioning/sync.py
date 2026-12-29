"""Mirror what a provider reports into ``node`` rows, and open a provider safely."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from orchestrator.models import Node
from orchestrator.provisioning.base import NodeInfo, Provisioner
from orchestrator.settings import Settings


@contextmanager
def open_provisioner(settings: Settings) -> Iterator[Provisioner]:
    """The configured provider, always closed. Raises ``ProvisioningError`` if unusable."""
    from orchestrator import provisioning

    provisioner = provisioning.get_provisioner(settings)
    try:
        yield provisioner
    finally:
        provisioner.close()


def save_node(db: Session, info: NodeInfo) -> Node:
    now = datetime.now(timezone.utc)
    row = db.get(Node, info.id)
    if row is None:
        row = Node(id=info.id, created_at=now)
        db.add(row)
    row.provider = info.provider
    row.status = info.status
    row.replicas_desired = info.replicas_desired
    row.replicas_running = info.replicas_running
    row.image = info.image or row.image or ""
    row.meta = info.meta
    row.last_seen_at = now
    return row


def sync_nodes(db: Session, infos: list[NodeInfo], provider: str) -> None:
    """Save every reported node; mark this provider's others as gone."""
    for info in infos:
        save_node(db, info)
    seen = {info.id for info in infos}
    for row in db.scalars(select(Node).where(Node.provider == provider)).all():
        if row.id not in seen:
            row.status = "gone"
            row.replicas_running = 0
