"""Keeping run rows and the queue in step: running / lost / dead runs, cancel, purge, retry."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from orchestrator import scheduler
from orchestrator.db import session_scope
from orchestrator.models import Category, CategorySchedule, Job, QueryObject, Schedule, Vendor
from orchestrator.queue import stream_stats
from orchestrator.runs import enqueue_run, reconcile_runs

CONFIG = {"url": {"start": "https://v.test/?q="}, "selectors": {"listings": "li"}}


@pytest.fixture
def catalog(settings, fake_redis, monkeypatch):
    monkeypatch.setattr(scheduler, "_settings", settings)
    with session_scope() as db:
        db.add_all([
            Vendor(identifier="v", config=CONFIG),
            Category(id="c"),
            QueryObject(id="q1", content="gpu", category_id="c"),
            QueryObject(id="q2", content="cpu", category_id="c"),
        ])
        db.flush()
        db.add(Schedule(id=1, vendor_id="v", query_object_id="q1", cron="0 * * * *", options={"max_pages": 2}))
        db.add(CategorySchedule(id=1, category_id="c", cron="0 * * * *"))
    return fake_redis


def _start(age_minutes: int = 0) -> str:
    with session_scope() as db:
        job = enqueue_run(db, db.get(Vendor, "v"), db.get(QueryObject, "q1"), scheduled_by="t", schedule_id=1)
        job.created_at = datetime.now(timezone.utc) - timedelta(minutes=age_minutes)
        return job.job_id


def _claim(r, n: int = 1) -> list[str]:
    _, entries = r.xreadgroup("workers", "w1", {"scrape.jobs": ">"}, count=n)[0]
    return [mid for mid, _ in entries]


def _reconcile() -> list[str]:
    with session_scope() as db:
        return [j.job_id for j in reconcile_runs(db)]


def _job(job_id: str) -> Job:
    with session_scope() as db:
        return db.get(Job, job_id)


def test_claimed_run_shows_as_running(catalog):
    job_id = _start()
    assert _reconcile() == [] and _job(job_id).status == "queued"
    _claim(catalog)
    _reconcile()
    assert _job(job_id).status == "running"


def test_reclaimed_run_is_followed_to_its_new_message(client, catalog):
    """A worker re-adds a stalled job under a new id; cancelling must still find it."""
    job_id = _start()
    [old] = _claim(catalog)
    payload = json.loads(catalog.xrange("scrape.jobs")[0][1]["payload"]) | {"attempt": 2}
    new = catalog.xadd("scrape.jobs", {"payload": json.dumps(payload)})
    catalog.xack("scrape.jobs", "workers", old)
    catalog.xdel("scrape.jobs", old)

    r = client.post(f"/api/v1/jobs/{job_id}/cancel")  # the row still has the old message id
    assert r.get_json()["removed_from_stream"] == 1
    assert catalog.xlen("scrape.jobs") == 0
    assert new != old


def test_reconcile_records_the_new_attempt(catalog):
    job_id = _start()
    [old] = _claim(catalog)
    payload = json.loads(catalog.xrange("scrape.jobs")[0][1]["payload"]) | {"attempt": 2}
    catalog.xack("scrape.jobs", "workers", old)
    catalog.xdel("scrape.jobs", old)
    new = catalog.xadd("scrape.jobs", {"payload": json.dumps(payload)})
    _reconcile()
    job = _job(job_id)
    assert (job.msg_id, job.attempt, job.status) == (new, 2, "queued")


def test_run_that_vanished_from_the_queue_is_declared_lost(catalog):
    recent, old = _start(), _start(age_minutes=30)
    catalog.xtrim("scrape.jobs", maxlen=0, approximate=False)
    assert _reconcile() == [old]
    assert _job(old).status == "dead" and _job(old).error_type == "LostMessage"
    assert _job(recent).status == "queued"  # too young to be sure


def test_old_run_still_waiting_is_not_lost(catalog):
    job_id = _start(age_minutes=600)
    assert _reconcile() == []
    assert _job(job_id).status == "queued"


def _dead_letter(r, job_id: str) -> str:
    mid, fields = next((m, f) for m, f in r.xrange("scrape.jobs") if job_id in f["payload"])
    r.xdel("scrape.jobs", mid)
    return r.xadd("scrape.jobs.deadletter", {"payload": fields["payload"], "reason": "max_attempts_exceeded"})


def test_dead_letter_reason_reaches_the_run_and_it_can_be_retried(client, catalog):
    job_id = _start()
    entry = _dead_letter(catalog, job_id)
    assert _reconcile() == [job_id]
    assert _reconcile() == []  # reported once
    assert _job(job_id).error_message == "max_attempts_exceeded"
    gave_up = client.get("/activity?show=gave-up").get_data(as_text=True)
    assert ">Retry<" in gave_up and f'value="dead:{entry}"' in gave_up

    r = client.post(f"/api/v1/deadletter/{entry}/retry")
    assert r.status_code == 202
    fresh = _job(r.get_json()["job_id"])
    assert fresh.job_id != job_id and fresh.status == "queued" and fresh.schedule_id == 1
    assert catalog.xlen("scrape.jobs.deadletter") == 0
    payload = json.loads(catalog.xrange("scrape.jobs")[0][1]["payload"])
    assert payload["options"] == {"max_pages": 2}  # the schedule's options carry over

    assert client.post(f"/api/v1/deadletter/{entry}/retry").status_code == 409


def test_clearing_the_dead_letter_stream(client, catalog):
    _dead_letter(catalog, _start())
    assert client.delete("/api/v1/deadletter").get_json() == {"removed": 1}
    _dead_letter(catalog, _start())
    _dead_letter(catalog, _start())
    r = client.post("/attention/act", data={"key": "dead", "action": "discard", "next": "/activity?show=gave-up"})
    assert r.status_code == 303 and r.location == "/activity?show=gave-up"
    assert catalog.xlen("scrape.jobs.deadletter") == 0


def test_purge_leaves_runs_in_progress_alone(client, catalog):
    running, waiting = _start(), _start()
    _claim(catalog)
    assert client.post("/api/v1/queue/purge").get_json() == {"removed_from_stream": 1, "jobs_canceled": 1}
    assert _job(waiting).status == "canceled"
    assert _job(running).status != "canceled"


def test_rerun_from_the_run_page(client, catalog):
    job_id = _start()
    r = client.post(f"/activity/runs/{job_id}/again", data={"open": "1", "next": f"/activity/runs/{job_id}"})
    assert r.status_code == 303 and r.location.startswith("/activity/runs/") and job_id not in r.location
    assert catalog.xlen("scrape.jobs") == 2
    fresh = _job(r.location.rsplit("/", 1)[1])
    assert (fresh.status, fresh.scheduled_by, fresh.schedule_id) == ("queued", "panel:rerun", 1)

    r = client.post(f"/activity/runs/{job_id}/again", data={"next": f"/activity?run={job_id}"})
    assert r.location == f"/activity?run={job_id}"  # from the timeline's rail: stay there
    assert catalog.xlen("scrape.jobs") == 3


def test_cancel_from_the_panel(client, catalog):
    job_id = _start()
    assert ">Cancel<" in client.get("/activity").get_data(as_text=True)
    r = client.post(f"/activity/runs/{job_id}/cancel")
    assert r.status_code == 303 and r.location == "/activity"
    assert _job(job_id).status == "canceled" and catalog.xlen("scrape.jobs") == 0
    client.post(f"/activity/runs/{job_id}/cancel")  # already over: said on the page, nothing changes
    assert _job(job_id).status == "canceled"


def test_clear_the_queue_from_the_panel(client, catalog):
    running, waiting = _start(), _start()
    _claim(catalog)
    assert "Clear the queue" in client.get("/activity").get_data(as_text=True)
    assert client.post("/activity/queue/clear").status_code == 303
    assert _job(waiting).status == "canceled" and _job(running).status != "canceled"
    assert catalog.xlen("scrape.jobs") == 1


def test_failed_enqueue_leaves_no_row_behind(client, catalog, monkeypatch):
    job_id = _start()

    def down(*_, **__):
        raise ConnectionError("redis down")

    monkeypatch.setattr("orchestrator.queue.enqueue", down)
    r = client.post(f"/activity/runs/{job_id}/again")
    assert r.status_code == 303 and r.location == f"/activity/runs/{job_id}"
    with session_scope() as db:
        assert db.query(Job).count() == 1


# ---- schedules ----


def _tick() -> None:
    scheduler._run_schedule(1)


def test_schedule_does_not_pile_up_behind_an_open_run(catalog):
    _tick()
    with session_scope() as db:
        first = db.get(Schedule, 1).last_run_at
    _tick()
    assert catalog.xlen("scrape.jobs") == 1
    with session_scope() as db:
        assert db.get(Schedule, 1).last_run_at == first  # a skipped tick is not a run


def test_category_schedule_only_fills_the_gaps(catalog):
    _start()  # q1 is still open
    scheduler._run_category_schedule(1)
    queued = [json.loads(f["payload"])["query_object"]["id"] for _, f in catalog.xrange("scrape.jobs")]
    assert queued == ["q1", "q2"]


def test_disabled_vendor_is_not_scraped(catalog):
    with session_scope() as db:
        db.get(Vendor, "v").enabled = False
    _tick()
    scheduler._run_category_schedule(1)
    assert catalog.xlen("scrape.jobs") == 0


def test_pause_resume_and_edit_a_schedule(client, catalog):
    client.post("/activity/schedules/product/1/update", data={"enabled": "0"})
    with session_scope() as db:
        assert db.get(Schedule, 1).enabled is False
        assert db.get(Schedule, 1).options == {"max_pages": 2}  # the switch alone changes nothing else
    client.post("/activity/schedules/product/1/update", data={"cron": "*/5 * * * *"})
    client.post("/activity/schedules/product/1/update", data={"cron": "nonsense"})
    client.post("/activity/schedules/product/1/update", data={"cron": "custom", "cron_custom": "also nonsense"})
    client.post("/activity/schedules/category/1/update", data={"cron": "custom", "cron_custom": "1 2 * * *", "enabled": "1"})
    with session_scope() as db:
        assert db.get(Schedule, 1).cron == "*/5 * * * *"
        assert db.get(Schedule, 1).enabled is False  # editing the cron doesn't resume it
        assert db.get(CategorySchedule, 1).cron == "1 2 * * *"
    assert client.post("/activity/schedules/product/99/update", data={"enabled": "1"}).status_code == 404
    assert client.post("/activity/schedules/weekly/1/update", data={"enabled": "1"}).status_code == 404


@pytest.mark.parametrize("path", ["/api/v1/vendors/v", "/api/v1/categories/c"])
def test_deleting_a_vendor_or_category_takes_its_schedules_along(client, catalog, path):
    """SQLite ignores ON DELETE CASCADE, and an orphaned schedule fails on every tick."""
    if path.endswith("/v"):
        with session_scope() as db:
            db.get(CategorySchedule, 1).vendor_id = "v"
    assert client.delete(path).status_code == 204
    with session_scope() as db:
        assert db.query(CategorySchedule).count() == 0
        assert db.query(Schedule).count() == (0 if path.endswith("/v") else 1)


# ---- autoscaling ----


class _Provider:
    def __init__(self, min_replicas: int = 1) -> None:
        self.min_replicas = min_replicas
        self.scaled: dict[str, int] = {}

    def scale(self, node_id: str, replicas: int) -> None:
        self.scaled[node_id] = replicas


def _node(node_id: str, desired: int):
    from orchestrator.provisioning import NodeInfo

    return NodeInfo(node_id, "local", "running", desired, desired, "img")


def test_running_jobs_are_counted_once(catalog):
    _start(), _start()
    _claim(catalog)
    stats = stream_stats()
    assert (stats["depth"], stats["waiting"], stats["pending"]) == (2, 1, 1)


def test_autoscale_spreads_over_every_node(settings, catalog):
    for _ in range(5):
        _start()
    settings.autoscale_per_replica_target = 1
    p = _Provider()
    scheduler._autoscale(settings, p, [_node("a", 1), _node("b", 2)])
    assert p.scaled == {"a": 3}  # b already has its share


def test_autoscale_never_removes_a_node_it_could_not_bring_back(settings, catalog):
    p = _Provider(min_replicas=1)
    scheduler._autoscale(settings, p, [_node("a", 3)])
    assert p.scaled == {"a": 1}
    p = _Provider(min_replicas=0)
    scheduler._autoscale(settings, p, [_node("a", 3)])
    assert p.scaled == {"a": 0}


def test_live_scheduler_registers_and_drops_schedules(settings, catalog):
    sched = scheduler.start_scheduler(settings)
    try:
        assert {j.id for j in sched.get_jobs()} == {"reconcile", "api-runs", "schedule:1", "catschedule:1"}
        with session_scope() as db:
            db.get(Schedule, 1).enabled = False
        scheduler.reload_jobs()
        assert "schedule:1" not in {j.id for j in sched.get_jobs()}
        with session_scope() as db:
            assert db.get(Schedule, 1).next_run_at is None
            assert db.get(CategorySchedule, 1).next_run_at is not None
    finally:
        scheduler.shutdown()


def test_only_workers_heard_from_lately_count_as_online(client, catalog, monkeypatch):
    _start()
    _claim(catalog)
    online = '<dt>Workers online</dt><dd><span class="num">{}</span>'
    assert stream_stats()["consumers"] == 1  # nothing provisioned it, and it still counts
    assert online.format(1) in client.get("/activity").get_data(as_text=True)
    monkeypatch.setattr("orchestrator.queue.CONSUMER_ONLINE_MS", -1)
    assert stream_stats()["consumers"] == 0
    assert online.format(0) in client.get("/activity").get_data(as_text=True)
    catalog.set("scrape.jobs.online:idle-one", "n1", ex=60)  # up, but never given a job
    assert stream_stats()["consumers"] == 1
