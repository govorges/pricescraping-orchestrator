from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx

from orchestrator import alerts
from orchestrator.db import session_scope
from orchestrator.models import Anomaly, Category, Job, QueryObject, TrackedListing

HOOK = "http://hook.test/x"


@pytest.fixture
def sent(settings, monkeypatch):
    settings.alert_webhook_url = HOOK
    settings.public_url = "https://panel.test/"
    events: list[dict] = []
    monkeypatch.setattr(alerts._pool, "submit", lambda fn, url, event: events.append(event))
    return events


def _product(target: float | None = 1000.0) -> None:
    with session_scope() as db:
        db.add(Category(id="c"))
        db.add(QueryObject(id="q", content="RTX 5090", target_price=target, category_id="c"))


def _ingest(client, job_id: str, *prices: float, hours: int = 0, title: str = "RTX 5090", **extra):
    at = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(hours=hours)
    listings = [
        {"title": f"{title} {i}", "link": f"https://v.test/itm/{i}", "price": p, "extra": extra}
        for i, p in enumerate(prices)
    ]
    r = client.post(
        "/api/v1/ingest/scrape-results", headers={"Authorization": "Bearer test-token"},
        json={"job_id": job_id, "vendor_id": "v", "query_object_id": "q", "status": "ok",
              "observed_at": at.isoformat(), "observed_date": at.date().isoformat(),
              "metrics": {"listings_found": len(prices), "listings_kept": len(prices),
                          "price_median": sorted(prices)[len(prices) // 2]},
              "listings": listings},
    )
    assert r.status_code == 202


def test_reaching_the_target_price_alerts_once(client, sent):
    _product()
    _ingest(client, "j1", 1200, 1300)
    assert sent == []
    _ingest(client, "j2", 950, 1300, hours=1)
    [event] = sent
    assert event["kind"] == "target" and event["link"] == "https://v.test/itm/0"
    assert "RTX 5090" in event["text"] and "$950" in event["text"]
    assert event["url"] == "https://panel.test/activity/runs/j2"  # the run's page, where it is settled
    assert json.dumps(event)  # serialisable as-is

    _ingest(client, "j3", 940, 1300, hours=2)  # still within target: already told
    _ingest(client, "j2", 950, 1300, hours=1)  # replay
    assert len(sent) == 1
    _ingest(client, "j4", 1200, 1300, hours=3)
    _ingest(client, "j5", 900, 1300, hours=4)  # left and came back
    assert len(sent) == 2


def test_implausible_and_auction_prices_do_not_meet_a_target(client, sent):
    _product()
    _ingest(client, "j1", 40, 1200, 1300, 1400)  # an empty box, below the outlier line
    _ingest(client, "j2", 900, 1200, hours=1, title="RTX 5090 current bid")
    assert not [e for e in sent if e["kind"] == "target"]


def test_no_target_no_alert(client, sent):
    _product(target=None)
    _ingest(client, "j1", 1, 2)
    assert sent == []


def test_alert_links_open_pages_that_exist(client, sent, settings):
    """The address an alert carries shows the thing it is about."""
    _product()
    _ingest(client, "j1", 950)
    [event] = sent
    page = client.get(event["url"].removeprefix("https://panel.test")).get_data(as_text=True)
    assert "listing at $950, within your $1,000 target" in page

    dead = alerts.dead_runs_event([Job(job_id="j9", vendor_id="v", query_object_id="q", error_message="gone")], settings)
    assert dead["url"] == "https://panel.test/activity?show=gave-up"
    assert client.get("/activity?show=gave-up").status_code == 200


def test_target_shows_in_review_and_rules_render(client, sent):
    _product()
    _ingest(client, "j1", 950)
    with session_scope() as db:
        aid = db.query(Anomaly).one().id
    page = client.get("/activity/review?kind=target").get_data(as_text=True)
    assert f'data-key="anomaly:{aid}"' in page
    assert "RTX 5090: listing at $950, within your $1,000 target" in page
    assert "Target price" in client.get("/activity/rules").get_data(as_text=True)


def test_severity_threshold(settings):
    def event(kind, severity, status="open"):
        a = Anomaly(id=1, kind=kind, severity=severity, status=status, title="t", summary="s",
                    query_object_id="q", vendor_id="v", details={})
        return alerts.anomaly_event(a, "p", settings)

    assert event("move", "med") is None
    assert event("move", "high") is not None
    assert event("move", "high", status="reviewed") is None  # handled automatically
    settings.alert_min_severity = "low"
    assert event("cut", "low") is not None


def test_nothing_is_sent_without_a_webhook(settings, monkeypatch):
    monkeypatch.setattr(alerts._pool, "submit", lambda *_: pytest.fail("sent"))
    alerts.send([{"title": "x"}], settings)


@respx.mock
def test_delivery_retries_outages_but_not_refusals():
    route = respx.post(HOOK).mock(side_effect=[httpx.ConnectError("x"), httpx.Response(503), httpx.Response(204)])
    assert alerts._deliver(HOOK, {"title": "t"}, backoff_s=0) is True
    assert route.call_count == 3
    route.reset()
    route.mock(side_effect=[httpx.Response(404)])
    assert alerts._deliver(HOOK, {"title": "t"}, backoff_s=0) is False
    assert route.call_count == 1


def test_late_result_does_not_turn_the_latest_price_back(client, settings):
    """A spooled result can arrive after newer ones."""
    _product(target=None)
    _ingest(client, "new", 900, hours=5)
    _ingest(client, "old", 1100, hours=1)
    with session_scope() as db:
        t = db.query(TrackedListing).one()
        assert (t.first_price, t.last_price, t.observations_count) == (1100, 900, 2)
        assert t.last_seen_at.hour == 5 and t.first_seen_at.hour == 1


def test_observations_returns_the_newest_rows(client, settings):
    _product(target=None)
    for h in range(4):
        _ingest(client, f"j{h}", 1000 + h, hours=h)
    rows = client.get("/api/v1/observations?limit=2").get_json()
    assert [r["job_id"] for r in rows] == ["j2", "j3"]
    assert len(client.get("/api/v1/observations?limit=junk").get_json()) == 4
