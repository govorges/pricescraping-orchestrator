"""APScheduler loop: cron ticks that enqueue jobs + a periodic reconcile pass.

Run exactly one scheduler process (``python -m orchestrator --scheduler``). It
uses its own SQLAlchemy sessions (:func:`orchestrator.db.session_scope`), never a
Flask request session.
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone

import redis
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.base import BaseTrigger
from croniter import croniter
from sqlalchemy import select
from sqlalchemy.orm import Session

from orchestrator import alerts
from orchestrator.autoscale import desired_replicas, spread
from orchestrator.db import session_scope
from orchestrator.dbadmin import purge_old
from orchestrator.logging import get_logger
from orchestrator.models import CategorySchedule, Schedule, Vendor
from orchestrator.provisioning import NodeInfo, Provisioner, ProvisioningError
from orchestrator.provisioning.sync import open_provisioner, sync_nodes
from orchestrator.queue import stream_stats
from orchestrator.runs import enqueue_run, has_open_run, out_of_calls, reconcile_runs
from orchestrator.settings import Settings, get_settings

log = get_logger("orchestrator.scheduler")

_scheduler: BackgroundScheduler | None = None
_settings: Settings | None = None
_lock = threading.Lock()

_RECONCILE_ID = "reconcile"
_RETENTION_ID = "retention"
_PULL_ID = "api-runs"
# ids of the cron jobs that belong to schedules; every other job is the scheduler's own
_SCHEDULE_PREFIXES = ("schedule:", "catschedule:")


class CrontabTrigger(BaseTrigger):
    """Fires when croniter says so, which is also what the panel previews. APScheduler's own
    ``CronTrigger.from_crontab`` counts weekdays from Monday, so ``0 9 * * 1`` would run on
    Tuesdays; it also rejects some expressions croniter accepts."""

    def __init__(self, expr: str) -> None:
        self.expr = expr

    def get_next_fire_time(self, previous_fire_time: datetime | None, now: datetime) -> datetime:
        return croniter(self.expr, previous_fire_time or now).get_next(datetime)

    def __str__(self) -> str:
        return f"crontab[{self.expr}]"


def _job_id_for(schedule_id: int) -> str:
    return f"schedule:{schedule_id}"


def _job_id_for_category(category_schedule_id: int) -> str:
    return f"catschedule:{category_schedule_id}"


# ---- firing a schedule: shared by the cron tick and "run now" ----


def enqueue_for_schedule(db: Session, schedule: Schedule, *, scheduled_by: str) -> tuple[str, str]:
    """Enqueue one run for ``schedule``. The caller commits."""
    job = enqueue_run(
        db, schedule.vendor, schedule.query_object, options=schedule.options,
        scheduled_by=scheduled_by, schedule_id=schedule.id, settings=_settings,
    )
    schedule.last_run_at = datetime.now(timezone.utc)
    _set_next_run(schedule)
    return job.job_id, job.msg_id


def _set_next_run(schedule: Schedule | CategorySchedule) -> None:
    if croniter.is_valid(schedule.cron):
        schedule.next_run_at = croniter(schedule.cron, datetime.now(timezone.utc)).get_next(datetime)


def _run_schedule(schedule_id: int) -> None:
    try:
        with session_scope() as db:
            schedule = db.get(Schedule, schedule_id)
            if schedule is None or not schedule.enabled:
                return
            if not schedule.vendor.enabled:
                log.info("schedule %s skipped: vendor %s is disabled", schedule_id, schedule.vendor_id)
                return
            if out_of_calls(db, schedule.vendor):
                # a run would only fail; Today says the day is used up, once
                log.info("schedule %s skipped: %s has no API calls left today", schedule_id, schedule.vendor_id)
                _set_next_run(schedule)
                return
            if has_open_run(db, schedule.vendor_id, schedule.query_object_id):
                # with no workers up, every tick would otherwise add to a pile of stale scrapes
                log.warning("schedule %s skipped: its previous run is still open", schedule_id)
                _set_next_run(schedule)
                return
            job_id, msg_id = enqueue_for_schedule(db, schedule, scheduled_by="scheduler:cron")
            log.info("schedule %s enqueued job %s (%s)", schedule_id, job_id, msg_id)
    except Exception:
        log.exception("schedule %s tick failed", schedule_id)


def enqueue_for_category_schedule(
    db: Session, cs: CategorySchedule, *, scheduled_by: str, skip_open: bool = False
) -> list[tuple[str, str]]:
    """Fan out one run per (vendor, query object) pair for a category schedule, leaving out
    pairs that still have a run open when ``skip_open``. The caller commits."""
    vendors = (
        [cs.vendor] if cs.vendor_id
        else db.scalars(select(Vendor).where(Vendor.enabled.is_(True))).all()
    )
    out: list[tuple[str, str]] = []
    for vendor in vendors:
        if skip_open and out_of_calls(db, vendor):
            continue  # a schedule's tick; asked for by hand, the runs are started and say why they fail
        for query in cs.category.queries:
            if skip_open and has_open_run(db, vendor.identifier, query.id):
                continue
            job = enqueue_run(
                db, vendor, query, options=cs.options, scheduled_by=scheduled_by,
                category_schedule_id=cs.id, settings=_settings,
            )
            out.append((job.job_id, job.msg_id))
    if out:
        cs.last_run_at = datetime.now(timezone.utc)
    _set_next_run(cs)
    return out


def _run_category_schedule(category_schedule_id: int) -> None:
    try:
        with session_scope() as db:
            cs = db.get(CategorySchedule, category_schedule_id)
            if cs is None or not cs.enabled:
                return
            if cs.vendor and not cs.vendor.enabled:
                log.info("category schedule %s skipped: vendor %s is disabled", cs.id, cs.vendor_id)
                return
            jobs = enqueue_for_category_schedule(db, cs, scheduled_by="scheduler:cron", skip_open=True)
            log.info("category schedule %s enqueued %d job(s)", category_schedule_id, len(jobs))
    except Exception:
        log.exception("category schedule %s tick failed", category_schedule_id)


# ---- reconcile pass ----


def _reconcile() -> None:
    settings = _settings or get_settings()
    try:
        _reconcile_open_runs(settings)
    except redis.RedisError as exc:
        log.warning("open runs not reconciled, Redis is unavailable: %s", exc)
    except Exception:
        log.exception("run reconcile failed")
    try:
        _reconcile_nodes(settings)
    except Exception:
        log.exception("node reconcile failed")


def _reconcile_open_runs(settings: Settings) -> None:
    with session_scope() as db:
        died = reconcile_runs(db, settings=settings)
        event = alerts.dead_runs_event(died, settings) if died else None
    if event:
        alerts.send([event], settings)


def _reconcile_nodes(settings: Settings) -> None:
    try:
        with open_provisioner(settings) as provisioner:
            nodes = provisioner.list_nodes()
            with session_scope() as db:
                sync_nodes(db, nodes, settings.provider)
            if settings.autoscale_enabled:
                _autoscale(settings, provisioner, nodes)
    except ProvisioningError as exc:
        log.debug("nodes not reconciled: %s", exc)


def _autoscale(settings: Settings, provisioner: Provisioner, nodes: list[NodeInfo]) -> None:
    stats = stream_stats(settings=settings)
    want = desired_replicas(
        stats["waiting"],
        stats["pending"],
        per_replica_target=settings.autoscale_per_replica_target,
        min_replicas=settings.autoscale_min_replicas,
        max_replicas=settings.autoscale_max_replicas,
    )
    if not nodes:
        log.info("autoscale: want %d replicas but no node exists to scale", want)
        return
    for node, share in zip(nodes, spread(want, len(nodes)), strict=True):
        share = max(share, provisioner.min_replicas)
        if node.replicas_desired == share:
            continue
        log.info("autoscale: node %s %d -> %d replicas", node.id, node.replicas_desired, share)
        try:
            provisioner.scale(node.id, share)
        except ProvisioningError as exc:  # one bad machine must not stop the others
            log.warning("autoscale: could not scale %s: %s", node.id, exc)


def _run_api_runs() -> None:
    """Carry out the runs of API vendors that are waiting (see orchestrator.pull.runner)."""
    from orchestrator.pull import runner

    try:
        runner.run_waiting(_settings or get_settings())
    except Exception:
        log.exception("API runs could not be carried out")


def _purge_expired() -> None:
    settings = _settings or get_settings()
    try:
        with session_scope() as db:
            log.info("retention: %s", purge_old(db, older_than_days=settings.retention_days))
    except Exception:
        log.exception("retention purge failed")


# ---- lifecycle ----


def start_scheduler(settings: Settings | None = None) -> BackgroundScheduler:
    global _scheduler, _settings
    with _lock:
        if _scheduler is not None:
            return _scheduler
        _settings = settings or get_settings()
        sched = BackgroundScheduler(timezone="UTC")
        sched.add_job(
            _reconcile,
            "interval",
            seconds=max(_settings.reconcile_interval_s, 5),
            id=_RECONCILE_ID,
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now(timezone.utc),
        )
        if _settings.retention_days:
            sched.add_job(_purge_expired, "cron", hour=4, minute=17, id=_RETENTION_ID, coalesce=True)
        from orchestrator.pull import runner

        runner.recover()
        sched.add_job(
            _run_api_runs, "interval", seconds=_settings.api_poll_interval_s, id=_PULL_ID,
            max_instances=1, coalesce=True, next_run_time=datetime.now(timezone.utc),
        )
        sched.start()
        _scheduler = sched
        reload_jobs()
        return sched


def get_scheduler() -> BackgroundScheduler | None:
    return _scheduler


def reload_jobs() -> None:
    """Sync live cron jobs to the enabled ``Schedule`` / ``CategorySchedule`` rows.
    No-op if not started."""
    if _scheduler is None:
        return
    now = datetime.now(timezone.utc)
    with session_scope() as db:
        schedules = db.scalars(select(Schedule)).all()
        cat_schedules = db.scalars(select(CategorySchedule)).all()
        wanted: dict[str, tuple] = {}
        for s in schedules:
            if s.enabled and croniter.is_valid(s.cron):
                wanted[_job_id_for(s.id)] = (_run_schedule, s.id, s.cron)
                s.next_run_at = croniter(s.cron, now).get_next(datetime)
            else:
                s.next_run_at = None
        for cs in cat_schedules:
            if cs.enabled and croniter.is_valid(cs.cron):
                wanted[_job_id_for_category(cs.id)] = (_run_category_schedule, cs.id, cs.cron)
                cs.next_run_at = croniter(cs.cron, now).get_next(datetime)
            else:
                cs.next_run_at = None

    # Only the schedules' own cron jobs are synced. Anything else on the scheduler (the
    # reconcile pass, retention, API runs, Claude's review timer) is not a schedule and
    # must survive a reload.
    existing = {j.id for j in _scheduler.get_jobs() if j.id.startswith(_SCHEDULE_PREFIXES)}

    for job_id in existing - set(wanted):
        _scheduler.remove_job(job_id)

    for job_id, (fn, sid, cron) in wanted.items():
        trigger = CrontabTrigger(cron)
        if job_id in existing:
            _scheduler.reschedule_job(job_id, trigger=trigger)
        else:
            _scheduler.add_job(
                fn,
                trigger=trigger,
                id=job_id,
                args=[sid],
                max_instances=1,
                coalesce=True,
                misfire_grace_time=300,  # the default drops a tick that is one second late
            )
    log.info("scheduler synced: %d cron job(s)", len(wanted))


def shutdown() -> None:
    global _scheduler
    with _lock:
        if _scheduler is not None:
            _scheduler.shutdown(wait=False)
            _scheduler = None
