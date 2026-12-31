"""The life of a run (a ``Job`` row and its queue message): start, cancel, retry, reconcile.

Shared by the scheduler, the JSON API and the panel, so a button and an endpoint can never
disagree about what "cancel" means.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from orchestrator import queue
from orchestrator.bands import band_for
from orchestrator.jobs import build_job
from orchestrator.logging import get_logger
from orchestrator.models import CategorySchedule, Job, QueryObject, Schedule, Vendor
from orchestrator.pull import config as pull_setup
from orchestrator.pull import usage as pull_usage
from orchestrator.settings import Settings, get_settings
from orchestrator.timeutil import as_utc

log = get_logger("orchestrator.runs")

# Statuses that mean "no result yet, and one may still come".
OPEN_STATUSES = ("queued", "running")

# A run is only written off as lost once it is this old: its message is added a moment
# after its row, and a reclaimed message briefly changes id.
LOST_AFTER = timedelta(minutes=10)


def enqueue_run(
    db: Session,
    vendor: Vendor,
    query: QueryObject,
    *,
    options: dict[str, Any] | None = None,
    scheduled_by: str,
    schedule_id: int | None = None,
    category_schedule_id: int | None = None,
    settings: Settings | None = None,
) -> Job:
    """Start a run and record its row. The caller commits.

    A scraping vendor's run is a job put on the queue for a worker. An API vendor's run is
    only the row: it waits there until the orchestrator carries it out itself
    (:mod:`orchestrator.pull.runner`), and has no queue message."""
    if vendor.pulled:
        job = Job(
            job_id=str(uuid.uuid4()),
            schedule_id=schedule_id,
            category_schedule_id=category_schedule_id,
            vendor_id=vendor.identifier,
            query_object_id=query.id,
            status="queued",
            source="api",
            options={k: v for k, v in (options or {}).items() if v is not None} or None,
            attempt=1,
            scheduled_by=scheduled_by,
            created_at=datetime.now(timezone.utc),
        )
        db.add(job)
        db.flush()
        return job
    payload = build_job(
        vendor, query, options=options or {}, scheduled_by=scheduled_by,
        band=band_for(db, query, vendor.identifier),
    )
    job = Job(
        job_id=payload["job_id"],
        schedule_id=schedule_id,
        category_schedule_id=category_schedule_id,
        vendor_id=vendor.identifier,
        query_object_id=query.id,
        status="queued",
        attempt=1,
        scheduled_by=scheduled_by,
        created_at=datetime.now(timezone.utc),
    )
    db.add(job)
    # The row goes first: if it can't be written, no message must be left on the queue.
    db.flush()
    job.msg_id = queue.enqueue(payload, settings=settings or get_settings())
    return job


def out_of_calls(db: Session, vendor: Vendor) -> bool:
    """Whether an API vendor's calls for today are used up, so a run would only fail. Always
    False for a scraping vendor, and for a setup too broken to tell (its run will say why)."""
    if not vendor.pulled:
        return False
    try:
        limits = pull_setup.parse(vendor.identifier, vendor.config).api.limits
    except ValueError:
        return False
    return pull_usage.of(db, vendor.identifier, limits).spent


def has_open_run(db: Session, vendor_id: str, query_object_id: str) -> bool:
    return db.scalar(
        select(Job.job_id).where(
            Job.vendor_id == vendor_id,
            Job.query_object_id == query_object_id,
            Job.status.in_(OPEN_STATUSES),
        ).limit(1)
    ) is not None


def rerun(db: Session, job: Job, *, scheduled_by: str, settings: Settings | None = None) -> Job:
    """Start a fresh run of the same product at the same vendor, with today's vendor config
    and filters and the options of the schedule that started the original, if it still exists."""
    vendor, query = db.get(Vendor, job.vendor_id), db.get(QueryObject, job.query_object_id)
    if vendor is None or query is None:
        raise ValueError("this run's vendor or product no longer exists")
    origin = None
    if job.schedule_id:
        origin = db.get(Schedule, job.schedule_id)
    elif job.category_schedule_id:
        origin = db.get(CategorySchedule, job.category_schedule_id)
    return enqueue_run(
        db, vendor, query, options=origin.options if origin else None, scheduled_by=scheduled_by,
        schedule_id=job.schedule_id if origin else None,
        category_schedule_id=job.category_schedule_id if origin else None,
        settings=settings,
    )


def cancel_run(db: Session, job: Job, *, settings: Settings | None = None) -> int:
    """Take an open run off the queue and mark it canceled. Returns messages removed."""
    if job.source == "api":
        # never on the queue: the runner skips a canceled run, and drops the result of one
        # canceled while it was being asked for
        job.status = "canceled"
        return 0
    settings = settings or get_settings()
    removed = queue.delete_message(job.msg_id, settings=settings) if job.msg_id else 0
    if not removed:
        # a reclaimed job is re-added under a new message id, so look it up by job id
        entry = queue.stream_jobs(settings=settings).get(job.job_id)
        removed = queue.delete_message(entry["msg_id"], settings=settings) if entry else 0
    job.status = "canceled"
    return removed


def purge_runs(db: Session, *, settings: Settings | None = None) -> tuple[int, int]:
    """Drop everything no worker has picked up yet. Runs in progress are left to finish.
    Returns (messages removed, runs canceled)."""
    settings = settings or get_settings()
    in_progress = {
        job_id for job_id, e in queue.stream_jobs(settings=settings).items() if e["consumer"]
    }
    removed = queue.purge_queue(settings=settings)
    canceled = 0
    for job in db.scalars(select(Job).where(Job.status.in_(OPEN_STATUSES))).all():
        asking = job.source == "api" and job.status == "running"
        if job.job_id not in in_progress and not asking:
            job.status = "canceled"
            canceled += 1
    return removed, canceled


def retry_dead(db: Session, entry_id: str, *, settings: Settings | None = None) -> Job:
    """Re-run a dead-lettered run and clear its dead-letter entry."""
    settings = settings or get_settings()
    entry = next((d for d in queue.read_deadletter(1000, settings=settings) if d["id"] == entry_id), None)
    if entry is None:
        raise ValueError("that dead-letter entry is gone")
    job = db.get(Job, entry["job_id"]) if entry["job_id"] else None
    if job is None:
        raise ValueError("this entry doesn't belong to a known run, so there is nothing to retry")
    fresh = rerun(db, job, scheduled_by="panel:dead-letter-retry", settings=settings)
    queue.delete_deadletter([entry_id], settings=settings)
    return fresh


def reconcile_runs(db: Session, *, settings: Settings | None = None) -> list[Job]:
    """Bring open runs in line with the queue: ``running`` once a worker holds the message,
    ``dead`` if a worker gave up on it, or if the message has vanished without a result (Redis
    was flushed or lost its data). Returns runs that just died."""
    settings = settings or get_settings()
    # Order matters. A worker reports the result before removing the message, so reading the
    # queue first means a run missing from it but still open afterwards really is lost.
    live = queue.stream_jobs(settings=settings)
    dead = {d["job_id"]: d["reason"] for d in queue.read_deadletter(1000, settings=settings) if d["job_id"]}
    cutoff = datetime.now(timezone.utc) - LOST_AFTER
    died: list[Job] = []
    db.expire_all()
    # API runs are never on the queue, so their absence from it means nothing
    for job in db.scalars(select(Job).where(Job.status.in_(OPEN_STATUSES), Job.source != "api")).all():
        entry = live.get(job.job_id)
        if entry is not None:
            job.status = "running" if entry["consumer"] else "queued"
            job.msg_id, job.attempt = entry["msg_id"], entry["attempt"]
        elif job.job_id in dead:
            job.status, job.error_type, job.error_message = "dead", "DeadLetter", dead[job.job_id]
            died.append(job)
        elif as_utc(job.created_at) < cutoff:
            job.status, job.error_type = "dead", "LostMessage"
            job.error_message = "The run disappeared from the queue without a result; Redis may have lost its data."
            died.append(job)
    return died
