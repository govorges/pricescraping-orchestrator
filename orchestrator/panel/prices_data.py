"""What the Prices pages show, gathered in a fixed handful of queries per page.

Figures come from :mod:`orchestrator.pricestats`, runs are worded by ``runview``, schedules by
``upcoming`` and things to review by ``attention``; this module only arranges them per product,
vendor or listing.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from flask import url_for
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from werkzeug.datastructures import MultiDict

from orchestrator import listing_activity, pricestats
from orchestrator.listing_activity import with_activity
from orchestrator.models import (
    Category,
    DroppedListing,
    Job,
    PriceObservation,
    QueryObject,
    TrackedListing,
)
from orchestrator.panel import runview
from orchestrator.panel.upcoming import Upcoming, scheduled_product_ids, upcoming
from orchestrator.timeutil import as_utc

T = TrackedListing
NO_CATEGORY = "-"  # ?category=- on the product list: products in no category

# (key in the query string, label, days back or None for everything)
RANGES = (("7", "7 days", 7), ("30", "30 days", 30), ("90", "90 days", 90), ("all", "All", None))
_THIN_ABOVE = 500  # a series longer than this is drawn as one point per day
# what pricestats.summaries has for a product that never got a price
NO_FIGURES = {"current": None, "change_7d": None, "change_30d": None, "volatility": None, "spark": [],
              "vendors_in_current": 0, "low": None, "runs": 0, "vendors": []}


def section_counts(db: Session) -> dict[str, int]:
    """The numbers on the section's tab row: products, and listings for sale."""
    return {
        "products": db.scalar(select(func.count()).select_from(QueryObject)) or 0,
        "listings": sum(listing_activity.active_counts(db).values()),
    }


# ---- the product list ---------------------------------------------------------------------


@dataclass
class ProductRow:
    q: QueryObject
    price: float | None = None
    change_7d: float | None = None
    change_30d: float | None = None
    spark: list[float] = field(default_factory=list)
    vendors: int = 0  # how many vendors stand behind the price
    low: float | None = None
    last: runview.RunView | None = None
    scheduled: bool = False
    next_at: datetime | None = None
    to_review: int = 0

    @property
    def name(self) -> str:
        return self.q.content or self.q.id

    @property
    def dir(self) -> str:
        return "down" if (self.change_7d or 0) < 0 else ("up" if (self.change_7d or 0) > 0 else "")


@dataclass
class Group:
    category: Category | None
    rows: list[ProductRow]
    schedules: list[Upcoming]  # what runs the whole category


def latest_run_by_product(db: Session) -> dict[str, runview.RunView]:
    """Each product's newest run, however it ended."""
    rank = func.row_number().over(partition_by=Job.query_object_id, order_by=Job.created_at.desc()).label("n")
    newest = select(Job.job_id, rank).subquery()
    jobs = db.scalars(select(Job).join(newest, newest.c.job_id == Job.job_id).where(newest.c.n == 1)).all()
    return {r.job.query_object_id: r for r in runview.describe_all(db, jobs)}


def schedule_cover(db: Session, products: list[QueryObject], categories: list[Category],
                   ) -> tuple[dict[str, datetime], dict[str, list[Upcoming]]]:
    """When each product runs next, and the schedules that run each category as a whole.
    Read from ``upcoming`` so it always agrees with Today and Activity; a schedule is matched
    to its product or category by the page it points at."""
    product_of = {url_for("prices.product", qid=q.id): q.id for q in products}
    category_of = {url_for("prices.index", category=c.id): c.id for c in categories}
    by_category: dict[str, list[Upcoming]] = {}
    next_at: dict[str, datetime] = {}
    for u in upcoming(db):
        if u.kind == "category" and u.target_url in category_of:
            by_category.setdefault(category_of[u.target_url], []).append(u)
        elif u.kind == "product" and u.at and (qid := product_of.get(u.target_url)):
            next_at[qid] = min(u.at, next_at.get(qid, u.at))
    for q in products:
        for u in by_category.get(q.category_id or "", []):
            if u.at:
                next_at[q.id] = min(u.at, next_at.get(q.id, u.at))
    return next_at, by_category


def product_rows(db: Session, products: list[QueryObject], categories: list[Category],
                 to_review: Counter) -> tuple[list[ProductRow], dict[str, list[Upcoming]]]:
    """A row per product with its price figures, last run and schedule cover."""
    figures = pricestats.summaries(db)
    last = latest_run_by_product(db)
    scheduled = scheduled_product_ids(db)
    next_at, by_category = schedule_cover(db, products, categories)
    rows = []
    for q in products:
        s = figures.get(q.id, {})
        rows.append(ProductRow(
            q=q, price=s.get("current"), change_7d=s.get("change_7d"), change_30d=s.get("change_30d"),
            spark=s.get("spark", []), vendors=s.get("vendors_in_current", 0), low=s.get("low"),
            last=last.get(q.id), scheduled=q.id in scheduled, next_at=next_at.get(q.id), to_review=to_review[q.id],
        ))
    return rows, by_category


SORTS = {
    "name": ("name", lambda r: r.name.lower()),
    "price": ("price", lambda r: r.price),
    "change": ("change over 7 days", lambda r: r.change_7d),
    "move": ("biggest move in 7 days", lambda r: abs(r.change_7d) if r.change_7d is not None else None),
}


def sort_rows(rows: list[ProductRow], sort: str, descending: bool) -> list[ProductRow]:
    """Rows in the order asked for. A product without the figure sorts last either way."""
    _, key = SORTS.get(sort, SORTS["move"])
    rows = sorted(rows, key=lambda r: r.name.lower())
    known = sorted((r for r in rows if key(r) is not None), key=key, reverse=descending)
    return known + [r for r in rows if key(r) is None]


def groups(rows: list[ProductRow], categories: list[Category], by_category: dict[str, list[Upcoming]],
           only: str = "") -> list[Group]:
    """Rows under their category, categories by name, products in no category last. ``only``
    keeps one category (or ``NO_CATEGORY``); without it an empty category still shows, so
    it can be opened and filled."""
    out = []
    for c in categories:
        if only and only != c.id:
            continue
        out.append(Group(c, [r for r in rows if r.q.category_id == c.id], by_category.get(c.id, [])))
    loose = [r for r in rows if r.q.category_id is None]
    if loose and only in ("", NO_CATEGORY):
        out.append(Group(None, loose, []))
    return out


# ---- one product --------------------------------------------------------------------------


def figures(db: Session, qid: str) -> dict:
    """One product's price figures; every key is there even before its first price."""
    return NO_FIGURES | pricestats.summaries(db, [qid]).get(qid, {})


def price_chart(db: Session, qid: str, days: int | None, vendor_names: dict[str, str]) -> dict:
    """The product's chart: one median series per vendor (vendors in a stable order) and the
    lowest price to buy at anywhere, with the same numbers as table rows, newest first.
    Runs left out of the trend are in the table, marked, but not in the lines."""
    stmt = select(
        PriceObservation.observed_at, PriceObservation.vendor_id, PriceObservation.price_median,
        PriceObservation.price_low, PriceObservation.listings_found, PriceObservation.listings_kept,
        PriceObservation.status, PriceObservation.excluded, PriceObservation.job_id,
    ).where(PriceObservation.query_object_id == qid).order_by(PriceObservation.observed_at.asc())
    if days:
        stmt = stmt.where(PriceObservation.observed_at >= datetime.now(timezone.utc) - timedelta(days=days))
    observations = db.execute(stmt).all()

    medians: dict[str, list[list[float]]] = {}
    lowest: list[list[float]] = []
    latest_low: dict[str, float] = {}
    for o in observations:
        if o.excluded:
            continue
        ms = int(as_utc(o.observed_at).timestamp() * 1000)
        if o.price_median is not None:
            medians.setdefault(o.vendor_id, []).append([ms, o.price_median])
        if o.price_low is not None:
            # each vendor's latest low carried forward: the cheapest you could buy at that moment
            latest_low[o.vendor_id] = o.price_low
            lowest.append([ms, min(latest_low.values())])
    series = [{"name": vendor_names.get(v, v), "points": _thin(medians[v])} for v in sorted(medians)]
    if lowest and series:
        series.append({"name": "Lowest", "points": _thin(lowest)})
    return {"series": series, "rows": observations[::-1],
            "colour": {v: n % 5 + 1 for n, v in enumerate(sorted(medians))}}  # the script's colour of each vendor's line


def _thin(points: list[list[float]]) -> list[list[float]]:
    """A long series as its last point of each day, so a year of runs stays quick to draw."""
    if len(points) <= _THIN_ABOVE:
        return points
    by_day: dict[int, list[float]] = {}
    for p in points:
        by_day[int(p[0] // 86_400_000)] = p
    return list(by_day.values())


def chart_marks(db: Session, items: list, days: int | None) -> list[dict]:
    """A mark on the chart for each thing to review that came from a run: where that run's
    median sits. The most serious is named, the rest are only circled."""
    jobs = [i.job_id for i in items if i.job_id]
    if not jobs:
        return []
    since = datetime.now(timezone.utc) - timedelta(days=days) if days else None
    at_run = {job_id: (as_utc(at), median) for job_id, at, median in db.execute(
        select(PriceObservation.job_id, PriceObservation.observed_at, PriceObservation.price_median)
        .where(PriceObservation.job_id.in_(jobs)))}
    marks, seen = [], set()
    for i in items:
        at, median = at_run.get(i.job_id, (None, None))
        if median is None or i.job_id in seen or (since and at < since):
            continue
        seen.add(i.job_id)
        marks.append({"t": int(at.timestamp() * 1000), "v": median, "label": "" if marks else "To review",
                      "level": {"crit": "crit", "warn": "warn"}.get(i.level, "soft")})
    return marks


def vendor_rows(db: Session, qid: str) -> list[dict]:
    """Per vendor that has run this product: its current median and low, and its newest run."""
    rank = func.row_number().over(partition_by=Job.vendor_id, order_by=Job.created_at.desc()).label("n")
    newest = select(Job.job_id, rank).where(Job.query_object_id == qid).subquery()
    jobs = db.scalars(select(Job).join(newest, newest.c.job_id == Job.job_id).where(newest.c.n == 1)).all()
    last = {r.job.vendor_id: r for r in runview.describe_all(db, jobs)}

    rank = func.row_number().over(
        partition_by=PriceObservation.vendor_id, order_by=PriceObservation.observed_at.desc()).label("n")
    priced = select(PriceObservation.id, rank).where(
        PriceObservation.query_object_id == qid, PriceObservation.excluded.is_(False),
        PriceObservation.price_median.is_not(None)).subquery()
    current = {o.vendor_id: o for o in db.scalars(
        select(PriceObservation).join(priced, priced.c.id == PriceObservation.id).where(priced.c.n == 1))}
    return [{"vendor_id": v, "obs": current.get(v), "last": last.get(v)} for v in sorted({*last, *current})]


def latest_runs(db: Session, qid: str, limit: int = 6) -> list[runview.RunView]:
    return runview.describe_all(db, db.scalars(
        select(Job).where(Job.query_object_id == qid).order_by(Job.created_at.desc()).limit(limit)).all())


def listing_totals(db: Session, qid: str) -> dict:
    """How many listings were ever seen for the product, and of what kind the visible ones are."""
    seen = hidden = 0
    kinds: Counter = Counter()
    for kind, is_hidden, n in db.execute(
        select(T.listing_type, T.hidden, func.count()).where(T.query_object_id == qid).group_by(T.listing_type, T.hidden)
    ):
        seen += n
        if is_hidden:
            hidden += n
        else:
            kinds[kind] += n
    return {"seen": seen, "hidden": hidden, "buy_now": kinds["buy_now"], "auction": kinds["auction"],
            "unknown": kinds["unknown"]}


def active_count(db: Session, qid: str) -> int:
    """Listings of the product still for sale, not counting hidden ones."""
    stmt, active = with_activity(func.count())
    return db.scalar(stmt.where(T.query_object_id == qid, active, ~T.hidden)) or 0


def cheapest_listings(db: Session, qid: str, limit: int = 3) -> list[TrackedListing]:
    """The cheapest listings still for sale."""
    stmt, active = with_activity(T)
    return list(db.scalars(
        stmt.where(T.query_object_id == qid, active, ~T.hidden, T.last_price.is_not(None))
        .order_by(T.last_price.asc(), T.id).limit(limit)))


def cheapest_to_buy(db: Session, qid: str) -> float | None:
    """The lowest price still for sale that isn't an auction's current bid."""
    stmt, active = with_activity(func.min(T.last_price))
    return db.scalar(stmt.where(T.query_object_id == qid, active, ~T.hidden, T.listing_type != "auction"))


def left_out_by_last_runs(db: Session, qid: str, limit: int = 60) -> tuple[list[dict], int]:
    """What each vendor's newest finished run found for the product but did not keep, and why.
    Returns ``(rows, how many there are in all)``."""
    rank = func.row_number().over(
        partition_by=PriceObservation.vendor_id, order_by=PriceObservation.observed_at.desc()).label("n")
    runs = select(PriceObservation.job_id, PriceObservation.vendor_id, rank).where(
        PriceObservation.query_object_id == qid, PriceObservation.status != "error").subquery()
    vendor_of = dict(db.execute(select(runs.c.job_id, runs.c.vendor_id).where(runs.c.n == 1)).all())
    if not vendor_of:
        return [], 0
    where = DroppedListing.job_id.in_(list(vendor_of))
    total = db.scalar(select(func.count()).select_from(DroppedListing).where(where)) or 0
    rows = [{"title": d.title, "reason": d.reason, "job_id": d.job_id, "vendor_id": vendor_of[d.job_id]}
            for d in db.scalars(select(DroppedListing).where(where).order_by(DroppedListing.reason, DroppedListing.id).limit(limit))]
    return rows, total


# ---- listings -----------------------------------------------------------------------------

LISTING_STATES = {"active": "active", "ended": "inactive", "all": "all", "hidden": "hidden"}


def find_listings(db: Session, args, *, qid: str | None = None, default_sort: str = "last_seen"):
    """The page of listings a query string asks for. The panel's own filter names (``product``,
    ``vendor``, ``state``, ``type``) are the ones other pages link with."""
    asked = MultiDict({
        "query_object_id": args.get("product", ""), "vendor_id": args.get("vendor", ""),
        "listing_type": args.get("type", ""), "q": args.get("q", ""),
        "status": LISTING_STATES.get(args.get("state", ""), "active"),
        "sort": args.get("sort", ""), "page": args.get("page", "1"),
    })
    return listing_activity.find(db, asked, qid=qid, default_sort=default_sort)


def listing_state(db: Session, t: TrackedListing) -> bool:
    """Whether one listing still counts as for sale."""
    stmt, active = with_activity(T.id)
    return bool(db.execute(stmt.with_only_columns(active).where(T.id == t.id)).scalar_one())


def listing_history(t: TrackedListing) -> list[dict]:
    """Every time the listing was seen, newest first, with the step from the time before."""
    out = []
    previous = None
    for p in t.price_points:
        step = p.price - previous.price if previous else None
        out.append({
            "at": as_utc(p.observed_at), "price": p.price, "job_id": p.job_id, "first": previous is None,
            "pct": step / previous.price * 100 if step and previous.price else None,
            "retitled": p.title if previous and p.title and (p.title or "") != (previous.title or "") else "",
        })
        previous = p
    return out[::-1]
