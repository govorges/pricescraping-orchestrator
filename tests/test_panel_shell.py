"""The panel's frame and Today: every page opens, the Jump box, what needs a look, and how
values are worded."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from orchestrator.db import session_scope
from orchestrator.models import (
    Category,
    DroppedListing,
    Job,
    PriceObservation,
    QueryObject,
    Schedule,
    Vendor,
)
from orchestrator.panel import fmt

CONFIG = {"url": {"start": "https://v.test/?q="}, "selectors": {"listings": "li"}}
NOW = datetime.now(timezone.utc)

PAGES = [
    "/", "/prices", "/prices/new", "/prices/listings", "/prices/cost-per-frame", "/prices/categories/new",
    "/activity", "/activity/review", "/activity/schedules", "/activity/rules", "/review",
    "/fleet", "/fleet/live", "/fleet/vendors", "/fleet/vendors/new", "/fleet/storage", "/fleet/workers/new",
]


@pytest.fixture
def shop(client, fake_redis):
    with session_scope() as db:
        db.add_all([
            Vendor(identifier="a", name="Alpha", config=CONFIG), Vendor(identifier="b", name="Beta", config=CONFIG),
            Vendor(identifier="off", name="Off", config=CONFIG, enabled=False), Category(id="gpu", name="GPUs"),
            QueryObject(id="gpu-x", content="RTX 5080", category_id="gpu", minimum_value=200.5, maximum_value=10000,
                        target_price=1000, include=["GeForce"], exclude=["Ti"]),
        ])
        db.flush()
        db.add(Schedule(name="x", vendor_id="a", query_object_id="gpu-x", cron="0 */6 * * *"))
    return client


def _html(client, url: str) -> str:
    r = client.get(url)
    assert r.status_code == 200, (url, r.status_code)
    return r.get_data(as_text=True)


def _obs(db, qid: str, vendor: str, hours_ago: float, median: float | None, kept: int = 5, error: str | None = None):
    at = NOW - timedelta(hours=hours_ago)
    job_id = f"{qid}-{vendor}-{hours_ago}"
    db.add(Job(job_id=job_id, vendor_id=vendor, query_object_id=qid, status="error" if error else "ok",
               error_type=error, created_at=at, result_at=at))
    db.add(PriceObservation(job_id=job_id, vendor_id=vendor, query_object_id=qid, observed_at=at, observed_date=at.date(),
                            status="error" if error else "ok", price_median=median, listings_kept=kept, listings_found=kept))


@pytest.mark.parametrize("path", PAGES)
def test_every_page_opens_on_an_empty_database(client, fake_redis, path):
    _html(client, path)


@pytest.mark.parametrize("path", PAGES + ["/prices/p/gpu-x", "/prices/p/gpu-x/settings", "/prices/categories/gpu",
                                          "/fleet/vendors/a", "/activity/schedules?product=gpu-x"])
def test_every_page_opens_with_data_and_sits_in_the_same_frame(shop, path):
    with session_scope() as db:
        _obs(db, "gpu-x", "a", 24 * 9, 1000)
        _obs(db, "gpu-x", "a", 1, 900)
    html = _html(shop, path)
    if path != "/fleet/live":  # a fragment
        for section in ("Today", "Prices", "Activity", "Fleet"):
            assert f">{section}" in html
        assert "Jump to a product, vendor or page" in html


def test_a_page_that_does_not_exist_says_so_inside_the_frame(shop):
    r = shop.get("/no-such-page", headers={"Accept": "text/html"})
    assert r.status_code == 404 and "Jump to a product" in r.get_data(as_text=True)
    assert shop.get("/api/v1/no-such").get_json() == {"error": "not found"}


def test_jump_box_lists_sections_products_and_vendors(shop):
    items = shop.get("/jump.json").get_json()
    assert {"label": "RTX 5080", "hint": "GPUs", "url": "/prices/p/gpu-x"} in items
    assert {"label": "Alpha", "hint": "Vendor", "url": "/fleet/vendors/a"} in items
    assert {"label": "Fleet", "hint": "Section", "url": "/fleet"} in items


def test_today_leads_with_what_moved(shop):
    with session_scope() as db:
        _obs(db, "gpu-x", "a", 24 * 9, 1000)
        _obs(db, "gpu-x", "a", 1, 900)
    html = _html(shop, "/")
    cheaper = html.split("Got cheaper")[1].split("Got dearer")[0]
    assert "RTX 5080" in cheaper and "10.0%" in cheaper and "$900" in cheaper


def test_a_blocked_vendor_is_one_item_and_pausing_it_settles_it(shop):
    with session_scope() as db:
        for n in range(5):
            db.add(QueryObject(id=f"q{n}", content=f"Thing {n}"))
            _obs(db, f"q{n}", "a", 1, None, kept=0, error="ChallengePage")
    html = _html(shop, "/")
    assert html.count("Alpha is answering with a block page") == 1
    r = shop.post("/attention/act", data={"key": "vendor:a", "action": "pause", "next": "/"})
    assert r.status_code == 303 and r.headers["Location"] == "/"
    with session_scope() as db:
        assert db.get(Vendor, "a").enabled is False
    assert "Alpha is answering with a block page" not in _html(shop, "/")


def test_today_warns_when_runs_wait_and_no_worker_is_online(shop):
    shop.post("/prices/p/gpu-x/run")
    assert "waiting and no worker is online" in _html(shop, "/")


def test_run_everything_starts_each_schedule_once(shop, fake_redis):
    shop.post("/run-all")
    shop.post("/run-all")  # the first run is still open
    with session_scope() as db:
        assert db.query(Job).count() == 1


def test_forms_only_return_to_pages_of_this_site(shop):
    r = shop.post("/attention/act", data={"key": "vendor:a", "action": "pause", "next": "https://evil.test/"})
    assert r.status_code == 303 and r.headers["Location"].startswith("/")


@pytest.mark.parametrize(("expr", "words"), [
    ("*/15 * * * *", "every 15 minutes"), ("0 * * * *", "hourly at :00"), ("7 */6 * * *", "every 6 hours"),
    ("30 2 * * *", "daily at 02:30"), ("0 9 * * 1", "Mondays at 09:00"), ("0 9 * * 1-5", "weekdays at 09:00"),
    ("0 0 1 * *", "0 0 1 * *"), ("1,2 * * * *", "1,2 * * * *"), ("", ""),
])
def test_cron_in_words(expr, words):
    assert fmt.cron_words(expr) == words


@pytest.mark.parametrize(("value", "text"), [
    (None, "—"), (1234.4, "$1,234"), (24.99, "$24.99"), (5.0, "$5"), (-12, "−$12"), (0, "$0"),
])
def test_money(value, text):
    assert fmt.money(value) == text


@pytest.mark.parametrize(("raw", "words"), [
    ("excluded_phrases_found: ['water block', 'read']", "Contains “water block”, “read”"),
    ("phrases_not_found: ['rtx 5080']", "Title lacks “rtx 5080”"),
    ("Price 40.0 not greater than MinimumValue 100.0", "$40 is at or below your minimum of $100"),
    ("Price 9000.0 greater than MaximumValue 5000.0", "$9,000 is above your maximum of $5,000"),
    ("missing required field(s): price", "No price on the page"), ("something new", "something new"),
])
def test_drop_reasons_in_words(raw, words):
    assert fmt.drop_reason(raw) == words


def test_a_product_that_kept_nothing_says_which_run_and_why(shop):
    with session_scope() as db:
        _obs(db, "gpu-x", "a", 2, None, kept=0)                       # came back, kept nothing
        _obs(db, "gpu-x", "b", 1, None, kept=0, error="ChallengePage")  # newer, and failed outright
        db.flush()
        fine = db.scalars(select(PriceObservation).where(PriceObservation.vendor_id == "a")).one()
        fine.listings_found = 3
        for reason in ("Price 7000.0 greater than MaximumValue 5000.0", "Price 7100.0 greater than MaximumValue 5000.0",
                       "missing required field: price"):
            db.add(DroppedListing(job_id=fine.job_id, title="x", reason=reason))
        run = fine.job_id
    page = _html(shop, "/activity/review")
    assert "RTX 5080 kept no listings in its last run" in page
    assert "Its run at Alpha found 3 listings and left every one out: 2 above your maximum price, 1 missing details." in page
    assert f"/activity/runs/{run}" in page
