"""Everything that needs a look, as one list, and the one place it is dealt with.

Price anomalies, a vendor that keeps failing, a node short of workers, runs that failed for good:
each becomes an :class:`Item` with the actions that settle it. Today shows the top of the list,
Activity's "To review" shows all of it, and a product or run page shows the items about itself.
Every button on every one of those pages posts to :func:`act_view`, so an item can be settled
wherever it is seen and disappears everywhere at once.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime

from flask import flash, g, has_request_context, request, url_for
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from orchestrator import anomalies, get_db, queue, runs
from orchestrator.models import (
    Anomaly,
    DroppedListing,
    Job,
    Node,
    PriceObservation,
    QueryObject,
    Vendor,
)
from orchestrator.panel import fmt, pulled
from orchestrator.panel.runview import FINISHED
from orchestrator.panel.shell import back, bp, product_name, vendor_name
from orchestrator.panel.shell import settings as current_settings
from orchestrator.panel.upcoming import scheduled_product_ids
from orchestrator.settings import Settings
from orchestrator.timeutil import as_utc

# A vendor is reported once this many of its runs in a row have failed.
VENDOR_STREAK = 3
_LOOKBACK = 12
_RANK = {"crit": 0, "warn": 1, "info": 2}
_SEVERITY_LEVEL = {"high": "crit", "med": "warn", "low": "info"}
KIND_WORDS = {
    "system": "System", "vendor": "Vendor", "api": "Vendor API", "node": "Workers", "dead": "Failed runs", "empty": "No listings",
    "unscheduled": "Schedules", "outlier": "Outlier listing", "move": "Median move", "cut": "Price cut",
    "target": "Target price", "health": "Scrape health",
}


@dataclass
class Link:
    label: str
    url: str


@dataclass
class Act:
    name: str
    label: str
    primary: bool = False
    ask: str = ""  # placeholder of a text field this action needs, sent as "phrase"
    confirm: str = ""  # asked before acting, for actions that can't be undone


@dataclass
class Item:
    key: str  # "anomaly:12", "vendor:ebay", "node:n1", "dead", "empty:rtx-4070", ...
    kind: str  # a key of KIND_WORDS
    level: str  # crit | warn | info
    title: str
    detail: str = ""
    at: datetime | None = None
    links: list[Link] = field(default_factory=list)
    acts: list[Act] = field(default_factory=list)
    product_id: str | None = None
    vendor_id: str | None = None
    job_id: str | None = None
    anomaly: Anomaly | None = None

    @property
    def kind_words(self) -> str:
        return KIND_WORDS.get(self.kind, self.kind)


# ---- collecting ---------------------------------------------------------------------------


def _system(db: Session, q: dict) -> list[Item]:
    items: list[Item] = []
    if "error" in q:
        items.append(Item("system:redis", "system", "crit", "The queue cannot be reached, so nothing can run",
                          f"Redis said: {q['error']}", links=[Link("Fleet", url_for("fleet.index"))]))
    elif q["waiting"] and not q["consumers"]:
        items.append(Item(
            "system:no-workers", "system", "crit",
            f"{fmt.count(q['waiting'], 'run')} waiting and no worker is online",
            "Runs stay queued until a worker reports in.",
            links=[Link("Add a worker", url_for("fleet.new_worker")), Link("Fleet", url_for("fleet.index"))],
        ))
    if n := q.get("deadletter", 0):
        items.append(Item(
            "dead", "dead", "crit", f"{fmt.count(n, 'run')} failed for good",
            "Every attempt failed, so the queue set them aside. Retrying starts each one afresh.",
            links=[Link("See them", url_for("activity.timeline", show="gave-up"))],
            acts=[Act("retry", "Retry them", primary=True),
                  Act("discard", "Discard", confirm="Discard the failed runs? They can't be retried afterwards.")],
        ))
    for node in db.scalars(select(Node).where(Node.status != "gone").order_by(Node.id)):
        up, wanted = node.replicas_running or 0, node.replicas_desired or 0
        if up < wanted:
            items.append(Item(
                f"node:{node.id}", "node", "warn", f"{node.id} has {up} of {fmt.count(wanted, 'worker')} up",
                "A container stopped or never started.", at=node.last_seen_at,
                links=[Link("Fleet", url_for("fleet.index") + f"#node-{node.id}")],
            ))
    return items


def dead_items(db: Session, settings: Settings, limit: int = 50) -> list[Item]:
    """Each run the queue gave up on, as an item of its own. The list a person sees carries
    them as one line ("3 runs failed for good"); a reviewer goes through them one by one."""
    try:
        entries = queue.read_deadletter(limit, settings=settings)
    except Exception:  # noqa: BLE001 - with Redis down there is nothing to list
        return []
    ids = [e["job_id"] for e in entries if e.get("job_id")]
    jobs = {j.job_id: j for j in db.scalars(select(Job).where(Job.job_id.in_(ids)))} if ids else {}
    items = []
    for e in entries:
        job = jobs.get(e.get("job_id"))
        what = (f"{product_name(job.query_object_id)} at {vendor_name(job.vendor_id)}" if job
                else "A run that is no longer on record")
        items.append(Item(
            f"dead:{e['id']}", "dead", "crit", f"{what} failed for good",
            e.get("reason") or "Every attempt failed, so the queue set it aside.",
            at=as_utc(job.result_at or job.created_at) if job else None,
            links=[Link("The run", url_for("activity.run", job_id=job.job_id))] if job else [],
            acts=[Act("retry", "Retry it", primary=True),
                  Act("discard", "Discard", confirm="Discard this failed run? It can't be retried afterwards.")],
            product_id=job.query_object_id if job else None, vendor_id=job.vendor_id if job else None,
            job_id=job.job_id if job else None,
        ))
    return items


def _failing_vendors(db: Session) -> list[Item]:
    rank = func.row_number().over(partition_by=Job.vendor_id, order_by=Job.created_at.desc()).label("n")
    recent = select(Job.vendor_id, Job.status, Job.error_type, Job.job_id, Job.result_at, Job.created_at,
                    Job.node_id, rank).where(Job.status.in_(FINISHED)).subquery()
    streaks: dict[str, list] = {}
    done: set[str] = set()
    for row in db.execute(select(recent).where(recent.c.n <= _LOOKBACK).order_by(recent.c.vendor_id, recent.c.n)):
        if row.vendor_id in done:
            continue
        if row.status in ("ok", "partial"):
            done.add(row.vendor_id)
        else:
            streaks.setdefault(row.vendor_id, []).append(row)
    off = set(db.scalars(select(Vendor.identifier).where(Vendor.enabled.is_(False))))
    items: list[Item] = []
    for vendor_id, failed in streaks.items():
        if len(failed) < VENDOR_STREAK or vendor_id in off:
            continue
        name, latest = vendor_name(vendor_id), failed[0]
        kinds = Counter(r.error_type for r in failed)
        if kinds["ApiKeyMissing"] + kinds["ApiLimitReached"] == len(failed):
            continue  # a missing key or a used-up day is one item of its own, with what to do about it
        blocked = kinds["ChallengePage"] * 2 > len(failed)
        refused = (kinds["ApiRefused"] + kinds["ApiSignInFailed"]) * 2 > len(failed)
        nodes = {r.node_id for r in failed if r.node_id}
        where = f" on {next(iter(nodes))}" if len(nodes) == 1 else ""
        many = f"{len(failed)}+" if len(failed) >= _LOOKBACK else str(len(failed))
        items.append(Item(
            f"vendor:{vendor_id}", "vendor", "crit",
            f"{name} is answering with a block page" if blocked
            else f"{name}'s API is refusing the key" if refused
            else f"{name} has failed its last {many} runs",
            f"{many} runs in a row failed{where}, the latest {fmt.ago(latest.result_at or latest.created_at)}. "
            "Pausing it stops its schedules until you turn it back on.",
            at=as_utc(latest.result_at or latest.created_at), vendor_id=vendor_id,
            links=[Link("Its runs", url_for("activity.timeline", vendor=vendor_id)),
                   Link(name, url_for("fleet.vendor", identifier=vendor_id))],
            acts=[Act("pause", f"Pause {name}", primary=True)],
        ))
    return items


def _api_vendors(db: Session) -> list[Item]:
    """Vendors the orchestrator asks itself that it cannot ask right now, and why."""
    vendors = list(db.scalars(select(Vendor).where(Vendor.enabled.is_(True)).order_by(Vendor.name, Vendor.identifier)))
    items: list[Item] = []
    for vendor_id, f in pulled.all_facts(db, vendors).items():
        name = vendor_name(vendor_id)
        links = [Link(name, url_for("fleet.vendor", identifier=vendor_id))]
        if f.problem:
            items.append(Item(
                f"api:setup:{vendor_id}", "api", "crit", f"{name}'s API setup cannot be used",
                f"{f.problem}. Its runs fail until the setup is fixed.", vendor_id=vendor_id, links=links,
                acts=[Act("pause", f"Pause {name}")],
            ))
        elif f.missing:
            items.append(Item(
                f"api:key:{vendor_id}", "api", "crit", f"{name} cannot be asked: its key is not set",
                f"{' and '.join(f.missing)} {'has' if len(f.missing) == 1 else 'have'} no value. Set "
                f"{'it' if len(f.missing) == 1 else 'them'} as "
                f"{'a variable' if len(f.missing) == 1 else 'variables'} of the orchestrator and restart it.",
                vendor_id=vendor_id, links=links, acts=[Act("pause", f"Pause {name}")],
            ))
        elif f.spent:
            said = f"{f.calls:,} of {f.per_day:,} made" if f.per_day and f.calls >= f.per_day else "its API says the limit is reached"
            items.append(Item(
                f"api:calls:{vendor_id}:{f.resets_at:%Y%m%d}", "api", "warn", f"{name} has no API calls left today",
                f"{said[0].upper()}{said[1:]}. Its schedules are skipped and start again by themselves "
                f"{fmt.until(f.resets_at)}.", vendor_id=vendor_id, links=links,
            ))
    return items


def _empty_products(db: Session, skip_vendors: set[str]) -> list[Item]:
    """Products whose latest two runs (or only run) came back fine but kept nothing."""
    rank = func.row_number().over(
        partition_by=PriceObservation.query_object_id, order_by=PriceObservation.observed_at.desc()
    ).label("n")
    recent = select(PriceObservation.id, rank).subquery()
    latest: dict[str, list[PriceObservation]] = {}
    for o in db.scalars(
        select(PriceObservation).join(recent, recent.c.id == PriceObservation.id)
        .where(recent.c.n <= 2).order_by(PriceObservation.observed_at.desc())
    ):
        latest.setdefault(o.query_object_id, []).append(o)
    items = []
    for qid, obs in latest.items():
        if any(o.listings_kept for o in obs) or all(o.vendor_id in skip_vendors for o in obs):
            continue
        # a run that failed outright says nothing about the filters; that is reported on the run
        fine = [o for o in obs if o.status != "error"]
        if not fine:
            continue
        o = fine[0]
        found = o.listings_found or 0
        if found:
            reasons = Counter(fmt.drop_group(r) for r in db.scalars(
                select(DroppedListing.reason).where(DroppedListing.job_id == o.job_id)))
            why = ", ".join(f"{n} {reason}" for reason, n in reasons.most_common(3))
            detail = (f"Its run at {vendor_name(o.vendor_id)} found {fmt.count(found, 'listing')} and left every one out"
                      + (f": {why}." if why else " by its price band or filters."))
        else:
            detail = "Nothing matching was found. The search phrase may need a look."
        items.append(Item(
            f"empty:{qid}", "empty", "warn",
            f"{product_name(qid)} kept no listings in its last {'run' if len(fine) == 1 else f'{len(fine)} runs'}",
            detail, at=as_utc(o.observed_at), product_id=qid, vendor_id=o.vendor_id, job_id=o.job_id,
            links=[Link("Its settings", url_for("prices.product_settings", qid=qid)),
                   Link("That run", url_for("activity.run", job_id=o.job_id))],
        ))
    return items


def _unscheduled(db: Session) -> list[Item]:
    scheduled = scheduled_product_ids(db)
    missing = [q for q in db.scalars(select(QueryObject).order_by(QueryObject.content)) if q.id not in scheduled]
    if not missing:
        return []
    names = [q.content or q.id for q in missing]
    listed = ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")
    one = len(missing) == 1
    return [Item(
        "unscheduled", "unscheduled", "info",
        f"{listed} {'is' if one else 'are'} not on any schedule",
        "Nothing scrapes " + ("it" if one else "them") + " unless you press Run now.",
        product_id=missing[0].id if one else None,
        links=[Link("Schedules", url_for("activity.schedules"))],
    )]


_ANOMALY_ACTS = {
    "outlier": [Act("hide_listing", "Hide the listing", primary=True),
                Act("exclude_phrase", "Exclude a phrase", ask="phrase, such as box only"),
                Act("dismiss", "Not an outlier")],
    "move": [Act("confirm", "It is a real move", primary=True), Act("dismiss", "Dismiss")],
    "cut": [Act("dismiss", "Noted", primary=True)],
    "target": [Act("dismiss", "Noted", primary=True)],
    "health": [Act("rerun", "Run it again", primary=True), Act("dismiss", "Dismiss")],
}


def anomaly_item(a: Anomaly, obs: PriceObservation | None = None) -> Item:
    """The item for one anomaly. Also used for anomalies already reviewed, which only offer
    Reopen."""
    acts = list(_ANOMALY_ACTS.get(a.kind, [Act("dismiss", "Dismiss")]))
    if a.status != "open":
        acts = [Act("reopen", "Reopen")]
        if obs is not None and obs.excluded and a.kind in ("move", "health"):
            acts.insert(0, Act("include_run", "Put the run back in the trend"))
    elif a.kind in ("move", "health") and obs is not None:
        acts.insert(1, Act("include_run", "Keep the run in the trend") if obs.excluded
                    else Act("exclude_run", "Leave the run out of the trend"))
    title = a.title or "Something unusual"
    links = [Link(product_name(a.query_object_id), url_for("prices.product", qid=a.query_object_id)),
             Link("The run", url_for("activity.run", job_id=a.job_id))]
    if a.tracked_listing_id:
        links.append(Link("The listing", url_for("prices.listing", tracked_id=a.tracked_listing_id)))
    held = " The run is held out of the price until you decide." if obs is not None and obs.excluded and a.status == "open" else ""
    return Item(
        f"anomaly:{a.id}", a.kind, _SEVERITY_LEVEL.get(a.severity, "info"),
        f"{product_name(a.query_object_id)}: {title[0].lower()}{title[1:]}", (a.summary or "") + held,
        at=as_utc(a.detected_at), links=links, acts=acts, product_id=a.query_object_id, vendor_id=a.vendor_id,
        job_id=a.job_id, anomaly=a,
    )


def _anomalies(db: Session, **where) -> list[Item]:
    stmt = select(Anomaly).where(Anomaly.status == "open").order_by(
        case({"high": 0, "med": 1}, value=Anomaly.severity, else_=2), Anomaly.detected_at.desc())
    for column, value in where.items():
        if value:
            stmt = stmt.where(getattr(Anomaly, column) == value)
    found = db.scalars(stmt).all()
    jobs = {a.job_id for a in found}
    obs = {o.job_id: o for o in db.scalars(select(PriceObservation).where(PriceObservation.job_id.in_(jobs)))} if jobs else {}
    return [anomaly_item(a, obs.get(a.job_id)) for a in found]


def collect(db: Session, settings: Settings, queue_stats: dict | None = None, *, product_id: str | None = None,
            vendor_id: str | None = None, job_id: str | None = None) -> list[Item]:
    """Everything open, most serious first. With a filter, only what concerns that product,
    vendor or run; system-wide items are then left out."""
    if job_id:
        return _anomalies(db, job_id=job_id)
    if product_id:
        items = _anomalies(db, query_object_id=product_id)
        items += [i for i in _empty_products(db, set()) if i.product_id == product_id]
        items += [i for i in _unscheduled(db) if i.product_id == product_id]
    elif vendor_id:
        items = [i for i in _api_vendors(db) + _failing_vendors(db) if i.vendor_id == vendor_id]
    else:
        # the whole list is asked for several times while one page is built
        if has_request_context() and "attention_all" in g:
            return list(g.attention_all)
        if queue_stats is None:
            try:
                queue_stats = queue.stream_stats(settings=settings)
            except Exception as exc:  # noqa: BLE001
                queue_stats = {"error": str(exc)}
        vendors = _api_vendors(db) + _failing_vendors(db)
        items = _system(db, queue_stats) + vendors
        items += _empty_products(db, {i.vendor_id for i in vendors})
        items += _anomalies(db) + _unscheduled(db)
        items = sorted(items, key=lambda i: _RANK[i.level])
        if has_request_context():
            g.attention_all = items
        return list(items)
    return sorted(items, key=lambda i: _RANK[i.level])  # stable: each source keeps its own order


# ---- acting -------------------------------------------------------------------------------


def act(db: Session, settings: Settings, key: str, action: str, *, phrase: str = "") -> str:
    """Do ``action`` on the item ``key``. Returns what happened, in a few words; raises
    ``ValueError`` with a message for the person when it can't. The caller commits."""
    kind, _, ref = key.partition(":")
    if has_request_context():
        g.pop("attention_all", None)  # whatever happens next, the list is no longer what it was
    if kind == "anomaly":
        a = db.get(Anomaly, int(ref)) if ref.isdigit() else None
        if a is None:
            raise ValueError("that anomaly no longer exists")
        if action == "rerun":
            job = db.get(Job, a.job_id)
            if job is None:
                raise ValueError("this run has been deleted, so it can't be run again")
            runs.rerun(db, job, scheduled_by="panel:anomaly-rerun", settings=settings)
        return anomalies.resolve(db, a, action, phrase=phrase)
    if kind in ("vendor", "api") and action == "pause":
        # "vendor:<id>", or "api:<what>:<id>" for a vendor asked through its API
        vendor = db.get(Vendor, ref.partition(":")[2] if kind == "api" else ref)
        if vendor is None:
            raise ValueError("that vendor no longer exists")
        vendor.enabled = False
        return f"{vendor.name or ref} is paused. Its schedules are skipped until you turn it back on"
    if kind == "dead" and action == "retry":
        # "dead" is every run the queue gave up on; "dead:<entry id>" is one of them
        ids = [ref] if ref else [e["id"] for e in queue.read_deadletter(1000, settings=settings)]
        retried, problems = 0, []
        for entry_id in ids:
            try:
                runs.retry_dead(db, entry_id, settings=settings)
                retried += 1
            except ValueError as exc:
                problems.append(str(exc))
        if not retried and problems:
            raise ValueError(problems[0])
        return f"{fmt.count(retried, 'run')} queued again"
    if kind == "dead" and action == "discard":
        gone = queue.delete_deadletter([ref] if ref else None, settings=settings)
        return f"{fmt.count(gone, 'failed run')} discarded"
    raise ValueError("that can't be done from here")


@bp.post("/attention/act")
def act_view():
    """Every "needs a look" button, on every page. ``key`` may be repeated to act on several
    items at once (Dismiss all)."""
    db = get_db()
    keys = request.form.getlist("key")
    action = request.form.get("action", "")
    done: list[str] = []
    try:
        for key in keys:
            done.append(act(db, current_settings(), key, action, phrase=request.form.get("phrase", "")))
        db.commit()
    except ValueError as exc:
        db.rollback()
        flash(str(exc), "error")
    else:
        if len(done) == 1:
            flash(done[0], "ok")
        elif done:
            flash(f"{fmt.count(len(done), 'item')} settled", "ok")
    return back(url_for("activity.review"))
