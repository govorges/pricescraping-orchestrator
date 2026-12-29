"""The "to review" inbox: the attention list grouped and counted, and what was already reviewed."""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from orchestrator import anomalies
from orchestrator.models import Anomaly, PriceObservation
from orchestrator.panel import attention, fmt
from orchestrator.settings import Settings

MAX_SHOWN = 200  # items listed at once; the rest appear as these are settled
PRODUCTS_LISTED = 12  # products named in the rail


@dataclass
class Group:
    kind: str
    words: str
    items: list[attention.Item]


@dataclass
class Inbox:
    groups: list[Group] = field(default_factory=list)
    shown: int = 0
    total: int = 0  # matching the filters, before the cap
    everything: int = 0  # open, whatever the filters
    by_kind: list[tuple[str, str, int]] = field(default_factory=list)  # (kind, words, count)
    by_product: list[tuple[str, int]] = field(default_factory=list)  # (product id, count), busiest first
    more_products: int = 0
    dismissable: list[str] = field(default_factory=list)  # keys of the flagged items in view


def _counted(values) -> dict:
    out: dict = {}
    for v in values:
        out[v] = out.get(v, 0) + 1
    return out


def _grouped(items: list[attention.Item]) -> list[Group]:
    groups: dict[str, Group] = {}
    for item in items:  # the list comes most serious first, so the groups do too
        groups.setdefault(item.kind, Group(item.kind, item.kind_words, [])).items.append(item)
    return list(groups.values())


def inbox(db: Session, settings: Settings, queue_stats: dict, *, kind: str = "", product: str = "") -> Inbox:
    """Everything open, narrowed to a kind and a product. The counts beside each filter say
    what picking it would show."""
    everything = attention.collect(db, settings, queue_stats)
    of_product = [i for i in everything if not product or i.product_id == product]
    of_kind = [i for i in everything if not kind or i.kind == kind]
    matching = [i for i in of_product if not kind or i.kind == kind]
    shown = matching[:MAX_SHOWN]
    kinds = _counted(i.kind for i in of_product)
    products = sorted(_counted(i.product_id for i in of_kind if i.product_id).items(), key=lambda kv: -kv[1])
    return Inbox(
        groups=_grouped(shown), shown=len(shown), total=len(matching), everything=len(everything),
        by_kind=[(k, attention.KIND_WORDS.get(k, k), n) for k, n in kinds.items()],
        by_product=products[:PRODUCTS_LISTED], more_products=max(len(products) - PRODUCTS_LISTED, 0),
        dismissable=[i.key for i in shown if i.anomaly is not None],
    )


def _reviewed_where(stmt, kind: str, product: str, job_id: str):
    stmt = stmt.where(Anomaly.status != "open")
    if kind:
        stmt = stmt.where(Anomaly.kind == kind)
    if product:
        stmt = stmt.where(Anomaly.query_object_id == product)
    if job_id:
        stmt = stmt.where(Anomaly.job_id == job_id)
    return stmt


def reviewed(db: Session, *, kind: str = "", product: str = "", job_id: str = "", limit: int = 100) -> list[attention.Item]:
    """Flags already decided, latest decision first, each saying what was decided and when.
    Their only buttons undo the decision."""
    found = db.scalars(
        _reviewed_where(select(Anomaly), kind, product, job_id)
        .order_by(Anomaly.reviewed_at.is_(None), Anomaly.reviewed_at.desc(), Anomaly.id.desc()).limit(limit)
    ).all()
    jobs = {a.job_id for a in found}
    obs = {o.job_id: o for o in db.scalars(select(PriceObservation).where(PriceObservation.job_id.in_(jobs)))} if jobs else {}
    out = []
    for a in found:
        item = attention.anomaly_item(a, obs.get(a.job_id))
        decided = f"{a.resolution or 'Reviewed'} {fmt.ago(a.reviewed_at)}" if a.reviewed_at else (a.resolution or "Reviewed")
        out.append(replace(item, detail=f"{decided}. {a.summary}" if a.summary else decided))
    return out


def reviewed_counts(db: Session, *, product: str = "") -> list[tuple[str, str, int]]:
    """(kind, words, how many reviewed), in the rules' order."""
    counts = dict(db.execute(
        _reviewed_where(select(Anomaly.kind, func.count()), "", product, "").group_by(Anomaly.kind)
    ).all())
    return [(k, attention.KIND_WORDS.get(k, k), counts[k]) for k in anomalies.KINDS if counts.get(k)]
