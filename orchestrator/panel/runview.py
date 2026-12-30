"""How a run is described, wherever it is shown: one status word, one level, one result line.

Today, a product page, the Activity timeline and Fleet all show runs. They get their wording
here so "Blocked" on one page is never "error" on another.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from orchestrator.models import Anomaly, Job, PriceObservation
from orchestrator.panel import fmt
from orchestrator.timeutil import as_utc

# status -> (word, level); level is one of ok / warn / crit / idle and picks the dot's colour
_STATUS = {
    "queued": ("Queued", "idle"),
    "running": ("Running", "idle"),
    "ok": ("Done", "ok"),
    "partial": ("Partly done", "warn"),
    "error": ("Failed", "crit"),
    "dead": ("Gave up", "crit"),
    "canceled": ("Canceled", "idle"),
}

# what went wrong, by the worker's error type
_ERRORS = {
    "ChallengePage": ("Blocked", "The vendor answered with a block page"),
    "NoListings": ("Failed", "The page had no listings where they were expected"),
    "DeadLetter": ("Gave up", "Every attempt failed"),
    "LostMessage": ("Gave up", "The run vanished from the queue without a result"),
    "TimeoutError": ("Failed", "The page took too long to load"),
}

FINISHED = ("ok", "partial", "error", "dead")
FAILED = ("error", "dead")


@dataclass
class RunView:
    job: Job
    status: str  # the word shown
    level: str
    result: str  # one line: what came back, or what went wrong
    at: datetime  # when it finished, or when it was created if it hasn't
    median: float | None
    found: int | None
    kept: int | None
    anomalies: int
    excluded: bool  # left out of the price trend

    @property
    def id(self) -> str:
        return self.job.job_id

    @property
    def open(self) -> bool:
        return self.job.status in ("queued", "running")

    @property
    def failed(self) -> bool:
        return self.job.status in FAILED


def describe(job: Job, obs: PriceObservation | None = None, anomalies: int = 0) -> RunView:
    word, level = _STATUS.get(job.status, (job.status.capitalize(), "idle"))
    found = obs.listings_found if obs else None
    kept = obs.listings_kept if obs else None
    median = obs.price_median if obs else None
    if job.status in FAILED:
        word, result = _ERRORS.get(job.error_type or "", (word, job.error_message or job.error_type or "No reason was recorded"))
    elif job.status == "queued":
        result = "Waiting for a free worker"
    elif job.status == "running":
        result = f"On {job.node_id}" if job.node_id else "A worker has it"
    elif job.status == "canceled":
        result = "Taken off the queue"
    elif obs is None:
        result = "No price summary was stored"
    else:
        result = f"{kept} of {found} kept"
        if median is not None:
            result += f" · median {fmt.money(median)}"
        elif not kept:
            level = "warn"
    if anomalies:
        result += f" · {fmt.count(anomalies, 'anomaly', 'anomalies')}"
        if level == "ok":
            level = "warn"
    return RunView(
        job=job, status=word, level=level, result=result, at=as_utc(job.result_at or job.created_at),
        median=median, found=found, kept=kept, anomalies=anomalies, excluded=bool(obs and obs.excluded),
    )


def describe_all(db: Session, jobs: list[Job]) -> list[RunView]:
    """:func:`describe` for many runs with two queries, in the order given."""
    ids = [j.job_id for j in jobs]
    if not ids:
        return []
    obs = {o.job_id: o for o in db.scalars(select(PriceObservation).where(PriceObservation.job_id.in_(ids)))}
    flagged: dict[str, int] = {}
    for job_id in db.scalars(select(Anomaly.job_id).where(Anomaly.job_id.in_(ids), Anomaly.status == "open")):
        flagged[job_id] = flagged.get(job_id, 0) + 1
    return [describe(j, obs.get(j.job_id), flagged.get(j.job_id, 0)) for j in jobs]


def started_by(job: Job) -> str:
    """Who or what started a run, from its ``scheduled_by`` stamp."""
    by = job.scheduled_by or ""
    if by.startswith("panel"):
        what = by.split(":", 1)[-1].replace("-", " ") if ":" in by else ""
        return f"Someone in the panel ({what})" if what and what != "panel" else "Someone in the panel"
    if by.startswith("api"):
        return "A call to the API"
    if by.startswith("scheduler"):
        return "A schedule"
    return by or "Not recorded"
