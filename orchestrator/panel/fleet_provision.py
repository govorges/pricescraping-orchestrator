"""Fleet: adding workers and updating their image, with progress.

The work itself is ``orchestrator.provisioning.operations``; this module starts operations
from forms and turns an operation's record into what the progress page shows.
"""

from __future__ import annotations

from datetime import datetime, timezone

from flask import abort, flash, redirect, render_template, request, url_for

from orchestrator import get_db
from orchestrator.models import Node, ProvisionOp
from orchestrator.panel import fmt
from orchestrator.panel.fleet import PROVIDER_WORDS, bp, forget_live, live_facts
from orchestrator.panel.shell import asked_by_page, back, render, settings
from orchestrator.provisioning import NodeSpec, ProvisioningError, operations
from orchestrator.provisioning.sync import open_provisioner
from orchestrator.settings import mask_url_password
from orchestrator.timeutil import as_utc

# ---- wording an operation -----------------------------------------------------------------

STEP_WORDS = {
    "check": "Ask the machine",
    "pull": "Pull the image",
    "create": "Create the containers",
    "start": "Start the containers",
    "replace": "Replace the containers",
    "report": "Wait for the workers to report in",
}
STEP_DOING = {
    "check": "Asking the machine",
    "pull": "Pulling the image",
    "create": "Creating the containers",
    "start": "Starting the containers",
    "replace": "Replacing the containers",
    "report": "Waiting for the workers to report in",
}
STATE_WORDS = {
    "waiting": "not started", "running": "under way", "done": "done", "skipped": "not needed",
    "failed": "failed", "canceled": "stopped", "warn": "gave up waiting",
}
STATE_MARKS = {"waiting": "", "running": "…", "done": "✓", "skipped": "–", "failed": "!", "canceled": "×", "warn": "!"}
LAYER_WORDS = {
    "waiting": "Waiting", "downloading": "Downloading", "downloaded": "Downloaded, waiting to unpack",
    "extracting": "Unpacking", "ready": "Ready",
}


def _when(stamp: str | None) -> datetime | None:
    return datetime.fromisoformat(stamp) if stamp else None


def _pull_view(pull: dict, running: bool) -> dict | None:
    if not pull or not pull.get("layers"):
        return None
    layers = []
    for layer in pull["layers"]:
        state, total = layer["state"], layer["total"]
        if state == "ready":
            pct = 100
        elif state in ("downloading", "extracting") and total:
            pct = min(round(100 * layer["current"] / total), 100)
        else:
            pct = 100 if state == "downloaded" else 0
        layers.append({
            "id": layer["id"], "pct": pct, "size": total,
            "state": "Already on the machine" if layer.get("present") else LAYER_WORDS.get(state, state),
        })
    return {
        "layers": layers, "ready": pull["ready"], "count": pull["count"], "bytes_done": pull["bytes_done"],
        "bytes_known": pull["bytes_known"], "all_sized": pull["all_sized"],
        "speed": pull.get("speed") if running else None,
        "seconds_left": pull.get("seconds_left") if running else None,
        "status": pull.get("status", ""), "lines": pull.get("lines", []),
    }


def describe(op: ProvisionOp) -> dict:
    """An operation's record, ready to show: a headline, each step in words, pull figures."""
    now = datetime.now(timezone.utc)
    spec = op.spec or {}
    replicas = spec.get("replicas") or 1
    steps, current = [], None
    for s in op.steps or []:
        started, ended = _when(s.get("started")), _when(s.get("ended"))
        took = ((ended or now) - started).total_seconds() if started and s["state"] != "waiting" else None
        step = {
            "key": s["key"], "title": STEP_WORDS.get(s["key"], s["key"]), "state": s["state"],
            "word": STATE_WORDS.get(s["state"], s["state"]), "mark": STATE_MARKS.get(s["state"], ""),
            "detail": s.get("detail") or "", "took": took, "pull": None, "fill": 0,
        }
        if s["key"] == "pull" and s["state"] != "skipped":
            step["pull"] = _pull_view(op.pull or {}, s["state"] == "running")
        if s["state"] in ("done", "warn", "failed", "canceled"):
            step["fill"] = 100
        elif s["state"] == "running":
            pull = step["pull"]
            step["fill"] = max(round(100 * pull["bytes_done"] / pull["bytes_known"]), 4) if pull and pull["bytes_known"] else 12
            current = step
        if s["state"] in ("failed", "canceled", "warn"):
            current = step
        steps.append(step)
    shown = [s for s in steps if s["state"] != "skipped" or s["detail"]]

    what = f"{fmt.count(replicas, 'worker')}" if op.kind == "add" else f"the image of {op.node_id}"
    if op.status == "running":
        if op.cancel_requested:
            headline = "Stopping"
        elif current is None:
            headline = "Starting"
        elif current["key"] == "pull" and current["pull"]:
            headline = f"Pulling the image: {current['pull']['ready']} of {current['pull']['count']} layers ready"
        else:
            headline = STEP_DOING.get(current["key"], current["title"]) + (f": {current['detail']}" if current["detail"] else "")
    else:
        headline = {
            "done": "Done" if op.kind == "update" else ("The worker is online and taking runs" if replicas == 1
                                                       else f"All {replicas} workers are online and taking runs"),
            "unconfirmed": "Started, but not heard from",
            "failed": f"Failed while {STEP_DOING.get(current['key'], 'starting').lower()}" if current else "Failed before it began",
            "canceled": "Stopped",
            "interrupted": "Interrupted",
        }.get(op.status, op.status)
    began = as_utc(op.created_at)
    ended = as_utc(op.finished_at) if op.finished_at else None
    return {
        "op": op, "running": op.status == "running", "status": op.status, "kind": op.kind, "what": what,
        "title": (f"Adding {what}" if op.kind == "add" else f"Updating {what}") if op.status == "running"
        else (f"Add {what}" if op.kind == "add" else f"Update {what}"),
        "headline": headline, "steps": shown, "elapsed": ((ended or now) - began).total_seconds(),
        "began": began, "ended": ended, "spec": spec, "replicas": replicas,
        "level": {"done": "ok", "running": "idle", "unconfirmed": "warn", "canceled": "idle"}.get(op.status, "crit"),
        "lines": (op.pull or {}).get("lines", []), "log": op.log or [],
        "provider": PROVIDER_WORDS.get(op.provider, op.provider),
    }


def summary(op: ProvisionOp) -> dict:
    """One line about an operation, for lists."""
    view = describe(op)
    return {"id": op.id, "title": view["title"], "headline": view["headline"], "level": view["level"],
            "node": op.node_id, "at": view["ended"] or view["began"], "running": view["running"]}


bp.add_app_template_global(summary, "provision_summary")


# ---- the form -----------------------------------------------------------------------------


def _machines_for_form() -> tuple[list[dict], str]:
    """(machines to choose from, why they could not be listed)."""
    s = settings()
    try:
        with open_provisioner(s) as provisioner:
            names = provisioner.targets()
    except ProvisioningError as exc:
        return [], str(exc)
    live = live_facts()
    out = []
    for name in names:
        m = live.machines.get(name)
        workers = sum(len(cs) for cs in live.containers.values() if cs and cs[0].machine == name)
        out.append({"name": name, "facts": m, "workers": workers})
    return out, ""


def _worker_env() -> dict[str, str]:
    env = settings().worker_base_env()
    env["ORCHESTRATOR_TOKEN"] = "••••••"
    env["REDIS_URL"] = mask_url_password(env["REDIS_URL"])
    return env


@bp.get("/fleet/workers/new")
def new_worker():
    s = settings()
    machines, problem = _machines_for_form()
    target = request.args.get("target") or (machines[0]["name"] if machines else "")
    return render(
        "panel/fleet/new_worker.html", section="fleet", machines=machines, problem=problem, target=target,
        image=request.args.get("image") or s.worker_image, provider=s.provider,
        provider_name=PROVIDER_WORDS.get(s.provider, s.provider), worker_env=_worker_env(),
        check=_check(target, request.args.get("image") or s.worker_image) if not problem else None,
    )


def _check(target: str, image: str) -> dict:
    """What is known before starting: does the machine answer, does it have the image."""
    out = {"target": target, "image": image, "machine": None, "state": None, "error": "", "workers": 0}
    if not image:
        return out
    try:
        with open_provisioner(settings()) as provisioner:
            out["state"] = provisioner.image_state(image, target or None)
    except ProvisioningError as exc:
        out["error"] = str(exc)
        return out
    live = live_facts()
    out["machine"] = live.machines.get(target) or (next(iter(live.machines.values()), None) if not target else None)
    out["workers"] = sum(len(cs) for cs in live.containers.values() if cs and cs[0].machine == target)
    return out


@bp.get("/fleet/workers/check")
def check_worker():
    """The 'before it starts' box of the form, redrawn when the machine or image changes."""
    return render_template("panel/fleet/_check.html", check=_check(request.args.get("target", ""), request.args.get("image", "").strip()))


@bp.post("/fleet/workers/new")
def add_worker():
    s = settings()
    form = request.form
    replicas = form.get("replicas", type=int)
    memory_gb = form.get("memory_gb", type=float)
    spec = NodeSpec(
        image=(form.get("image") or "").strip() or s.worker_image,
        replicas=1 if replicas is None else replicas,
        name=(form.get("name") or "").strip() or None,
        cpu=form.get("cpu", type=int) or None,
        memory_mb=round(memory_gb * 1024) if memory_gb else None,
        gpu_class=(form.get("gpu_class") or "").strip() or None,
        target=form.get("target") or None,
        refresh_image=form.get("refresh_image") == "on",
    )
    if spec.replicas < 1:
        flash("Add at least one worker", "error")
        return redirect(url_for("fleet.new_worker"), 303)
    try:
        op = operations.start(get_db(), s, "add", spec)
    except ProvisioningError as exc:
        flash(str(exc), "error")
        return redirect(url_for("fleet.new_worker", target=spec.target, image=spec.image), 303)
    return redirect(url_for("fleet.provision", op_id=op.id), 303)


@bp.post("/fleet/workers/<node_id>/update")
def update_worker(node_id: str):
    """Pull the node's image again and replace its workers if it changed."""
    db = get_db()
    row = db.get(Node, node_id)
    image = (request.form.get("image") or "").strip() or (row.image if row else "")
    try:
        op = operations.start(db, settings(), "update", NodeSpec(image=image, replicas=row.replicas_desired if row else 1), node_id=node_id)
    except ProvisioningError as exc:
        flash(str(exc), "error")
        return back(url_for("fleet.index"))
    return redirect(url_for("fleet.provision", op_id=op.id), 303)


# ---- following an operation ---------------------------------------------------------------


def _op_or_404(op_id: str) -> ProvisionOp:
    db = get_db()
    op = operations.get(db, op_id)
    if op is None:
        abort(404)
    db.commit()  # it may just have been marked interrupted
    return op


@bp.get("/fleet/provision/<op_id>")
def provision(op_id: str):
    op = _op_or_404(op_id)
    if op.status != "running":
        forget_live()
    return render("panel/fleet/provision.html", section="fleet", view=describe(op))


@bp.get("/fleet/provision/<op_id>/progress")
def provision_progress(op_id: str):
    """The moving part of the page; it asks for itself again while the work is under way."""
    if not asked_by_page():
        return redirect(url_for("fleet.provision", op_id=op_id))
    return render_template("panel/fleet/_progress.html", view=describe(_op_or_404(op_id)))


@bp.post("/fleet/provision/<op_id>/stop")
def provision_stop(op_id: str):
    op = _op_or_404(op_id)
    operations.cancel(get_db(), op)
    return redirect(url_for("fleet.provision", op_id=op.id), 303)


@bp.post("/fleet/provision/<op_id>/again")
def provision_again(op_id: str):
    op = _op_or_404(op_id)
    try:
        new = operations.again(get_db(), settings(), op)
    except ProvisioningError as exc:
        flash(str(exc), "error")
        return redirect(url_for("fleet.provision", op_id=op.id), 303)
    return redirect(url_for("fleet.provision", op_id=new.id), 303)
