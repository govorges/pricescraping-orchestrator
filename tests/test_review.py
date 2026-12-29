"""Claude's review of what needs a look: the facts it is shown, what it may decide, when a
decision is carried out, and the two ways in (the built-in reviewer and the review API)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from orchestrator.db import session_scope
from orchestrator.models import (
    Anomaly,
    Job,
    Listing,
    PriceObservation,
    QueryObject,
    ReviewDecision,
    ReviewRun,
    TrackedListing,
    Vendor,
)
from orchestrator.review import claude, decisions, evidence, passes

NOW = datetime.now(timezone.utc)


def _seed() -> dict:
    """One product at one vendor with four runs; the last has a box-only listing flagged as an
    outlier and a median that fell."""
    with session_scope() as db:
        db.add(Vendor(identifier="ebay", name="eBay"))
        db.add(QueryObject(id="gpu", content="RTX 4070 Super", minimum_value=300, maximum_value=900))
        for n, median in enumerate((589, 592, 585, 482)):
            at = NOW - timedelta(hours=6 * (4 - n))
            db.add(Job(job_id=f"j{n}", vendor_id="ebay", query_object_id="gpu", status="ok", node_id="n1",
                       created_at=at, result_at=at, duration_ms=40_000))
            db.add(PriceObservation(observed_at=at, observed_date=at.date(), vendor_id="ebay", query_object_id="gpu",
                                    job_id=f"j{n}", price_low=median - 40, price_median=median, listings_found=30,
                                    listings_kept=24, excluded=n == 3))
        tracked = TrackedListing(vendor_id="ebay", query_object_id="gpu", canonical_url="https://e/1",
                                 title="RTX 4070 Super BOX ONLY no card", first_price=310, last_price=310)
        db.add(tracked)
        db.flush()
        db.add(Listing(job_id="j3", title="RTX 4070 Super BOX ONLY no card", price=310, tracked_listing_id=tracked.id))
        db.add(Listing(job_id="j3", title="RTX 4070 Super 12GB", price=560))
        outlier = Anomaly(dedupe_key="o1", kind="outlier", severity="med", vendor_id="ebay", query_object_id="gpu",
                          job_id="j3", tracked_listing_id=tracked.id, title="A listing far below the rest",
                          summary="$310 against a median of $482")
        move = Anomaly(dedupe_key="m1", kind="move", severity="high", vendor_id="ebay", query_object_id="gpu",
                       job_id="j3", title="Median fell 18% in one run", summary="$589 to $482")
        db.add_all([outlier, move])
        db.flush()
        return {"outlier": f"anomaly:{outlier.id}", "move": f"anomaly:{move.id}", "tracked": tracked.id}


class FakeClaude:
    """Stands in for the Anthropic client: answers each item from ``answers`` by item key."""

    def __init__(self, answers: dict | None = None, default: dict | None = None, stop_reason: str = "end_turn"):
        self.answers, self.default, self.stop_reason = answers or {}, default, stop_reason
        self.requests: list[dict] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.requests.append(kwargs)
        asked = json.loads(kwargs["messages"][0]["content"])
        answer = self.answers.get(asked["item"]["key"], self.default) or {
            "decision": "leave", "confidence": "low", "finding": "Unclear.", "reasoning": "Not enough to go on.",
            "next_step": "Have a look yourself.", "phrase": ""}
        answer = {"next_step": "", "phrase": "", **answer}
        return SimpleNamespace(stop_reason=self.stop_reason, model="claude-test",
                               content=[SimpleNamespace(type="thinking", thinking=""),
                                        SimpleNamespace(type="text", text=json.dumps(answer))],
                               usage=SimpleNamespace(input_tokens=1200, output_tokens=90))


HIDE = {"decision": "hide_listing", "confidence": "high", "finding": "A box-only listing priced as a card.",
        "reasoning": "Its title says BOX ONLY and it is $172 under the median."}
REAL = {"decision": "confirm", "confidence": "medium", "finding": "Probably a real drop.",
        "reasoning": "The median fell from $589 to $482 with the usual number of listings."}


@pytest.fixture
def seeded(app, fake_redis):
    return _seed()


def _pass(app, fake, trigger="panel") -> SimpleNamespace | None:
    """Run one pass in the foreground and return its record as plain values."""
    with app.test_request_context("/"):
        run = passes.start(app, trigger=trigger, in_thread=False, client=fake)
        if run is None:
            return None
        return SimpleNamespace(**{c.name: getattr(run, c.name) for c in ReviewRun.__table__.columns})


def _decisions() -> dict[str, ReviewDecision]:
    with session_scope() as db:
        rows = db.scalars(select(ReviewDecision).order_by(ReviewDecision.id)).all()
        db.expunge_all()
        return {d.item_key: d for d in rows}


def _anomaly_status(key: str) -> str:
    with session_scope() as db:
        return db.get(Anomaly, int(key.split(":")[1])).status


# ---- what the reviewer is shown -----------------------------------------------------------


def test_evidence_for_an_outlier_has_the_listing_the_run_and_the_history(app, seeded, settings):
    with app.test_request_context("/"):
        from orchestrator import get_db

        db = get_db()
        item = decisions.find(db, settings, seeded["outlier"])
        facts = evidence.describe(db, settings, item)
        choices = decisions.options(settings, item)
    assert facts["the_listing"]["title"] == "RTX 4070 Super BOX ONLY no card"
    assert facts["product"]["price_band"] == {"from": 300, "to": 900, "follows_recent_median": False}
    assert [o["median"] for o in facts["earlier_runs_same_vendor"]] == [482, 585, 592, 589]
    assert facts["listings_kept_by_this_run"]["count"] == 2
    assert [c["name"] for c in choices] == ["hide_listing", "exclude_phrase", "dismiss", "leave"]
    assert not any(c["carried_out_without_a_person_when_confidence_is_high"] for c in choices)  # suggest mode
    json.dumps(facts)  # plain data


# ---- the built-in reviewer ----------------------------------------------------------------


def test_a_pass_records_a_suggestion_for_each_item_and_changes_nothing(app, seeded):
    fake = FakeClaude({seeded["outlier"]: HIDE, seeded["move"]: REAL})
    run = _pass(app, fake)
    assert (run.status, run.items_total, run.items_done, run.input_tokens) == ("done", 3, 3, 3600)
    made = _decisions()
    assert made[seeded["outlier"]].status == "suggested" and made[seeded["outlier"]].action_label == "Hide the listing"
    assert made[seeded["move"]].status == "suggested"
    assert made["unscheduled"].status == "left"  # an item with no action can only be left, with a next step
    assert _anomaly_status(seeded["outlier"]) == "open"
    # Claude could only answer with one of the item's own actions
    asked = {json.loads(r["messages"][0]["content"])["item"]["key"]: r for r in fake.requests}
    schema = asked[seeded["outlier"]]["output_config"]["format"]["schema"]
    assert schema["properties"]["decision"]["enum"] == ["hide_listing", "exclude_phrase", "dismiss", "leave"]
    assert asked[seeded["outlier"]]["fallbacks"] == "default"
    # nothing is waiting any more, so a second pass does not start
    assert _pass(app, fake) is None


def test_saying_yes_carries_a_suggestion_out_and_no_sets_it_aside(app, client, seeded):
    _pass(app, FakeClaude({seeded["outlier"]: HIDE, seeded["move"]: REAL}))
    made = _decisions()
    page = client.get("/").get_data(as_text=True)
    assert "Suggests: Hide the listing" in page and "A box-only listing priced as a card." in page

    assert client.post(f"/review/decisions/{made[seeded['outlier']].id}/accept").status_code == 303
    assert _anomaly_status(seeded["outlier"]) == "reviewed"
    with session_scope() as db:
        assert db.get(TrackedListing, seeded["tracked"]).hidden is True
    after = _decisions()[seeded["outlier"]]
    assert (after.status, after.settled_by, after.outcome) == ("applied", "person", "Listing hidden")

    client.post(f"/review/decisions/{made[seeded['move']].id}/decline")
    assert _decisions()[seeded["move"]].status == "declined"
    assert _anomaly_status(seeded["move"]) == "open"
    # a suggestion a person turned down is not made again
    with app.test_request_context("/"):
        from orchestrator import get_db

        assert seeded["move"] not in {i.key for i in passes.waiting(get_db(), app.config["SETTINGS"])}
    log = client.get("/review").get_data(as_text=True)
    assert "carried out after your yes" in log and "You said no" in log


def test_in_apply_mode_only_sure_decisions_on_allowed_actions_are_carried_out(app, seeded, settings):
    settings.review_mode = "apply"
    settings.review_apply_actions = "hide_listing,confirm,discard"
    _pass(app, FakeClaude({seeded["outlier"]: HIDE, seeded["move"]: REAL}))  # REAL is only medium confidence
    made = _decisions()
    assert (made[seeded["outlier"]].status, made[seeded["outlier"]].settled_by) == ("applied", "reviewer")
    assert _anomaly_status(seeded["outlier"]) == "reviewed"
    assert made[seeded["move"]].status == "suggested" and _anomaly_status(seeded["move"]) == "open"
    assert "discard" not in decisions.alone(settings)  # it cannot be undone, whatever the setting says


def test_an_action_outside_the_allowed_list_waits_for_a_person_even_when_sure(app, seeded, settings):
    settings.review_mode = "apply"
    phrase = {**HIDE, "decision": "exclude_phrase", "phrase": "box only"}
    _pass(app, FakeClaude({seeded["outlier"]: phrase}))
    d = _decisions()[seeded["outlier"]]
    assert (d.status, d.phrase) == ("suggested", "box only")
    with session_scope() as db:
        assert db.get(QueryObject, "gpu").exclude == []


def test_an_answer_that_cannot_be_used_is_noted_and_the_pass_goes_on(app, seeded):
    fake = FakeClaude({seeded["outlier"]: {**HIDE, "decision": "exclude_phrase", "phrase": ""}}, stop_reason="end_turn")
    run = _pass(app, fake)
    assert run.status == "done"
    d = _decisions()[seeded["outlier"]]
    assert d.status == "left" and d.finding == "Not reviewed" and "needs a phrase" in d.reasoning

    refused = FakeClaude(stop_reason="refusal")
    with pytest.raises(claude.Skipped):
        claude.judge(app.config["SETTINGS"], {"item": {"key": "x"}}, [{"name": "leave"}], client=refused)


def test_a_pass_stops_and_says_why_when_claude_cannot_be_asked(app, seeded, monkeypatch):
    def down(*a, **k):
        raise claude.Down("Claude's API refused the key. Check ANTHROPIC_API_KEY.")

    monkeypatch.setattr(claude, "judge", down)
    run = _pass(app, FakeClaude())
    assert (run.status, run.items_done) == ("failed", 0) and "refused the key" in run.error
    assert _decisions() == {}


def test_api_errors_become_messages_a_person_can_act_on(app, settings):
    import anthropic
    import httpx2

    def failing(status):
        def create(**kwargs):
            response = httpx2.Response(status, request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))
            cls = {401: anthropic.AuthenticationError, 429: anthropic.RateLimitError}[status]
            raise cls("nope", response=response, body=None)
        return SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create)))

    with pytest.raises(claude.Down, match="ANTHROPIC_API_KEY"):
        claude.judge(settings, {"item": {"key": "x"}}, [{"name": "leave"}], client=failing(401))
    with pytest.raises(claude.Down, match="rate limiting"):
        claude.judge(settings, {"item": {"key": "x"}}, [{"name": "leave"}], client=failing(429))


def test_without_credentials_the_panel_says_what_is_missing(client, seeded, monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE", "ANTHROPIC_FEDERATION_RULE_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", "/nonexistent")
    assert "not set up" in client.get("/").get_data(as_text=True)
    page = client.post("/review/start", follow_redirects=True).get_data(as_text=True)
    assert "Set ANTHROPIC_API_KEY" in page


# ---- the review API, for a Claude that runs somewhere else --------------------------------


def test_another_claude_can_read_the_items_and_post_decisions(client, seeded, settings):
    settings.review_mode = "apply"
    listed = client.get("/api/v1/review").get_json()
    assert listed["needs_review"] == 3 and "dismiss" in listed["carried_out_without_a_person"]
    one = next(i for i in listed["items"] if i["key"] == seeded["outlier"])
    assert one["needs_review"] and one["choices"] == ["hide_listing", "exclude_phrase", "dismiss", "leave"]

    facts = client.get(one["url"]).get_json()
    assert facts["the_listing"]["latest_price"] == 310 and facts["choices"][0]["name"] == "hide_listing"

    bad = client.post(one["decide"], json={"decision": "pause", "confidence": "high", "finding": "x", "reasoning": "y"})
    assert bad.status_code == 422 and "choose one of" in bad.get_json()["error"]

    done = client.post(one["decide"], json={**HIDE, "reviewer": "claude-code"})
    assert done.status_code == 201 and done.get_json()["result"] == "carried out"
    assert _anomaly_status(seeded["outlier"]) == "reviewed"
    assert client.get(one["url"]).status_code == 404  # settled, so no longer open
    assert client.get("/api/v1/review/decisions").get_json()["decisions"][0]["reviewer"] == "claude-code"

    # suggest_only records the decision and leaves the doing to a person
    move = client.post(f"/api/v1/review/items/{seeded['move']}/decision",
                       json={**REAL, "confidence": "high", "suggest_only": True}).get_json()
    assert move["decision"]["status"] == "suggested" and _anomaly_status(seeded["move"]) == "open"


def test_the_review_token_opens_the_review_api_and_nothing_else(client, seeded, settings):
    settings.panel_password, settings.review_token = "secret", "rv-token"
    bearer = {"Authorization": "Bearer rv-token"}
    assert client.get("/api/v1/review").status_code == 401
    assert client.get("/api/v1/review", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/api/v1/review", headers=bearer).status_code == 200
    assert client.get("/api/v1/vendors", headers=bearer).status_code == 401
    assert client.get("/", headers=bearer).status_code == 401


def test_runs_that_failed_for_good_are_reviewed_one_by_one(app, client, seeded, settings, fake_redis):
    settings.review_mode = "apply"
    with session_scope() as db:
        db.add(Job(job_id="dead-1", vendor_id="ebay", query_object_id="gpu", status="dead", attempt=3,
                   error_type="Timeout", error_message="page did not load"))
    payload = {"job_id": "dead-1", "attempt": 3, "vendor": {"identifier": "ebay"}, "query_object": {"id": "gpu"}}
    entry = fake_redis.xadd(settings.deadletter_stream, {"payload": json.dumps(payload), "reason": "max attempts"})
    listed = client.get("/api/v1/review").get_json()
    one = next(i for i in listed["items"] if i["key"] == f"dead:{entry}")
    assert one["title"] == "RTX 4070 Super at eBay failed for good" and one["choices"] == ["retry", "discard", "leave"]
    facts = client.get(one["url"]).get_json()
    assert facts["run"]["error"] == "page did not load" and facts["set_aside_because"] == "max attempts"
    # discarding cannot be undone, so even a sure decision waits for a person
    kept = client.post(one["decide"], json={"decision": "discard", "confidence": "high", "finding": "Stale.",
                                            "reasoning": "The product was scraped since."}).get_json()
    assert kept["decision"]["status"] == "suggested" and fake_redis.xlen(settings.deadletter_stream) == 1
    assert "Went through 1 of these one by one" in client.get("/").get_data(as_text=True)
