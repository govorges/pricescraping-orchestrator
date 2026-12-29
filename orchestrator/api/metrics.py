"""``GET /metrics`` in the Prometheus text format."""

from __future__ import annotations

from datetime import datetime, timezone

from flask import Blueprint, Response, current_app
from sqlalchemy import func, select

from orchestrator import get_db
from orchestrator.models import Anomaly, Job, Node
from orchestrator.queue import stream_stats
from orchestrator.timeutil import as_utc

bp = Blueprint("metrics", __name__)

_STATUSES = ("queued", "running", "ok", "partial", "error", "dead", "canceled")


def _escape(value: str) -> str:
    return value.replace("\\", r"\\").replace('"', r"\"").replace("\n", r"\n")


@bp.get("/metrics")
def metrics():
    db = get_db()
    out: list[str] = []

    def gauge(name: str, help_text: str, samples: list[tuple[dict[str, str], float]]) -> None:
        out.append(f"# HELP {name} {help_text}")
        out.append(f"# TYPE {name} gauge")
        for labels, value in samples:
            inner = ",".join(f'{k}="{_escape(v)}"' for k, v in labels.items())
            out.append(f"{name}{{{inner}}} {value}" if inner else f"{name} {value}")

    try:
        q = stream_stats(settings=current_app.config["SETTINGS"])
        up = 1
    except Exception:  # noqa: BLE001 - "Redis is down" is itself a metric
        q, up = {}, 0
    gauge("orchestrator_redis_up", "1 when Redis answers", [({}, up)])
    if up:
        gauge("orchestrator_queue_waiting", "Jobs no worker has picked up yet", [({}, q["waiting"])])
        gauge("orchestrator_queue_running", "Jobs held by a worker", [({}, q["pending"])])
        gauge("orchestrator_queue_consumers", "Workers heard from in the last two minutes", [({}, q["consumers"])])
        gauge("orchestrator_deadletter", "Entries in the dead-letter stream", [({}, q["deadletter"])])

    counts = dict(db.execute(select(Job.status, func.count()).group_by(Job.status)).all())
    gauge("orchestrator_runs", "Stored runs by status", [({"status": s}, counts.get(s, 0)) for s in _STATUSES])

    now = datetime.now(timezone.utc)
    latest = db.execute(
        select(Job.vendor_id, func.max(Job.result_at)).where(Job.status.in_(("ok", "partial"))).group_by(Job.vendor_id)
    ).all()
    gauge("orchestrator_last_success_age_seconds", "Time since a vendor last returned usable data",
          [({"vendor": v}, round((now - as_utc(at)).total_seconds())) for v, at in latest if at])

    nodes = db.scalars(select(Node).order_by(Node.id)).all()
    gauge("orchestrator_node_replicas_running", "Running worker replicas", [({"node": n.id}, n.replicas_running) for n in nodes])
    gauge("orchestrator_node_replicas_desired", "Wanted worker replicas", [({"node": n.id}, n.replicas_desired) for n in nodes])

    open_anomalies = db.execute(
        select(Anomaly.kind, func.count()).where(Anomaly.status == "open").group_by(Anomaly.kind)
    ).all()
    gauge("orchestrator_anomalies_open", "Anomalies waiting for review", [({"kind": k}, n) for k, n in open_anomalies])
    return Response("\n".join(out) + "\n", mimetype="text/plain; version=0.0.4")
