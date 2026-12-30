from __future__ import annotations

import copy
import html
import json
import re
from pathlib import Path

from orchestrator.db import session_scope
from orchestrator.listing_activity import active_counts
from orchestrator.models import Job, QueryObject, Vendor
from orchestrator.panel.activity_runs import listings, observation
from orchestrator.panel.fmt import drop_group

RESULT = json.loads(
    (Path(__file__).parent / "fixtures" / "scrape_result.example.json").read_text(encoding="utf-8")
)
PATH = "/api/v1/ingest/scrape-results"
AUTH = {"Authorization": "Bearer test-token"}


def _listing(n: int, price: float) -> dict:
    return {"title": f"RTX 5090 card #{n}", "link": f"https://www.ebay.com/itm/{n}", "price": price, "extra": {}}


def _ingest(client, job_id: str, at: str, listings: list[dict], status: str = "ok") -> None:
    payload = copy.deepcopy(RESULT)
    payload.update(job_id=job_id, observed_at=at, observed_date=at[:10], status=status, listings=listings)
    assert client.post(PATH, json=payload, headers=AUTH).status_code == 202


def _seed_names():
    with session_scope() as db:
        db.add(Vendor(identifier="usa_ebay", name="eBay US", config={}))
        db.add(QueryObject(id="gpu-rtx-5090", content="RTX 5090"))


def _page(client, job_id: str) -> str:
    r = client.get(f"/activity/runs/{job_id}")
    assert r.status_code == 200
    return html.unescape(r.get_data(as_text=True))


def _row(page: str, n: int) -> str:
    """The kept-listings row of card ``n``."""
    return re.search(rf'<tr data-text="RTX 5090 card #{n}">.*?</tr>', page, re.S)[0]


def _changes(job_id: str):
    with session_scope() as db:
        return listings(db, db.get(Job, job_id), observation(db, job_id))


def test_run_page_shows_new_and_repriced_listings(client):
    """Compared with the previous clean run: #1 was repriced and #3 is new; an errored run in between is skipped."""
    _seed_names()
    _ingest(client, "run-1", "2026-09-01T08:00:00Z", [_listing(1, 2000.0), _listing(2, 2100.0)])
    _ingest(client, "run-err", "2026-09-01T14:00:00Z", [], status="error")
    _ingest(client, "run-2", "2026-09-01T20:00:00Z", [_listing(1, 1900.0), _listing(2, 2100.0), _listing(3, 2200.0)])

    page = _page(client, "run-2")
    assert "<h1>RTX 5090 at eBay US</h1>" in page
    assert 'href="/activity/runs/run-1"' in page  # compared against run-1, not the errored run
    assert "↓ $100" in _row(page, 1) and "from $2,000" in _row(page, 1)
    assert "New" in _row(page, 3)
    assert "New" not in _row(page, 2) and "from $" not in _row(page, 2)  # unchanged price, nothing to report
    assert "1 new, 1 repriced" in page

    found = _changes("run-2")
    assert (found.new, found.repriced, found.seen_before) == (1, 1, 2)
    assert found.previous.job_id == "run-1"


def test_listing_is_gone_only_after_missing_two_runs_in_a_row(client):
    """One miss is noted but not called gone (results shuffle); the second miss reports it gone, once."""
    _ingest(client, "run-1", "2026-09-01T08:00:00Z", [_listing(1, 2000.0), _listing(2, 2100.0)])
    _ingest(client, "run-2", "2026-09-01T14:00:00Z", [_listing(1, 2000.0)])
    _ingest(client, "run-3", "2026-09-01T20:00:00Z", [_listing(1, 2000.0)])
    _ingest(client, "run-4", "2026-09-02T02:00:00Z", [_listing(1, 2000.0)])

    first_miss = _page(client, "run-2")
    assert "Gone since" not in first_miss
    assert "1 listing from the run before isn't in this one" in first_miss

    second_miss = _page(client, "run-3")
    gone = second_miss[second_miss.index("Gone since"):second_miss.index("Listings it left out")]
    assert "RTX 5090 card #2" in gone
    assert [t.title for t in _changes("run-3").gone] == ["RTX 5090 card #2"]

    assert "Gone since" not in _page(client, "run-4")
    assert _changes("run-4").gone == []


def test_listing_stays_active_until_it_misses_two_runs(client):
    """A listing still counts as for sale after one missed run and no longer after two."""
    _seed_names()
    _ingest(client, "run-1", "2026-09-01T08:00:00Z", [_listing(1, 2000.0), _listing(2, 2100.0)])
    _ingest(client, "run-2", "2026-09-01T14:00:00Z", [_listing(1, 2000.0)])
    with session_scope() as db:
        assert active_counts(db) == {"gpu-rtx-5090": 2}

    _ingest(client, "run-3", "2026-09-01T20:00:00Z", [_listing(1, 2000.0)])
    with session_scope() as db:
        assert active_counts(db) == {"gpu-rtx-5090": 1}


def test_first_run_has_nothing_to_compare_against(client):
    """A product's first run at a vendor lists every listing as new rather than inventing a comparison."""
    _ingest(client, "run-first", "2026-09-01T08:00:00Z", [_listing(1, 2000.0)])
    page = _page(client, "run-first")
    assert "the first run of this product at" in page
    assert "New" in _row(page, 1)
    assert _changes("run-first").previous is None


def test_failed_run_page_says_what_went_wrong_and_compares_nothing(client):
    """A failed run shows the worker's error and no listings sections."""
    _ingest(client, "run-1", "2026-09-01T08:00:00Z", [_listing(1, 2000.0)])
    _ingest(client, "run-err", "2026-09-01T14:00:00Z", [], status="error")
    with session_scope() as db:
        job = db.get(Job, "run-err")
        job.error_type, job.error_message = "ChallengePage", "HTTP 403 from the vendor"
    page = _page(client, "run-err")
    assert "What went wrong" in page and "The vendor answered with a block page" in page
    assert "ChallengePage: HTTP 403 from the vendor" in page
    assert "Listings it kept" not in page
    assert _changes("run-err").compared is False


def test_drop_reasons_are_grouped():
    """The worker's raw drop reasons collapse into a few readable groups for the run summary."""
    assert drop_group("excluded_phrases_found: ['read']") == "excluded phrase"
    assert drop_group("phrases_not_found: ['rtx 5080']") == "search phrase missing"
    assert drop_group("Price 80.0 not greater than MinimumValue 100.0") == "below your minimum price"
    assert drop_group("Price 9000.0 greater than MaximumValue 5000.0") == "above your maximum price"
    assert drop_group("missing required field(s): price") == "missing details"
    assert drop_group("condition_for_parts: 'For parts'") == "sold for parts"
    assert drop_group("") == "other"


def test_run_that_does_not_exist_is_not_found(client):
    assert client.get("/activity/runs/abc123").status_code == 404
    assert client.post("/activity/runs/abc123/again").status_code == 404
    assert client.post("/activity/runs/abc123/cancel").status_code == 404


def test_gave_up_filter_shows_what_the_queue_set_aside(client, fake_redis, settings):
    """Runs the queue gave up on (and why) appear on the timeline under the gave-up filter only."""
    fake_redis.xadd(settings.deadletter_stream,
                    {"payload": json.dumps({"job_id": "job-dead-1"}), "reason": "max_attempts_exceeded"})
    page = client.get("/activity?show=gave-up").get_data(as_text=True)
    assert "Set aside by the queue" in page
    assert "Every attempt failed" in page
    assert "it can only be discarded" in page and ">Retry<" not in page  # no stored run to start again

    with session_scope() as db:
        db.add(Job(job_id="job-dead-1", vendor_id="usa_ebay", query_object_id="gpu-rtx-5090", status="dead"))
    page = client.get("/activity?show=gave-up").get_data(as_text=True)
    assert 'href="/activity/runs/job-dead-1"' in page and ">Retry<" in page

    assert "Set aside by the queue" not in client.get("/activity").get_data(as_text=True)
