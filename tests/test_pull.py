"""Vendors the orchestrator asks through their API. A stand-in answers in eBay's place, with
answers shaped like eBay's, so nothing here needs a key or the network."""

from __future__ import annotations

import copy
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from orchestrator import scheduler
from orchestrator.db import session_scope
from orchestrator.models import (
    ApiUsage,
    DroppedListing,
    Job,
    Listing,
    PriceObservation,
    QueryObject,
    Schedule,
    Vendor,
)
from orchestrator.pull import config as setup
from orchestrator.pull import runner, search, template, usage
from orchestrator.pull.auth import Tokens, secret
from orchestrator.pull.errors import KeyMissing
from orchestrator.pull.read import amount, get_path
from orchestrator.runs import cancel_run, enqueue_run, has_open_run, purge_runs, reconcile_runs
from orchestrator.schemas import QueryObject as QuerySnapshot

# the setup the README hands out, so what is documented is what is tested
EBAY = json.loads((Path(__file__).parent.parent / "config" / "ebay_api.example.json").read_text(encoding="utf-8"))
ENV = {"VENDOR_EBAY_CLIENT_ID": "the-id", "VENDOR_EBAY_CLIENT_SECRET": "the-secret"}
TOKEN_URL, SEARCH_URL = EBAY["api"]["auth"]["token_url"], EBAY["api"]["request"]["url"]


def item(n: int, price: float = 500.0, **over) -> dict:
    base = {
        "itemId": f"v1|{n}|0",
        "title": f"RTX 3080 card #{n}",
        "itemWebUrl": f"https://www.ebay.com/itm/{n}?hash=abc",
        "image": {"imageUrl": f"https://i.ebayimg.com/{n}.jpg"},
        "price": {"value": f"{price:.2f}", "currency": "USD"},
        "shippingOptions": [{"shippingCostType": "FIXED", "shippingCost": {"value": "0.00", "currency": "USD"}}],
        "condition": "Used",
        "buyingOptions": ["FIXED_PRICE", "BEST_OFFER"],
    }
    base.update(over)
    return base


class FakeEbay:
    """Answers the token and search requests, and remembers every request it got."""

    def __init__(self, items: list[dict] | None = None, *, total: int | None = None):
        self.items = [item(1), item(2, 550)] if items is None else items
        self.total = total
        self.requests: list[httpx.Request] = []
        self.tokens = 0
        self.token_status = 200
        self.token_life = 7200
        self.search_answers: list[httpx.Response | Exception] = []  # used first, then the items

    @property
    def searches(self) -> list[httpx.Request]:
        return [r for r in self.requests if str(r.url).startswith(SEARCH_URL)]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if str(request.url) == TOKEN_URL:
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_client", "error_description": "client authentication failed"})
            self.tokens += 1
            return httpx.Response(200, json={"access_token": f"token-{self.tokens}", "expires_in": self.token_life, "token_type": "Application Access Token"})
        if self.search_answers:
            answer = self.search_answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        if request.headers.get("Authorization") != f"Bearer token-{self.tokens}":
            return httpx.Response(401, json={"errors": [{"message": "Invalid access token"}]})
        offset, limit = int(request.url.params.get("offset", 0)), int(request.url.params.get("limit", 50))
        total = len(self.items) if self.total is None else self.total
        page = self.items[offset:offset + limit]
        body: dict = {"total": total, "limit": limit, "offset": offset}
        if page:
            body["itemSummaries"] = page
        return httpx.Response(200, json=body)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))


def vendor_config(**api_over) -> setup.ApiVendorConfig:
    config = copy.deepcopy(EBAY)
    for path, value in api_over.items():
        here = config["api"]
        *parents, last = path.split("__")
        for step in parents:
            here = here[step]
        here[last] = value
    return setup.parse("usa_ebay", config)


def query(**over) -> QuerySnapshot:
    return QuerySnapshot(**{"id": "gpu", "Content": "RTX 3080", "MinimumValue": 200, "MaximumValue": 600, **over})


def pull(ebay: FakeEbay, vendor=None, q=None, **kw):
    kw.setdefault("tokens", Tokens())
    kw.setdefault("environ", ENV)
    kw.setdefault("sleep", lambda s: None)
    return search.run(vendor or vendor_config(), q or query(), ebay.client(), **kw)


# ---- the request ----


def test_a_search_signs_in_then_asks_with_the_products_words_and_band():
    ebay = FakeEbay()
    out = pull(ebay)
    token, asked = ebay.requests
    assert token.headers["Authorization"].startswith("Basic ") and b"grant_type=client_credentials" in token.content
    assert b"scope=https%3A%2F%2Fapi.ebay.com%2Foauth%2Fapi_scope" in token.content
    assert asked.headers["Authorization"] == "Bearer token-1" and asked.headers["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_US"
    params = asked.url.params
    assert params["q"] == "RTX 3080" and params["limit"] == "200" and params["offset"] == "0"
    assert params["filter"] == "buyingOptions:{FIXED_PRICE},price:[200..600],priceCurrency:USD,itemLocationCountry:US"
    assert out.error is None and out.calls == 1 and out.total == 2 and out.found == 2


def test_a_product_with_no_upper_price_sends_no_price_filter():
    ebay = FakeEbay()
    pull(ebay, q=query(MaximumValue=None))
    assert ebay.searches[0].url.params["filter"] == "buyingOptions:{FIXED_PRICE},itemLocationCountry:US"
    pull(ebay, q=query(MinimumValue=0))
    assert "price:[0..600],priceCurrency:USD" in ebay.searches[1].url.params["filter"]


def test_placeholders():
    values = {"query": "a b", "price_max": None, "price_min": ""}
    assert template.fill("x={{query}}", values) == "x=a b"
    assert template.fill("{{ query }}", values) == "a b"
    assert template.fill("to {{price_max}}", values) is None
    assert template.fill("to {{price_max|999}}", values) == "to 999"
    assert template.fill("from {{price_min|}}", values) == "from "
    assert template.fill("buyingOptions:{FIXED_PRICE}", values) == "buyingOptions:{FIXED_PRICE}"
    assert template.build_params({"a": "{{price_max}}", "b": ["{{price_max}}", "k"], "c": ["{{price_max}}"]}, values) == [("b", "k")]
    assert [template.number(n) for n in (200.0, 199.5, 199.99, None)] == ["200", "199.5", "199.99", None]


# ---- reading the answer ----


def test_listings_are_read_by_their_paths_and_shipping_is_added():
    ebay = FakeEbay([item(1, 500, shippingOptions=[{"shippingCost": {"value": "12.50"}}]), item(2, 550, shippingOptions=[])])
    first, second = pull(ebay).listings
    assert (first.title, first.link, first.image) == ("RTX 3080 card #1", "https://www.ebay.com/itm/1?hash=abc", "https://i.ebayimg.com/1.jpg")
    assert first.price == 512.5 and second.price == 550.0
    assert first.extra == {"condition": "Used", "listing_format": "buy_now"}


def test_the_apis_words_are_mapped_and_an_auction_wins_over_buy_it_now():
    ebay = FakeEbay([item(1, buyingOptions=["FIXED_PRICE", "AUCTION"]), item(2, buyingOptions=["CLASSIFIED_AD"])])
    first, second = pull(ebay).listings
    assert first.extra["listing_format"] == "auction" and second.extra["listing_format"] == "CLASSIFIED_AD"


def test_the_products_filter_decides_what_is_kept_and_says_why():
    ebay = FakeEbay([
        item(1), item(2, 100), item(3, 900), item(4, title="RTX 3080 waterblock"), item(5, title="GTX 1080"),
        item(6) | {"price": None}, item(7, condition="RTX 3080 waterblock"),
    ])
    out = pull(ebay, q=query(Exclude=["waterblock"]))
    assert out.found == 7 and [x.title for x in out.listings] == ["RTX 3080 card #1", "RTX 3080 card #7"]
    reasons = [d.reason for d in out.dropped]
    assert "not greater than MinimumValue" in reasons[0] and "greater than MaximumValue" in reasons[1]
    assert reasons[2].startswith("excluded_phrases_found") and reasons[3].startswith("phrases_not_found")
    assert reasons[4] == "missing required field(s): price"
    # the condition line is not searched for phrases (ignore_filter), so listing 7 stays


def test_paths_and_amounts():
    data = {"a": [{"b": 1}, {"b": 2}], "c": {"d": "x"}}
    assert get_path(data, "a.1.b") == 2 and get_path(data, "a.-1.b") == 2 and get_path(data, "c.d") == "x"
    assert get_path(data, "a.5.b") is None and get_path(data, "c.d.e") is None and get_path(data, "z") is None
    assert [amount(v) for v in (12.5, "12.50", "$1,299.00", "Free shipping", "soon", None, True)] == [12.5, 12.5, 1299.0, 0.0, None, None, None]


def test_nothing_matching_is_a_result_and_a_missing_list_is_not():
    out = pull(FakeEbay([]))
    assert out.error is None and out.found == 0 and out.total == 0
    ebay = FakeEbay()
    ebay.search_answers = [httpx.Response(200, json={"href": "x", "items": []})]
    out = pull(ebay)
    assert out.error.type == "ApiAnswerChanged" and "itemSummaries" in str(out.error) and "href, items" in str(out.error)


# ---- paging ----


def test_paging_stops_at_the_total_the_call_limit_and_the_listing_limit():
    items = [item(n) for n in range(1, 8)]
    ebay = FakeEbay(items)
    out = pull(ebay, vendor_config(request__page_size=3, request__max_calls=10))
    assert [r.url.params["offset"] for r in ebay.searches] == ["0", "3", "6"] and out.found == 7 and out.calls == 3
    ebay = FakeEbay(items)
    assert pull(ebay, vendor_config(request__page_size=3, request__max_calls=2)).found == 6
    ebay = FakeEbay(items)
    assert pull(ebay, vendor_config(request__page_size=3, request__max_calls=10), max_calls=1).calls == 1
    ebay = FakeEbay(items)
    out = pull(ebay, vendor_config(request__page_size=3, request__max_calls=10), max_listings=4)
    assert out.found == 4 and out.calls == 2
    ebay = FakeEbay(items, total=100)
    assert pull(ebay, vendor_config(request__page_size=3, request__max_calls=10, request__max_offset=3)).calls == 2


def test_a_request_that_cannot_page_is_asked_once_and_repeats_are_not_counted_twice():
    params = {"q": "{{query}}"}
    ebay = FakeEbay([item(1), item(1), item(2)])
    out = pull(ebay, vendor_config(request__params=params, request__page_size=1, request__max_calls=5))
    assert out.calls == 1 and out.found == 2  # one call; the repeated listing is one listing


def test_the_gap_between_calls_is_kept():
    waits: list[float] = []
    pull(FakeEbay([item(n) for n in range(1, 6)]), vendor_config(request__page_size=2, request__max_calls=3), sleep=waits.append)
    assert waits == [0.25, 0.25]


# ---- signing in ----


def test_a_token_is_reused_renewed_before_it_ends_and_asked_again_after_a_401():
    now = [0.0]
    tokens, ebay = Tokens(clock=lambda: now[0]), FakeEbay()
    pull(ebay, tokens=tokens)
    pull(ebay, tokens=tokens)
    assert ebay.tokens == 1
    now[0] = 7200 - 59  # inside the last minute of its life
    pull(ebay, tokens=tokens)
    assert ebay.tokens == 2
    ebay.tokens = 3  # the API has withdrawn token-2: the next request gets a 401
    out = pull(ebay, tokens=tokens)
    assert out.error is None and out.calls == 2 and ebay.tokens == 4


def test_failures_are_named():
    ebay = FakeEbay()
    ebay.token_status = 401
    out = pull(ebay)
    assert out.error.type == "ApiSignInFailed" and "client authentication failed" in str(out.error) and out.calls == 0

    assert pull(FakeEbay(), environ={"VENDOR_EBAY_CLIENT_ID": "x"}).error.type == "ApiKeyMissing"

    for status, kind in ((403, "ApiRefused"), (429, "ApiLimitReached"), (400, "ApiError")):
        ebay = FakeEbay()
        ebay.search_answers = [httpx.Response(status, json={"errors": [{"message": "Insufficient permissions"}]})]
        out = pull(ebay)
        assert out.error.type == kind and "Insufficient permissions" in str(out.error) and out.calls == 1


def test_a_timeout_or_a_server_error_is_tried_again_twice():
    ebay = FakeEbay()
    ebay.search_answers = [httpx.ReadTimeout("slow"), httpx.Response(503, text="busy")]
    out = pull(ebay)
    assert out.error is None and out.calls == 3 and out.found == 2
    ebay = FakeEbay()
    ebay.search_answers = [httpx.Response(500, text="no")] * 3
    out = pull(ebay)
    assert out.error.type == "ApiError" and out.calls == 3 and "failed 3 times" in str(out.error)


def test_a_failure_on_a_later_page_keeps_what_was_read():
    ebay = FakeEbay([item(n) for n in range(1, 6)])
    vendor = vendor_config(request__page_size=2, request__max_calls=3)
    tokens = Tokens()
    pull(ebay, vendor, tokens=tokens, max_calls=1)
    ebay.requests.clear()
    ebay.search_answers = []
    calls = {"n": 0}

    def second_fails() -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            ebay.search_answers.append(httpx.Response(403, text="stop"))

    out = pull(ebay, vendor, tokens=tokens, before_call=second_fails)
    assert out.error.type == "ApiRefused" and out.found == 2 and len(out.listings) == 2


# ---- the setup ----


def test_only_a_vendors_own_variables_can_be_named():
    for name in ("SECRET_KEY", "ANTHROPIC_API_KEY", "vendor_ebay", "VENDOR_x"):
        with pytest.raises(ValueError, match="VENDOR_"):
            vendor_config(auth__client_id_env=name)
    with pytest.raises(KeyMissing):
        secret("INGEST_TOKEN", {"INGEST_TOKEN": "t"})  # refused even if the setup got past the check


@pytest.mark.parametrize(("change", "says"), [
    ({"request__url": "http://api.ebay.com/x"}, "must start with https://"),
    ({"auth__token_url": "http://api.ebay.com/t"}, "must start with https://"),
    ({"request__params": {"q": "{{words}}"}}, "unknown placeholder {{words}}"),
    ({"response__fields": [{"name": "title", "path": "title"}]}, "read as the price"),
    ({"response__fields": [{"name": "p", "path": "a", "type": "price"}, {"name": "p", "path": "b"}]}, "same name"),
    ({"auth__client_secret_env": ""}, "names of both variables"),
    ({"request__page_size": 0}, "greater than or equal to 1"),
])
def test_an_unusable_setup_says_what_is_wrong(change, says):
    with pytest.raises(ValueError, match=says):
        vendor_config(**change)


def test_a_setup_without_a_mode_is_a_scraping_one():
    assert setup.mode_of({}) == "scrape" and setup.mode_of(None) == "scrape" and setup.mode_of(EBAY) == "api"
    scrape = {"url": {"start": "https://shop.example/s?q="}, "selectors": {"listings": "li"}}
    setup.check("v", scrape)
    setup.check("v", {**scrape, "api": EBAY["api"]})  # the API half may be kept beside it, unchecked
    with pytest.raises(ValueError, match="search address is missing"):
        setup.check("v", {"url": {"start": ""}, "selectors": {"listings": "li"}})
    with pytest.raises(ValueError):
        setup.check("v", {"mode": "api"})
    vendor = Vendor(identifier="v", config={**scrape, **EBAY})
    assert vendor.pulled and set(vendor.snapshot()) == {"identifier", "metadata", "url", "selectors"}


# ---- runs ----


@pytest.fixture
def shop(settings, fake_redis, monkeypatch):
    monkeypatch.setattr(scheduler, "_settings", settings)
    with session_scope() as db:
        db.add(Vendor(identifier="usa_ebay", name="eBay US", config=copy.deepcopy(EBAY)))
        db.add(QueryObject(id="gpu", content="RTX 3080", minimum_value=200, maximum_value=600))
        db.flush()
        db.add(Schedule(id=1, vendor_id="usa_ebay", query_object_id="gpu", cron="0 * * * *"))
    return fake_redis


def start(**kw) -> str:
    with session_scope() as db:
        return enqueue_run(db, db.get(Vendor, "usa_ebay"), db.get(QueryObject, "gpu"), scheduled_by="t", **kw).job_id


def carry_out(settings, ebay: FakeEbay, **kw) -> int:
    kw.setdefault("tokens", Tokens())
    return runner.run_waiting(settings, http=ebay.client(), environ=ENV, sleep=lambda s: None, **kw)


def test_an_api_vendors_run_never_touches_the_queue_and_is_stored_like_a_workers(settings, shop):
    job_id = start()
    assert shop.xlen("scrape.jobs") == 0
    with session_scope() as db:
        job = db.get(Job, job_id)
        assert (job.source, job.status, job.msg_id, job.node_id) == ("api", "queued", None, None)
        assert has_open_run(db, "usa_ebay", "gpu")
    ebay = FakeEbay([item(1, 500), item(2, 550), item(3, 90), item(4, 520, condition="For parts or not working")])
    assert carry_out(settings, ebay) == 1
    with session_scope() as db:
        job = db.get(Job, job_id)
        assert (job.status, job.api_calls, job.error_type, job.node_id) == ("ok", 1, None, None)
        assert job.result_at is not None and job.duration_ms is not None
        obs = db.scalar(select(PriceObservation).where(PriceObservation.job_id == job_id))
        assert (obs.listings_found, obs.listings_kept, obs.price_low, obs.price_median) == (4, 2, 500.0, 525.0)
        kept = db.scalars(select(Listing).where(Listing.job_id == job_id).order_by(Listing.price)).all()
        assert [(x.price, x.listing_type, x.tracked_listing_id is not None) for x in kept] == [(500.0, "buy_now", True), (550.0, "buy_now", True)]
        reasons = sorted(d.reason for d in db.scalars(select(DroppedListing).where(DroppedListing.job_id == job_id)))
        assert reasons[0].startswith("Price 90.0 not greater") and reasons[1].startswith("condition_for_parts")
        assert db.get(ApiUsage, ("usa_ebay", usage.today(setup.parse("usa_ebay", EBAY).api.limits))).calls == 1
        assert not has_open_run(db, "usa_ebay", "gpu")
    assert carry_out(settings, ebay) == 0  # nothing left waiting


def test_a_runs_options_are_its_schedules(settings, shop):
    with session_scope() as db:
        db.get(Vendor, "usa_ebay").config = {**copy.deepcopy(EBAY), "api": {**copy.deepcopy(EBAY["api"]), "request": {**EBAY["api"]["request"], "page_size": 2, "max_calls": 1}}}
    ebay = FakeEbay([item(n) for n in range(1, 8)])
    job_id = start(options={"max_pages": 3, "max_listings": 5, "headless": None})
    carry_out(settings, ebay)
    with session_scope() as db:
        job = db.get(Job, job_id)
        assert job.options == {"max_pages": 3, "max_listings": 5} and job.api_calls == 3
        assert db.scalar(select(PriceObservation).where(PriceObservation.job_id == job_id)).listings_found == 5


def test_the_days_limit_stops_asking_and_the_schedule_waits_for_tomorrow(settings, shop, caplog):
    limits = setup.parse("usa_ebay", EBAY).api.limits
    with session_scope() as db:
        usage.add(db, "usa_ebay", limits, 5000)
    ebay = FakeEbay()
    job_id = start()
    carry_out(settings, ebay)
    assert ebay.requests == []  # nothing was sent, not even a sign-in
    with session_scope() as db:
        job = db.get(Job, job_id)
        assert (job.status, job.error_type, job.api_calls) == ("error", "ApiLimitReached", 0)
        assert job.error_message == "Today's calls are used up (5000 of 5000)"
    with caplog.at_level(logging.INFO):
        scheduler._run_schedule(1)
    with session_scope() as db:
        assert db.scalar(select(Job.job_id).where(Job.status == "queued")) is None
    assert "no API calls left today" in caplog.text
    with session_scope() as db:  # the count belongs to its day: tomorrow starts at nothing
        assert not usage.of(db, "usa_ebay", limits, now=usage.next_day_at(limits)).spent


def test_the_api_saying_stop_ends_the_day_whatever_our_count_says(settings, shop):
    ebay = FakeEbay()
    ebay.search_answers = [httpx.Response(429, json={"errors": [{"message": "The request limit has been reached for the resource."}]})]
    first, second = start(), start()
    carry_out(settings, ebay)
    with session_scope() as db:
        a, b = db.get(Job, first), db.get(Job, second)
        assert (a.error_type, a.api_calls) == ("ApiLimitReached", 1) and "request limit has been reached" in a.error_message
        assert (b.error_type, b.api_calls) == ("ApiLimitReached", 0)
        assert b.error_message == "Today's calls are used up (1 of 5000)"
    assert len(ebay.searches) == 1


def test_a_refused_key_fails_the_run_with_its_reason(settings, shop):
    ebay = FakeEbay()
    ebay.search_answers = [httpx.Response(403, json={"errors": [{"message": "Insufficient permissions to fulfill the request."}]})]
    job_id = start()
    carry_out(settings, ebay)
    with session_scope() as db:
        job = db.get(Job, job_id)
        assert (job.status, job.error_type) == ("error", "ApiRefused") and "Insufficient permissions" in job.error_message
        assert db.scalar(select(PriceObservation).where(PriceObservation.job_id == job_id)).listings_kept == 0


def test_a_missing_variable_is_named_and_no_secret_or_token_is_ever_written(settings, shop, caplog):
    job_id = start()
    with caplog.at_level(logging.DEBUG):
        runner.run_waiting(settings, http=FakeEbay().client(), environ={"VENDOR_EBAY_CLIENT_ID": "the-id"}, tokens=Tokens())
        second = start()
        carry_out(settings, FakeEbay())
    with session_scope() as db:
        job = db.get(Job, job_id)
        assert job.error_type == "ApiKeyMissing" and job.error_message == "The variable VENDOR_EBAY_CLIENT_SECRET is not set"
        assert db.get(Job, second).status == "ok"
        stored = json.dumps([[j.error_message, j.options] for j in db.scalars(select(Job))])
    for hidden in ("the-secret", "token-1", "the-id"):
        assert hidden not in caplog.text and hidden not in stored


def test_cancel_purge_and_reconcile_leave_api_runs_alone(settings, shop):
    waiting, asking, old = start(), start(), start()
    with session_scope() as db:
        db.get(Job, asking).status = "running"
        db.get(Job, old).created_at = datetime(2020, 1, 1, tzinfo=timezone.utc)
        db.flush()
        assert reconcile_runs(db, settings=settings) == []  # not "lost": it was never on the queue
        assert db.get(Job, old).status == "queued"
        assert cancel_run(db, db.get(Job, old), settings=settings) == 0 and db.get(Job, old).status == "canceled"
        purge_runs(db, settings=settings)
        assert (db.get(Job, waiting).status, db.get(Job, asking).status) == ("canceled", "running")
    assert carry_out(settings, FakeEbay()) == 0  # canceled runs are not carried out


def test_runs_a_stopped_process_left_half_done_are_run_again(settings, shop):
    job_id = start()
    with session_scope() as db:
        db.get(Job, job_id).status = "running"
    assert carry_out(settings, FakeEbay()) == 0
    assert runner.recover() == 1
    assert carry_out(settings, FakeEbay()) == 1
    with session_scope() as db:
        assert db.get(Job, job_id).status == "ok"


def test_a_broken_setup_or_a_vanished_product_fails_the_run_and_the_next_one_still_runs(settings, shop):
    first = start()
    with session_scope() as db:
        db.get(Vendor, "usa_ebay").config = {"mode": "api", "api": {"request": {"url": "nope"}}}
    carry_out(settings, FakeEbay())
    with session_scope() as db:
        job = db.get(Job, first)
        assert job.status == "error" and job.error_message.startswith("The vendor's API setup is not usable")
        db.get(Vendor, "usa_ebay").config = copy.deepcopy(EBAY)
    assert carry_out(settings, FakeEbay()) == 0
    second = start()
    carry_out(settings, FakeEbay())
    with session_scope() as db:
        assert db.get(Job, second).status == "ok"


def test_a_schedule_starts_api_runs_and_a_reload_keeps_the_schedulers_own_jobs(settings, shop):
    scheduler._run_schedule(1)
    with session_scope() as db:
        job = db.scalar(select(Job))
        assert (job.source, job.schedule_id, job.scheduled_by) == ("api", 1, "scheduler:cron")
    sched = scheduler.start_scheduler(settings)
    try:
        sched.pause()
        sched.add_job(lambda: None, "interval", minutes=30, id="review")
        scheduler.reload_jobs()
        assert {"reconcile", "api-runs", "review", "schedule:1"} <= {j.id for j in sched.get_jobs()}
    finally:
        scheduler.shutdown()
