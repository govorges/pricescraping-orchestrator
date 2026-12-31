"""Fleet: the machines and workers that do the scraping, the vendors they scrape, the queue
between them, and where the results are stored.

This module holds the section's blueprint, its overview page and the actions on workers. The
rest of the section adds its routes to the same blueprint: ``fleet_provision`` (adding and
updating workers, with progress), ``fleet_vendors`` (vendor setup) and ``fleet_storage``.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from flask import Blueprint, flash, redirect, render_template, request, url_for
from sqlalchemy import distinct, func, select

from orchestrator import dbadmin, get_db
from orchestrator.models import Job, ListingPricePoint, Node, ProvisionOp, Vendor
from orchestrator.panel import fmt, pulled, workers
from orchestrator.panel.shell import asked_by_page, back, queue_stats, render, settings
from orchestrator.provisioning import ProvisioningError, operations
from orchestrator.provisioning.base import Machine, WorkerContainer
from orchestrator.provisioning.sync import open_provisioner, save_node, sync_nodes
from orchestrator.queue import build_redis
from orchestrator.timeutil import as_utc

bp = Blueprint("fleet", __name__)

PROVIDER_WORDS = {"portainer": "Portainer", "local": "Docker on this machine", "salad": "SaladCloud"}
GOOD = ("ok", "partial")
FINISHED = ("ok", "partial", "error", "dead")
ELSEWHERE = ""  # the "machine" of workers this panel did not start


def tabs() -> list[tuple]:
    """The section's tab row: (label, url, count, is current)."""
    n_vendors = get_db().scalar(select(func.count()).select_from(Vendor)) or 0
    return [
        ("Workers and vendors", url_for("fleet.index"), None, request.endpoint == "fleet.index"),
        ("Vendor setup", url_for("fleet.vendors"), n_vendors, (request.endpoint or "").startswith("fleet.vendor")),
        ("Storage and backups", url_for("fleet.storage"), None, request.endpoint == "fleet.storage"),
    ]


# ---- what the provider says right now -----------------------------------------------------
# Asking every machine for its facts and every container for its usage takes a second or two
# (Docker samples CPU over a second), so the page is drawn first and this arrives after,
# and what was learned is kept for a short while.

LIVE_TTL_S = 20.0


@dataclass
class Live:
    machines: dict[str, Machine] = field(default_factory=dict)
    containers: dict[str, list[WorkerContainer]] = field(default_factory=dict)  # by node id
    error: str = ""
    took_s: float = 0.0


_live: dict[str, tuple[float, Live]] = {}
_live_lock = threading.Lock()


def live_facts(*, fresh: bool = False) -> Live:
    s = settings()
    key = f"{s.provider}|{s.portainer_url}|{s.database_url}"
    with _live_lock:
        cached = _live.get(key)
        if cached and not fresh and time.monotonic() - cached[0] < LIVE_TTL_S:
            return cached[1]
    out = Live()
    began = time.monotonic()
    try:
        with open_provisioner(s) as provisioner:
            out.machines = {m.name: m for m in provisioner.machines()}
            for c in provisioner.containers():
                out.containers.setdefault(c.node_id, []).append(c)
    except ProvisioningError as exc:
        out.error = str(exc)
    out.took_s = time.monotonic() - began
    with _live_lock:
        _live[key] = (time.monotonic(), out)
    return out


def forget_live() -> None:
    """After anything that changes the workers, so the next look asks again."""
    with _live_lock:
        _live.clear()


# ---- read models --------------------------------------------------------------------------


@dataclass
class WorkerRow:
    name: str
    level: str  # ok | warn | crit | idle
    state: str
    since: str = ""
    cpu: float | None = None
    memory: int | None = None
    memory_limit: int | None = None
    job: Job | None = None


@dataclass
class NodeRow:
    id: str
    row: Node | None  # None for workers this panel did not start
    machine: str
    workers: list[WorkerRow]
    online: int
    wanted: int
    last_result: datetime | None
    op: ProvisionOp | None = None  # work under way on it

    @property
    def gone(self) -> bool:
        return self.row is not None and self.row.status == "gone"

    @property
    def level(self) -> str:
        if self.gone:
            return "idle"
        if self.online >= max(self.wanted, 1):
            return "ok"
        return "warn" if self.online else "crit"


@dataclass
class MachineCard:
    name: str
    facts: Machine | None
    nodes: list[NodeRow]
    bars: list[tuple[int, int]]  # per hour, oldest first: (runs that brought prices, runs that did not)
    runs: int
    last_result: datetime | None

    @property
    def level(self) -> str:
        if self.facts is not None and not self.facts.ok:
            return "crit"
        levels = {n.level for n in self.nodes if not n.gone}
        if not levels:
            return "idle"
        return "crit" if levels == {"crit"} else ("warn" if levels & {"crit", "warn"} else "ok")

    @property
    def online(self) -> int:
        return sum(n.online for n in self.nodes)

    @property
    def peak(self) -> int:
        return max((a + b for a, b in self.bars), default=0)


def _hourly(db, now: datetime) -> dict[str, list[tuple[int, int]]]:
    """Per node, 24 hourly (good, bad) counts of finished runs, oldest first."""
    out: dict[str, list[list[int]]] = {}
    for node, status, at in db.execute(
        select(Job.node_id, Job.status, Job.result_at)
        .where(Job.result_at >= now - timedelta(hours=24), Job.status.in_(FINISHED), Job.node_id.is_not(None))
    ):
        hour = 23 - int((now - as_utc(at)).total_seconds() // 3600)
        if 0 <= hour <= 23:
            out.setdefault(node, [[0, 0] for _ in range(24)])[hour][0 if status in GOOD else 1] += 1
    return {node: [(a, b) for a, b in bars] for node, bars in out.items()}


_STOPPED_WORDS = {"exited": "Stopped", "dead": "Stopped", "created": "Not started", "paused": "Paused"}


def _worker_rows(online: list[workers.Worker], containers: list[WorkerContainer] | None) -> list[WorkerRow]:
    if containers is None:  # only the queue's word: who reported in under this node's name
        return [WorkerRow(w.consumer, "ok", "Online", job=w.job) for w in online]
    by_host = {w.consumer: w for w in online}
    rows = []
    for c in containers:
        w = by_host.pop(c.id[:12], None) if c.id else None
        if c.state == "restarting":
            level, state = "warn", "Restarting"
        elif c.state != "running":
            level, state = "crit", _STOPPED_WORDS.get(c.state, c.state.capitalize() or "Unknown")
        elif w is None:
            level, state = "warn", "Running, not reporting in"
        else:
            level, state = "ok", "Online"
        rows.append(WorkerRow(
            c.name.removeprefix("pricescraping-worker-"), level, state, c.since, c.cpu_percent, c.memory_bytes,
            c.memory_limit, w.job if w else None,
        ))
    # reported in, but matched to no container: the listing is a moment older than the queue's word
    rows += [WorkerRow(w.consumer, "ok", "Online", job=w.job) for w in by_host.values()]
    return rows


def machine_cards(db, live: Live | None = None) -> list[MachineCard]:
    """Machines, the nodes on each, and each node's workers. With ``live`` the provider's
    current facts are folded in; without, only what the database and the queue know."""
    now = datetime.now(timezone.utc)
    online = workers.by_node(workers.online(db, settings()))
    last = workers.last_result_by_node(db)
    hourly = _hourly(db, now)
    ops = {op.node_id: op for op in operations.active(db) if op.node_id}
    cards: dict[str, MachineCard] = {}

    def card(name: str) -> MachineCard:
        if name not in cards:
            cards[name] = MachineCard(name, live.machines.get(name) if live else None, [], [(0, 0)] * 24, 0, None)
        return cards[name]

    def add(node: NodeRow) -> None:
        c = card(node.machine)
        c.nodes.append(node)
        if bars := hourly.get(node.id):
            c.bars = [(a + x, b + y) for (a, b), (x, y) in zip(c.bars, bars, strict=True)]
            c.runs += sum(a + b for a, b in bars)
        if node.last_result and (c.last_result is None or node.last_result > c.last_result):
            c.last_result = node.last_result

    only = next(iter(live.machines), None) if live and len(live.machines) == 1 else None
    for row in db.scalars(select(Node).order_by(Node.id)):
        mine = online.pop(row.id, [])
        containers = live.containers.get(row.id, []) if live and not live.error and row.status != "gone" else None
        machine = (row.meta or {}).get("environment") or (containers[0].machine if containers else None) or only \
            or PROVIDER_WORDS.get(row.provider, row.provider)
        add(NodeRow(row.id, row, machine, _worker_rows(mine, containers), len(mine), row.replicas_desired or 0,
                    last.get(row.id), ops.get(row.id)))
    for name in (live.machines if live else {}):  # machines with nothing on them yet
        card(name)
    for node_id, mine in sorted(online.items()):  # reporting in, but not started from here
        add(NodeRow(node_id or "unnamed", None, ELSEWHERE, _worker_rows(mine, None), len(mine), len(mine), last.get(node_id)))
    return sorted(cards.values(), key=lambda c: (c.name == ELSEWHERE, c.name))


def figures(db, q: dict, cards: list[MachineCard]) -> dict:
    since = datetime.now(timezone.utc) - timedelta(hours=24)
    done = dict(db.execute(
        select(Job.status, func.count()).where(Job.result_at >= since, Job.status.in_(FINISHED)).group_by(Job.status)
    ).all())
    total = sum(done.values())
    avg, slowest = db.execute(
        select(func.avg(Job.duration_ms), func.max(Job.duration_ms)).where(Job.result_at >= since)
    ).one()
    return {
        "online": q["consumers"],
        "wanted": sum(n.wanted for c in cards for n in c.nodes if n.row is not None and not n.gone),
        "runs": total,
        "good_pct": round(100 * sum(done.get(s, 0) for s in GOOD) / total) if total else None,
        "avg_ms": avg, "slowest_ms": slowest,
        "waiting": q["waiting"],
        "oldest_wait": db.scalar(select(func.min(Job.created_at)).where(Job.status == "queued", Job.source != "api")) if q["waiting"] else None,
    }


def vendor_rows(db) -> list[dict]:
    now = datetime.now(timezone.utc)
    rows = {
        v.identifier: {"vendor": v, "today": 0, "today_bad": 0, "blocked": 0, "week": 0, "week_good": 0,
                       "avg_ms": None, "products": 0, "last_good": None}
        for v in db.scalars(select(Vendor).order_by(Vendor.name, Vendor.identifier))
    }
    for vendor, status, n, avg, last in db.execute(
        select(Job.vendor_id, Job.status, func.count(), func.avg(Job.duration_ms), func.max(Job.result_at))
        .where(Job.created_at >= now - timedelta(days=7), Job.status.in_(FINISHED)).group_by(Job.vendor_id, Job.status)
    ):
        if (r := rows.get(vendor)) is None:
            continue
        r["week"] += n
        if status in GOOD:
            r["week_good"] += n
            r["avg_ms"] = max(filter(None, (r["avg_ms"], avg)), default=None)
            r["last_good"] = max(filter(None, (r["last_good"], as_utc(last) if last else None)), default=None)
    for vendor, status, error, n in db.execute(
        select(Job.vendor_id, Job.status, Job.error_type, func.count())
        .where(Job.created_at >= now - timedelta(hours=24), Job.status.in_(FINISHED))
        .group_by(Job.vendor_id, Job.status, Job.error_type)
    ):
        if (r := rows.get(vendor)) is None:
            continue
        r["today"] += n
        if status not in GOOD:
            r["today_bad"] += n
            r["blocked"] += n if error == "ChallengePage" else 0
    for vendor, n in db.execute(
        select(Job.vendor_id, func.count(distinct(Job.query_object_id)))
        .where(Job.created_at >= now - timedelta(days=7)).group_by(Job.vendor_id)
    ):
        if vendor in rows:
            rows[vendor]["products"] = n
    # how each is searched: None for a vendor workers scrape, its API's standing for one the
    # orchestrator asks itself
    asked = pulled.all_facts(db, [r["vendor"] for r in rows.values()])
    for identifier, r in rows.items():
        r["api"] = asked.get(identifier)
    return list(rows.values())


def queue_facts(q: dict) -> dict:
    s = settings()
    out = {"ok": "error" not in q, "error": q.get("error", ""), "ping_ms": None, "stream": s.job_stream,
           "group": s.consumer_group, "waiting": q["waiting"], "running": q["pending"], "gave_up": q["deadletter"]}
    if out["ok"]:
        try:
            began = time.perf_counter()
            build_redis(s).ping()
            out["ping_ms"] = (time.perf_counter() - began) * 1000
        except Exception as exc:  # noqa: BLE001 - any Redis failure reads the same here
            out["ok"], out["error"] = False, str(exc)
    return out


def source_facts(live: Live | None) -> dict:
    """Where workers come from: the provider, whether it answers, what it would start."""
    s = settings()
    return {
        "provider": s.provider, "name": PROVIDER_WORDS.get(s.provider, s.provider), "image": s.worker_image,
        "autoscale": s.autoscale_enabled, "min": s.autoscale_min_replicas, "max": s.autoscale_max_replicas,
        "per": s.autoscale_per_replica_target,
        "asked": live is not None, "error": live.error if live else "", "took_s": live.took_s if live else None,
        "machines": len(live.machines) if live else 0,
        "unreachable": [m.name for m in live.machines.values() if not m.ok] if live else [],
    }


def storage_facts(db) -> dict:
    s = settings()
    info = dbadmin.db_info(s)
    return {
        "dialect": info["dialect"], "size": info["size_bytes"],
        "points": db.scalar(select(func.count()).select_from(ListingPricePoint)) or 0,
        "runs": db.scalar(select(func.count()).select_from(Job)) or 0,
        "retention_days": s.retention_days,
        "last_backup": max((b.created_at for b in dbadmin.list_backups(s)), default=None),
        "can_backup": dbadmin.sqlite_path(s) is not None,
    }


# ---- pages --------------------------------------------------------------------------------


def _overview(live: Live | None) -> dict:
    db = get_db()
    cards = machine_cards(db, live)
    return {"cards": cards, "fig": figures(db, queue_stats(), cards), "live": live, "source": source_facts(live),
            "can_update": settings().provider in ("portainer", "local")}


@bp.get("/fleet")
def index():
    db = get_db()
    return render(
        "panel/fleet/index.html", section="fleet", tabs=tabs(), **_overview(None),
        vendors=vendor_rows(db), queue=queue_facts(queue_stats()), storage=storage_facts(db),
        ops=operations.recent(db, 5), active=operations.active(db),
    )


def _learn_unknown(facts: Live) -> None:
    """Record workers the provider reports that this database has not heard of: started by
    another orchestrator, or before this database existed. Without it they would run on the
    machines and be missing from the list until the periodic check."""
    if facts.error or not facts.containers:
        return
    db = get_db()
    known = set(db.scalars(select(Node.id).where(Node.status != "gone")))
    busy = {op.node_id for op in operations.active(db)}  # being added: recorded when that ends
    if not set(facts.containers) - known - busy:
        return
    try:
        with open_provisioner(settings()) as provisioner:
            sync_nodes(db, provisioner.list_nodes(), provisioner.provider)
        db.commit()
    except ProvisioningError:
        db.rollback()


@bp.get("/fleet/live")
def live():
    """The parts of the overview that need the provider's answer, for the page to swap in."""
    if not asked_by_page():
        return redirect(url_for("fleet.index"))
    facts = live_facts(fresh="fresh" in request.args)
    _learn_unknown(facts)
    return render_template("panel/fleet/_live.html", **_overview(facts))


# ---- actions on workers -------------------------------------------------------------------


def _with_provisioner(work, done: str):
    """Run ``work(provisioner)``, say ``done`` or what went wrong, and go back to Fleet.
    ``{result}`` in ``done`` is replaced by what ``work`` returns."""
    try:
        with open_provisioner(settings()) as provisioner:
            result = work(provisioner)
    except ProvisioningError as exc:
        flash(str(exc), "error")
    else:
        forget_live()
        flash(done.replace("{result}", str(result)), "ok")
    return back(url_for("fleet.index"))


@bp.post("/fleet/workers/<node_id>/scale")
def scale(node_id: str):
    wanted = request.form.get("replicas", type=int)
    if wanted is None or wanted < 0:
        flash("Give the number of workers as a whole number", "error")
        return back(url_for("fleet.index"))

    def work(provisioner):
        info = provisioner.scale(node_id, wanted)
        save_node(get_db(), info)
        get_db().commit()
        return f"{fmt.count(info.replicas_desired, 'worker')}, {info.replicas_running} running"

    return _with_provisioner(work, f"{node_id} now has {{result}}")


@bp.post("/fleet/workers/<node_id>/restart")
def restart(node_id: str):
    return _with_provisioner(lambda p: fmt.count(p.restart(node_id), "worker"), f"Restarted {{result}} of {node_id}")


@bp.post("/fleet/workers/<node_id>/remove")
def remove(node_id: str):
    db = get_db()
    row = db.get(Node, node_id)

    def work(provisioner):
        # a node whose containers are already gone only needs its record removed
        if row is None or row.status != "gone":
            provisioner.delete_node(node_id)
        if row is not None:
            db.delete(row)
            db.commit()

    return _with_provisioner(work, f"{node_id} is removed and its workers are stopped")


@bp.post("/fleet/refresh")
def refresh():
    """Ask the provider what exists right now, instead of waiting for the periodic check."""
    def work(provisioner):
        db = get_db()
        sync_nodes(db, provisioner.list_nodes(), provisioner.provider)
        db.commit()

    return _with_provisioner(work, "Checked: the list matches what is running now")


@bp.post("/fleet/vendors/<identifier>/toggle")
def toggle_vendor(identifier: str):
    db = get_db()
    vendor = db.get(Vendor, identifier)
    if vendor is None:
        flash("That vendor no longer exists", "error")
    else:
        vendor.enabled = not vendor.enabled
        db.commit()
        name = vendor.name or identifier
        flash(f"{name} is on again" if vendor.enabled
              else f"{name} is paused. Its schedules are skipped until you turn it back on", "ok")
    return back(url_for("fleet.index"))


from orchestrator.panel import (  # noqa: E402, F401 - they add routes to bp
    fleet_provision,
    fleet_storage,
    fleet_vendors,
)
