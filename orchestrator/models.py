"""ORM models.

The ``Vendor`` / ``QueryObject`` rows are the panel-managed source of truth that
the scheduler resolves into the *embedded snapshots* a worker job carries
(see ``pricescraping-worker/config/job.example.json``).
"""

from __future__ import annotations

from datetime import date, datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from orchestrator.db import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Vendor(Base):
    __tablename__ = "vendor"

    identifier: Mapped[str] = mapped_column(String(128), primary_key=True)
    name: Mapped[str] = mapped_column(String(256), default="")
    # The vendor's whole setup, minus the identifier. "mode" says how it is searched: by a
    # worker reading its search page (the frogscraper-compatible block: metadata/url/selectors/...)
    # or by the orchestrator asking its API (the "api" block; see orchestrator.pull.config).
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )

    # Deleted by the ORM for the same reason as QueryObject.schedules
    schedules: Mapped[list[Schedule]] = relationship(
        back_populates="vendor", cascade="all, delete-orphan"
    )
    category_schedules: Mapped[list[CategorySchedule]] = relationship(
        back_populates="vendor", cascade="all, delete-orphan"
    )

    @property
    def mode(self) -> str:
        """``scrape``: a worker reads its search page. ``api``: the orchestrator asks its API."""
        mode = (self.config or {}).get("mode")
        return mode if mode in ("scrape", "api") else "scrape"

    @property
    def pulled(self) -> bool:
        """Whether the orchestrator asks this vendor itself, with no worker involved."""
        return self.mode == "api"

    def snapshot(self) -> dict:
        """The ``vendor`` block for a worker's job payload: the scraping half of the setup."""
        config = {k: v for k, v in (self.config or {}).items() if k not in ("mode", "api")}
        return {"identifier": self.identifier, **config}


class Category(Base):
    """A named group of query objects — the scoped analogue of frogscraper's single
    global filtered-phrases list. Every query in the category gets these extra
    ``Exclude`` phrases OR'd onto its own, plus optional price-band guard rails,
    merged in at job-build time (see :meth:`QueryObject.snapshot`)."""

    __tablename__ = "category"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    name: Mapped[str] = mapped_column(String(256), default="")
    extra_exclude: Mapped[list] = mapped_column(JSON, default=list)
    exclude_settings: Mapped[dict] = mapped_column(JSON, default=dict)
    # optional guard rails: widen a query's own band inward, never outward
    minimum_value_floor: Mapped[float | None] = mapped_column(Float, nullable=True)
    maximum_value_ceiling: Mapped[float | None] = mapped_column(Float, nullable=True)
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )

    queries: Mapped[list[QueryObject]] = relationship(back_populates="category")
    schedules: Mapped[list[CategorySchedule]] = relationship(
        back_populates="category", cascade="all, delete-orphan"
    )


class QueryObject(Base):
    __tablename__ = "query_object"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    content: Mapped[str] = mapped_column(String(512), default="")
    include: Mapped[list] = mapped_column(JSON, default=list)
    include_settings: Mapped[dict] = mapped_column(JSON, default=dict)
    exclude: Mapped[list] = mapped_column(JSON, default=list)
    exclude_settings: Mapped[dict] = mapped_column(JSON, default=dict)
    minimum_value: Mapped[float] = mapped_column(Float, default=0.0)
    maximum_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    # When on, each job's MinimumValue/MaximumValue follow that vendor's recent
    # median price instead of the fixed values above -- see orchestrator.bands.
    dynamic_band: Mapped[bool] = mapped_column(Boolean, default=False)
    # Raise an alert when a listing is newly at or below this price
    target_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    category_id: Mapped[str | None] = mapped_column(
        ForeignKey("category.id", ondelete="SET NULL"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )

    category: Mapped[Category | None] = relationship(back_populates="queries", lazy="joined")
    # Deleted with the query object by the ORM rather than left to the FK's
    # ON DELETE CASCADE, which SQLite ignores unless foreign keys are switched
    # on -- a schedule for a missing query object can never run.
    schedules: Mapped[list[Schedule]] = relationship(
        back_populates="query_object", cascade="all, delete-orphan"
    )

    def effective_exclude(self) -> list[str]:
        own = list(self.exclude or [])
        if self.category:
            for phrase in self.category.extra_exclude or []:
                if phrase not in own:
                    own.append(phrase)
        return own

    def effective_band(self) -> tuple[float, float | None]:
        lo = self.minimum_value or 0.0
        hi = self.maximum_value
        if self.category:
            if self.category.minimum_value_floor is not None:
                lo = max(lo, self.category.minimum_value_floor)
            if self.category.maximum_value_ceiling is not None:
                hi = min(hi, self.category.maximum_value_ceiling) if hi is not None \
                    else self.category.maximum_value_ceiling
        return lo, hi

    def snapshot(self, band: tuple[float, float | None] | None = None) -> dict:
        """The ``query_object`` block for a job payload — category exclude
        phrases and price-band guard rails already merged in. ``band``
        overrides the price band (a dynamic band worked out per vendor)."""
        lo, hi = band if band is not None else self.effective_band()
        out: dict = {
            "id": self.id,
            "Content": self.content,
            "Include": list(self.include or []),
            "Exclude": self.effective_exclude(),
            "MinimumValue": lo,
        }
        if self.include_settings:
            out["IncludeSettings"] = self.include_settings
        exclude_settings = self.exclude_settings or (self.category.exclude_settings if self.category else None)
        if exclude_settings:
            out["ExcludeSettings"] = exclude_settings
        if hi is not None:
            out["MaximumValue"] = hi
        return out


class Schedule(Base):
    __tablename__ = "schedule"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(256), default="")
    vendor_id: Mapped[str] = mapped_column(ForeignKey("vendor.identifier", ondelete="CASCADE"))
    query_object_id: Mapped[str] = mapped_column(
        ForeignKey("query_object.id", ondelete="CASCADE")
    )
    cron: Mapped[str] = mapped_column(String(128))
    options: Mapped[dict] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )

    vendor: Mapped[Vendor] = relationship(back_populates="schedules", lazy="joined")
    query_object: Mapped[QueryObject] = relationship(back_populates="schedules", lazy="joined")


class CategorySchedule(Base):
    """A recurring rule scoped to a whole category: on its cron schedule, one job
    is assembled and enqueued for *every* query object in the category, against
    either one vendor or every enabled vendor (``vendor_id is None``)."""

    __tablename__ = "category_schedule"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(256), default="")
    category_id: Mapped[str] = mapped_column(ForeignKey("category.id", ondelete="CASCADE"))
    # None = every enabled vendor, resolved fresh on each tick
    vendor_id: Mapped[str | None] = mapped_column(
        ForeignKey("vendor.identifier", ondelete="CASCADE"), nullable=True
    )
    cron: Mapped[str] = mapped_column(String(128))
    options: Mapped[dict] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )

    category: Mapped[Category] = relationship(back_populates="schedules", lazy="joined")
    vendor: Mapped[Vendor | None] = relationship(back_populates="category_schedules", lazy="joined")


class Job(Base):
    __tablename__ = "job"

    job_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    schedule_id: Mapped[int | None] = mapped_column(
        ForeignKey("schedule.id", ondelete="SET NULL"), nullable=True
    )
    category_schedule_id: Mapped[int | None] = mapped_column(
        ForeignKey("category_schedule.id", ondelete="SET NULL"), nullable=True
    )
    vendor_id: Mapped[str] = mapped_column(String(128), index=True)
    query_object_id: Mapped[str] = mapped_column(String(128), index=True)
    # which worker Node actually ran this job, from the reported result's
    # worker.node field -- None for jobs that never got a result (queued/dead).
    node_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    # Who carries the run out. "worker": it is a message on the queue and a worker reports
    # the result. "api": the orchestrator asks the vendor's API itself (orchestrator.pull.runner);
    # such a run waits in this table, never on the queue, and has no msg_id and no node.
    source: Mapped[str] = mapped_column(String(16), default="worker", server_default="worker", index=True)
    # requests an "api" run made of the vendor, retries included; None for a worker's run
    api_calls: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # the options an "api" run was started with; a worker's run carries them in its message
    options: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    scheduled_by: Mapped[str] = mapped_column(String(256), default="")
    msg_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, index=True)
    result_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    listings: Mapped[list[Listing]] = relationship(
        back_populates="job", cascade="all, delete-orphan"
    )
    dropped_listings: Mapped[list[DroppedListing]] = relationship(
        back_populates="job", cascade="all, delete-orphan"
    )


class ApiUsage(Base):
    """Requests the orchestrator made of a vendor's API on one day, counted against the
    vendor's daily limit. ``day`` is a date in the limit's own time zone."""

    __tablename__ = "api_usage"

    vendor_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    calls: Mapped[int] = mapped_column(Integer, default=0)
    # set when the vendor itself said the limit was reached, whatever our count says
    spent: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)


class PriceObservation(Base):
    __tablename__ = "price_observation"
    __table_args__ = (
        UniqueConstraint(
            "vendor_id", "query_object_id", "observed_date", "job_id", name="uq_price_obs"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    observed_date: Mapped[date] = mapped_column(Date, index=True)
    vendor_id: Mapped[str] = mapped_column(String(128), index=True)
    query_object_id: Mapped[str] = mapped_column(String(128), index=True)
    job_id: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(16), default="ok")
    price_low: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_mean: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_median: Mapped[float | None] = mapped_column(Float, nullable=True)
    listings_found: Mapped[int] = mapped_column(Integer, default=0)
    listings_kept: Mapped[int] = mapped_column(Integer, default=0)
    # Left out of price trends (product figures, charts, cost per frame) and of
    # the "is this listing still for sale" check -- set when a run is judged
    # untrustworthy, e.g. a scrape that kept far fewer listings than usual.
    excluded: Mapped[bool] = mapped_column(Boolean, default=False, index=True)


class Listing(Base):
    __tablename__ = "listing"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(ForeignKey("job.job_id", ondelete="CASCADE"), index=True)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    link: Mapped[str | None] = mapped_column(Text, nullable=True)
    image: Mapped[str | None] = mapped_column(Text, nullable=True)
    price: Mapped[float] = mapped_column(Float)
    extra: Mapped[dict] = mapped_column(JSON, default=dict)
    # operator-set: hide a noisy/irrelevant listing from the panel without touching scrape data
    hidden: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    # "auction" | "buy_now" | "unknown" — see orchestrator.classify.classify_listing_type
    listing_type: Mapped[str] = mapped_column(String(16), default="unknown", index=True)
    tracked_listing_id: Mapped[int | None] = mapped_column(
        ForeignKey("tracked_listing.id", ondelete="SET NULL"), nullable=True, index=True
    )

    job: Mapped[Job] = relationship(back_populates="listings")


class DroppedListing(Base):
    """A listing the worker's selector found on the page but didn't keep --
    kept separate from :class:`Listing` (rather than a nullable-price row
    there) so it never leaks into the price-sorted ``/api/v1/listings``
    browsing endpoint, which assumes every row is a real, priced listing."""

    __tablename__ = "dropped_listing"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(ForeignKey("job.job_id", ondelete="CASCADE"), index=True)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    reason: Mapped[str] = mapped_column(Text)

    job: Mapped[Job] = relationship(back_populates="dropped_listings")


class TrackedListing(Base):
    """One real-world listing, identified across scrapes by its canonicalised URL
    (session/tracking query args stripped — see :mod:`orchestrator.urlnorm`)."""

    __tablename__ = "tracked_listing"
    __table_args__ = (
        UniqueConstraint("vendor_id", "canonical_url", name="uq_tracked_listing"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    vendor_id: Mapped[str] = mapped_column(String(128), index=True)
    query_object_id: Mapped[str] = mapped_column(String(128), index=True)
    canonical_url: Mapped[str] = mapped_column(Text, index=True)
    link: Mapped[str | None] = mapped_column(Text, nullable=True)  # latest full URL, for "open"
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    image: Mapped[str | None] = mapped_column(Text, nullable=True)
    listing_type: Mapped[str] = mapped_column(String(16), default="unknown")
    first_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    observations_count: Mapped[int] = mapped_column(Integer, default=0)
    # operator-set: hide a noisy/irrelevant listing from the panel
    hidden: Mapped[bool] = mapped_column(Boolean, default=False, index=True)

    price_points: Mapped[list[ListingPricePoint]] = relationship(
        back_populates="tracked_listing", cascade="all, delete-orphan",
        order_by="ListingPricePoint.observed_at",
    )

    @property
    def price_change_pct(self) -> float | None:
        if self.first_price in (None, 0) or self.last_price is None:
            return None
        return round((self.last_price - self.first_price) / self.first_price * 100, 1)


class ListingPricePoint(Base):
    __tablename__ = "listing_price_point"
    __table_args__ = (
        UniqueConstraint("tracked_listing_id", "job_id", name="uq_listing_price_point"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tracked_listing_id: Mapped[int] = mapped_column(
        ForeignKey("tracked_listing.id", ondelete="CASCADE"), index=True
    )
    job_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    price: Mapped[float] = mapped_column(Float)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    extra: Mapped[dict] = mapped_column(JSON, default=dict)

    tracked_listing: Mapped[TrackedListing] = relationship(back_populates="price_points")


class Anomaly(Base):
    """Something odd in a run worth a look: an outlier listing, a sudden or
    sustained median move, a listing price cut, or a run whose data looks
    broken. Raised by :mod:`orchestrator.anomalies` when a result is ingested;
    ``dedupe_key`` keeps an ingest replay from raising the same one twice."""

    __tablename__ = "anomaly"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    dedupe_key: Mapped[str] = mapped_column(String(256), unique=True)
    kind: Mapped[str] = mapped_column(String(16), index=True)  # outlier | move | cut | health | target
    severity: Mapped[str] = mapped_column(String(8), index=True)  # high | med | low
    status: Mapped[str] = mapped_column(String(16), default="open", index=True)  # open | reviewed
    resolution: Mapped[str] = mapped_column(String(128), default="")
    vendor_id: Mapped[str] = mapped_column(String(128), index=True)
    query_object_id: Mapped[str] = mapped_column(String(128), index=True)
    job_id: Mapped[str] = mapped_column(String(64), index=True)
    tracked_listing_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    title: Mapped[str] = mapped_column(Text, default="")
    summary: Mapped[str] = mapped_column(Text, default="")
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, index=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AnomalyRuleSet(Base):
    """Stored overrides for the anomaly rules: ``scope`` is ``"default"`` (all
    products) or a category id. Only the numbers someone changed are kept;
    :func:`orchestrator.anomalies.rules_for` merges them over the code defaults."""

    __tablename__ = "anomaly_rule_set"

    scope: Mapped[str] = mapped_column(String(128), primary_key=True)
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class BenchmarkSnapshot(Base):
    """The last successful fetch of an external benchmark source (e.g. Tom's
    Hardware's GPU hierarchy), cached whole so pages don't hit the source on
    every request -- see :mod:`orchestrator.benchmarks`. One row per source."""

    __tablename__ = "benchmark_snapshot"

    source: Mapped[str] = mapped_column(String(64), primary_key=True)
    url: Mapped[str] = mapped_column(Text, default="")
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    data: Mapped[dict] = mapped_column(JSON, default=dict)


class Node(Base):
    __tablename__ = "node"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    provider: Mapped[str] = mapped_column(String(32), default="local")
    status: Mapped[str] = mapped_column(String(32), default="unknown")
    replicas_desired: Mapped[int] = mapped_column(Integer, default=0)
    replicas_running: Mapped[int] = mapped_column(Integer, default=0)
    image: Mapped[str] = mapped_column(String(256), default="")
    meta: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ProvisionOp(Base):
    """One piece of work on worker capacity that takes a while (adding workers, updating their
    image), recorded as it goes so a page can follow it. Written by ``provisioning.operations``."""

    __tablename__ = "provision_op"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))  # add | update
    node_id: Mapped[str | None] = mapped_column(String(128), nullable=True)  # known once it exists
    provider: Mapped[str] = mapped_column(String(32), default="")
    # what was asked for (image, replicas, target, limits), enough to try it again
    spec: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="running")
    # [{key, state, detail, started, ended}], in the order they happen
    steps: Mapped[list] = mapped_column(JSON, default=list)
    pull: Mapped[dict] = mapped_column(JSON, default=dict)  # layers and speed while pulling
    log: Mapped[list] = mapped_column(JSON, default=list)
    error: Mapped[str] = mapped_column(Text, default="")
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)  # also its heartbeat
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ReviewRun(Base):
    """One pass of Claude over what needs a look: how far it got and what it cost."""

    __tablename__ = "review_run"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    trigger: Mapped[str] = mapped_column(String(16), default="panel")  # panel | schedule | cli
    reviewer: Mapped[str] = mapped_column(String(64), default="")  # the model that did it
    status: Mapped[str] = mapped_column(String(16), default="running")  # running | done | failed
    items_total: Mapped[int] = mapped_column(Integer, default=0)
    items_done: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)  # also its heartbeat
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ReviewDecision(Base):
    """What a reviewer (Claude) decided about one thing that needed a look, and what became
    of the decision. The item itself is described at the time of the review, because most
    items stop existing once they are settled."""

    __tablename__ = "review_decision"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    item_key: Mapped[str] = mapped_column(String(192), index=True)
    item_digest: Mapped[str] = mapped_column(String(40), default="")
    item_kind: Mapped[str] = mapped_column(String(32), default="")
    item_level: Mapped[str] = mapped_column(String(8), default="")
    item_title: Mapped[str] = mapped_column(Text, default="")
    item_detail: Mapped[str] = mapped_column(Text, default="")
    product_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    vendor_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    job_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # one of the item's actions, or "leave" when it is for a person to settle
    verdict: Mapped[str] = mapped_column(String(32))
    action_label: Mapped[str] = mapped_column(String(128), default="")
    phrase: Mapped[str] = mapped_column(String(128), default="")
    confidence: Mapped[str] = mapped_column(String(8), default="")  # high | medium | low
    finding: Mapped[str] = mapped_column(Text, default="")  # one line: what this is
    reasoning: Mapped[str] = mapped_column(Text, default="")
    next_step: Mapped[str] = mapped_column(Text, default="")  # what a person should do, if anything
    reviewer: Mapped[str] = mapped_column(String(64), default="")  # model id, or what an outside reviewer calls itself
    source: Mapped[str] = mapped_column(String(16), default="panel")  # panel | schedule | cli | api
    # suggested: waiting for a person to agree · applied: carried out · left: for a person ·
    # failed: carrying it out did not work · declined: a person said no · superseded: replaced
    status: Mapped[str] = mapped_column(String(16), default="suggested", index=True)
    outcome: Mapped[str] = mapped_column(Text, default="")
    settled_by: Mapped[str] = mapped_column(String(16), default="")  # reviewer | person
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, index=True)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
