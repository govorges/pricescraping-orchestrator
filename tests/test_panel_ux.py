"""Behaviour of the panel's working pages: nothing lost on save, quick actions, triage flow."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest

from orchestrator.db import session_scope
from orchestrator.models import (
    Anomaly,
    Category,
    Job,
    PriceObservation,
    QueryObject,
    Schedule,
    TrackedListing,
    Vendor,
)
from orchestrator.ui.views import _cron_words, _drop_reason_filter, _money_filter

CONFIG = {"url": {"start": "https://v.test/?q="}, "selectors": {"listings": "li"}}
NOW = datetime.now(timezone.utc)


@pytest.fixture
def shop(client, fake_redis):
    with session_scope() as db:
        db.add_all([
            Vendor(identifier="a", name="Alpha", config=CONFIG), Vendor(identifier="b", name="Beta", config=CONFIG),
            Vendor(identifier="off", name="Off", config=CONFIG, enabled=False), Category(id="gpu", name="GPUs"),
            QueryObject(id="gpu-x", content="RTX 5080", category_id="gpu", minimum_value=200.5, maximum_value=10000,
                        target_price=1000, include=["GeForce"], exclude=["Ti"]),
        ])
    return client


def _html(client, url: str) -> str:
    r = client.get(url)
    assert r.status_code == 200, (url, r.status_code)
    return r.get_data(as_text=True)


# ---- products ----


def test_saving_settings_untouched_changes_nothing(shop):
    """The old price slider read a maximum at the end of its scale as "no cap" and dropped it."""
    form = _html(shop, "/products/gpu-x/settings").split('action="/queries/gpu-x/update"')[1].split("</form>")[0]
    data = {n: v for n, v in re.findall(r'<input[^>]*?name="(\w+)"[^>]*?value="([^"]*)"', form)}
    data |= {n: v for n, v in re.findall(r'<textarea name="(\w+)"[^>]*>([^<]*)</textarea>', form)}
    data["category_id"] = re.search(r'<option value="([^"]*)" selected', form)[1]
    assert (data["minimum_value"], data["maximum_value"]) == ("200.5", "10000")
    shop.post("/queries/gpu-x/update", data=data)
    with session_scope() as db:
        q = db.get(QueryObject, "gpu-x")
        assert (q.content, q.minimum_value, q.maximum_value, q.target_price) == ("RTX 5080", 200.5, 10000, 1000)
        assert (q.include, q.exclude, q.category_id) == (["GeForce"], ["Ti"], "gpu")


def test_new_product_needs_only_a_name(shop):
    r = shop.post("/queries", data={"content": "RTX 5090 Ti", "category_id": "gpu", "every": "6h"})
    assert r.location.endswith("/products/gpu-rtx-5090-ti")
    shop.post("/queries", data={"content": "RTX 5090 Ti", "category_id": "gpu"})
    with session_scope() as db:
        assert db.get(QueryObject, "gpu-rtx-5090-ti-2") is not None  # same name, its own id
        rows = db.query(Schedule).all()
        assert {s.vendor_id for s in rows} == {"a", "b"}  # not the vendor that is off
        assert all(re.fullmatch(r"\d+ \*/6 \* \* \*", s.cron) for s in rows)
    assert shop.post("/queries", data={"content": " "}).status_code == 302


def test_run_now_covers_every_vendor_once(shop, fake_redis):
    shop.post("/products/gpu-x/run")
    shop.post("/products/gpu-x/run")  # still open: must not queue a second copy
    with session_scope() as db:
        assert sorted(j.vendor_id for j in db.query(Job)) == ["a", "b"]
    assert fake_redis.xlen("scrape.jobs") == 2
    assert "already being scraped" in _html(shop, "/products/gpu-x")
    assert shop.post("/products/nope/run").status_code == 404


def test_run_now_does_not_redirect_off_site(shop):
    r = shop.post("/products/gpu-x/run", data={"next": "//evil.test/"})
    assert "evil.test" not in r.location


def test_quick_search_lists_products_and_vendors(shop):
    items = shop.get("/palette.json").get_json()
    assert {"label": "RTX 5080", "hint": "GPUs", "url": "/products/gpu-x"} in items
    assert any(i["label"] == "Alpha" for i in items)


# ---- overview ----


def _obs(db, qid: str, vendor: str, hours_ago: float, median: float | None, kept: int = 5, error: str | None = None):
    at = NOW - timedelta(hours=hours_ago)
    job_id = f"{qid}-{vendor}-{hours_ago}"
    db.add(Job(job_id=job_id, vendor_id=vendor, query_object_id=qid, status="error" if error else "ok",
               error_type=error, created_at=at, result_at=at))
    db.add(PriceObservation(job_id=job_id, vendor_id=vendor, query_object_id=qid, observed_at=at, observed_date=at.date(),
                            status="error" if error else "ok", price_median=median, listings_kept=kept, listings_found=kept))


def test_overview_leads_with_what_moved(shop):
    with session_scope() as db:
        _obs(db, "gpu-x", "a", 24 * 9, 1000)
        _obs(db, "gpu-x", "a", 1, 900)
    html = _html(shop, "/")
    drops = html.split("Biggest drops")[1].split("Biggest rises")[0]
    assert "RTX 5080" in drops and "-10.0%" in drops and "$900" in drops


def test_overview_groups_a_blocked_vendor_into_one_alert(shop):
    with session_scope() as db:
        for n in range(5):
            db.add(QueryObject(id=f"q{n}", content=f"Thing {n}"))
            _obs(db, f"q{n}", "a", 1, None, kept=0, error="ChallengePage")
    html = _html(shop, "/")
    assert html.count("Alpha blocked the scrape") == 1 and "and 2 more" in html


def test_overview_warns_when_nobody_is_working_the_queue(shop):
    shop.post("/products/gpu-x/run")
    assert "2 run(s) are waiting and no worker is online" in _html(shop, "/")


# ---- listings ----


def _listing(db, n: int, *, vendor: str = "a", seen_hours: float = 1, **kw) -> None:
    db.add(TrackedListing(**{
        "vendor_id": vendor, "query_object_id": "gpu-x", "canonical_url": f"https://v.test/{vendor}/{n}",
        "title": f"Card {n}", "first_price": 100.0, "last_price": 100.0 + n, "observations_count": 1,
        "first_seen_at": NOW - timedelta(days=9), "last_seen_at": NOW - timedelta(hours=seen_hours), **kw}))


def test_listings_are_counted_filtered_and_paged_in_full(shop):
    """The status filter used to be applied after cutting the list to 500 rows."""
    with session_scope() as db:
        for h in (1, 2, 3):
            _obs(db, "gpu-x", "a", h, 100)
        for n in range(130):
            _listing(db, n)
        for n in range(200, 240):
            _listing(db, n, seen_hours=5)  # missed two clean runs
        _listing(db, 999, hidden=True)
        _listing(db, 1, vendor="b", seen_hours=500)  # a vendor with no second run proves nothing
    first = _html(shop, "/tracked")
    assert "For sale (131)" in first and "Ended or sold (40)" in first and "Hidden by you (1)" in first
    assert "1–100 of 131" in first and "page=2" in first
    second = _html(shop, "/tracked?page=2")
    assert "101–131 of 131" in second
    titles = re.findall(r'class="ltitle"[^>]*>([^<]+)<', first + second)
    assert len(titles) == 131
    assert re.findall(r'class="ltitle"[^>]*>([^<]+)<', _html(shop, "/tracked?q=card+23&status=all")) != []
    assert "Card 999" in _html(shop, "/tracked?status=hidden")
    assert "No listings match" in _html(shop, "/tracked?q=100%25")  # % is not a wildcard
    assert _html(shop, "/tracked?page=junk&sort=junk")


def test_product_listings_start_with_the_cheapest(shop):
    with session_scope() as db:
        _listing(db, 5), _listing(db, 2), _listing(db, 9, last_price=None)
    assert re.findall(r'class="ltitle"[^>]*>([^<]+)<', _html(shop, "/products/gpu-x/listings")) == ["Card 2", "Card 5", "Card 9"]


# ---- anomalies ----


@pytest.fixture
def inbox(shop):
    with session_scope() as db:
        for n, kind in enumerate(["target", "target", "outlier"], start=1):
            db.add(Anomaly(id=n, dedupe_key=str(n), kind=kind, severity="med", title=f"Anomaly {n}", summary="s", vendor_id="a",
                           query_object_id="gpu-x", job_id="j", detected_at=NOW - timedelta(minutes=n), details={}))
    return shop


def _status(aid: int) -> str:
    with session_scope() as db:
        return db.get(Anomaly, aid).status


def test_dismissing_moves_on_and_can_be_undone(inbox):
    html = _html(inbox, "/anomalies?id=1")
    nxt = re.search(r'name="action" value="dismiss">\s*<input type="hidden" name="next" value="([^"]+)"', html) \
        or re.search(r'name="action" value="confirm">\s*<input type="hidden" name="next" value="([^"]+)"', html)
    nxt = nxt[1].replace("&amp;", "&")
    assert "id=2" in nxt and "undo=1" in nxt
    after = _html(inbox, inbox.post("/anomalies/1/resolve", data={"action": "dismiss", "next": nxt}).location)
    assert "Undo" in after and _status(1) == "reviewed"
    inbox.post("/anomalies/1/resolve", data={"action": "reopen", "next": "/anomalies"})
    assert _status(1) == "open"


def test_bulk_dismiss_keeps_to_the_filter(inbox):
    inbox.post("/anomalies/dismiss", data={"kind": "target"})
    assert [_status(n) for n in (1, 2, 3)] == ["reviewed", "reviewed", "open"]
    inbox.post("/anomalies/dismiss", data={})
    assert _status(3) == "reviewed"
    assert "Nothing to review" in _html(inbox, "/anomalies")


# ---- setup pages ----


def test_vendor_health_and_switch(shop):
    with session_scope() as db:
        _obs(db, "gpu-x", "a", 1, 100)
        _obs(db, "gpu-x", "a", 2, None, error="ChallengePage")
    html = _html(shop, "/vendors")
    assert "1 of 2 runs worked" in html and "blocked" in html
    shop.post("/vendors/a/toggle")
    with session_scope() as db:
        assert db.get(Vendor, "a").enabled is False


def test_schedule_form_opens_for_the_product_you_came_from(shop):
    html = _html(shop, "/schedules?product=gpu-x")
    assert 'id="schedule-new" open' in html and '<option value="gpu-x" selected>' in html


@pytest.mark.parametrize(("expr", "words"), [
    ("*/15 * * * *", "Every 15 minutes"), ("0 * * * *", "Hourly at :00"), ("7 */6 * * *", "Every 6 hours at :07"),
    ("30 2 * * *", "Daily at 02:30"), ("0 9 * * 1", "Mondays at 09:00"), ("0 9 * * 1-5", "Weekdays at 09:00"),
    ("0 0 1 * *", "0 0 1 * *"), ("1,2 * * * *", "1,2 * * * *"), ("", ""),
])
def test_cron_in_words(expr, words):
    assert _cron_words(expr) == words


@pytest.mark.parametrize(("value", "text"), [
    (None, "—"), (1234.4, "$1,234"), (24.99, "$24.99"), (5.0, "$5"), (-12, "−$12"), (0, "$0"),
])
def test_money(value, text):
    assert _money_filter(value) == text


@pytest.mark.parametrize(("raw", "words"), [
    ("excluded_phrases_found: ['water block', 'read']", "Contains “water block”, “read”"),
    ("phrases_not_found: ['rtx 5080']", "Title lacks “rtx 5080”"),
    ("Price 40.0 not greater than MinimumValue 100.0", "$40 is at or below your minimum of $100"),
    ("Price 9000.0 greater than MaximumValue 5000.0", "$9,000 is above your maximum of $5,000"),
    ("missing required field(s): price", "No price on the page"), ("something new", "something new"),
])
def test_drop_reasons_in_words(raw, words):
    assert _drop_reason_filter(raw) == words
