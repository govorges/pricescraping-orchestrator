"""What will run next: product schedules and category schedules in one list.

Shown on Today, at the top of Activity and on a product's page, always from here.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from flask import url_for
from sqlalchemy import select
from sqlalchemy.orm import Session

from orchestrator.models import CategorySchedule, QueryObject, Schedule
from orchestrator.panel import fmt


@dataclass
class Upcoming:
    kind: str  # "product" | "category": which of the two schedule tables
    id: int
    what: str  # the product, or the category
    where: str  # the vendor, or "every vendor"
    scope: str  # "" for one product, "all 9 products" for a category
    cron: str
    words: str  # the cron in words
    at: datetime | None
    enabled: bool
    target_url: str  # the product or category it runs

    @property
    def run_url(self) -> str:
        return url_for("activity.schedule_run", kind=self.kind, sid=self.id)


def _row(s: Schedule | CategorySchedule) -> Upcoming:
    if isinstance(s, Schedule):
        q = s.query_object
        return Upcoming(
            kind="product", id=s.id, what=q.content or q.id, where=s.vendor.name or s.vendor_id, scope="",
            cron=s.cron, words=fmt.cron_words(s.cron), at=fmt.cron_next(s.cron), enabled=s.enabled,
            target_url=url_for("prices.product", qid=q.id),
        )
    c = s.category
    return Upcoming(
        kind="category", id=s.id, what=c.name or c.id, where=(s.vendor.name or s.vendor_id) if s.vendor else "every vendor",
        scope=f"all {fmt.count(len(c.queries), 'product')}", cron=s.cron, words=fmt.cron_words(s.cron),
        at=fmt.cron_next(s.cron), enabled=s.enabled, target_url=url_for("prices.index", category=c.id),
    )


def upcoming(db: Session, *, limit: int | None = None, product: QueryObject | None = None,
             include_off: bool = False) -> list[Upcoming]:
    """Schedules, soonest first. With ``product``, only those that run it (its own, and its
    category's). Schedules that are off, or whose vendor is off, are left out unless asked for."""
    direct = select(Schedule)
    by_category = select(CategorySchedule)
    if product is not None:
        direct = direct.where(Schedule.query_object_id == product.id)
        by_category = by_category.where(CategorySchedule.category_id == (product.category_id or "__none__"))
    rows = [*db.scalars(direct), *db.scalars(by_category)]
    if not include_off:
        rows = [s for s in rows if s.enabled and (s.vendor is None or s.vendor.enabled)]
    out = sorted((_row(s) for s in rows), key=lambda u: u.at or datetime.max.replace(tzinfo=timezone.utc))
    return out[:limit] if limit else out


def scheduled_product_ids(db: Session) -> set[str]:
    """Products something runs on a schedule, directly or through their category."""
    ids = set(db.scalars(select(Schedule.query_object_id).where(Schedule.enabled)))
    categories = set(db.scalars(select(CategorySchedule.category_id).where(CategorySchedule.enabled)))
    if categories:
        ids |= set(db.scalars(select(QueryObject.id).where(QueryObject.category_id.in_(categories))))
    return ids
