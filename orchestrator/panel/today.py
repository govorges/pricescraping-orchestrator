"""Today: what needs a look, how prices moved, what ran and what runs next."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from flask import flash, url_for
from sqlalchemy import func, select

from orchestrator import get_db, pricestats, scheduler
from orchestrator.models import CategorySchedule, Job, Node, QueryObject, Schedule, Vendor
from orchestrator.panel import attention, fmt, pulled, runview, workers
from orchestrator.panel.shell import back, bp, queue_stats, render, settings
from orchestrator.panel.upcoming import upcoming
from orchestrator.runs import has_open_run

SHOWN = 6  # items of the needs-a-look list shown here; the rest are one click away


@bp.get("/")
def today():
    db = get_db()
    items = attention.collect(db, settings(), queue_stats())
    products = {q.id: q for q in db.scalars(select(QueryObject))}
    moves = [
        {"id": qid, "name": products[qid].content or qid, "price": s["current"], "change": s["change_7d"], "spark": s["spark"]}
        for qid, s in pricestats.summaries(db).items()
        if qid in products and s["change_7d"] and s["current"] is not None
    ]
    moves.sort(key=lambda m: m["change"])
    since = datetime.now(timezone.utc) - timedelta(hours=24)
    online = workers.online(db, settings())
    busy = workers.by_node(online)
    idle_since = workers.last_result_by_node(db)
    nodes = [
        {"id": n.id, "up": n.replicas_running or 0, "wanted": n.replicas_desired or 0,
         "jobs": [w.job for w in busy.get(n.id, []) if w.job], "last": idle_since.get(n.id)}
        for n in db.scalars(select(Node).where(Node.status != "gone").order_by(Node.id))
    ]
    known = {n["id"] for n in nodes}
    return render(
        "panel/today.html", section="today",
        items=items[:SHOWN], more=max(len(items) - SHOWN, 0), total=len(items),
        drops=[m for m in moves if m["change"] < 0][:5],
        rises=[m for m in reversed(moves) if m["change"] > 0][:5],
        runs=runview.describe_all(db, db.scalars(select(Job).order_by(Job.created_at.desc()).limit(6)).all()),
        next=upcoming(db, limit=5),
        schedules_on=sum(db.scalar(select(func.count()).select_from(m).where(m.enabled)) or 0 for m in (Schedule, CategorySchedule)),
        nodes=nodes,
        apis=list(pulled.all_facts(db, db.scalars(select(Vendor).order_by(Vendor.name)).all()).values()),
        elsewhere=sum(1 for w in online if w.node not in known),  # workers nobody started from here
        n_products=len(products),
        n_vendors=db.scalar(select(func.count()).select_from(Vendor).where(Vendor.enabled)) or 0,
        runs_24h=db.scalar(select(func.count()).select_from(Job).where(Job.created_at >= since)) or 0,
    )


@bp.post("/run-all")
def run_all():
    """Fire every schedule that is on, once, skipping anything that already has a run open."""
    db = get_db()
    started = 0
    for cs in db.scalars(select(CategorySchedule).where(CategorySchedule.enabled)):
        if cs.vendor is None or cs.vendor.enabled:
            started += len(scheduler.enqueue_for_category_schedule(db, cs, scheduled_by="panel:run-all", skip_open=True))
    for s in db.scalars(select(Schedule).where(Schedule.enabled)):
        if s.vendor.enabled and not has_open_run(db, s.vendor_id, s.query_object_id):
            scheduler.enqueue_for_schedule(db, s, scheduled_by="panel:run-all")
            started += 1
    db.commit()
    flash(f"{fmt.count(started, 'run')} queued" if started else "Nothing to start: every scheduled product already has a run open", "ok")
    return back(url_for("panel.today"))

