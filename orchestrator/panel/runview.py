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
    # a vendor asked through its API (orchestrator.pull.errors)
    "ApiKeyMissing": ("No key", "The key for this vendor's API is not set"),
    "ApiSignInFailed": ("Key refused", "The vendor's API did not accept the key"),
    "ApiRefused": ("Refused", "The vendor's API does not allow this key to search"),
    "ApiLimitReached": ("Out of calls", "Today's calls of the vendor's API are used up"),
    "ApiAnswerChanged": ("Failed", "The API's answer no longer looks the way the setup expects"),
    "ApiError": ("Failed", "The vendor's API could not be asked"),
}
# of those, the ones whose own message says more than the line above: which variable, which answer
_OWN_WORDS = ("ApiKeyMissing", "ApiSignInFailed", "ApiRefused", "ApiLimitReached", "ApiAnswerChanged", "ApiError")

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

    @property
    def pulled(self) -> bool:
        """Carried out by the orchestrator asking the vendor's API, not by a worker."""
        return self.job.source == "api"

    @property
    def by(self) -> str:
        """Who carried the run out, in a few words; empty while nobody has."""
        if self.pulled:
            calls = self.job.api_calls
            return "The orchestrator" + (f", {fmt.count(calls, 'call')}" if calls else "")
        return self.job.node_id or ""


def describe(job: Job, obs: PriceObservation | None = None, anomalies: int = 0) -> RunView:
    word, level = _STATUS.get(job.status, (job.status.capitalize(), "idle"))
    found = obs.listings_found if obs else None
    kept = obs.listings_kept if obs else None
    median = obs.price_median if obs else None
    pulled = job.source == "api"
    if job.status in FAILED:
        word, result = _ERRORS.get(job.error_type or "", (word, job.error_message or job.error_type or "No reason was recorded"))
        if job.error_type in _OWN_WORDS and job.error_message:
            result = job.error_message
    elif job.status == "queued":
        result = "Waiting for the orchestrator to ask the API" if pulled else "Waiting for a free worker"
    elif job.status == "running":
        if pulled:
            result = "The orchestrator is asking the API"
        else:
            result = f"On {job.node_id}" if job.node_id else "A worker has it"
    elif job.status == "canceled":
        result = "Stopped before it was asked" if pulled else "Taken off the queue"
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


def error_words(kind: str | None) -> tuple[str, str]:
    """The status word and the sentence for an error type; the type itself if it is not known."""
    return _ERRORS.get(kind or "", ("Failed", kind or "No reason was recorded"))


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
