"""Product hub: the product list plus one page per query object with Overview,
Listings and Settings tabs.

Replaces the separate Query objects, Insights and per-query Listings pages,
which all showed a slice of the same thing; their old URLs redirect here (see
``orchestrator.ui.views`` and ``orchestrator.ui.insights``). The create/update/
delete form posts still live in ``views`` -- only where they land changed.
"""

from __future__ import annotations

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for
from sqlalchemy import case, func, select

from orchestrator import get_db
from orchestrator.bands import bands_by_vendor
from orchestrator.models import (
    Anomaly,
    Category,
    CategorySchedule,
    Job,
    PriceObservation,
    QueryObject,
    Schedule,
    TrackedListing,
    Vendor,
)
from orchestrator.runs import enqueue_run, has_open_run
from orchestrator.timeutil import as_utc
from orchestrator.ui import listing_query
from orchestrator.ui.insights import _leaderboard, _query_insights
from orchestrator.ui.views import (
    _local_next,
    _products_without_listings,
    _query_price_stats,
    _vendor_map,
)

bp = Blueprint("products", __name__, template_folder="templates")


def _run_states(db) -> dict[str, dict]:
    """Per product: its latest run, whether its latest runs all came back empty (a sign the
    vendor's selectors drifted), and whether anything schedules it -- directly or through its
    category. A handful of queries however many products there are."""
    scheduled = set(db.scalars(select(Schedule.query_object_id).where(Schedule.enabled)))
    scheduled_cats = set(db.scalars(select(CategorySchedule.category_id).where(CategorySchedule.enabled)))
    rank = func.row_number().over(
        partition_by=Job.query_object_id, order_by=Job.created_at.desc()
    ).label("n")
    jobs = select(Job.query_object_id, Job.status, Job.result_at, Job.created_at, rank).subquery()
    latest = {
        qid: (status, as_utc(result_at or created_at))
        for qid, status, result_at, created_at, _ in db.execute(select(jobs).where(jobs.c.n == 1))
    }
    empty = _products_without_listings(db)
    return {
        qid: {
            "status": latest.get(qid, (None, None))[0],
            "at": latest.get(qid, (None, None))[1],
            "zero_runs": qid in empty,
            "scheduled": qid in scheduled or category_id in scheduled_cats,
        }
        for qid, category_id in db.execute(select(QueryObject.id, QueryObject.category_id))
    }


def _product_or_404(db, qid: str) -> QueryObject:
    q = db.get(QueryObject, qid)
    if q is None:
        abort(404)
    return q


def _schedules_for(db, q: QueryObject) -> tuple[list[Schedule], list[CategorySchedule]]:
    direct = db.scalars(
        select(Schedule).where(Schedule.query_object_id == q.id).order_by(Schedule.id)
    ).all()
    via_category = (
        db.scalars(
            select(CategorySchedule).where(CategorySchedule.category_id == q.category_id)
            .order_by(CategorySchedule.id)
        ).all()
        if q.category_id
        else []
    )
    return list(direct), list(via_category)


def _frame(db, q: QueryObject, tab: str) -> dict:
    """What the shared product header and tab strip (``_product.html``) need."""
    direct, via_category = _schedules_for(db, q)
    open_anomalies = db.scalars(
        select(Anomaly).where(Anomaly.query_object_id == q.id, Anomaly.status == "open")
        .order_by(case({"high": 0, "med": 1}, value=Anomaly.severity, else_=2), Anomaly.detected_at.desc())
    ).all()
    return {
        "q": q,
        "tab": tab,
        "vmap": _vendor_map(db),
        "product": {
            "active_listings": listing_query.active_counts(db).get(q.id, 0),
            "schedules_enabled": sum(1 for s in [*direct, *via_category] if s.enabled),
            "open_anomalies": open_anomalies,
        },
    }


# ---- pages ------------------------------------------------------------


@bp.get("/products")
def products_list():
    db = get_db()
    rows = _leaderboard(db)
    return render_template(
        "products.html",
        rows=rows,
        queries={q.id: q for q in db.scalars(select(QueryObject)).all()},
        run_state=_run_states(db),
        categories=db.scalars(select(Category).order_by(Category.id)).all(),
        category_id=request.args.get("category_id", ""),
    )


@bp.post("/products/<qid>/run")
def run_now(qid: str):
    """Scrape this product now, at every enabled vendor that isn't already on it."""
    db = get_db()
    q = _product_or_404(db, qid)
    vendors = db.scalars(select(Vendor).where(Vendor.enabled.is_(True)).order_by(Vendor.name)).all()
    schedules = {s.vendor_id: s for s in q.schedules}
    try:
        started = [
            v.name or v.identifier for v in vendors if not has_open_run(db, v.identifier, q.id)
            and enqueue_run(db, v, q, scheduled_by="panel:run-product",
                            options=schedules[v.identifier].options if v.identifier in schedules else None,
                            schedule_id=schedules[v.identifier].id if v.identifier in schedules else None,
                            settings=current_app.config["SETTINGS"])
        ]
        db.commit()
    except Exception as exc:  # noqa: BLE001 - e.g. Redis is down
        db.rollback()
        flash(f"could not start the run: {exc}", "error")
    else:
        name = q.content or q.id
        if started:
            flash(f"{name}: run queued at {' and '.join(started)}", "ok")
        else:
            flash(f"{name} is already being scraped" if vendors else "no vendor is switched on", "error")
    return redirect(_local_next() or request.referrer or url_for("products.overview", qid=qid))


@bp.get("/products/<qid>")
def overview(qid: str):
    db = get_db()
    q = _product_or_404(db, qid)
    return render_template("product_overview.html", **_frame(db, q, "overview"), **_query_insights(db, q))


@bp.get("/products/<qid>/listings")
def listings(qid: str):
    db = get_db()
    q = _product_or_404(db, qid)

    page, counts = listing_query.find(db, request.args, qid=qid, default_sort="price_asc")
    vendors_used = sorted(
        vid for (vid,) in db.execute(
            select(TrackedListing.vendor_id).where(TrackedListing.query_object_id == qid).distinct()
        ).all()
    )
    return render_template(
        "product_listings.html",
        **_frame(db, q, "listings"),
        result=page,
        vendors_used=vendors_used,
        counts=counts,
        args=request.args,
    )


@bp.get("/products/<qid>/settings")
def settings(qid: str):
    db = get_db()
    q = _product_or_404(db, qid)
    direct, via_category = _schedules_for(db, q)
    vendor_ids = sorted(
        {s.vendor_id for s in direct}
        | {vid for (vid,) in db.execute(
            select(PriceObservation.vendor_id).where(PriceObservation.query_object_id == q.id).distinct()
        ).all()}
    )
    return render_template(
        "product_settings.html",
        band_rows=bands_by_vendor(db, q, vendor_ids),
        **_frame(db, q, "settings"),
        categories=db.scalars(select(Category).order_by(Category.id)).all(),
        stats=_query_price_stats(db, q.id),
        schedules=direct,
        category_schedules=via_category,
    )
