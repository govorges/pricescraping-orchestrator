"""Which workers are online, where they run and what each is doing right now.

Read from the queue (who announced themselves, who holds which run) and joined to the stored
runs. Today, Activity and Fleet all show this, always from here.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from orchestrator import queue
from orchestrator.models import Job
from orchestrator.settings import Settings
from orchestrator.timeutil import as_utc


@dataclass
class Worker:
    consumer: str  # its name on the queue
    node: str  # the node it reported, "" if it didn't say
    job: Job | None  # the run it holds, if any


def online(db: Session, settings: Settings) -> list[Worker]:
    """Workers heard from lately, each with the run it is busy with. Empty when the queue
    can't be reached."""
    try:
        who = queue.online_workers(settings=settings)
        held = {e["consumer"]: job_id for job_id, e in queue.stream_jobs(settings=settings).items() if e["consumer"]}
    except Exception:  # noqa: BLE001 - Redis is down; the header already says so
        return []
    jobs = {j.job_id: j for j in db.scalars(select(Job).where(Job.job_id.in_(list(held.values()))))} if held else {}
    return [Worker(consumer, node, jobs.get(held.get(consumer, ""))) for consumer, node in sorted(who.items())]


def by_node(workers: list[Worker]) -> dict[str, list[Worker]]:
    out: dict[str, list[Worker]] = {}
    for w in workers:
        out.setdefault(w.node, []).append(w)
    return out


def last_result_by_node(db: Session) -> dict[str, datetime]:
    """When each node last reported a result."""
    return {node: as_utc(at) for node, at in db.execute(
        select(Job.node_id, func.max(Job.result_at)).where(Job.node_id.is_not(None)).group_by(Job.node_id)
    ) if at}
