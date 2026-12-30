"""Finding tracked listings: which are still for sale, filtering, sorting and paging.

"For sale" is decided in SQL so it can be filtered and counted without loading every listing
ever seen.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import ceil
from typing import Any

from flask import request, url_for
from sqlalchemy import case, func, literal, or_, select

from orchestrator.models import PriceObservation, TrackedListing

# A listing absent from this many of its vendor's latest clean runs in a row
# is treated as sold or ended. One miss isn't enough: search results shuffle
# between runs, so a listing that's still for sale often drops off one page
# of results and comes back on the next run.
ENDED_AFTER_MISSED_RUNS = 2
PAGE_SIZE = 100

T = TrackedListing
_change = (T.last_price - T.first_price) / func.nullif(T.first_price, 0)
SORTS = {
    "last_seen": (T.last_seen_at.desc(),),
    "first_seen": (T.first_seen_at.desc(),),
    "price_asc": (T.last_price.is_(None), T.last_price.asc()),
    "price_desc": (T.last_price.is_(None), T.last_price.desc()),
    "change_asc": (_change.is_(None), _change.asc()),
}


def _cutoffs():
    """Per vendor and product, when the second-newest trustworthy run happened: a listing last
    seen before that has missed two runs. Failed runs, and runs left out of trends, prove nothing
    about what is still listed."""
    rank = func.row_number().over(
        partition_by=(PriceObservation.vendor_id, PriceObservation.query_object_id),
        order_by=PriceObservation.observed_at.desc(),
    ).label("n")
    runs = select(
        PriceObservation.vendor_id, PriceObservation.query_object_id, PriceObservation.observed_at, rank
    ).where(PriceObservation.status != "error", PriceObservation.excluded.is_(False)).subquery()
    return select(runs).where(runs.c.n == ENDED_AFTER_MISSED_RUNS).subquery()


def with_activity(*columns):
    """``(select(*columns) over tracked listings, condition for "still for sale")``."""
    cut = _cutoffs()
    stmt = select(*columns).select_from(T).outerjoin(
        cut, (cut.c.vendor_id == T.vendor_id) & (cut.c.query_object_id == T.query_object_id)
    )
    return stmt, or_(cut.c.observed_at.is_(None), T.last_seen_at >= cut.c.observed_at)


def active_counts(db) -> dict[str, int]:
    """Listings for sale per product, not counting hidden ones."""
    stmt, active = with_activity(T.query_object_id, func.count())
    return dict(db.execute(stmt.where(active, ~T.hidden).group_by(T.query_object_id)).all())


@dataclass
class Page:
    rows: list[TrackedListing]
    number: int
    pages: int
    total: int

    @property
    def start(self) -> int:
        return (self.number - 1) * PAGE_SIZE + 1

    def url(self, number: int) -> str:
        return url_for(request.endpoint, **{**(request.view_args or {}), **request.args, "page": number})


def find(db, args, *, qid: str | None = None, default_sort: str = "last_seen") -> tuple[Page, dict[str, Any]]:
    """The page of listings ``args`` asks for, and counts for the status filter."""
    where = []
    if product := qid or args.get("query_object_id"):
        where.append(T.query_object_id == product)
    if vendor := args.get("vendor_id"):
        where.append(T.vendor_id == vendor)
    if listing_type := args.get("listing_type"):
        where.append(T.listing_type == listing_type)
    for word in (args.get("q") or "").split():
        where.append(T.title.icontains(word, autoescape=True))

    counting, active = with_activity(literal(1))
    n_active, n_ended, n_hidden = db.execute(
        counting.with_only_columns(
            func.count(case((~T.hidden & active, 1))),
            func.count(case((~T.hidden & ~active, 1))),
            func.count(case((T.hidden, 1))),
        ).where(*where)
    ).one()
    counts = {"active": n_active, "inactive": n_ended, "hidden": n_hidden}

    status = args.get("status", "active")
    if status == "hidden":
        where.append(T.hidden)
        total = n_hidden
    else:
        where.append(~T.hidden)
        total = {"active": n_active, "inactive": n_ended}.get(status, n_active + n_ended)
        if status in ("active", "inactive"):
            where.append(active if status == "active" else ~active)

    pages = max(1, ceil(total / PAGE_SIZE))
    number = max(1, min(args.get("page", 1, type=int), pages))
    order = SORTS.get(args.get("sort", ""), SORTS[default_sort])
    rows = []
    for listing, is_active in db.execute(
        counting.with_only_columns(T, active).where(*where)
        .order_by(*order, T.id).limit(PAGE_SIZE).offset((number - 1) * PAGE_SIZE)
    ):
        listing.active = bool(is_active)
        rows.append(listing)
    return Page(rows, number, pages, total), counts
