"""Prices: every product with its price, one page per product, the listings behind the prices,
cost per frame, categories, and downloads.

Scheduling belongs to Activity and settling flagged things to ``attention``; these pages show
both (through ``upcoming`` and the ``look`` macro) and link there.
"""

from __future__ import annotations

import statistics
from collections import Counter

from flask import Blueprint, abort, flash, redirect, request, url_for
from sqlalchemy import func, select

from orchestrator import costperframe, get_db, pricestats
from orchestrator.bands import bands_by_vendor
from orchestrator.benchmarks import BRANDS, MODES, RESOLUTIONS, get_gpu_benchmarks
from orchestrator.excludes import apply_excludes_to_category, apply_excludes_to_query
from orchestrator.models import Category, PriceObservation, QueryObject, TrackedListing, Vendor
from orchestrator.panel import attention
from orchestrator.panel import prices_data as data
from orchestrator.panel import prices_export as export
from orchestrator.panel import prices_forms as forms
from orchestrator.panel.fmt import count
from orchestrator.panel.shell import back, names, queue_stats, reload_schedules, render, settings
from orchestrator.panel.upcoming import upcoming
from orchestrator.prices import (
    delete_tracked_listing,
    recompute_for_tracked,
    recompute_observations,
)
from orchestrator.runs import enqueue_run, has_open_run

bp = Blueprint("prices", __name__)

_DEFAULT_DESCENDING = {"name": False, "price": True, "change": False, "move": True}


def _page(template: str, **context):
    return render(f"panel/prices/{template}", section="prices", **context)


def _product(db, qid: str) -> QueryObject:
    return db.get(QueryObject, qid) or abort(404)


def _category(db, cid: str) -> Category:
    return db.get(Category, cid) or abort(404)


def _categories(db) -> list[Category]:
    return db.scalars(select(Category).order_by(Category.name, Category.id)).all()


# ---- the product list ---------------------------------------------------------------------


@bp.get("/prices")
def index():
    db = get_db()
    args = request.args
    categories = _categories(db)
    products = db.scalars(select(QueryObject)).all()
    to_review = Counter(i.product_id for i in attention.collect(db, settings(), queue_stats()) if i.product_id)
    rows, by_category = data.product_rows(db, products, categories, to_review)

    only = args.get("category", "")
    if only not in {c.id for c in categories} | {data.NO_CATEGORY}:
        only = ""
    show = args.get("show") if args.get("show") in ("priced", "unpriced") else ""
    sort = args.get("sort") if args.get("sort") in data.SORTS else "move"
    descending = args["dir"] == "desc" if args.get("dir") in ("asc", "desc") else _DEFAULT_DESCENDING[sort]

    in_category = [r for r in rows if not only or (r.q.category_id or data.NO_CATEGORY) == only]
    view = [r for r in in_category if not show or (r.price is not None) == (show == "priced")]
    view = data.sort_rows(view, sort, descending)
    moved = sorted((r for r in view if r.change_7d), key=lambda r: r.change_7d)

    def link(**changes) -> str:
        kept = {"category": only, "show": show, "sort": args.get("sort", ""), "dir": args.get("dir", "")} | changes
        return url_for("prices.index", **{k: v for k, v in kept.items() if v})

    return _page(
        "index.html",
        counts=data.section_counts(db),
        groups=data.groups(view, categories, by_category, only), view=view,
        categories=categories, only=only, show=show, sort=sort, descending=descending,
        sorted_by=data.SORTS[sort][0], link=link,
        # a click on the column already sorted by turns it round
        sort_links={key: link(sort=key, dir=("asc" if descending else "desc") if key == sort else "")
                    for key in ("name", "price", "change")},
        per_category=Counter(r.q.category_id or data.NO_CATEGORY for r in rows), n_products=len(rows),
        n_priced=sum(1 for r in in_category if r.price is not None), n_in_category=len(in_category),
        drops=[r for r in moved if r.change_7d < 0][:5], rises=[r for r in reversed(moved) if r.change_7d > 0][:5],
        unpriced=[r for r in view if r.price is None],
        n_vendors=db.scalar(select(func.count()).select_from(Vendor).where(Vendor.enabled)) or 0,
        no_category=data.NO_CATEGORY,
    )


@bp.route("/prices/new", methods=["GET", "POST"])
def new_product():
    db = get_db()
    categories = _categories(db)
    # with a single category, a new product most likely belongs to it
    values = forms.product_values() | {
        "category_id": request.args.get("category") or (categories[0].id if len(categories) == 1 else "")}
    if request.method == "POST":
        values = forms.product_values(form=request.form)
        q = QueryObject(id=values["id"])
        forms.apply_product(q, request.form)
        problem = forms.product_problem(q) or (forms.product_id_problem(db, q.id) if q.id else None)
        if not problem:
            q.id = q.id or forms.new_product_id(db, q.content, q.category_id)
            db.add(q)
            db.commit()
            flash(f"{q.content} added. Run it now, or give it a schedule, to start collecting prices.", "ok")
            return redirect(url_for("prices.product", qid=q.id), 303)
        flash(problem, "error")
    return _page("product_new.html", v=values, categories=categories), 400 if request.method == "POST" else 200


# ---- one product --------------------------------------------------------------------------


def _product_frame(db, q: QueryObject, tab: str) -> dict:
    """What the head of every product page needs: its figures and the count on the Listings tab."""
    return {"q": q, "tab": tab, "figures": data.figures(db, q.id),
            "n_listings": data.active_count(db, q.id)}


@bp.get("/prices/p/<qid>")
def product(qid: str):
    db = get_db()
    q = _product(db, qid)
    span = request.args.get("range") if request.args.get("range") in {key for key, *_ in data.RANGES} else "30"
    days = next(d for key, _, d in data.RANGES if key == span)
    items = attention.collect(db, settings(), product_id=qid)
    return _page(
        "product.html", **_product_frame(db, q, "overview"),
        items=items, chart=data.price_chart(db, qid, days, names()["vendor"]),
        marks=data.chart_marks(db, items, days), span=span, ranges=data.RANGES,
        vendors=data.vendor_rows(db, qid), runs=data.latest_runs(db, qid),
        next=upcoming(db, product=q, include_off=True),
        totals=data.listing_totals(db, qid), cheapest=data.cheapest_listings(db, qid),
        cheapest_to_buy=data.cheapest_to_buy(db, qid),
        band=q.effective_band(), vendor_names=names()["vendor"],
    )


@bp.post("/prices/p/<qid>/run")
def product_run(qid: str):
    """Scrape this product now, at every vendor that is on and doesn't already have a run open."""
    db = get_db()
    q = _product(db, qid)
    vendors = db.scalars(select(Vendor).where(Vendor.enabled.is_(True)).order_by(Vendor.name)).all()
    own = {s.vendor_id: s for s in q.schedules}  # a vendor's own schedule lends the run its options
    name = q.content or q.id
    try:
        started = []
        for v in vendors:
            if not has_open_run(db, v.identifier, q.id):
                s = own.get(v.identifier)
                enqueue_run(db, v, q, scheduled_by="panel:run-product", options=s.options if s else None,
                            schedule_id=s.id if s else None, settings=settings())
                started.append(v.name or v.identifier)
        db.commit()
    except Exception as exc:  # noqa: BLE001 - the queue can't be reached
        db.rollback()
        flash(f"The run could not be started: {exc}", "error")
    else:
        if started:
            flash(f"{name}: run queued at {' and '.join(started)}", "ok")
        elif vendors:
            flash(f"{name} already has a run open at every vendor", "error")
        else:
            flash("No vendor is switched on, so there is nowhere to run it", "error")
    return back(url_for("prices.product", qid=qid))


@bp.get("/prices/p/<qid>/listings")
def product_listings(qid: str):
    db = get_db()
    q = _product(db, qid)
    page, states = data.find_listings(db, request.args, qid=qid, default_sort="price_asc")
    left_out, n_left_out = data.left_out_by_last_runs(db, qid)
    return _page(
        "product_listings.html", **_product_frame(db, q, "listings"), page=page, states=states, args=request.args,
        vendors_used=sorted(db.scalars(
            select(TrackedListing.vendor_id).where(TrackedListing.query_object_id == qid).distinct())),
        left_out=left_out, n_left_out=n_left_out, names=names(),
    )


def _settings_page(db, q: QueryObject, values: dict):
    vendor_ids = sorted({s.vendor_id for s in q.schedules} | set(db.scalars(
        select(PriceObservation.vendor_id).where(PriceObservation.query_object_id == q.id).distinct())))
    return _page(
        "product_settings.html", **_product_frame(db, q, "settings"), v=values, categories=_categories(db),
        bands=bands_by_vendor(db, q, vendor_ids), next=upcoming(db, product=q, include_off=True),
        band=q.effective_band(), inherited=[p for p in q.effective_exclude() if p not in (q.exclude or [])],
        n_schedules=len(q.schedules), vendor_names=names()["vendor"],
    )


@bp.get("/prices/p/<qid>/settings")
def product_settings(qid: str):
    db = get_db()
    q = _product(db, qid)
    return _settings_page(db, q, forms.product_values(q))


@bp.post("/prices/p/<qid>/settings")
def product_save(qid: str):
    db = get_db()
    q = _product(db, qid)
    forms.apply_product(q, request.form)
    if problem := forms.product_problem(q):
        db.rollback()  # the stored product stays as it was; the form keeps what was typed
        flash(problem, "error")
        return _settings_page(db, _product(db, qid), forms.product_values(form=request.form) | {"id": qid}), 400
    db.commit()
    flash("Changes saved. They apply from the next run.", "ok")
    return back(url_for("prices.product_settings", qid=qid))


@bp.post("/prices/p/<qid>/apply-exclusions")
def product_apply_exclusions(qid: str):
    """Hide the listings already stored whose title contains a phrase the product leaves out."""
    db = get_db()
    q = _product(db, qid)
    hidden = apply_excludes_to_query(db, q)
    db.commit()
    flash(f"{count(hidden, 'stored listing')} hidden and taken out of the prices" if hidden
          else "No stored listing contains a phrase that is left out", "ok")
    return back(url_for("prices.product_settings", qid=qid))


@bp.post("/prices/p/<qid>/delete")
def product_delete(qid: str):
    db = get_db()
    q = _product(db, qid)
    name, n = q.content or q.id, len(q.schedules)
    db.delete(q)  # its own schedules go with it
    db.commit()
    reload_schedules()
    flash(f"{name} deleted" + (f", along with {count(n, 'schedule')}" if n else ""), "ok")
    return redirect(url_for("prices.index"), 303)


# ---- listings -----------------------------------------------------------------------------


@bp.get("/prices/listings")
def listings():
    db = get_db()
    page, states = data.find_listings(db, request.args)
    return _page(
        "listings.html", counts=data.section_counts(db), page=page, states=states, args=request.args, names=names(),
        vendors_used=sorted(db.scalars(select(TrackedListing.vendor_id).distinct())),
    )


@bp.get("/prices/listings/<int:tracked_id>")
def listing(tracked_id: int):
    db = get_db()
    t = db.get(TrackedListing, tracked_id) or abort(404)
    q = db.get(QueryObject, t.query_object_id)
    history = data.listing_history(t)
    about_it = [i for i in attention.collect(db, settings(), product_id=t.query_object_id)
                if i.anomaly is not None and i.anomaly.tracked_listing_id == t.id] if q else []
    return _page(
        "listing.html", t=t, q=q, history=history, items=about_it, for_sale=data.listing_state(db, t), names=names(),
        series=[{"name": "Price", "points": [[int(h["at"].timestamp() * 1000), h["price"]] for h in reversed(history)]}],
    )


def _set_hidden(tracked_id: int, hidden: bool):
    db = get_db()
    t = db.get(TrackedListing, tracked_id) or abort(404)
    t.hidden = hidden
    recompute_for_tracked(db, [t.id])  # every run it was kept in counts it, or stops counting it
    db.commit()
    flash("Listing hidden. It no longer counts towards any price." if hidden
          else "Listing shown again. It counts towards prices as before.", "ok")
    return back(url_for("prices.listing", tracked_id=tracked_id))


@bp.post("/prices/listings/<int:tracked_id>/hide")
def listing_hide(tracked_id: int):
    return _set_hidden(tracked_id, True)


@bp.post("/prices/listings/<int:tracked_id>/unhide")
def listing_unhide(tracked_id: int):
    return _set_hidden(tracked_id, False)


@bp.post("/prices/listings/<int:tracked_id>/delete")
def listing_delete(tracked_id: int):
    db = get_db()
    t = db.get(TrackedListing, tracked_id) or abort(404)
    qid = t.query_object_id
    delete_tracked_listing(db, t)
    db.commit()
    flash("Listing deleted with its price history, and taken out of the runs it was in", "ok")
    known = db.get(QueryObject, qid) is not None
    return back(url_for("prices.product_listings", qid=qid) if known else url_for("prices.listings"))


# ---- cost per frame -----------------------------------------------------------------------


def _frame_choice(db) -> dict:
    """Vendor, workload, resolution and price asked for, each falling back to a sensible one."""
    def pick(name: str, allowed, default: str) -> str:
        return request.args.get(name) if request.args.get(name) in allowed else default

    vendors = db.scalars(select(Vendor).order_by(Vendor.identifier)).all()
    vendor = request.args.get("vendor")
    if vendor not in {v.identifier for v in vendors}:
        vendor = costperframe.default_vendor(db, vendors)
    return {"vendor": vendor or "", "mode": pick("mode", MODES, "raster"), "res": pick("res", RESOLUTIONS, "1440p"),
            "price": pick("price", costperframe.PRICE_FIELDS, "median"), "vendors": vendors}


def _frame_rows(db, choice: dict, bench):
    if not choice["vendor"]:
        return [], [], []
    return costperframe.cost_per_frame_rows(
        db, bench.data.get(choice["mode"], []), choice["vendor"], choice["res"],
        costperframe.PRICE_FIELDS[choice["price"]])


@bp.get("/prices/cost-per-frame")
def cost_per_frame():
    db = get_db()
    choice = _frame_choice(db)
    bench = get_gpu_benchmarks(db)
    rows, unmatched, unpriced = _frame_rows(db, choice, bench)
    params = {k: choice[k] for k in ("vendor", "mode", "res", "price")}
    return _page(
        "cost_per_frame.html", counts=data.section_counts(db), choice=choice, params=params, bench=bench,
        rows=rows, unmatched=unmatched, unpriced=unpriced, modes=MODES, resolutions=RESOLUTIONS, brands=BRANDS,
        dearest=max((r["cost_per_frame"] for r in rows), default=0),
        middle=statistics.median(r["cost_per_frame"] for r in rows) if rows else None,
        vendor_options=[(v.identifier, v.name or v.identifier) for v in choice["vendors"]],
        link=lambda **changes: url_for("prices.cost_per_frame", **(params | changes)),
    )


@bp.post("/prices/cost-per-frame/refresh")
def cost_per_frame_refresh():
    bench = get_gpu_benchmarks(get_db(), force=True)
    if bench.error:
        flash(f"The benchmarks could not be fetched: {bench.error}", "error")
    else:
        flash("Benchmarks fetched again from Tom's Hardware", "ok")
    return back(url_for("prices.cost_per_frame"))


@bp.post("/prices/cost-per-frame/recompute")
def cost_per_frame_recompute():
    """Rebuild a vendor's stored run prices from the listings still stored and visible."""
    db = get_db()
    changed = recompute_observations(db, request.form.get("vendor") or "")
    db.commit()
    flash(f"Prices worked out again from the stored listings: {count(changed, 'run')} changed", "ok")
    return back(url_for("prices.cost_per_frame"))


@bp.get("/prices/cost-per-frame/export.<fmt>")
def cost_per_frame_export(fmt: str):
    db = get_db()
    choice = _frame_choice(db)
    rows, _, _ = _frame_rows(db, choice, get_gpu_benchmarks(db))
    stem = "cost-per-frame-{vendor}-{mode}-{res}-{price}".format(**choice)
    return export.respond(fmt, export.COST_PER_FRAME_FIELDS, rows, stem)


# ---- categories ---------------------------------------------------------------------------


@bp.route("/prices/categories/new", methods=["GET", "POST"])
def new_category():
    db = get_db()
    values = forms.category_values()
    if request.method == "POST":
        values = forms.category_values(form=request.form)
        c = Category(id=values["id"])
        forms.apply_category(c, request.form)
        problem = forms.category_problem(c) or (forms.category_id_problem(db, c.id) if c.id else None)
        if not problem:
            c.id = c.id or forms.new_category_id(db, c.name)
            db.add(c)
            db.commit()
            flash(f"{c.name} added. Put products in it from their settings, or add a new one to it.", "ok")
            return redirect(url_for("prices.category", cid=c.id), 303)
        flash(problem, "error")
    return _page("category_new.html", v=values), 400 if request.method == "POST" else 200


def _category_page(db, c: Category, values: dict):
    products = sorted(c.queries, key=lambda q: (q.content or q.id).lower())
    its_prices = url_for("prices.index", category=c.id)
    return _page(
        "category.html", c=c, v=values, products=products,
        figures=pricestats.summaries(db, [q.id for q in products]),
        # the schedules that run the whole category, as ``upcoming`` words them
        next=[u for u in upcoming(db, include_off=True) if u.kind == "category" and u.target_url == its_prices],
    )


@bp.get("/prices/categories/<cid>")
def category(cid: str):
    db = get_db()
    c = _category(db, cid)
    return _category_page(db, c, forms.category_values(c))


@bp.post("/prices/categories/<cid>")
def category_save(cid: str):
    db = get_db()
    c = _category(db, cid)
    forms.apply_category(c, request.form)
    if problem := forms.category_problem(c):
        db.rollback()
        flash(problem, "error")
        return _category_page(db, _category(db, cid), forms.category_values(form=request.form) | {"id": cid}), 400
    db.commit()
    flash("Changes saved. They apply to its products from their next run.", "ok")
    return back(url_for("prices.category", cid=cid))


@bp.post("/prices/categories/<cid>/apply-exclusions")
def category_apply_exclusions(cid: str):
    db = get_db()
    c = _category(db, cid)
    hidden = apply_excludes_to_category(db, c)
    db.commit()
    flash(f"{count(hidden, 'stored listing')} hidden across {count(len(c.queries), 'product')}" if hidden
          else "No stored listing contains a phrase that is left out", "ok")
    return back(url_for("prices.category", cid=cid))


@bp.post("/prices/categories/<cid>/delete")
def category_delete(cid: str):
    db = get_db()
    c = _category(db, cid)
    name = c.name or c.id
    db.delete(c)  # its schedules go with it; its products stay, in no category
    db.commit()
    reload_schedules()
    flash(f"{name} deleted. Its products are kept, without a category.", "ok")
    return redirect(url_for("prices.index"), 303)


# ---- downloads ----------------------------------------------------------------------------


@bp.get("/prices/export.<fmt>")
def export_products(fmt: str):
    db = get_db()
    cid = request.args.get("category") or request.args.get("category_id") or None
    return export.respond(fmt, export.PRODUCT_FIELDS, export.product_rows(db, cid), f"prices-{cid or 'all'}")


@bp.get("/prices/p/<qid>/export.<fmt>")
def export_product(qid: str, fmt: str):
    db = get_db()
    _product(db, qid)
    return export.respond(fmt, export.RUN_FIELDS, export.run_rows(db, [qid]), f"runs-{qid}")


@bp.get("/prices/categories/<cid>/export.<fmt>")
def export_category(cid: str, fmt: str):
    db = get_db()
    c = _category(db, cid)
    return export.respond(fmt, export.RUN_FIELDS, export.run_rows(db, [q.id for q in c.queries]), f"runs-{cid}")
