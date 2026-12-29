"""Activity: one timeline of what runs, the inbox of things to review, schedules, and the
detection rules. Resolving anything flagged is :mod:`orchestrator.panel.attention`'s job; the
pages here only show its items."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for
from sqlalchemy import func, select

from orchestrator import anomalies, get_db, runs, scheduler
from orchestrator.models import (
    Anomaly,
    AnomalyRuleSet,
    Category,
    CategorySchedule,
    Job,
    QueryObject,
    Schedule,
    Vendor,
)
from orchestrator.panel import activity_review as reviewing
from orchestrator.panel import activity_runs as one_run
from orchestrator.panel import activity_schedules as scheduling
from orchestrator.panel import activity_timeline as feed
from orchestrator.panel import attention, fmt, runview, shell, workers
from orchestrator.panel.shell import back, queue_stats, reload_schedules, render, settings
from orchestrator.panel.upcoming import upcoming

bp = Blueprint("activity", __name__)

RULES_PREVIEW_DAYS = 30


def _schedule_count() -> int:
    if "activity_schedules" not in g:
        db = get_db()
        g.activity_schedules = sum(
            db.scalar(select(func.count()).select_from(m)) or 0 for m in (Schedule, CategorySchedule))
    return g.activity_schedules


def _tabs(current: str) -> list[tuple]:
    """The section's tab row, for the ``tabs`` macro."""
    return [
        ("Timeline", url_for("activity.timeline"), None, current == "timeline"),
        ("To review", url_for("activity.review"), shell.status()["attention"], current == "review"),
        ("Schedules", url_for("activity.schedules"), _schedule_count(), current == "schedules"),
        ("Detection rules", url_for("activity.rules"), None, current == "rules"),
        ("Claude's reviews", url_for("panel.reviews"), None, False),
    ]


@bp.context_processor
def _frame() -> dict:
    return {"activity_tabs": _tabs, "kind_words": lambda kind: attention.KIND_WORDS.get(kind, kind)}


def _job(job_id: str) -> Job:
    job = get_db().get(Job, job_id)
    if job is None:
        abort(404)
    return job


# ---- timeline -----------------------------------------------------------------------------


@bp.get("/activity")
def timeline():
    db = get_db()
    f = feed.Filters.read(request.args)
    number = request.args.get("page", 1, type=int)
    live = f.show in ("", "running") and number <= 1  # what is coming and what is running sit above page one
    online = workers.online(db, settings())
    product = db.get(QueryObject, f.product) if f.product else None
    gave_up = feed.gave_up(db, settings(), f) if f.show == "gave-up" else []
    # a run the queue still holds is listed with its Retry button, not a second time below
    page = feed.finished_runs(db, f, number, skip=[e.job.job_id for e in gave_up if e.job]) if f.show != "running" else None
    picked = db.get(Job, request.args["run"]) if request.args.get("run") else None
    day = feed.last_day(db)
    return render(
        "panel/activity/timeline.html", section="activity", f=f, shows=feed.SHOWS,
        next=upcoming(db, limit=5, product=product) if live and not (f.vendor or f.node) and (product or not f.product) else [],
        now=feed.open_runs(db, f, online) if live else [],
        page=page, runs=runview.describe_all(db, page.rows) if page else [],
        gave_up=gave_up if number <= 1 else [],
        picked=one_run.detail(db, settings(), picked) if picked else None,
        q=queue_stats(), online=online, day=day,
        runs_24h=sum(d.done + d.failed + d.other for d in day),
    )


@bp.post("/activity/queue/clear")
def clear_queue():
    """Take every run no worker has picked up yet off the queue. Runs in progress finish."""
    db = get_db()
    try:
        _, canceled = runs.purge_runs(db, settings=settings())
        db.commit()
    except Exception as exc:  # noqa: BLE001 - Redis is down
        db.rollback()
        flash(f"The queue could not be cleared: {exc}", "error")
    else:
        flash(f"{fmt.count(canceled, 'waiting run')} canceled" if canceled else "No run was waiting", "ok")
    return back(url_for("activity.timeline"))


# ---- one run ------------------------------------------------------------------------------


@bp.get("/activity/runs/<job_id>")
def run(job_id: str):
    db = get_db()
    job = _job(job_id)
    d = one_run.detail(db, settings(), job)
    return render(
        "panel/activity/run.html", section="activity", d=d, lists=one_run.listings(db, job, d.obs),
        reviewed=reviewing.reviewed(db, job_id=job_id),
    )


@bp.post("/activity/runs/<job_id>/again")
def run_again(job_id: str):
    """Start a fresh run of the same product at the same vendor."""
    db = get_db()
    job = _job(job_id)
    try:
        fresh = runs.rerun(db, job, scheduled_by="panel:rerun", settings=settings())
        db.commit()
    except Exception as exc:  # noqa: BLE001 - Redis is down, or the product or vendor is gone
        db.rollback()
        flash(f"The run could not be started: {exc}", "error")
        return back(url_for("activity.run", job_id=job_id))
    flash("A new run is queued", "ok")
    if request.form.get("open"):  # asked from the run's own page: show the new run
        return redirect(url_for("activity.run", job_id=fresh.job_id), 303)
    return back(url_for("activity.run", job_id=fresh.job_id))


@bp.post("/activity/runs/<job_id>/cancel")
def run_cancel(job_id: str):
    db = get_db()
    job = _job(job_id)
    if job.status not in runs.OPEN_STATUSES:
        flash("That run is already over, so there is nothing to cancel", "error")
    else:
        try:
            runs.cancel_run(db, job, settings=settings())
            db.commit()
        except Exception as exc:  # noqa: BLE001 - Redis is down
            db.rollback()
            flash(f"The run could not be canceled: {exc}", "error")
        else:
            flash("The run is canceled and off the queue", "ok")
    return back(url_for("activity.timeline"))


@bp.post("/activity/runs/<job_id>/trend")
def run_trend(job_id: str):
    """Leave a run out of the price trend, or (``include=1``) put it back."""
    db = get_db()
    obs = one_run.observation(db, job_id)
    if obs is None:
        flash("This run has no result to leave out or put back", "error")
    else:
        obs.excluded = request.form.get("include") != "1"
        db.commit()
        flash("The run is left out of the price trend" if obs.excluded else "The run counts in the price trend again", "ok")
    return back(url_for("activity.run", job_id=job_id))


# ---- to review ----------------------------------------------------------------------------


@bp.get("/activity/review")
def review():
    db = get_db()
    kind, product = request.args.get("kind", ""), request.args.get("product", "")
    if request.args.get("view") == "reviewed":
        kind = kind if kind in anomalies.KINDS else ""
        return render(
            "panel/activity/review.html", section="activity", view="reviewed", kind=kind, product=product,
            items=reviewing.reviewed(db, kind=kind, product=product),
            kinds=reviewing.reviewed_counts(db, product=product), inbox=None,
        )
    kind = kind if kind in attention.KIND_WORDS else ""
    return render(
        "panel/activity/review.html", section="activity", view="open", kind=kind, product=product,
        inbox=reviewing.inbox(db, settings(), queue_stats(), kind=kind, product=product),
    )


# ---- schedules ----------------------------------------------------------------------------


def _schedules_page(draft=None, status: int = 200):
    """The Schedules page. ``draft`` is a form that could not be saved, shown again as typed."""
    db = get_db()
    product = db.get(QueryObject, request.args.get("product", ""))
    category = db.get(Category, request.args.get("category", ""))
    listed = scheduling.rows(db, product=product, category=category)
    edit = request.args.get("edit", "")
    return render(
        "panel/activity/schedules.html", section="activity", rows=listed, product=product, category=category,
        editing=(scheduling.find(listed, edit) or scheduling.find(scheduling.rows(db), edit)) if edit else None,
        draft=draft or {}, presets=scheduling.PRESETS,
        products=db.execute(select(QueryObject.id, QueryObject.content).order_by(QueryObject.content)).all(),
        categories=db.scalars(select(Category).order_by(Category.name)).all(),
        vendors=db.scalars(select(Vendor).order_by(Vendor.name)).all(),
    ), status


@bp.get("/activity/schedules")
def schedules():
    return _schedules_page()


@bp.post("/activity/schedules")
def schedule_create():
    db = get_db()
    try:
        made = scheduling.create(db, request.form)
        db.commit()
    except ValueError as exc:
        db.rollback()
        flash(str(exc), "error")
        return _schedules_page(draft=request.form, status=400)
    reload_schedules()
    flash(f"{scheduling.describe(made[0])} is scheduled" if len(made) == 1
          else f"{fmt.count(len(made), 'schedule')} added, one for each vendor that is on", "ok")
    return back(url_for("activity.schedules"))


def _schedule(kind: str, sid: int) -> Schedule | CategorySchedule:
    row = scheduling.get(get_db(), kind, sid)
    if row is None:
        abort(404)
    return row


@bp.post("/activity/schedules/<kind>/<int:sid>/update")
def schedule_update(kind: str, sid: int):
    """Change a schedule's cadence, options or name, or switch it on or off."""
    db = get_db()
    row = _schedule(kind, sid)
    try:
        scheduling.update(row, request.form)
        db.commit()
    except ValueError as exc:
        db.rollback()
        flash(str(exc), "error")
        return back(url_for("activity.schedules", edit=f"{kind}:{sid}"))
    reload_schedules()
    if set(request.form) - {"next"} == {"enabled"}:
        flash(f"{scheduling.describe(row)} is switched {'on' if row.enabled else 'off'}", "ok")
    else:
        flash(f"{scheduling.describe(row)} now runs {fmt.cron_words(row.cron)}", "ok")
    return back(url_for("activity.schedules"))


@bp.post("/activity/schedules/<kind>/<int:sid>/delete")
def schedule_delete(kind: str, sid: int):
    db = get_db()
    row = _schedule(kind, sid)
    what = scheduling.describe(row)
    db.delete(row)
    db.commit()
    reload_schedules()
    flash(f"The schedule for {what} is deleted", "ok")
    return back(url_for("activity.schedules"))


@bp.post("/activity/schedules/<kind>/<int:sid>/run")
def schedule_run(kind: str, sid: int):
    """Start what a schedule would start, now. A category leaves out products that already
    have a run open."""
    db = get_db()
    row = _schedule(kind, sid)
    try:
        if isinstance(row, CategorySchedule):
            started = len(scheduler.enqueue_for_category_schedule(db, row, scheduled_by="panel:run-now", skip_open=True))
        else:
            scheduler.enqueue_for_schedule(db, row, scheduled_by="panel:run-now")
            started = 1
        db.commit()
    except Exception as exc:  # noqa: BLE001 - Redis is down
        db.rollback()
        flash(f"Nothing could be started: {exc}", "error")
    else:
        flash(f"{fmt.count(started, 'run')} queued for {scheduling.describe(row)}" if started
              else "Nothing to start: every product in it already has a run open", "ok")
    return back(url_for("activity.schedules"))


@bp.get("/activity/schedules/next-runs")
def cron_hint():
    """When a cadence chosen in the schedule form fires next, as a line for that form."""
    try:
        cron = scheduling.read_cron(request.args)
    except ValueError as exc:
        return render_template("panel/activity/_cron_hint.html", times=[], problem=str(exc))
    return render_template("panel/activity/_cron_hint.html", times=scheduling.next_runs(cron), problem="")


# ---- detection rules ----------------------------------------------------------------------


def _rules_scope(scope: str) -> str | None:
    """The category a scope names, None for the defaults; an unknown category is a 404."""
    if scope == "default":
        return None
    if get_db().get(Category, scope) is None:
        abort(404)
    return scope


def _rules_page(scope: str, rules: dict, preview: dict | None = None):
    db = get_db()
    category_id = _rules_scope(scope)
    since = datetime.now(timezone.utc) - timedelta(days=RULES_PREVIEW_DAYS)
    raised = select(Anomaly.kind, func.count()).where(Anomaly.detected_at >= since)
    if category_id:
        raised = raised.where(
            Anomaly.query_object_id.in_(select(QueryObject.id).where(QueryObject.category_id == category_id)))
    return render(
        "panel/activity/rules.html", section="activity", scope=scope, rules=rules, preview=preview,
        raised=dict(db.execute(raised.group_by(Anomaly.kind)).all()), days=RULES_PREVIEW_DAYS,
        categories=db.scalars(select(Category).order_by(Category.name)).all(),
        overridden=set(db.scalars(select(AnomalyRuleSet.scope))),
        actions=anomalies.ACTIONS, auction_modes=anomalies.AUCTION_MODES,
    )


@bp.get("/activity/rules")
def rules():
    scope = request.args.get("scope", "default")
    return _rules_page(scope, anomalies.rules_for(get_db(), _rules_scope(scope)))


@bp.post("/activity/rules")
def rules_save():
    """Save the rules for a scope, or (``intent=test``) count what they would have flagged."""
    db = get_db()
    scope = request.form.get("scope", "default")
    category_id = _rules_scope(scope)
    new = anomalies.parse_rules_form(request.form, anomalies.rules_for(db, category_id))
    if request.form.get("intent") == "test":
        preview = anomalies.preview_counts(db, new, days=RULES_PREVIEW_DAYS, category_id=category_id)
        db.rollback()  # detection only reads, but nothing a preview touched may be kept
        return _rules_page(scope, new, preview)
    anomalies.save_rules(db, scope, new)
    db.commit()
    flash("Detection rules saved. They apply to runs from now on", "ok")
    return back(url_for("activity.rules", scope=scope if scope != "default" else None))
