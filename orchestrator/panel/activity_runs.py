"""One run in full: who started it, what came back, what it kept and left out, and what
changed since the run before it."""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from orchestrator.listing_activity import ENDED_AFTER_MISSED_RUNS
from orchestrator.models import (
    CategorySchedule,
    DroppedListing,
    Job,
    Listing,
    ListingPricePoint,
    PriceObservation,
    Schedule,
    TrackedListing,
)
from orchestrator.panel import attention, runview, workers
from orchestrator.runs import OPEN_STATUSES
from orchestrator.settings import Settings


@dataclass
class Detail:
    """What the rail and the run page both show about a run."""

    job: Job
    view: runview.RunView
    obs: PriceObservation | None
    items: list[attention.Item]  # what is open about this run
    origin: Schedule | CategorySchedule | None  # the schedule that started it, if it still exists
    node: str  # the worker that ran it or has it now; "" while it waits

    @property
    def started_by(self) -> str:
        return runview.started_by(self.job)


def observation(db: Session, job_id: str) -> PriceObservation | None:
    return db.scalars(
        select(PriceObservation).where(PriceObservation.job_id == job_id).order_by(PriceObservation.observed_at.desc())
    ).first()


def detail(db: Session, settings: Settings, job: Job) -> Detail:
    obs = observation(db, job.job_id)
    items = attention.collect(db, settings, job_id=job.job_id)
    origin = None
    if job.schedule_id:
        origin = db.get(Schedule, job.schedule_id)
    elif job.category_schedule_id:
        origin = db.get(CategorySchedule, job.category_schedule_id)
    node = job.node_id or ""
    if not node and job.status in OPEN_STATUSES:  # no result yet: ask the queue who holds it
        node = next((w.node for w in workers.online(db, settings) if w.job is not None and w.job.job_id == job.job_id), "")
    return Detail(job, runview.describe(job, obs, len(items)), obs, items, origin, node)


# ---- listings ---------------------------------------------------------------------------


@dataclass
class Kept:
    listing: Listing
    new: bool = False  # first time this listing was seen
    before: float | None = None  # its price at the sighting before, when that differs


@dataclass
class Listings:
    kept: list[Kept] = field(default_factory=list)
    dropped: list[DroppedListing] = field(default_factory=list)
    drop_groups: list[tuple[str, int]] = field(default_factory=list)  # (why, how many), most common first
    previous: PriceObservation | None = None  # the run this one is compared with
    compared: bool = False  # False when the run failed, so nothing can be said about changes
    missing: int = 0  # listings of the previous run that are not in this one
    gone: list[TrackedListing] = field(default_factory=list)  # missed twice in a row: reported here, once

    @property
    def new(self) -> int:
        return sum(1 for k in self.kept if k.new)

    @property
    def repriced(self) -> int:
        return sum(1 for k in self.kept if k.before is not None)

    @property
    def seen_before(self) -> int:
        return sum(1 for k in self.kept if k.listing.tracked_listing_id and not k.new)


def drop_group(reason: str | None) -> str:
    """A short label for why a listing was left out, so a run's drops can be summed up."""
    r = reason or ""
    if r.startswith("excluded_phrases_found"):
        return "excluded phrase"
    if r.startswith("phrases_not_found"):
        return "search phrase missing"
    if r.startswith("missing required field"):
        return "missing details"
    if r.startswith("condition_for_parts"):
        return "sold for parts"
    if "not greater than MinimumValue" in r:
        return "below your minimum price"
    if "MaximumValue" in r:
        return "above your maximum price"
    return r.split(":")[0][:40] or "other"


def _previous_clean_runs(db: Session, obs: PriceObservation, n: int) -> list[PriceObservation]:
    """Up to ``n`` runs of the same product at the same vendor just before this one, newest
    first. Failed runs, and runs left out of the trend, prove nothing about what was listed."""
    return list(db.scalars(
        select(PriceObservation).where(
            PriceObservation.vendor_id == obs.vendor_id,
            PriceObservation.query_object_id == obs.query_object_id,
            PriceObservation.status != "error",
            PriceObservation.excluded.is_(False),
            PriceObservation.observed_at < obs.observed_at,
        ).order_by(PriceObservation.observed_at.desc()).limit(n)
    ))


def _sightings(db: Session, job_id: str, tracked_ids: set[int]) -> dict[int, tuple[int, float | None]]:
    """For each tracked listing this run saw: (which sighting this was, its price the time before)."""
    if not tracked_ids:
        return {}
    p = ListingPricePoint
    over = {"partition_by": p.tracked_listing_id, "order_by": p.observed_at}
    history = select(
        p.tracked_listing_id, p.job_id, func.row_number().over(**over).label("n"),
        func.lag(p.price).over(**over).label("before"),
    ).where(p.tracked_listing_id.in_(tracked_ids)).subquery()
    return {
        tracked_id: (n, before)
        for tracked_id, n, before in db.execute(
            select(history.c.tracked_listing_id, history.c.n, history.c.before).where(history.c.job_id == job_id)
        )
    }


def _seen_in(db: Session, runs: list[PriceObservation]) -> dict[str, set[int]]:
    """Tracked listings each of these runs saw, by run."""
    out: dict[str, set[int]] = {r.job_id: set() for r in runs}
    if runs:
        for job_id, tracked_id in db.execute(
            select(ListingPricePoint.job_id, ListingPricePoint.tracked_listing_id)
            .where(ListingPricePoint.job_id.in_(list(out)))
        ):
            out[job_id].add(tracked_id)
    return out


def listings(db: Session, job: Job, obs: PriceObservation | None) -> Listings:
    """What the run kept and left out, and what changed against the run before it: listings
    seen for the first time, listings whose price moved, and listings this run counts as gone
    (missing for the second clean run in a row, so each is reported once, by the run that
    ended it)."""
    kept = db.scalars(select(Listing).where(Listing.job_id == job.job_id).order_by(Listing.price, Listing.id)).all()
    dropped = db.scalars(select(DroppedListing).where(DroppedListing.job_id == job.job_id).order_by(DroppedListing.id)).all()
    groups: dict[str, int] = {}
    for d in dropped:
        groups[drop_group(d.reason)] = groups.get(drop_group(d.reason), 0) + 1
    out = Listings(dropped=list(dropped), drop_groups=sorted(groups.items(), key=lambda kv: -kv[1]))

    tracked_ids = {x.tracked_listing_id for x in kept if x.tracked_listing_id}
    sightings = _sightings(db, job.job_id, tracked_ids)
    for item in kept:
        n, before = sightings.get(item.tracked_listing_id, (None, None))
        out.kept.append(Kept(item, new=n == 1, before=before if n and n > 1 and before != item.price else None))

    if obs is None or obs.status == "error":
        return out
    out.compared = True
    earlier = _previous_clean_runs(db, obs, ENDED_AFTER_MISSED_RUNS)
    if not earlier:
        return out
    out.previous = earlier[0]
    seen = _seen_in(db, earlier)
    out.missing = len(seen[earlier[0].job_id] - tracked_ids)
    if len(earlier) == ENDED_AFTER_MISSED_RUNS:
        since = set().union(*(seen[r.job_id] for r in earlier[:-1]))  # seen in any run after the oldest checked
        gone = seen[earlier[-1].job_id] - since - tracked_ids
        if gone:
            out.gone = list(db.scalars(
                select(TrackedListing).where(TrackedListing.id.in_(gone)).order_by(TrackedListing.last_price)
            ))
    return out
