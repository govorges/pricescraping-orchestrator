"""The panel's side of vendors the orchestrator asks through their API: the setup form, the
trial call, where they show on Fleet, Today and a run's page, and their problems."""

from __future__ import annotations

import copy
import json
import re
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from orchestrator.db import session_scope
from orchestrator.models import ApiUsage, Job, QueryObject, Schedule, Vendor
from orchestrator.panel import fleet_vendors
from orchestrator.pull import config as setup
from orchestrator.pull import runner, search, usage
from orchestrator.pull.auth import Tokens
from orchestrator.runs import enqueue_run
from tests.test_pull import EBAY, ENV, FakeEbay, item

SCRAPE = {"url": {"start": "https://shop.test/s?q="}, "selectors": {"listings": "li.item", "price": {"css_selector": ".p", "type": "price"}}}

# the eBay setup of the fixture, typed into the form field by field
FORM = {
    "name": "eBay US", "homepage": "https://www.ebay.com", "enabled": "on", "mode": "api",
    "api_url": "https://api.ebay.com/buy/browse/v1/item_summary/search",
    "param": ["0", "1", "2", "3", "4", "5"],
    "param_name_0": "q", "param_value_0": "{{query}}",
    "param_name_1": "limit", "param_value_1": "{{page_size}}",
    "param_name_2": "offset", "param_value_2": "{{offset}}",
    "param_name_3": "filter", "param_value_3": "buyingOptions:{FIXED_PRICE}",
    "param_name_4": "filter", "param_value_4": "price:[{{price_min|0}}..{{price_max}}],priceCurrency:USD",
    "param_name_5": "filter", "param_value_5": "itemLocationCountry:US",
    "header": ["0"], "header_name_0": "X-EBAY-C-MARKETPLACE-ID", "header_value_0": "EBAY_US",
    "api_page_size": "200", "api_max_calls": "1", "api_max_offset": "9800",
    "api_auth": "client_credentials",
    "api_token_url": "https://api.ebay.com/identity/v1/oauth2/token", "api_scope": "https://api.ebay.com/oauth/api_scope",
    "api_client_id_env": "VENDOR_EBAY_CLIENT_ID", "api_client_secret_env": "VENDOR_EBAY_CLIENT_SECRET",
    "api_items": "itemSummaries", "api_total": "total",
    "afield": ["0", "1", "2", "3", "4", "5", "6"],
    "afield_name_0": "title", "afield_path_0": "title", "afield_type_0": "text", "afield_required_0": "on",
    "afield_name_1": "link", "afield_path_1": "itemWebUrl", "afield_type_1": "link", "afield_required_1": "on",
    "afield_name_2": "image", "afield_path_2": "image.imageUrl", "afield_type_2": "image",
    "afield_name_3": "price", "afield_path_3": "price.value", "afield_type_3": "price", "afield_required_3": "on",
    "afield_name_4": "shipping", "afield_path_4": "shippingOptions.0.shippingCost.value", "afield_type_4": "additive_price",
    "afield_name_5": "condition", "afield_path_5": "condition", "afield_type_5": "text", "afield_ignore_5": "on",
    "afield_name_6": "listing_format", "afield_path_6": "buyingOptions", "afield_type_6": "text", "afield_ignore_6": "on",
    "afield_map_6": "AUCTION=auction, FIXED_PRICE=buy_now",
    "api_per_day": "5000", "api_timezone": "America/Los_Angeles", "api_min_gap_ms": "250",
}


@pytest.fixture
def ebay(monkeypatch):
    """A stand-in for eBay that answers the panel's own calls, with the two variables set."""
    fake = FakeEbay([item(1, 500), item(2, 550), item(3, 90)])
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    real = httpx.Client  # the panel builds its own client; whatever it asks for, it gets the stand-in
    monkeypatch.setattr(fleet_vendors.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(fake)))
    monkeypatch.setattr(search, "TOKENS", Tokens())
    return fake


@pytest.fixture
def shop(client, fake_redis, ebay):
    with session_scope() as db:
        db.add(Vendor(identifier="usa_ebay", name="eBay US", config={**SCRAPE, **copy.deepcopy(EBAY)}))
        db.add(QueryObject(id="gpu", content="RTX 3080", minimum_value=200, maximum_value=600))
        db.flush()
        db.add(Schedule(id=1, vendor_id="usa_ebay", query_object_id="gpu", cron="0 * * * *"))
    return client


def _html(client, url: str, **kw) -> str:
    r = client.get(url, **kw)
    assert r.status_code == 200, (url, r.status_code)
    return r.get_data(as_text=True)


def _post(client, url: str, data: dict | None = None, **kw) -> str:
    r = client.post(url, data=data or {}, follow_redirects=True, **kw)
    assert r.status_code == 200, (url, r.status_code)
    return r.get_data(as_text=True)


def _config(identifier: str = "usa_ebay") -> dict:
    with session_scope() as db:
        return copy.deepcopy(db.get(Vendor, identifier).config)


def _limits():
    return setup.parse("usa_ebay", EBAY).api.limits


def _use(calls: int, spent: bool = False) -> None:
    with session_scope() as db:
        usage.add(db, "usa_ebay", _limits(), calls)
        if spent:
            usage.mark_spent(db, "usa_ebay", _limits())


def _run(settings, fake: FakeEbay) -> str:
    """One run of the product at the vendor, carried out against the stand-in."""
    with session_scope() as db:
        job_id = enqueue_run(db, db.get(Vendor, "usa_ebay"), db.get(QueryObject, "gpu"), scheduled_by="panel:run-product").job_id
    runner.run_waiting(settings, http=fake.client(), environ=ENV, sleep=lambda s: None, tokens=Tokens())
    return job_id


# ---- the form ----


def test_the_form_writes_the_same_setup_the_json_does(client, fake_redis, ebay):
    assert "eBay US is set up" in _post(client, "/fleet/vendors/new", {**FORM, "identifier": "usa_ebay"})
    saved = _config()
    assert saved["mode"] == "api" and "selectors" not in saved
    assert setup.parse("usa_ebay", saved).api == setup.parse("usa_ebay", EBAY).api
    assert saved["api"]["request"]["params"]["filter"] == EBAY["api"]["request"]["params"]["filter"]  # one row per part

    page = _html(client, "/fleet/vendors/usa_ebay")
    assert "asked by the orchestrator, through its API" in page
    for shown in ('value="https://api.ebay.com/buy/browse/v1/item_summary/search"', 'value="itemLocationCountry:US"',
                  'value="X-EBAY-C-MARKETPLACE-ID"', 'value="shippingOptions.0.shippingCost.value"',
                  'value="AUCTION=auction, FIXED_PRICE=buy_now"', 'value="America/Los_Angeles"',
                  "VENDOR_EBAY_CLIENT_SECRET is set"):
        assert shown in page, shown
    assert "the-secret" not in page and "the-id" not in page  # a key's value is never shown


def test_switching_keeps_both_setups(shop):
    scrape_form = {"name": "eBay US", "enabled": "on", "mode": "scrape", "url_start": "https://shop.test/s?q=", "listings": "li.row",
                   "field": ["0"], "field_name_0": "price", "field_css_0": ".p", "field_type_0": "price"}
    assert "eBay US is saved" in _post(shop, "/fleet/vendors/usa_ebay", scrape_form)
    saved = _config()
    assert "mode" not in saved and saved["selectors"]["listings"] == "li.row"
    assert saved["api"] == EBAY["api"]  # the API half was not on the form, and is still there
    assert "searched by workers, on its search page" in _html(shop, "/fleet/vendors/usa_ebay")
    with session_scope() as db:
        assert db.get(Vendor, "usa_ebay").pulled is False

    # and back, with the scraping fields left empty: that half stays as it was stored
    assert "eBay US is saved" in _post(shop, "/fleet/vendors/usa_ebay", {**FORM, "api_per_day": "4000"})
    saved = _config()
    assert saved["mode"] == "api" and saved["api"]["limits"]["per_day"] == 4000 and saved["selectors"]["listings"] == "li.row"


@pytest.mark.parametrize(("change", "says"), [
    ({"api_url": "http://api.shop.test/search"}, "https"),
    ({"api_client_secret_env": "AWS_SECRET_ACCESS_KEY"}, "VENDOR_"),
    ({"param_value_0": "{{nonsense}}"}, "nonsense"),
    ({"afield_type_3": "text"}, "price"),
])
def test_a_refused_setup_comes_back_as_typed_and_nothing_is_saved(shop, change, says):
    before = _config()
    page = _post(shop, "/fleet/vendors/usa_ebay", {**FORM, "api_scope": "https://typed.test/scope", **change})
    assert "That setup is not usable" in page and says in page
    assert 'value="https://typed.test/scope"' in page  # what was typed, not what is stored
    assert _config() == before


def test_pasted_json_keeps_the_half_it_leaves_out(client, fake_redis, ebay):
    with session_scope() as db:
        db.add(Vendor(identifier="usa_ebay", name="eBay US", config=SCRAPE))
    assert "eBay US is saved" in _post(client, "/fleet/vendors/usa_ebay", {"name": "eBay US", "enabled": "on", "config_json": json.dumps(EBAY)})
    saved = _config()
    assert saved["mode"] == "api" and saved["api"] == EBAY["api"] and saved["selectors"] == SCRAPE["selectors"]
    assert "eBay US is saved" in _post(client, "/fleet/vendors/usa_ebay", {"name": "eBay US", "enabled": "on", "config_json": json.dumps(SCRAPE)})
    saved = _config()
    assert "mode" not in saved and saved["api"] == EBAY["api"]


def test_refused_json_comes_back_in_its_box(shop):
    page = _post(shop, "/fleet/vendors/usa_ebay", {"config_json": '{"mode": "api", "api": {"request": {"url": "ftp://x"}}}'})
    assert "That setup is not usable" in page and "ftp://x" in page and "<details open>" in page
    assert "could not be read" in _post(shop, "/fleet/vendors/usa_ebay", {"config_json": "{nope"})


def test_a_new_vendor_keeps_its_id_and_name_when_refused(client, fake_redis, ebay):
    page = _post(client, "/fleet/vendors/new", {**FORM, "identifier": "usa_shop", "name": "The Shop", "api_url": "http://x.test"})
    assert "That setup is not usable" in page and 'value="usa_shop"' in page and 'value="The Shop"' in page
    with session_scope() as db:
        assert db.get(Vendor, "usa_shop") is None


def test_a_problems_buttons_are_not_inside_the_setup_form(shop, monkeypatch):
    """A form inside a form ends the outer one in every browser, which broke the page."""
    monkeypatch.delenv("VENDOR_EBAY_CLIENT_SECRET")
    page = _html(shop, "/fleet/vendors/usa_ebay")
    assert "its key is not set" in page
    depth = 0
    for tag in re.findall(r"<form\b|</form>", page):
        depth += 1 if tag == "<form" else -1
        assert depth in (0, 1), "a form is nested in another"
    assert page.index("Pause eBay US") < page.index('name="api_url"')


# ---- trying a setup ----


def test_ask_once_shows_what_came_back_counts_the_call_and_saves_nothing(shop, ebay):
    before = _config()
    form = {**FORM, "vendor_id": "usa_ebay", "try_words": "rtx 3080", "try_max": "600", "mode": "scrape"}
    part = _post(shop, "/fleet/vendors/try", form, headers={"HX-Request": "true"})
    assert "<html" not in part and '3 match "rtx 3080"' in part and "3 could be read" in part
    assert "RTX 3080 card #1" in part and "$500" in part and "listing_format: buy_now" in part
    assert "&#34;itemWebUrl&#34;" in part  # the first listing as the API sent it
    assert "1 of 5,000 calls made today" in part
    asked = ebay.searches[-1].url.params
    assert asked["q"] == "rtx 3080" and "price:[0..600]" in asked["filter"]
    assert _config() == before
    # the product's own band is not applied: the $90 one is listed too
    assert "$90" in _post(shop, "/fleet/vendors/try", {**form, "try_max": ""}, headers={"HX-Request": "true"})

    page = _post(shop, "/fleet/vendors/try", form)  # without the page's script, the same on a page of its own
    assert "<html" in page and '3 match "rtx 3080"' in page and "3 of 5,000 calls made today" in page


def test_ask_once_says_what_is_wrong(shop, ebay, monkeypatch):
    form = {**FORM, "vendor_id": "usa_ebay", "try_words": "rtx 3080"}
    hx = {"HX-Request": "true"}
    assert "Type some search words" in _post(shop, "/fleet/vendors/try", {**form, "try_words": " "}, headers=hx)
    assert "https" in _post(shop, "/fleet/vendors/try", {**form, "api_url": "http://x.test"}, headers=hx)
    assert not ebay.requests

    ebay.token_status = 401
    part = _post(shop, "/fleet/vendors/try", form, headers=hx)
    assert "did not accept the key" in part and "the-secret" not in part
    ebay.token_status = 200

    monkeypatch.delenv("VENDOR_EBAY_CLIENT_SECRET")
    assert "VENDOR_EBAY_CLIENT_SECRET is not set" in _post(shop, "/fleet/vendors/try", form, headers=hx)
    monkeypatch.setenv("VENDOR_EBAY_CLIENT_SECRET", "the-secret")

    _use(5000)
    searches = len(ebay.searches)
    part = _post(shop, "/fleet/vendors/try", form, headers=hx)
    assert "used up" in part and "nothing was asked" in part and len(ebay.searches) == searches


def test_an_unsaved_vendor_can_be_tried_and_nothing_is_counted(client, fake_redis, ebay):
    part = _post(client, "/fleet/vendors/try", {**FORM, "try_words": "rtx 3080"}, headers={"HX-Request": "true"})
    assert '3 match "rtx 3080"' in part and "calls made today" not in part
    with session_scope() as db:
        assert db.query(ApiUsage).count() == 0 and db.query(Vendor).count() == 0


# ---- where they show ----


def test_fleet_and_today_say_who_searches_a_vendor_and_how_many_calls_are_used(shop):
    with session_scope() as db:
        db.add(Vendor(identifier="usa_shop", name="Shop", config=SCRAPE))
    _use(312)
    vendors = _html(shop, "/fleet/vendors")
    assert "The orchestrator, its API" in vendors and "312 of 5,000 calls today" in vendors and "api.ebay.com" in vendors
    assert "Workers, its search page" in vendors and "https://shop.test/s?q=" in vendors
    fleet = _html(shop, "/fleet")
    assert "Vendor APIs" in fleet and "312 of 5,000 calls today" in fleet and "The orchestrator" in fleet
    today = _html(shop, "/")
    assert "Vendor APIs" in today and "312 of 5,000 calls today" in today
    assert "Its API" in _html(shop, "/fleet/vendors/usa_ebay")

    with session_scope() as db:
        db.get(Vendor, "usa_ebay").config = SCRAPE
    assert "Vendor APIs" not in _html(shop, "/fleet") and "Vendor APIs" not in _html(shop, "/")


def test_a_runs_page_says_the_orchestrator_carried_it_out(shop, settings, ebay):
    with session_scope() as db:
        waiting = enqueue_run(db, db.get(Vendor, "usa_ebay"), db.get(QueryObject, "gpu"), scheduled_by="t").job_id
    page = _html(shop, f"/activity/runs/{waiting}")
    assert "Waiting for the orchestrator to ask the API" in page and "Waiting for a free worker" not in page
    assert "1 waiting" in _html(shop, "/fleet")
    assert "waiting and no worker is online" not in _html(shop, "/")  # no worker is needed for it

    runner.run_waiting(settings, http=ebay.client(), environ=ENV, sleep=lambda s: None, tokens=Tokens())
    page = _html(shop, f"/activity/runs/{waiting}")
    assert "Carried out by" in page and "The orchestrator, through the vendor's API · 1 call" in page
    assert "in the API&#39;s answer" in page and "found on the page" not in page and "Not recorded" not in page
    assert "RTX 3080 card #1" in page
    assert "RTX 3080" in _html(shop, "/activity")


def test_a_failed_api_run_says_why_in_the_apis_words(shop, settings, ebay):
    ebay.token_status = 401
    job_id = _run(settings, ebay)
    page = _html(shop, f"/activity/runs/{job_id}")
    assert "Key refused" in page and "What was recorded" in page and "What the worker reported" not in page


# ---- their problems ----


def test_a_missing_key_is_one_problem_and_pausing_the_vendor_settles_it(shop, settings, ebay, monkeypatch):
    monkeypatch.delenv("VENDOR_EBAY_CLIENT_SECRET")
    for _ in range(4):  # each fails for want of the key; that is this problem, not a failing vendor
        with session_scope() as db:
            enqueue_run(db, db.get(Vendor, "usa_ebay"), db.get(QueryObject, "gpu"), scheduled_by="t")
        runner.run_waiting(settings, http=ebay.client(), sleep=lambda s: None, tokens=Tokens())
    with session_scope() as db:
        assert {j.error_type for j in db.query(Job)} == {"ApiKeyMissing"}
    today = _html(shop, "/")
    assert today.count("eBay US cannot be asked: its key is not set") == 1
    assert "VENDOR_EBAY_CLIENT_SECRET has no value" in today and "key not set" in today
    assert "is failing" not in today and "refusing the key" not in today
    assert "key not set" in _html(shop, "/fleet/vendors")

    r = shop.post("/attention/act", data={"key": "api:key:usa_ebay", "action": "pause", "next": "/"})
    assert r.status_code == 303
    with session_scope() as db:
        assert db.get(Vendor, "usa_ebay").enabled is False
    assert "its key is not set" not in _html(shop, "/")


def test_a_refused_key_is_a_failing_vendor(shop, settings, ebay):
    ebay.token_status = 401
    for _ in range(3):
        _run(settings, ebay)
    assert "eBay US&#39;s API is refusing the key" in _html(shop, "/")


def test_used_up_calls_are_a_warning_that_ends_by_itself(shop):
    _use(5000)
    today = _html(shop, "/")
    assert "eBay US has no API calls left today" in today and "5,000 of 5,000 made" in today and "start again by themselves" in today
    assert "no calls left" in today  # the side rail
    assert "none left; starts over" in _html(shop, "/fleet")

    with session_scope() as db:  # yesterday's count is not today's
        row = db.query(ApiUsage).one()
        row.day = (datetime.now(timezone.utc) - timedelta(days=3)).date()
    assert "no API calls left" not in _html(shop, "/") and "0 of 5,000 calls today" in _html(shop, "/fleet")

    _use(40, spent=True)  # the API itself said so, before the count got there
    assert "Its API says the limit is reached" in _html(shop, "/")


def test_a_setup_that_cannot_be_used_is_a_problem(shop):
    with session_scope() as db:
        broken = copy.deepcopy(EBAY)
        broken["api"]["request"]["url"] = "http://api.ebay.com/search"
        db.get(Vendor, "usa_ebay").config = broken
    assert "eBay US&#39;s API setup cannot be used" in _html(shop, "/")
    assert "setup cannot be used" in _html(shop, "/fleet/vendors") and "Its setup cannot be used" in _html(shop, "/fleet")
    page = _html(shop, "/fleet/vendors/usa_ebay")  # and its page still opens, to fix it
    assert 'value="http://api.ebay.com/search"' in page
