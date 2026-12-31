"""The Activity section: the timeline and its filters, one run, the review inbox, schedules and
detection rules, as far as the other test files don't already walk them."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event

from orchestrator import scheduler
from orchestrator.db import get_engine, session_scope
from orchestrator.models import (
    Anomaly,
    Category,
    CategorySchedule,
    DroppedListing,
    Job,
    Listing,
    PriceObservation,
    QueryObject,
    Schedule,
    Vendor,
)
from orchestrator.panel import attention
from orchestrator.panel.activity_timeline import PAGE_SIZE

CONFIG = {"url": {"start": "https://v.test/?q="}, "selectors": {"listings": "li"}}
NOW = datetime.now(timezone.utc)

GET_PAGES = [
    "/activity", "/activity?show=failed", "/activity?show=gave-up", "/activity?show=flagged",
    "/activity?show=left-out", "/activity?show=running", "/activity?show=nonsense", "/activity?page=7",
    "/activity?product=nope&vendor=nope&node=nope", "/activity?run=nope", "/activity?page=abc",
    "/activity/review", "/activity/review?kind=move", "/activity/review?kind=nonsense&product=nope",
    "/activity/review?view=reviewed", "/activity/review?view=reviewed&kind=cut&product=nope",
    "/activity/schedules", "/activity/schedules?product=nope", "/activity/schedules?category=nope",
    "/activity/schedules?edit=product:1", "/activity/schedules?edit=nonsense",
    "/activity/schedules/next-runs", "/activity/schedules/next-runs?cron=custom&cron_custom=nonsense",
    "/activity/rules",
]


@pytest.fixture
def catalog(settings, fake_redis, monkeypatch):
    """Two vendors, a category with two products, a product schedule and a category schedule."""
    monkeypatch.setattr(scheduler, "_settings", settings)
    with session_scope() as db:
        db.add_all([
            Vendor(identifier="ebay", name="eBay", config=CONFIG),
            Vendor(identifier="newegg", name="Newegg", config=CONFIG),
            Category(id="gpu", name="Graphics cards"),
            QueryObject(id="q1", content="RTX 5090", category_id="gpu"),
            QueryObject(id="q2", content="RX 7600", category_id="gpu"),
            QueryObject(id="q3", content="Ryzen 7"),
        ])
        db.flush()
        db.add(Schedule(id=1, vendor_id="ebay", query_object_id="q1", cron="0 */6 * * *", options={"max_listings": 120}))
        db.add(CategorySchedule(id=1, category_id="gpu", cron="30 2 * * *"))
    return fake_redis


def _finished(db, job_id: str, *, status: str = "ok", product: str = "q1", vendor: str = "ebay", node: str = "n1",
              minutes_ago: int = 5, excluded: bool = False, median: float = 500.0, **job) -> None:
    at = NOW - timedelta(minutes=minutes_ago)
    db.add(Job(job_id=job_id, vendor_id=vendor, query_object_id=product, node_id=node, status=status,
               created_at=at, result_at=at, duration_ms=4200, **job))
    db.add(PriceObservation(job_id=job_id, vendor_id=vendor, query_object_id=product, observed_at=at,
                            observed_date=at.date(), status="error" if status == "error" else "ok",
                            price_median=None if status == "error" else median, price_low=median - 50,
                            listings_found=12, listings_kept=0 if status == "error" else 9, excluded=excluded))


def _flag(db, job_id: str, *, product: str = "q1", vendor: str = "ebay", kind: str = "move", **more) -> None:
    db.add(Anomaly(dedupe_key=f"{kind}:{job_id}", kind=kind, severity="med", vendor_id=vendor, query_object_id=product,
                   job_id=job_id, title="Median rose 20% in one run", summary="It rose.", **more))


def _text(client, path: str) -> str:
    r = client.get(path)
    assert r.status_code == 200, path
    return r.get_data(as_text=True)


def _listed(page: str) -> list[str]:
    """Run ids of the timeline's rows, in order."""
    return re.findall(r'<a class="arow[^"]*" href="[^"]*[?&amp;]run=([^"#&]+)', page)


# ---- every page, with nothing to show -------------------------------------------------------


@pytest.mark.parametrize("queue_up", [True, False])
def test_every_page_renders_on_an_empty_database(client, request, queue_up):
    """No products, no runs, no schedules -- with the queue reachable, and with it down."""
    if queue_up:
        request.getfixturevalue("fake_redis")
    for path in GET_PAGES:
        assert client.get(path).status_code == 200, path
    assert client.get("/activity/runs/nope").status_code == 404
    assert client.get("/activity/rules?scope=nope").status_code == 404

    timeline = _text(client, "/activity")
    assert "Nothing has run yet" in timeline and "No run was started in the last 24 hours" in timeline
    assert ("The queue cannot be reached" in timeline) is not queue_up
    assert "No schedules yet" in _text(client, "/activity/schedules")
    assert ("All clear" in _text(client, "/activity/review")) is queue_up  # a queue that is down needs a look
    assert "Nothing has been reviewed" in _text(client, "/activity/review?view=reviewed")


def test_posts_about_things_that_do_not_exist(client, fake_redis):
    for path in ("/activity/runs/nope/again", "/activity/runs/nope/cancel", "/activity/schedules/product/1/run",
                 "/activity/schedules/category/1/delete", "/activity/schedules/yearly/1/run"):
        assert client.post(path).status_code == 404, path
    assert client.post("/activity/queue/clear").status_code == 303
    assert client.post("/activity/rules", data={"scope": "nope", "intent": "save"}).status_code == 404


# ---- timeline -------------------------------------------------------------------------------


def test_timeline_filters_compose_and_show_as_chips(client, catalog):
    with session_scope() as db:
        _finished(db, "done", minutes_ago=50)
        _finished(db, "failed", status="error", minutes_ago=40, error_type="ChallengePage")
        _finished(db, "dead", status="dead", minutes_ago=30, error_type="DeadLetter")
        _finished(db, "flagged", minutes_ago=20, product="q2", vendor="newegg", node="n2")
        _finished(db, "left-out", minutes_ago=10, product="q2", excluded=True)
        _flag(db, "flagged", product="q2", vendor="newegg")

    everything = _text(client, "/activity")
    assert _listed(everything) == ["left-out", "flagged", "dead", "failed", "done"]  # newest first
    assert "Blocked" in everything and "Gave up" in everything and "left out of the trend" in everything
    assert _listed(_text(client, "/activity?show=failed")) == ["dead", "failed"]
    assert _listed(_text(client, "/activity?show=gave-up")) == ["dead"]
    assert _listed(_text(client, "/activity?show=flagged")) == ["flagged"]
    assert _listed(_text(client, "/activity?show=left-out")) == ["left-out"]
    assert _listed(_text(client, "/activity?product=q2")) == ["left-out", "flagged"]
    assert _listed(_text(client, "/activity?vendor=newegg")) == ["flagged"]
    assert _listed(_text(client, "/activity?node=n2")) == ["flagged"]
    assert _listed(_text(client, "/activity?product=q2&vendor=ebay&show=left-out")) == ["left-out"]
    assert "No runs match" in _text(client, "/activity?product=q2&show=failed")

    narrowed = _text(client, "/activity?product=q2&vendor=newegg&node=n2&show=flagged")
    assert "of RX 7600" in narrowed and "at Newegg" in narrowed and "on n2" in narrowed  # chips name the thing
    assert 'href="/activity?show=flagged&amp;vendor=newegg&amp;node=n2"' in narrowed  # removing one keeps the rest
    assert 'href="/activity?show=failed&amp;product=q2&amp;vendor=newegg&amp;node=n2"' in narrowed  # so do the pills
    assert "product=q2&amp;vendor=newegg&amp;node=n2&amp;run=flagged#picked" in narrowed  # and the rows

    rail = _text(client, "/activity?vendor=newegg")
    assert '<a href="/activity?vendor=ebay">2 done</a>' in rail  # the last day, by vendor
    assert 'href="/activity?vendor=ebay&amp;show=failed">2 failed</a>' in rail


def test_timeline_pages_keep_the_filters_and_stay_cheap(client, catalog):
    with session_scope() as db:
        for i in range(PAGE_SIZE + 5):
            _finished(db, f"r{i:03d}", minutes_ago=i, product="q1" if i % 2 else "q2")
            if i % 10 == 0:
                _flag(db, f"r{i:03d}", product="q2")

    statements: list[str] = []

    def count(conn, cursor, statement, *rest):
        statements.append(statement)

    event.listen(get_engine(), "before_cursor_execute", count)
    try:
        first = _text(client, "/activity")
    finally:
        event.remove(get_engine(), "before_cursor_execute", count)
    assert 0 < len(statements) < 40, len(statements)

    assert len(_listed(first)) == PAGE_SIZE and _listed(first)[0] == "r000"
    assert f"Page 1 of 2 · {PAGE_SIZE + 5} runs" in first and 'href="/activity?page=2"' in first
    second = _text(client, "/activity?page=2")
    assert len(_listed(second)) == 5 and "page=2&amp;run=r054" in second
    assert "Up next" in first and "Up next" not in second  # what is coming sits above page one only
    assert _listed(_text(client, "/activity?page=99")) == _listed(second)  # past the end: the last page

    filtered = _text(client, "/activity?product=q2")
    assert "Page 1 of" not in filtered and len(_listed(filtered)) == 28
    with session_scope() as db:
        for i in range(60, 60 + PAGE_SIZE):
            _finished(db, f"r{i:03d}", minutes_ago=i, product="q2")
    assert 'href="/activity?product=q2&amp;page=2"' in _text(client, "/activity?product=q2")


def test_picking_a_run_fills_the_rail_without_leaving_the_list(client, catalog):
    with session_scope() as db:
        _finished(db, "a", schedule_id=1, scheduled_by="scheduler:cron")
        _finished(db, "b", status="error", error_type="TimeoutError", error_message="Timeout 30000ms exceeded")
        _flag(db, "a")
        db.flush()
        anomaly_id = db.query(Anomaly).one().id

    nothing = _text(client, "/activity")
    assert "Pick a run to see what it found" in nothing and "Open the full run" not in nothing
    assert 'hx-get="/activity?run=a#picked"' in nothing and 'href="/activity?run=a#picked"' in nothing  # works without JS

    picked = _text(client, "/activity?show=flagged&run=a")
    assert 'class="arow sel"' in picked and _listed(picked) == ["a"]  # the list is still there, filtered
    assert "A schedule" in picked and "every 6 hours" in picked  # started by
    assert 'href="/fleet#node-n1"' in picked and 'href="/prices/p/q1"' in picked and 'href="/fleet/vendors/ebay"' in picked
    assert "12 found, 9 kept" in picked and "median $500" in picked
    assert f'data-key="anomaly:{anomaly_id}"' in picked  # settled from the rail, through the attention endpoint
    assert 'name="next" value="/activity?show=flagged&amp;run=a"' in picked
    assert 'action="/activity/runs/a/again"' in picked and "Leave out of the trend" in picked
    assert 'href="/activity/runs/a"' in picked and "Open the full run" in picked

    failed = _text(client, "/activity?run=b")
    assert "The page took too long to load" in failed and "TimeoutError: Timeout 30000ms exceeded" in failed
    assert 'action="/activity/runs/b/trend"' not in failed  # a failed run is in no trend to begin with


def test_now_shows_open_runs_with_their_worker(client, catalog):
    client.post("/activity/schedules/product/1/run")
    client.post("/activity/schedules/category/1/run")
    with session_scope() as db:
        jobs = {(j.query_object_id, j.vendor_id): j.job_id for j in db.query(Job)}
    assert len(jobs) == 4  # q1 at ebay was already open, so the category added the other three
    _, [(held, fields)] = catalog.xreadgroup("workers", "w1", {"scrape.jobs": ">"}, count=1)[0]
    catalog.set("scrape.jobs.online:w1", "rack-1", ex=60)
    running = json.loads(fields["payload"])["job_id"]

    page = _text(client, "/activity")
    assert "1 running · 3 waiting" in page and "Clear the queue" in page
    assert 'on <a href="/fleet#node-rack-1">rack-1</a>' in page and "waiting for a free worker" in page
    assert page.count(">Cancel<") == 4 and f'action="/activity/runs/{running}/cancel"' in page
    assert "Earlier" in page and "Nothing has run yet" in page

    only_running = _text(client, "/activity?show=running")
    assert "1 running · 3 waiting" in only_running and "Earlier" not in only_running
    assert "1 running · 0 waiting" in _text(client, "/activity?node=rack-1")
    assert "0 running · 2 waiting" in _text(client, "/activity?show=running&vendor=newegg")

    rail = _text(client, f"/activity?run={running}")
    assert "Cancel the run" in rail and 'href="/fleet#node-rack-1"' in rail and "Someone in the panel (run now)" in rail
    full = _text(client, f"/activity/runs/{running}")
    assert "Cancel the run" in full and "The run has not finished" in full and "Run again" not in full


# ---- gave up: retried and discarded through the attention endpoint ---------------------------


def _give_up(r, job_id: str) -> str:
    mid, fields = next((m, f) for m, f in r.xrange("scrape.jobs") if job_id in f["payload"])
    r.xdel("scrape.jobs", mid)
    return r.xadd("scrape.jobs.deadletter", {"payload": fields["payload"], "reason": "max_attempts_exceeded"})


def test_one_given_up_run_is_retried_or_discarded_by_its_own_key(client, catalog, settings):
    for _ in range(3):
        client.post("/activity/schedules/product/1/run")
    with session_scope() as db:
        first, second, third = [j.job_id for j in db.query(Job).order_by(Job.created_at)]
    entries = {job_id: _give_up(catalog, job_id) for job_id in (first, second, third)}
    with session_scope() as db:
        for job_id in entries:
            db.get(Job, job_id).status = "dead"

    page = _text(client, "/activity?show=gave-up")
    assert page.count('<div class="look" data-key="dead:') == 3 and _listed(page) == []  # listed once, with buttons
    for entry in entries.values():
        assert f'name="key" value="dead:{entry}"' in page
    assert 'name="key" value="dead"' in page and "Retry all" in page and "Discard all" in page
    assert '<b class="num">3</b> to retry or discard' in _text(client, "/activity")

    # through the function ...
    with session_scope() as db:
        said = attention.act(db, settings, f"dead:{entries[first]}", "retry")
    assert said == "1 run queued again"
    assert catalog.xlen("scrape.jobs.deadletter") == 2 and catalog.xlen("scrape.jobs") == 1
    with session_scope() as db:
        with pytest.raises(ValueError, match="gone"):
            attention.act(db, settings, f"dead:{entries[first]}", "retry")  # it is no longer set aside

    # ... and through the one endpoint, as the page's buttons do
    r = client.post("/attention/act", data={"key": f"dead:{entries[second]}", "action": "discard",
                                            "next": "/activity?show=gave-up"})
    assert r.status_code == 303 and r.location == "/activity?show=gave-up"
    left = catalog.xrange("scrape.jobs.deadletter")
    assert [mid for mid, _ in left] == [entries[third]]  # only the one asked for went

    page = _text(client, "/activity?show=gave-up")
    assert page.count('<div class="look" data-key="dead:') == 1
    assert _listed(page) == [second, first]  # no longer in the queue's pile: back among the earlier runs

    r = client.post("/attention/act", data={"key": f"dead:{entries[third]}", "action": "retry"})
    assert r.status_code == 303
    assert catalog.xlen("scrape.jobs.deadletter") == 0 and catalog.xlen("scrape.jobs") == 2
    with session_scope() as db:
        assert db.query(Job).filter_by(scheduled_by="panel:dead-letter-retry", status="queued").count() == 2
    assert "The queue has set nothing aside" in _text(client, "/activity?show=gave-up")


# ---- one run -----------------------------------------------------------------------------


def test_run_page_lists_what_was_kept_and_left_out(client, catalog):
    with session_scope() as db:
        _finished(db, "a", schedule_id=1, scheduled_by="scheduler:cron")
        db.flush()
        job = db.get(Job, "a")
        job.listings.append(Listing(title="RTX 5090 Founders", price=1999.0, link="https://v.test/1", listing_type="buy_now"))
        job.dropped_listings.append(DroppedListing(title="RTX 5090 box only", reason="excluded_phrases_found: ['box only']"))
        job.dropped_listings.append(DroppedListing(title="Cheap thing", reason="Price 80.0 not greater than MinimumValue 100.0"))
        _flag(db, "a", status="reviewed", resolution="Confirmed real", reviewed_at=NOW)

    page = _text(client, "/activity/runs/a")
    assert 'href="/activity">Activity</a>' in page and 'href="/prices/p/q1">RTX 5090</a>' in page  # breadcrumb
    assert "<h1>RTX 5090 at eBay</h1>" in page
    assert "RTX 5090 Founders" in page and "$1,999" in page and 'href="https://v.test/1"' in page
    assert "RTX 5090 box only" in page and "Contains “box only”" in page
    assert "$80 is at or below your minimum of $100" in page
    assert "1 excluded phrase · 1 below your minimum price" in page
    assert "Already reviewed" in page and "Confirmed real" in page and ">Reopen<" in page
    assert 'href="/activity/schedules?edit=product:1"' in page  # the schedule that started it
    assert 'href="/activity?product=q1&amp;vendor=ebay"' in page  # other runs like it
    assert 'name="open" value="1"' in page  # Run again from here opens the new run


# ---- schedules ---------------------------------------------------------------------------


def _schedules() -> list[tuple]:
    with session_scope() as db:
        rows = [("product", s.query_object_id, s.vendor_id, s.cron, s.enabled, s.options) for s in db.query(Schedule)]
        rows += [("category", s.category_id, s.vendor_id, s.cron, s.enabled, s.options) for s in db.query(CategorySchedule)]
    return rows


def test_schedules_page_lists_both_kinds_and_filters(client, catalog):
    with session_scope() as db:
        db.add(Schedule(id=2, vendor_id="newegg", query_object_id="q3", cron="0 9 * * 1", enabled=False, name="weekly cpu"))
        db.get(Vendor, "newegg").enabled = False

    page = _text(client, "/activity/schedules")
    assert "2 switched on · 1 switched off" in page
    assert "Every 6 hours" in page and "Daily at 02:30" in page and "Mondays at 09:00" in page  # cadence in words
    assert "all 2 products" in page and "Every vendor that is on" in page and "up to 120 listings" in page
    assert "weekly cpu" in page and "vendor is paused" in page
    assert page.count(">Switch off<") == 2 and page.count(">Switch on<") == 1 and page.count(">Run now<") == 3
    assert 'action="/activity/schedules/category/1/run"' in page
    assert page.index("RTX 5090") < page.index("weekly cpu")  # switched-off ones come last

    of_product = _text(client, "/activity/schedules?product=q1")
    assert "Only schedules that run" in of_product and of_product.count(">Run now<") == 2  # its own and its category's
    assert '<option value="q1" selected>' in of_product  # the form is ready for it
    assert _text(client, "/activity/schedules?product=q3").count(">Run now<") == 1
    of_category = _text(client, "/activity/schedules?category=gpu")
    assert of_category.count(">Run now<") == 2 and "weekly cpu" not in of_category
    assert 'value="category" checked' in of_category and '<option value="gpu" selected>' in of_category

    editing = _text(client, "/activity/schedules?edit=product:1&product=q1")
    assert "Edit the schedule" in editing and 'action="/activity/schedules/product/1/update"' in editing
    assert 'name="max_listings" min="1" step="1" value="120"' in editing and "Delete the schedule" in editing
    assert '<option value="0 */6 * * *" selected>' in editing
    custom = _text(client, "/activity/schedules?edit=category:1")
    assert '<option value="custom" selected>' in custom and 'name="cron_custom" value="30 2 * * *"' in custom


def test_adding_schedules(client, catalog):
    form = {"kind": "product", "query_object_id": "q3", "vendor_id": "newegg", "cron": "0 * * * *", "enabled": "on",
            "max_listings": "60", "options": '{"headless": true}', "name": "hourly", "next": "/activity/schedules?product=q3"}
    r = client.post("/activity/schedules", data=form)
    assert r.status_code == 303 and r.location == "/activity/schedules?product=q3"
    assert ("product", "q3", "newegg", "0 * * * *", True, {"headless": True, "max_listings": 60}) in _schedules()

    # one product, every vendor: a schedule for each vendor that is on
    with session_scope() as db:
        db.add(Vendor(identifier="paused", name="Paused", config=CONFIG, enabled=False))
    client.post("/activity/schedules", data={"kind": "product", "query_object_id": "q2", "vendor_id": "",
                                             "cron": "custom", "cron_custom": "5 4 * * *"})
    made = [s for s in _schedules() if s[1] == "q2"]
    assert sorted(s[2] for s in made) == ["ebay", "newegg"] and all(s[3] == "5 4 * * *" and s[4] is False for s in made)

    # a whole category, at one vendor or at all of them
    client.post("/activity/schedules", data={"kind": "category", "category_id": "gpu", "vendor_id": "newegg",
                                             "cron": "0 9 * * *", "enabled": "on", "query_object_id": "q1"})
    assert ("category", "gpu", "newegg", "0 9 * * *", True, {}) in _schedules()

    before = _schedules()
    for bad, says in (
        ({"cron": "every now and then"}, "is not a cron expression"),
        ({"cron": "custom", "cron_custom": ""}, "Say how often it should run"),
        ({"query_object_id": "gone"}, "Choose the product to run"),
        ({"kind": "category", "category_id": "gone"}, "Choose the category to run"),
        ({"vendor_id": "gone"}, "That vendor no longer exists"),
        ({"options": "{not json"}, "not valid JSON"),
        ({"options": "[1, 2]"}, "must be a JSON object"),
        ({"max_pages": "0"}, "must be a whole number, 1 or more"),
    ):
        r = client.post("/activity/schedules", data=form | bad)
        page = r.get_data(as_text=True)
        assert r.status_code == 400 and says in page, bad
        assert 'name="name" value="hourly"' in page  # what was typed is still in the form
    assert _schedules() == before


def test_editing_running_and_deleting_schedules(client, catalog):
    r = client.post("/activity/schedules/product/1/update", data={
        "cron": "0 9 * * *", "max_listings": "", "max_pages": "3", "options": '{"engine": "firefox"}', "name": "mornings"})
    assert r.status_code == 303 and r.location == "/activity/schedules"
    with session_scope() as db:
        s = db.get(Schedule, 1)
        assert (s.cron, s.options, s.name, s.enabled) == ("0 9 * * *", {"engine": "firefox", "max_pages": 3}, "mornings", True)
    r = client.post("/activity/schedules/product/1/update", data={"cron": "0 9 * * *", "options": "nope"})
    assert r.location == "/activity/schedules?edit=product:1"  # back to the form, nothing changed
    with session_scope() as db:
        assert db.get(Schedule, 1).options == {"engine": "firefox", "max_pages": 3}

    r = client.post("/activity/schedules/product/1/run", data={"next": "/"})
    assert r.status_code == 303 and r.location == "/"  # pressed on Today: back to Today
    client.post("/activity/schedules/product/1/run")  # a product runs even with a run open: it was asked for
    r = client.post("/activity/schedules/category/1/run")
    assert r.location == "/activity/schedules"
    with session_scope() as db:
        jobs = db.query(Job).all()
        assert sorted((j.query_object_id, j.vendor_id) for j in jobs) == [
            ("q1", "ebay"), ("q1", "ebay"), ("q1", "newegg"), ("q2", "ebay"), ("q2", "newegg")]
        assert {j.scheduled_by for j in jobs} == {"panel:run-now"} and {j.status for j in jobs} == {"queued"}
        assert db.get(Schedule, 1).last_run_at is not None
    assert catalog.xlen("scrape.jobs") == 5
    payload = json.loads(catalog.xrange("scrape.jobs")[0][1]["payload"])
    assert payload["options"] == {"engine": "firefox", "max_pages": 3}
    client.post("/activity/schedules/category/1/run")  # everything in it is open now
    assert catalog.xlen("scrape.jobs") == 5

    assert client.post("/activity/schedules/product/1/delete").status_code == 303
    assert client.post("/activity/schedules/category/1/delete", data={"next": "/activity/schedules?category=gpu"}).location \
        == "/activity/schedules?category=gpu"
    assert _schedules() == []
    with session_scope() as db:
        assert db.query(Job).count() == 5  # past runs stay


def test_schedule_changes_reach_the_running_scheduler(client, catalog, settings):
    sched = scheduler.start_scheduler(settings)
    try:
        assert {j.id for j in sched.get_jobs()} == {"reconcile", "api-runs", "schedule:1", "catschedule:1"}
        client.post("/activity/schedules/product/1/update", data={"enabled": "0"})
        assert "schedule:1" not in {j.id for j in sched.get_jobs()}
        client.post("/activity/schedules", data={"kind": "product", "query_object_id": "q3", "vendor_id": "ebay",
                                                 "cron": "0 * * * *", "enabled": "on"})
        client.post("/activity/schedules/category/1/delete")
        assert {j.id for j in sched.get_jobs()} == {"reconcile", "api-runs", "schedule:2"}
    finally:
        scheduler.shutdown()


def test_next_runs_hint(client):
    hint = _text(client, "/activity/schedules/next-runs?cron=0+9+*+*+*")
    assert hint.count("<time ") == 3 and "Next:" in hint and "<html" not in hint
    assert _text(client, "/activity/schedules/next-runs?cron=custom&cron_custom=30+2+*+*+*").count("<time ") == 3
    assert "is not a cron expression" in _text(client, "/activity/schedules/next-runs?cron=custom&cron_custom=soon")


# ---- to review ---------------------------------------------------------------------------


def test_review_groups_by_kind_and_filters(client, catalog):
    with session_scope() as db:
        _finished(db, "a")
        _finished(db, "b", product="q2")
        _flag(db, "a")
        _flag(db, "b", product="q2", kind="cut")
        _flag(db, "b", product="q2", kind="move")

    page = _text(client, "/activity/review")
    groups = re.findall(r'<section class="sec" id="kind-(\w+)">', page)
    assert set(groups) == {"move", "cut", "unscheduled"} and len(groups) == 3  # Ryzen 7 has no schedule
    assert "Dismiss all 3 flags in view" in page and page.count('name="key" value="anomaly:') >= 3
    assert 'href="/activity/review?kind=move"' in page and 'href="/activity/review?product=q2"' in page  # the rail's filters
    moves = _text(client, "/activity/review?kind=move")
    assert moves.count('<div class="look"') == 2 and "Dismiss all 2 flags in view" in moves
    one = _text(client, "/activity/review?kind=move&product=q2")
    assert one.count('<div class="look"') == 1 and "Dismiss the 1 flag in view" in one
    assert "Nothing open matches" in _text(client, "/activity/review?kind=health")
    assert "Dismiss" not in _text(client, "/activity/review?kind=unscheduled")  # nothing there is a flag
