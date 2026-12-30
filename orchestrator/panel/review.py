"""Claude's reviews in the panel: its decision shown on every item that needs a look, the bar
that starts a pass and shows how far it is, and the log of what was decided.

All of it reads ``orchestrator.review``; nothing here decides or settles anything itself.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from flask import current_app, flash, g, make_response, render_template, request, url_for
from sqlalchemy import func, select

from orchestrator import get_db
from orchestrator.models import ReviewDecision, ReviewRun
from orchestrator.panel import fmt
from orchestrator.panel.shell import back, bp, here, queue_stats, render, settings
from orchestrator.review import claude, decisions, passes

SHOWN = ("suggested", "left", "failed")  # decisions worth a line under an open item
FILTERS = (("all", "All"), ("suggested", "Waiting for you"), ("applied", "Carried out"), ("left", "Left for you"))
PAGE = 40


def _standing() -> dict[str, ReviewDecision]:
    """Decisions that may still apply to an open item, by item key, read once per request."""
    if "review_standing" not in g:
        out: dict[str, ReviewDecision] = {}
        for d in get_db().scalars(
            select(ReviewDecision).where(ReviewDecision.status.in_(decisions.STANDING))
            .order_by(ReviewDecision.created_at.desc(), ReviewDecision.id.desc())
        ):
            out.setdefault(d.item_key, d)
        g.review_standing = out
    return g.review_standing


def review_of(item) -> ReviewDecision | None:
    """Claude's decision about this open item, if it has one worth showing."""
    d = _standing().get(item.key)
    if d is None or d.status not in SHOWN or d.item_digest != decisions.digest(item):
        return None
    return d


def reviews_within(item) -> dict | None:
    """For the one line that stands for several failed runs: how many of them Claude has been
    through, since each of those has its own decision."""
    if item.key != "dead":
        return None
    found = [d for key, d in _standing().items() if key.startswith("dead:") and d.status in SHOWN]
    if not found:
        return None
    return {"count": len(found), "suggested": sum(1 for d in found if d.status == "suggested")}


def bar_state() -> dict:
    """What the review bar shows: whether Claude can be asked, whether a pass is under way, how
    much is waiting and what the last pass did."""
    if "review_bar" not in g:
        db, s = get_db(), settings()
        ok, why = claude.available(s)
        run = passes.active(db)
        last = passes.latest(db)
        waiting = 0
        if s.review_mode != "off":
            waiting = len(decisions.to_review(db, s, decisions.open_items(db, s, queue_stats())))
        host = urlsplit(request.headers.get("HX-Current-URL", ""))  # the page a refreshed bar sits on
        g.review_bar = {
            "next": (host.path + (f"?{host.query}" if host.query else "")) if host.path else here(),
            "on": s.review_mode != "off", "ok": ok, "why": why, "mode": s.review_mode,
            "run": run, "last": last if last is not None and last is not run else None,
            "waiting": waiting, "batch": min(waiting, s.review_max_items),
            "suggested": db.scalar(select(func.count()).select_from(ReviewDecision)
                                   .where(ReviewDecision.status == "suggested")) or 0,
        }
    return g.review_bar


GLOBALS = {"review_of": review_of, "reviews_within": reviews_within, "review_bar": bar_state}


@bp.post("/review/start")
def review_start():
    ok, why = claude.available(settings())
    if not ok:
        flash(why, "error")
        return back(url_for("panel.reviews"))
    run = passes.start(current_app._get_current_object(), trigger="panel")
    if run is None:
        flash("Claude is already reviewing." if passes.active(get_db()) else
              "Nothing new for Claude to review: everything open already has a decision.", "ok")
    return back(url_for("panel.reviews"))


@bp.get("/review/bar")
def review_bar_view():
    """The bar alone, for its refresh while a pass runs. When the pass it was watching has
    ended, the whole page is reloaded so the decisions appear."""
    watched = request.args.get("run")
    state = bar_state()
    response = make_response(render_template("panel/_review_bar.html"))
    if watched and (state["run"] is None or state["run"].id != watched):
        response.headers["HX-Refresh"] = "true"
    return response


def _decision(decision_id: int) -> ReviewDecision | None:
    return get_db().get(ReviewDecision, decision_id)


@bp.post("/review/decisions/<int:decision_id>/accept")
def review_accept(decision_id: int):
    db = get_db()
    d = _decision(decision_id)
    if d is None:
        flash("That suggestion no longer exists.", "error")
        return back(url_for("panel.reviews"))
    try:
        flash(decisions.accept(db, settings(), d), "ok")
    except decisions.Invalid as exc:
        flash(str(exc), "error")
    db.commit()
    return back(url_for("panel.reviews"))


@bp.post("/review/decisions/<int:decision_id>/decline")
def review_decline(decision_id: int):
    db = get_db()
    d = _decision(decision_id)
    if d is not None:
        decisions.decline(db, d)
        db.commit()
        flash("Claude's suggestion is set aside. The item stays open for you.", "ok")
    return back(url_for("panel.reviews"))


@bp.get("/review")
def reviews():
    db, s = get_db(), settings()
    show = request.args.get("show", "all")
    stmt = select(ReviewDecision).where(ReviewDecision.status != "superseded")
    if show in ("suggested", "applied", "left"):
        stmt = stmt.where(ReviewDecision.status == show)
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    page = max(request.args.get("page", 1, type=int), 1)
    rows = db.scalars(stmt.order_by(ReviewDecision.created_at.desc(), ReviewDecision.id.desc())
                      .limit(PAGE).offset((page - 1) * PAGE)).all()
    open_keys = {i.key for i in decisions.open_items(db, s, queue_stats())}
    counts = dict(db.execute(select(ReviewDecision.status, func.count()).group_by(ReviewDecision.status)).all())
    runs = db.scalars(select(ReviewRun).order_by(ReviewRun.created_at.desc()).limit(8)).all()
    return render(
        "panel/review.html", section="activity", rows=rows, open_keys=open_keys, show=show, filters=FILTERS,
        counts=counts, total=total, page=page, pages=max((total + PAGE - 1) // PAGE, 1), runs=runs,
        alone=sorted(decisions.alone(s)), never=sorted(decisions.NEVER_ALONE), s=s,
        token_set=bool(s.review_token), fmt=fmt,
    )
