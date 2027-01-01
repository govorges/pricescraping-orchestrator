"""What a reviewer is shown about one thing that needs a look.

Plain data, ready to be JSON: the item, the actions that would settle it, and the facts
behind it (recent prices, the listings of the run, the errors of the failed runs...). Text
that came from a vendor's site (listing titles, error pages) is passed along as it is; the
reviewer is told to treat it as data.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from orchestrator.models import (
    Anomaly,
    CategorySchedule,
    DroppedListing,
    Job,
    Listing,
    ListingPricePoint,
    Node,
    PriceObservation,
    ProvisionOp,
    QueryObject,
    Schedule,
    TrackedListing,
    Vendor,
)
from orchestrator.settings import Settings
from orchestrator.timeutil import iso_utc

HISTORY = 20  # earlier runs of the same product shown
LISTINGS = 40  # listings of one run shown
_FAILED = ("error", "blocked", "dead", "timeout")


def _clip(text: str | None, n: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def _round(v: float | None) -> float | None:
    return None if v is None else round(v, 2)


def _product(db: Session, qid: str | None) -> dict | None:
    q = db.get(QueryObject, qid) if qid else None
    if q is None:
        return None
    lo, hi = q.effective_band()
    return {
        "id": q.id, "name": q.content or q.id, "category": q.category.name if q.category else None,
        "must_include": list(q.include or []), "excluded_phrases": q.effective_exclude(),
        "price_band": {"from": lo, "to": hi, "follows_recent_median": bool(q.dynamic_band)},
        "target_price": q.target_price,
    }


def _vendor(db: Session, vendor_id: str | None) -> dict | None:
    v = db.get(Vendor, vendor_id) if vendor_id else None
    if v is None:
        return None
    return {
        "id": v.identifier, "name": v.name or v.identifier, "switched_on": bool(v.enabled),
        "searched_by": "the orchestrator, asking the vendor's API (no worker and no browser is involved)"
        if v.pulled else "workers, each reading the vendor's search page in a browser",
    }


def _run(db: Session, job_id: str | None) -> dict | None:
    job = db.get(Job, job_id) if job_id else None
    if job is None:
        return None
    return {
        "id": job.job_id, "status": job.status, "attempt": job.attempt, "worker": job.node_id,
        "started_by": job.scheduled_by, "queued_at": iso_utc(job.created_at), "result_at": iso_utc(job.result_at),
        "took_seconds": round(job.duration_ms / 1000, 1) if job.duration_ms else None,
        "error_type": job.error_type, "error": _clip(job.error_message, 600),
    }


def _observation(o: PriceObservation) -> dict:
    return {
        "at": iso_utc(o.observed_at), "vendor": o.vendor_id, "run": o.job_id, "status": o.status,
        "median": _round(o.price_median), "lowest": _round(o.price_low),
        "listings_found": o.listings_found, "listings_kept": o.listings_kept,
        "left_out_of_trend": bool(o.excluded),
    }


def _history(db: Session, qid: str, vendor_id: str | None = None, limit: int = HISTORY) -> list[dict]:
    stmt = select(PriceObservation).where(PriceObservation.query_object_id == qid)
    if vendor_id:
        stmt = stmt.where(PriceObservation.vendor_id == vendor_id)
    return [_observation(o) for o in db.scalars(stmt.order_by(PriceObservation.observed_at.desc()).limit(limit))]


def _listings(db: Session, job_id: str, limit: int = LISTINGS) -> dict:
    rows = db.scalars(select(Listing).where(Listing.job_id == job_id).order_by(Listing.price)).all()
    shown = rows if len(rows) <= limit else rows[: limit // 2] + rows[-(limit - limit // 2):]
    return {
        "count": len(rows),
        "note": None if len(rows) <= limit else f"the {limit // 2} cheapest and the {limit - limit // 2} dearest of {len(rows)}",
        "listings": [{"title": _clip(r.title, 140), "price": _round(r.price), "type": r.listing_type,
                      "hidden": bool(r.hidden)} for r in shown],
    }


def _dropped(db: Session, job_id: str, limit: int = 25) -> dict:
    rows = db.scalars(select(DroppedListing).where(DroppedListing.job_id == job_id)).all()
    reasons = Counter(_clip(r.reason, 80) for r in rows)
    return {
        "count": len(rows), "by_reason": dict(reasons.most_common(8)),
        "examples": [{"title": _clip(r.title, 140), "reason": _clip(r.reason, 120)} for r in rows[:limit]],
    }


def _recent_runs(db: Session, *, vendor_id: str | None = None, limit: int = 12) -> list[dict]:
    stmt = select(Job).where(Job.status.notin_(("queued", "running")))
    if vendor_id:
        stmt = stmt.where(Job.vendor_id == vendor_id)
    return [
        {"at": iso_utc(j.result_at or j.created_at), "product": j.query_object_id, "vendor": j.vendor_id,
         "status": j.status, "worker": j.node_id, "error_type": j.error_type, "error": _clip(j.error_message, 200),
         "took_seconds": round(j.duration_ms / 1000, 1) if j.duration_ms else None}
        for j in db.scalars(stmt.order_by(Job.created_at.desc()).limit(limit))
    ]


def _workers_last_day(db: Session) -> list[dict]:
    """How each worker did across every vendor in the last 24 hours: tells a vendor that
    blocks one address from a vendor that is down for everyone."""
    since = datetime.now(timezone.utc) - timedelta(hours=24)
    out: dict[tuple, dict] = {}
    for node, vendor, status, n in db.execute(
        select(Job.node_id, Job.vendor_id, Job.status, func.count())
        .where(Job.created_at >= since, Job.node_id.is_not(None))
        .group_by(Job.node_id, Job.vendor_id, Job.status)
    ):
        row = out.setdefault((node, vendor), {"worker": node, "vendor": vendor, "worked": 0, "failed": 0})
        row["failed" if status in _FAILED else "worked"] += n
    return list(out.values())


def _anomaly(db: Session, a: Anomaly) -> dict[str, Any]:
    out: dict[str, Any] = {
        "anomaly": {"kind": a.kind, "severity": a.severity, "title": a.title, "summary": a.summary,
                    "figures": a.details or {}, "detected_at": iso_utc(a.detected_at)},
        "this_run": _run(db, a.job_id),
        "earlier_runs_same_vendor": _history(db, a.query_object_id, a.vendor_id),
        "latest_at_other_vendors": [
            o for o in _history(db, a.query_object_id, limit=30) if o["vendor"] != a.vendor_id][:6],
        "listings_kept_by_this_run": _listings(db, a.job_id),
    }
    obs = db.scalars(select(PriceObservation).where(PriceObservation.job_id == a.job_id)).first()
    if obs is not None:
        out["this_run_prices"] = _observation(obs)
    if a.kind == "health":
        out["listings_left_out_by_this_run"] = _dropped(db, a.job_id)
    t = db.get(TrackedListing, a.tracked_listing_id) if a.tracked_listing_id else None
    if t is not None:
        points = db.scalars(
            select(ListingPricePoint).where(ListingPricePoint.tracked_listing_id == t.id)
            .order_by(ListingPricePoint.observed_at.desc()).limit(12)
        ).all()
        out["the_listing"] = {
            "title": _clip(t.title, 200), "link": t.link, "type": t.listing_type, "hidden": bool(t.hidden),
            "first_seen": iso_utc(t.first_seen_at), "last_seen": iso_utc(t.last_seen_at),
            "first_price": _round(t.first_price), "latest_price": _round(t.last_price), "times_seen": t.observations_count,
            "price_history": [{"at": iso_utc(p.observed_at), "price": _round(p.price)} for p in points],
        }
    return out


def _dead(db: Session, settings: Settings, item) -> dict[str, Any]:
    from orchestrator import queue

    entry_id = item.key.partition(":")[2]
    entry = next((e for e in queue.read_deadletter(1000, settings=settings) if e["id"] == entry_id), None)
    out: dict[str, Any] = {"run": _run(db, item.job_id)}
    if entry:
        try:
            payload = json.loads(entry["payload"])
        except (TypeError, ValueError):
            payload = {}
        out["set_aside_because"] = _clip(entry.get("reason"), 400)
        out["what_was_asked"] = {k: payload.get(k) for k in ("job_id", "attempt", "scheduled_by") if k in payload}
    if item.vendor_id:
        out["vendor_recent_runs"] = _recent_runs(db, vendor_id=item.vendor_id, limit=8)
    return out


def _node(db: Session, item) -> dict[str, Any]:
    node = db.get(Node, item.key.partition(":")[2])
    if node is None:
        return {}
    ops = db.scalars(select(ProvisionOp).where(ProvisionOp.node_id == node.id)
                     .order_by(ProvisionOp.created_at.desc()).limit(3)).all()
    return {
        "workers": {"name": node.id, "started_through": node.provider, "state": node.status, "image": node.image,
                    "wanted": node.replicas_desired, "up": node.replicas_running, "last_seen": iso_utc(node.last_seen_at)},
        "recent_changes": [{"kind": o.kind, "status": o.status, "at": iso_utc(o.created_at), "error": _clip(o.error, 300),
                            "steps": [{"step": s.get("key"), "state": s.get("state"), "detail": _clip(s.get("detail"), 160)}
                                      for s in (o.steps or [])]} for o in ops],
        "its_recent_runs": [r for r in _recent_runs(db, limit=40) if r["worker"] == node.id][:8],
    }


def describe(db: Session, settings: Settings, item, queue_stats: dict | None = None) -> dict[str, Any]:
    """Everything a reviewer is shown about ``item`` (an ``attention.Item``)."""
    out: dict[str, Any] = {
        "item": {"key": item.key, "kind": item.kind_words, "seriousness": item.level, "title": item.title,
                 "detail": item.detail, "since": iso_utc(item.at)},
        "product": _product(db, item.product_id),
        "vendor": _vendor(db, item.vendor_id),
    }
    kind = item.key.partition(":")[0]
    if kind == "anomaly" and item.anomaly is not None:
        out.update(_anomaly(db, item.anomaly))
    elif kind == "vendor":
        out["its_recent_runs"] = _recent_runs(db, vendor_id=item.vendor_id)
        out["workers_last_24_hours"] = _workers_last_day(db)
    elif kind == "api":
        out["its_recent_runs"] = _recent_runs(db, vendor_id=item.vendor_id)
    elif kind == "dead" and ":" in item.key:
        out.update(_dead(db, settings, item))
    elif kind == "empty" and item.product_id:
        out["its_recent_runs"] = _history(db, item.product_id, limit=6)
        if item.job_id:
            out["last_run"] = _run(db, item.job_id)
            out["listings_left_out_by_the_last_run"] = _dropped(db, item.job_id)
    elif kind == "node":
        out.update(_node(db, item))
    elif kind == "system":
        out["queue"] = {k: v for k, v in (queue_stats or {}).items() if k != "groups"}
        out["workers"] = [{"name": n.id, "wanted": n.replicas_desired, "up": n.replicas_running, "state": n.status}
                          for n in db.scalars(select(Node).where(Node.status != "gone"))]
    elif kind == "unscheduled":
        out["schedules"] = {
            "for_one_product": db.scalar(select(func.count()).select_from(Schedule)) or 0,
            "for_a_category": db.scalar(select(func.count()).select_from(CategorySchedule)) or 0,
        }
    return {k: v for k, v in out.items() if v is not None}
