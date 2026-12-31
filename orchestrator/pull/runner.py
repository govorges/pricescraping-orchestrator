"""Runs the orchestrator carries out itself.

A run of an API vendor is a ``Job`` row with ``source == "api"`` and no queue message. It
waits as ``queued`` until :func:`run_waiting` picks it up, which the scheduler does every few
seconds, one run at a time: a vendor's API is asked no faster than one run after another.
The result is stored through the same code a worker's result is, so prices, Activity,
anomaly checks and alerts cannot tell the two apart.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from datetime import datetime, timezone

import httpx
from sqlalchemy import select, update

from orchestrator import alerts
from orchestrator.api.ingest import price_metrics, store_result
from orchestrator.bands import band_for
from orchestrator.db import session_scope
from orchestrator.logging import get_logger
from orchestrator.models import Job, QueryObject, Vendor
from orchestrator.pull import config as setup
from orchestrator.pull import search, usage
from orchestrator.pull.auth import Tokens
from orchestrator.pull.errors import LimitReached, PullError
from orchestrator.schemas import QueryObject as QuerySnapshot
from orchestrator.schemas import ResultErrorIn, ResultMetricsIn, ScrapeResultIn
from orchestrator.settings import Settings

log = get_logger("orchestrator.pull")

SOURCE = "api"


def recover() -> int:
    """Put back in line the runs a stopped process left half done. Called once at start,
    before anything is running, so a ``running`` run can only be a leftover."""
    with session_scope() as db:
        done = db.execute(
            update(Job).where(Job.source == SOURCE, Job.status == "running").values(status="queued")
        ).rowcount
    if done:
        log.info("%d API run(s) left unfinished by the last stop are back in line", done)
    return done


def run_waiting(
    settings: Settings,
    *,
    http: httpx.Client | None = None,
    limit: int = 25,
    tokens: Tokens | None = None,
    environ: Mapping[str, str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Carry out the API runs that are waiting, oldest first. Returns how many were run."""
    with session_scope() as db:
        waiting = list(db.scalars(
            select(Job.job_id).where(Job.source == SOURCE, Job.status == "queued")
            .order_by(Job.created_at).limit(limit)
        ))
    if not waiting:
        return 0
    own = http is None
    http = http or httpx.Client(timeout=settings.api_timeout_s, follow_redirects=False)
    last_asked: dict[str, float] = {}
    try:
        for job_id in waiting:
            try:
                _run_one(job_id, settings, http, tokens, environ, sleep, last_asked)
            except Exception:  # noqa: BLE001 - one run's surprise must not stop the others
                log.exception("API run %s failed unexpectedly", job_id)
                _fail(job_id, "ApiError", "The run stopped on an unexpected error; the orchestrator's log has it.")
    finally:
        if own:
            http.close()
    return len(waiting)


def _fail(job_id: str, kind: str, message: str) -> None:
    with session_scope() as db:
        job = db.get(Job, job_id)
        if job is not None and job.status in ("queued", "running"):
            job.status, job.error_type, job.error_message = "error", kind, message
            job.result_at = datetime.now(timezone.utc)


def _run_one(job_id, settings, http, tokens, environ, sleep, last_asked) -> None:
    started = time.monotonic()
    with session_scope() as db:
        job = db.get(Job, job_id)
        if job is None or job.status != "queued":
            return  # canceled while it waited
        vendor, product = db.get(Vendor, job.vendor_id), db.get(QueryObject, job.query_object_id)
        if vendor is None or product is None:
            job.status, job.error_type = "error", "ApiError"
            job.error_message = "This run's vendor or product no longer exists."
            job.result_at = datetime.now(timezone.utc)
            return
        try:
            vendor_config = setup.parse(vendor.identifier, vendor.config)
        except ValueError as exc:
            job.status, job.error_type = "error", "ApiError"
            job.error_message = f"The vendor's API setup is not usable: {str(exc)[:300]}"
            job.result_at = datetime.now(timezone.utc)
            return
        query = QuerySnapshot.model_validate(product.snapshot(band=band_for(db, product, vendor.identifier)))
        options = dict(job.options or {})
        vendor_id, product_id = vendor.identifier, product.id
        job.status = "running"
    limits = vendor_config.api.limits

    def used_up(used: usage.Usage) -> LimitReached:
        return LimitReached(
            f"Today's calls are used up ({used.calls} of {used.per_day})" if used.per_day
            else "The API said its limit for today is reached"
        )

    def count() -> None:
        """Before every request: stop if the day is used up, else count this one."""
        with session_scope() as db:
            used = usage.of(db, vendor_id, limits)
            if used.spent:
                raise used_up(used)
            usage.add(db, vendor_id, limits)

    # runs of one vendor keep the vendor's gap between them too, not only calls within a run
    gap = limits.min_gap_ms / 1000
    with session_scope() as db:
        used = usage.of(db, vendor_id, limits)
    if used.spent:
        outcome = search.Outcome(error=used_up(used))  # nothing is sent, not even a sign-in
    else:
        if gap and vendor_id in last_asked and (wait := last_asked[vendor_id] + gap - time.monotonic()) > 0:
            sleep(wait)
        outcome = search.run(
            vendor_config, query, http,
            max_calls=options.get("max_pages"), max_listings=options.get("max_listings"),
            tokens=tokens, environ=environ, before_call=count, sleep=sleep,
        )
        last_asked[vendor_id] = time.monotonic()
    if isinstance(outcome.error, LimitReached):
        with session_scope() as db:
            usage.mark_spent(db, vendor_id, limits)

    status, error = "ok", None
    if outcome.error is not None:
        status = "partial" if outcome.found else "error"
        error = ResultErrorIn(type=outcome.error.type, message=str(outcome.error)[:500])
    result = ScrapeResultIn(
        job_id=job_id, vendor_id=vendor_id, query_object_id=product_id, attempt=1,
        status=status, error=error, duration_ms=int((time.monotonic() - started) * 1000),
        worker={"source": SOURCE, "calls": outcome.calls},
        metrics=ResultMetricsIn(listings_found=outcome.found, **price_metrics([x.price for x in outcome.listings])),
        listings=outcome.listings, dropped=outcome.dropped,
    )
    events: list[dict] = []
    with session_scope() as db:
        job = db.get(Job, job_id)
        if job is None:
            return
        job.api_calls = outcome.calls
        if job.status == "canceled":
            return  # canceled while it ran: the calls are counted, the result is not kept
        events = store_result(db, result, settings)
    alerts.send(events, settings)
    log.info("API run %s vendor=%s status=%s calls=%s kept=%s", job_id, vendor_id, status,
             outcome.calls, len(outcome.listings))


__all__ = ["SOURCE", "PullError", "recover", "run_waiting"]
