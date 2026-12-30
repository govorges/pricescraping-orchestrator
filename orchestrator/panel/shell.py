"""The frame every page shares: section list, status strip, formatting, and small helpers.

A page module imports from here and from the shared read models (``attention``, ``runview``,
``upcoming``); page modules never import each other.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from flask import Blueprint, current_app, g, jsonify, redirect, render_template, request, url_for
from sqlalchemy import func, select

from orchestrator import get_db
from orchestrator.models import Category, Job, Node, QueryObject, Vendor
from orchestrator.panel import fmt
from orchestrator.queue import stream_stats
from orchestrator.settings import Settings

bp = Blueprint(
    "panel", __name__, template_folder="templates", static_folder="static", static_url_path="/panel-static",
)

# (key, label, endpoint): the whole navigation
SECTIONS = (
    ("today", "Today", "panel.today"),
    ("prices", "Prices", "prices.index"),
    ("activity", "Activity", "activity.timeline"),
    ("fleet", "Fleet", "fleet.index"),
)

for _name, _fn in fmt.FILTERS.items():
    bp.add_app_template_filter(_fn, _name)


def settings() -> Settings:
    return current_app.config["SETTINGS"]


def queue_stats() -> dict:
    """The queue's figures, read once per request. With Redis down every figure is zero and
    ``error`` says why."""
    if "queue_stats" not in g:
        try:
            g.queue_stats = stream_stats(settings=settings())
        except Exception as exc:  # noqa: BLE001 - any Redis failure means the same thing here
            g.queue_stats = {"error": str(exc), "depth": 0, "waiting": 0, "pending": 0, "consumers": 0,
                             "deadletter": 0, "groups": []}
    return g.queue_stats


def names() -> dict[str, dict[str, str]]:
    """Display names of products, vendors and categories by id, read once per request."""
    if "names" not in g:
        db = get_db()
        g.names = {
            "product": {i: c or i for i, c in db.execute(select(QueryObject.id, QueryObject.content))},
            "vendor": {i: n or i for i, n in db.execute(select(Vendor.identifier, Vendor.name))},
            "category": {i: n or i for i, n in db.execute(select(Category.id, Category.name))},
        }
    return g.names


def product_name(qid: str) -> str:
    return names()["product"].get(qid, qid)


def vendor_name(vendor_id: str) -> str:
    return names()["vendor"].get(vendor_id, vendor_id)


def status() -> dict:
    """The strip in the header: workers, queue, last result, and how much needs a look."""
    from orchestrator.panel import attention

    if "shell_status" not in g:
        db = get_db()
        q = queue_stats()
        g.shell_status = {
            "redis_ok": "error" not in q,
            "workers": q["consumers"],
            "wanted": sum(n.replicas_desired or 0 for n in db.scalars(select(Node).where(Node.status != "gone"))),
            "waiting": q["waiting"],
            "running": q["pending"],
            "last_result": db.scalar(select(func.max(Job.result_at))),
            "attention": len(attention.collect(db, settings(), q)),
        }
    return g.shell_status


def asked_by_page() -> bool:
    """Whether a page asked for this piece of itself (htmx), rather than a person opening its address."""
    return request.headers.get("HX-Request") == "true"


def _local(path: str) -> bool:
    return path.startswith("/") and not path.startswith("//") and "\\" not in path


def here() -> str:
    """The page being shown, as a path a form can ask to come back to. A piece that a page fetches
    for itself answers with that page's address, never its own: a form inside it would otherwise
    send the person to the bare piece."""
    if asked_by_page():
        shown = urlsplit(request.headers.get("HX-Current-URL", ""))
        path = shown.path + (f"?{shown.query}" if shown.query else "")
        if _local(path):
            return path
    return request.full_path.rstrip("?")


# Available in every template and macro without being passed in.
GLOBALS = {"sections": SECTIONS, "shell_status": status, "pname": product_name, "vname": vendor_name, "here": here}


def render(template: str, *, section: str, **context):
    """Render a page inside the shared frame; ``section`` lights up its navigation entry."""
    return render_template(template, section=section, **context)


def local_next() -> str | None:
    """Where a form asked to go back to, if that is a path on this site."""
    target = request.form.get("next") or request.args.get("next") or ""
    return target if _local(target) else None


def back(fallback: str):
    """After a form post: return to the page it came from, else ``fallback``."""
    return redirect(local_next() or fallback, 303)


def reload_schedules() -> None:
    """Tell the running scheduler that schedules changed. Without one (tests, or a web process
    with the scheduler elsewhere) there is nothing to tell."""
    from orchestrator import scheduler

    if scheduler.get_scheduler() is not None:
        scheduler.reload_jobs()


@bp.get("/shell/status")
def status_strip():
    """The header strip alone, for its periodic refresh."""
    return render_template("panel/_status.html")


@bp.get("/jump.json")
def jump():
    """Everything the Jump box can open."""
    db = get_db()
    out = [{"label": label, "hint": "Section", "url": url_for(endpoint)} for _, label, endpoint in SECTIONS]
    out += [
        {"label": "To review", "hint": "Activity", "url": url_for("activity.review")},
        {"label": "Schedules", "hint": "Activity", "url": url_for("activity.schedules")},
        {"label": "Detection rules", "hint": "Activity", "url": url_for("activity.rules")},
        {"label": "Listings", "hint": "Prices", "url": url_for("prices.listings")},
        {"label": "Cost per frame", "hint": "Prices", "url": url_for("prices.cost_per_frame")},
        {"label": "Vendor setup", "hint": "Fleet", "url": url_for("fleet.vendors")},
        {"label": "Storage and backups", "hint": "Fleet", "url": url_for("fleet.storage")},
        {"label": "Add a worker", "hint": "Fleet", "url": url_for("fleet.new_worker")},
        {"label": "Add a product", "hint": "Prices", "url": url_for("prices.new_product")},
    ]
    for q in db.scalars(select(QueryObject).order_by(QueryObject.content)):
        hint = (q.category.name or q.category.id) if q.category else "Product"
        out.append({"label": q.content or q.id, "hint": hint, "url": url_for("prices.product", qid=q.id)})
    for c in db.scalars(select(Category).order_by(Category.name)):
        out.append({"label": c.name or c.id, "hint": "Category", "url": url_for("prices.index", category=c.id)})
    for v in db.scalars(select(Vendor).order_by(Vendor.name)):
        out.append({"label": v.name or v.identifier, "hint": "Vendor", "url": url_for("fleet.vendor", identifier=v.identifier)})
    for n in db.scalars(select(Node).where(Node.status != "gone").order_by(Node.id)):
        out.append({"label": n.id, "hint": "Workers", "url": url_for("fleet.index") + f"#node-{n.id}"})
    return jsonify(out)
