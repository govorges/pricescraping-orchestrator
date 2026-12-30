"""A pass: the built-in reviewer going through everything that is open and not yet decided.

It runs in the background (a thread of the web process), writes a ``ReviewRun`` row as it goes
so the panel can show how far it is, and never runs twice at once.
"""

from __future__ import annotations

import threading
import uuid
from datetime import datetime, timedelta, timezone

from flask import Flask
from sqlalchemy import select
from sqlalchemy.orm import Session

from orchestrator import get_db, queue
from orchestrator.logging import get_logger
from orchestrator.models import ReviewRun
from orchestrator.review import claude, decisions, evidence
from orchestrator.settings import Settings
from orchestrator.timeutil import as_utc

log = get_logger("orchestrator.review")

STALE_AFTER = timedelta(minutes=10)  # a running pass that has not written for this long has died
_lock = threading.Lock()
_live: set[str] = set()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def active(db: Session) -> ReviewRun | None:
    """The pass under way, if any. One whose process died is closed as it is found."""
    run = db.scalars(select(ReviewRun).where(ReviewRun.status == "running").order_by(ReviewRun.created_at.desc())).first()
    if run is None:
        return None
    if run.id not in _live and _now() - as_utc(run.updated_at) > STALE_AFTER:
        run.status, run.error, run.finished_at = "failed", "The panel restarted while this was under way.", _now()
        return None
    return run


def latest(db: Session) -> ReviewRun | None:
    return db.scalars(select(ReviewRun).order_by(ReviewRun.created_at.desc())).first()


def _queue_stats(settings: Settings) -> dict:
    try:
        return queue.stream_stats(settings=settings)
    except Exception as exc:  # noqa: BLE001 - Redis being down is itself one of the items
        return {"error": str(exc), "depth": 0, "waiting": 0, "pending": 0, "consumers": 0, "deadletter": 0}


def waiting(db: Session, settings: Settings, queue_stats: dict | None = None) -> list:
    """The items a pass started now would go through."""
    items = decisions.open_items(db, settings, queue_stats or _queue_stats(settings))
    return decisions.to_review(db, settings, items)[: settings.review_max_items]


def start(app: Flask, *, trigger: str, in_thread: bool = True, client=None) -> ReviewRun | None:
    """Begin a pass and return its record, or ``None`` when one is already under way or
    nothing is waiting. Needs an application context for the session it reads with."""
    settings: Settings = app.config["SETTINGS"]
    with _lock:
        db = get_db()
        if active(db) is not None or not waiting(db, settings):
            db.commit()
            return None
        run = ReviewRun(id=uuid.uuid4().hex, trigger=trigger, reviewer=settings.review_model, status="running")
        db.add(run)
        db.commit()
        _live.add(run.id)
    if in_thread:
        threading.Thread(target=_work, args=(app, run.id, client), name=f"review-{run.id[:8]}", daemon=True).start()
    else:
        _work(app, run.id, client)
        db.expire_all()
    return run


def _work(app: Flask, run_id: str, client) -> None:
    settings: Settings = app.config["SETTINGS"]
    try:
        # the attention list builds links and reads names the way a page does
        with app.test_request_context("/"):
            db = get_db()
            run = db.get(ReviewRun, run_id)
            try:
                stats = _queue_stats(settings)
                items = waiting(db, settings, stats)
                run.items_total = len(items)
                db.commit()
                for item in items:
                    facts = evidence.describe(db, settings, item, stats)
                    try:
                        verdict, usage = claude.judge(settings, facts, decisions.options(settings, item), client=client)
                    except claude.Skipped as exc:
                        decisions.unreviewed(db, item, str(exc), reviewer=settings.review_model, source=run.trigger, run_id=run.id)
                    else:
                        run.input_tokens += usage.input_tokens
                        run.output_tokens += usage.output_tokens
                        run.reviewer = usage.model or run.reviewer
                        try:
                            decisions.record(db, settings, item, verdict, reviewer=run.reviewer, source=run.trigger, run_id=run.id)
                        except decisions.Invalid as exc:
                            decisions.unreviewed(db, item, f"Claude's answer was not usable: {exc}",
                                                 reviewer=run.reviewer, source=run.trigger, run_id=run.id)
                    run.items_done += 1
                    run.updated_at = _now()
                    db.commit()
                run.status = "done"
            except claude.Down as exc:
                db.rollback()
                run.status, run.error = "failed", str(exc)
            except Exception as exc:  # noqa: BLE001 - whatever it was, the record must say the pass ended
                log.exception("review pass %s failed", run_id)
                db.rollback()
                run.status, run.error = "failed", f"Something went wrong: {exc}"
            run.finished_at = run.updated_at = _now()
            db.commit()
    finally:
        _live.discard(run_id)


def on_timer(app: Flask) -> None:
    """The scheduler's tick: a pass, if Claude can be asked and something is waiting."""
    settings: Settings = app.config["SETTINGS"]
    if not claude.available(settings)[0]:
        return
    try:
        with app.test_request_context("/"):
            start(app, trigger="schedule", in_thread=False)
    except Exception:  # noqa: BLE001
        log.exception("scheduled review failed")
