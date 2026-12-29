"""What the Activity timeline is made of: the filters in the address, the runs they pick,
the runs the queue gave up on, and the last day in figures."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import ceil

from flask import url_for
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from orchestrator import queue
from orchestrator.models import Anomaly, Job, PriceObservation
from orchestrator.panel.runview import FAILED
from orchestrator.panel.workers import Worker
from orchestrator.runs import OPEN_STATUSES
from orchestrator.settings import Settings

PAGE_SIZE = 50

# (value of ?show=, label): the filter pills, in order
SHOWS = (("", "All"), ("failed", "Failed"), ("gave-up", "Gave up"), ("flagged", "Flagged"),
         ("left-out", "Left out of the trend"))
_KNOWN_SHOWS = {value for value, _ in SHOWS} | {"running"}

_GAVE_UP_WORDS = {
    "max_attempts_exceeded": "Every attempt failed",
    "malformed_payload": "The queue message could not be read",
}


@dataclass(frozen=True)
class Filters:
    """The timeline's filters, as they stand in the address."""

    show: str = ""
    product: str = ""
    vendor: str = ""
    node: str = ""

    @classmethod
    def read(cls, args) -> Filters:
        show = args.get("show", "")
        return cls(show if show in _KNOWN_SHOWS else "", args.get("product", ""), args.get("vendor", ""),
                   args.get("node", ""))

    def url(self, **changes) -> str:
        """The timeline with these filters, changed as given; an empty value drops a filter."""
        args = {"show": self.show, "product": self.product, "vendor": self.vendor, "node": self.node} | changes
        return url_for("activity.timeline", **{k: v for k, v in args.items() if v})

    @property
    def narrowed(self) -> bool:
        return bool(self.product or self.vendor or self.node)

    def scope(self, stmt, *, node: bool = True):
        """``stmt`` over runs, limited to the product, vendor and worker asked for."""
        if self.product:
            stmt = stmt.where(Job.query_object_id == self.product)
        if self.vendor:
            stmt = stmt.where(Job.vendor_id == self.vendor)
        if self.node and node:
            stmt = stmt.where(Job.node_id == self.node)
        return stmt


@dataclass
class Page:
    rows: list[Job]
    number: int
    pages: int
    total: int


def finished_runs(db: Session, f: Filters, page: int, *, skip: list[str] | None = None) -> Page:
    """Runs that are over, newest first, one page of them. ``skip``: runs already shown elsewhere."""
    stmt = f.scope(select(Job).where(Job.status.not_in(OPEN_STATUSES)))
    if skip:
        stmt = stmt.where(Job.job_id.not_in(skip))
    if f.show == "failed":
        stmt = stmt.where(Job.status.in_(FAILED))
    elif f.show == "gave-up":
        stmt = stmt.where(Job.status == "dead")
    elif f.show == "flagged":
        stmt = stmt.where(Job.job_id.in_(select(Anomaly.job_id).where(Anomaly.status == "open")))
    elif f.show == "left-out":
        stmt = stmt.where(Job.job_id.in_(select(PriceObservation.job_id).where(PriceObservation.excluded)))
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    pages = max(ceil(total / PAGE_SIZE), 1)
    number = min(max(page, 1), pages)
    rows = db.scalars(
        stmt.order_by(func.coalesce(Job.result_at, Job.created_at).desc(), Job.job_id)
        .limit(PAGE_SIZE).offset((number - 1) * PAGE_SIZE)
    ).all()
    return Page(list(rows), number, pages, total)


@dataclass
class OpenRun:
    job: Job
    worker: Worker | None  # who has it; None while it waits

    @property
    def running(self) -> bool:
        return self.worker is not None or self.job.status == "running"


def open_runs(db: Session, f: Filters, online: list[Worker]) -> list[OpenRun]:
    """Runs queued or running, the running ones first, each with the worker that holds it."""
    held = {w.job.job_id: w for w in online if w.job is not None}
    stmt = f.scope(select(Job).where(Job.status.in_(OPEN_STATUSES)), node=False).order_by(Job.created_at)
    rows = [OpenRun(j, held.get(j.job_id)) for j in db.scalars(stmt)]
    if f.node:  # a run has no worker until one picks it up, so only held runs can match
        rows = [r for r in rows if r.worker is not None and r.worker.node == f.node]
    return sorted(rows, key=lambda r: not r.running)  # stable: oldest first within each half


@dataclass
class GaveUp:
    """A run the queue set aside after every attempt failed."""

    entry_id: str
    reason: str
    job: Job | None  # None when the entry belongs to no stored run; it can then only be discarded
    product_id: str
    vendor_id: str

    @property
    def key(self) -> str:
        return f"dead:{self.entry_id}"


def gave_up(db: Session, settings: Settings, f: Filters) -> list[GaveUp]:
    """The queue's set-aside runs, newest first. Empty when the queue can't be reached."""
    try:
        entries = queue.read_deadletter(200, settings=settings)
    except Exception:  # noqa: BLE001 - Redis is down; the header already says so
        return []
    ids = [e["job_id"] for e in entries if e["job_id"]]
    jobs = {j.job_id: j for j in db.scalars(select(Job).where(Job.job_id.in_(ids)))} if ids else {}
    out = []
    for e in entries:
        job = jobs.get(e["job_id"] or "")
        product_id, vendor_id = (job.query_object_id, job.vendor_id) if job else _payload_ids(e["payload"])
        if (f.product and product_id != f.product) or (f.vendor and vendor_id != f.vendor):
            continue
        if f.node and (job is None or job.node_id != f.node):
            continue
        out.append(GaveUp(e["id"], _GAVE_UP_WORDS.get(e["reason"], e["reason"] or "No reason was recorded"),
                          job, product_id, vendor_id))
    return out


def _payload_ids(raw: str) -> tuple[str, str]:
    """(product, vendor) named in a queue message, as far as it can be read."""
    try:
        p = json.loads(raw)
        product = (p.get("query_object") or {}).get("id") or p.get("query_object_id") or ""
        vendor = (p.get("vendor") or {}).get("identifier") or p.get("vendor_id") or ""
        return str(product), str(vendor)
    except (ValueError, AttributeError):
        return "", ""


@dataclass
class VendorDay:
    vendor_id: str
    done: int = 0
    failed: int = 0
    other: int = 0  # still open, or canceled


def last_day(db: Session) -> list[VendorDay]:
    """Runs started in the last 24 hours, counted per vendor."""
    since = datetime.now(timezone.utc) - timedelta(hours=24)
    out: dict[str, VendorDay] = {}
    for vendor_id, status, n in db.execute(
        select(Job.vendor_id, Job.status, func.count()).where(Job.created_at >= since)
        .group_by(Job.vendor_id, Job.status)
    ):
        day = out.setdefault(vendor_id, VendorDay(vendor_id))
        if status in ("ok", "partial"):
            day.done += n
        elif status in FAILED:
            day.failed += n
        else:
            day.other += n
    return sorted(out.values(), key=lambda d: d.vendor_id)
