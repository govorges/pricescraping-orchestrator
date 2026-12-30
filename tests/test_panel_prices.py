"""The Prices section of the panel: what its pages show and what its forms and buttons do,
where the older test files (products, insights, prices, cost per frame) don't already say."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from html import unescape

import pytest
from sqlalchemy import event

from orchestrator.db import get_engine, session_scope
from orchestrator.models import (
    Anomaly,
    Category,
    CategorySchedule,
    DroppedListing,
    Job,
    ListingPricePoint,
    PriceObservation,
    QueryObject,
    Schedule,
    TrackedListing,
    Vendor,
)
from orchestrator.panel import prices_forms as forms

CONFIG = {"url": {"start": "https://v.test/?q="}, "selectors": {"listings": "li"}}
NOW = datetime.now(timezone.utc)

# every page of the section that needs nothing to exist
PAGES = ["/prices", "/prices?category=nope&show=priced&sort=price&dir=asc", "/prices?show=unpriced&sort=junk&dir=junk",
         "/prices/new", "/prices/new?category=nope", "/prices/listings", "/prices/listings?state=hidden&q=x&page=9",
         "/prices/cost-per-frame", "/prices/cost-per-frame?vendor=nope&mode=junk&res=junk&price=junk",
         "/prices/categories/new"]
DOWNLOADS = ["/prices/export.csv", "/prices/export.json", "/prices/export.csv?category=nope",
             "/prices/cost-per-frame/export.csv", "/prices/cost-per-frame/export.json"]


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Cost per frame fetches its benchmarks from the web when none are stored; here that fails at once."""
    from orchestrator import benchmarks
    from orchestrator.panel import prices as view

    def unreachable():
        raise RuntimeError("no network in tests")

    monkeypatch.setattr(view, "get_gpu_benchmarks",
                        lambda db, **kw: benchmarks.get_gpu_benchmarks(db, fetch=unreachable, **kw))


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


def _html(client, url: str, status: int = 200) -> str:
    r = client.get(url)
    assert r.status_code == status, (url, r.status_code)
    return r.get_data(as_text=True)


def _after(client, response) -> str:
    """The page a POST sends the browser to, which carries what the action said."""
    assert response.status_code == 303, response.status_code
    return _html(client, response.headers["Location"])


def _run(db, qid: str, vendor: str, hours_ago: float, median: float | None, *, low: float | None = None,
         kept: int = 3, error: str | None = None) -> str:
    at = NOW - timedelta(hours=hours_ago)
    job_id = f"{qid}-{vendor}-{hours_ago}"
    db.add(Job(job_id=job_id, vendor_id=vendor, query_object_id=qid, status="error" if error else "ok",
               error_type=error, created_at=at, result_at=at))
    db.add(PriceObservation(job_id=job_id, vendor_id=vendor, query_object_id=qid, observed_at=at,
                            observed_date=at.date(), status="error" if error else "ok", price_median=median,
                            price_mean=median, price_low=low if low is not None else median, listings_kept=kept,
                            listings_found=kept + 2))
    return job_id


def _listing(db, n: int, *, vendor: str = "a", qid: str = "gpu-x", seen_hours: float = 1, **kw) -> TrackedListing:
    t = TrackedListing(**{
        "vendor_id": vendor, "query_object_id": qid, "canonical_url": f"https://v.test/{vendor}/{n}",
        "title": f"Card {n}", "first_price": 100.0, "last_price": 100.0 + n, "observations_count": 1,
        "first_seen_at": NOW - timedelta(days=9), "last_seen_at": NOW - timedelta(hours=seen_hours), **kw})
    db.add(t)
    return t


def _titles(html: str) -> list[str]:
    return re.findall(r'<a href="/prices/listings/\d+">([^<]+)</a>', html)


# ---- nothing stored yet ----


@pytest.mark.parametrize("url", PAGES)
def test_every_page_renders_on_an_empty_database(client, url):
    """No product, vendor, run or listing: every page still renders, and says what it will show."""
    html = _html(client, url)
    assert "<h1" in html and "Traceback" not in html


@pytest.mark.parametrize("url", DOWNLOADS)
def test_every_download_works_on_an_empty_database(client, url):
    r = client.get(url)
    assert r.status_code == 200 and "attachment" in r.headers["Content-Disposition"]
    if url.split("?")[0].endswith(".json"):
        assert r.get_json() == []
    else:
        assert len(r.get_data(as_text=True).strip().splitlines()) == 1  # the heading row alone


def test_empty_pages_say_what_they_will_show_and_offer_the_first_step(client):
    html = _html(client, "/prices")
    assert "No products yet" in html and 'href="/prices/new">Add a product</a>' in html
    assert "0 products in 0 categories" in html
    assert "No listings match" in _html(client, "/prices/listings")
    html = _html(client, "/prices/cost-per-frame")
    assert "The benchmarks could not be fetched" in html and "no network in tests" in html


def test_pages_of_things_that_do_not_exist_are_not_found(client):
    for url in ("/prices/p/nope", "/prices/p/nope/listings", "/prices/p/nope/settings", "/prices/p/nope/export.csv",
                "/prices/listings/1", "/prices/categories/nope", "/prices/categories/nope/export.json",
                "/prices/export.xml", "/prices/cost-per-frame/export.xml"):
        assert client.get(url).status_code == 404, url
    for url in ("/prices/p/nope/run", "/prices/p/nope/settings", "/prices/p/nope/apply-exclusions",
                "/prices/p/nope/delete", "/prices/listings/1/hide", "/prices/listings/1/unhide",
                "/prices/listings/1/delete", "/prices/categories/nope", "/prices/categories/nope/apply-exclusions",
                "/prices/categories/nope/delete"):
        assert client.post(url).status_code == 404, url


def test_a_product_that_never_ran_has_every_page(shop):
    """One product, no runs: its three pages, its category's page and its downloads all work."""
    assert "It has not run yet" in _html(shop, "/prices/p/gpu-x")
    assert "No listings match" in _html(shop, "/prices/p/gpu-x/listings")
    assert "No vendor has run it yet" in _html(shop, "/prices/p/gpu-x/settings")
    assert "RTX 5080" in _html(shop, "/prices/categories/gpu")
    assert shop.get("/prices/p/gpu-x/export.json").get_json() == []
    assert shop.get("/prices/categories/gpu/export.json").get_json() == []
    html = _html(shop, "/prices")
    assert "Never ran" in html and "No price yet" in html


# ---- the product list ----


def _priced_shop():
    with session_scope() as db:
        db.add_all([QueryObject(id="gpu-y", content="RX 9070", category_id="gpu"),
                    QueryObject(id="cpu-z", content="Ryzen 9800X3D"), QueryObject(id="gpu-w", content="Arc B580", category_id="gpu")])
        _run(db, "gpu-x", "a", 24 * 9, 1000)
        _run(db, "gpu-x", "a", 1, 900, low=850)  # down 10%
        _run(db, "gpu-y", "a", 24 * 9, 500)
        _run(db, "gpu-y", "a", 2, 600)  # up 20%
        _run(db, "cpu-z", "b", 3, 400)  # one run: a price, no change yet


def _order(html: str) -> list[str]:
    return re.findall(r'<tr data-text="[^"]* ([\w-]+)">', html)


def test_product_list_shows_price_change_and_last_run(shop):
    _priced_shop()
    html = _html(shop, "/prices")
    row = html[html.index('data-text="RTX 5080 gpu-x"'):]
    row = row[:row.index("</tr>")]
    assert '<span class="tag">$900</span>' in row and "10.0%" in row and 'class="num down"' in row
    assert "$850" in row and 'href="/activity/runs/gpu-x-a-1"' in row and "1 vendor" in row
    assert "4 products in 1 category" in html
    # what moved is in the side column, biggest first, each linked to its product
    rail = html[html.index("<h2>Got cheaper</h2>"):]
    assert rail.index("RTX 5080") < rail.index("<h2>Got dearer</h2>") < rail.index("RX 9070")
    assert "<h2>No price yet</h2>" in rail and "Arc B580" in rail[rail.index("<h2>No price yet</h2>"):]
    # exactly one yellow field per row: the current price
    assert row.count('class="tag"') == 1


def test_product_list_sorts_and_filters(shop):
    _priced_shop()
    # the default order is the biggest move first; a product with no figure comes last in its group
    assert _order(_html(shop, "/prices")) == ["gpu-y", "gpu-x", "gpu-w", "cpu-z"]
    assert _order(_html(shop, "/prices?sort=price")) == ["gpu-x", "gpu-y", "gpu-w", "cpu-z"]
    assert _order(_html(shop, "/prices?sort=price&dir=asc")) == ["gpu-y", "gpu-x", "gpu-w", "cpu-z"]
    assert _order(_html(shop, "/prices?sort=name")) == ["gpu-w", "gpu-x", "gpu-y", "cpu-z"]
    assert _order(_html(shop, "/prices?sort=change")) == ["gpu-x", "gpu-y", "gpu-w", "cpu-z"]
    html = _html(shop, "/prices?sort=price")
    assert 'href="/prices?sort=price&amp;dir=asc"' in html  # the column sorted by turns round on a click
    assert 'href="/prices?sort=name"' in html
    assert _order(_html(shop, "/prices?show=priced")) == ["gpu-y", "gpu-x", "cpu-z"]
    assert _order(_html(shop, "/prices?show=unpriced")) == ["gpu-w"]
    html = _html(shop, "/prices?show=unpriced&category=-")
    assert "No product matches" in html and 'href="/prices">Show every product</a>' in html
    # filters carry over when the category changes
    assert 'href="/prices?category=gpu&amp;show=priced"' in _html(shop, "/prices?show=priced")


def test_product_list_shows_what_runs_next_and_what_needs_review(shop):
    with session_scope() as db:
        db.add_all([QueryObject(id="cpu-z", content="Ryzen 9800X3D"),
                    Schedule(id=1, vendor_id="a", query_object_id="cpu-z", cron="0 */6 * * *"),
                    CategorySchedule(id=1, category_id="gpu", vendor_id=None, cron="0 4 * * 1"),
                    QueryObject(id="loose", content="Loose thing")])
        job = _run(db, "gpu-x", "a", 1, 900)
        db.add(Anomaly(dedupe_key="1", kind="move", severity="med", title="Median moved", summary="s", vendor_id="a",
                       query_object_id="gpu-x", job_id=job, details={}))
    html = _html(shop, "/prices")
    rows = {qid: html[html.index(f' {qid}">'):].split("</tr>")[0] for qid in ("gpu-x", "cpu-z", "loose")}
    assert "Not scheduled" not in rows["gpu-x"] and "Not scheduled" not in rows["cpu-z"]  # category's, and its own
    assert re.search(r'<span class="lbl">in \d', rows["gpu-x"]) and re.search(r'<span class="lbl">in \d', rows["cpu-z"])
    assert '<a href="/activity/schedules?product=loose">Not scheduled</a>' in rows["loose"]
    assert '<a class="warn" href="/activity/review?product=gpu-x">1 to review</a>' in rows["gpu-x"]
    # the category's schedule sits on its heading, in words, with a button that runs it and comes back here
    head = html[html.index('<tr class="grp">'):].split("</tr>")[0]
    assert "GPUs" in head and "next in" in head and 'action="/activity/schedules/category/1/run"' in head
    assert 'name="next" value="/prices"' in head and 'href="/prices/categories/gpu">Edit</a>' in head


def _count_queries(client, url: str) -> int:
    seen = []

    def note(conn, cursor, statement, *rest):
        seen.append(statement)

    engine = get_engine()
    event.listen(engine, "before_cursor_execute", note)
    try:
        assert client.get(url).status_code == 200
    finally:
        event.remove(engine, "before_cursor_execute", note)
    return len(seen)


def test_list_pages_do_not_query_once_per_row(shop):
    """The product list, both listing pages and a category ask the database the same handful of
    questions however many products, runs and listings there are."""
    with session_scope() as db:
        db.add(CategorySchedule(id=1, category_id="gpu", vendor_id=None, cron="0 4 * * 1"))
        for n in range(40):
            qid = f"gpu-{n}"
            db.add(QueryObject(id=qid, content=f"Card model {n}", category_id="gpu" if n % 2 else None))
            db.add(Schedule(vendor_id="a", query_object_id=qid, cron="0 */6 * * *"))
            for h in (30, 20, 10):
                _run(db, qid, "a", h, 500 + n + h)
                _run(db, qid, "b", h + 1, 480 + n + h)
            _listing(db, n, qid=qid)
            _listing(db, 100 + n, qid=qid, vendor="b")
    # about eleven of each are the frame's own (the status in the top bar)
    for url, limit in (("/prices", 40), ("/prices/listings", 25), ("/prices/p/gpu-1/listings", 30),
                       ("/prices/categories/gpu", 25), ("/prices/p/gpu-1", 45), ("/prices/cost-per-frame", 30)):
        n = _count_queries(shop, url)
        assert n <= limit, (url, n)


# ---- adding and changing a product ----


def test_new_product_needs_only_a_name(shop):
    r = shop.post("/prices/new", data={"content": "RTX 5090 Ti", "category_id": "gpu"})
    assert r.status_code == 303 and r.location.endswith("/prices/p/gpu-rtx-5090-ti")
    assert "RTX 5090 Ti added. Run it now, or give it a schedule" in _html(shop, r.location)
    shop.post("/prices/new", data={"content": "RTX 5090 Ti", "category_id": "gpu"})
    with session_scope() as db:
        assert db.get(QueryObject, "gpu-rtx-5090-ti-2") is not None  # same name, its own id
        assert db.query(Schedule).count() == 0  # scheduling it is a separate step, on Activity
        q = db.get(QueryObject, "gpu-rtx-5090-ti")
        assert (q.minimum_value, q.maximum_value, q.target_price, q.include, q.exclude) == (0.0, None, None, [], [])


def test_new_product_form_starts_in_the_category_it_was_opened_from(shop):
    assert '<option value="gpu" selected>GPUs</option>' in _html(shop, "/prices/new?category=gpu")
    # with a single category it is the likely one; with two, nothing is assumed
    assert '<option value="gpu" selected>' in _html(shop, "/prices/new")
    with session_scope() as db:
        db.add(Category(id="cpu", name="CPUs"))
    assert " selected>" not in _html(shop, "/prices/new")


@pytest.mark.parametrize(("data", "says"), [
    ({"content": " "}, "Give the product a name"),
    ({"content": "X", "minimum_value": "500", "maximum_value": "100"}, "The highest price has to be above the lowest price"),
    ({"content": "X", "minimum_value": "-5"}, "below zero"),
    ({"content": "X", "target_price": "-1"}, "target price"),
    ({"content": "X", "id": "has space"}, "can only use letters"),
    ({"content": "X", "id": "gpu-x"}, "already a product with the short name"),
])
def test_a_refused_product_comes_back_as_typed(shop, data, says):
    data = {"exclude": "refurbished\nfor parts", "category_id": "gpu"} | data
    r = shop.post("/prices/new", data=data)
    assert r.status_code == 400
    html = r.get_data(as_text=True)
    assert says in html
    assert "refurbished\nfor parts</textarea>" in html and '<option value="gpu" selected>' in html
    with session_scope() as db:
        assert db.query(QueryObject).count() == 1


def test_saving_settings_untouched_changes_nothing(shop):
    """Every stored value reappears in the form in a shape that saves back to the same value."""
    form = _html(shop, "/prices/p/gpu-x/settings").split('action="/prices/p/gpu-x/settings"')[1].split("</form>")[0]
    data = dict(re.findall(r'<input[^>]*?name="(\w+)"[^>]*?value="([^"]*)"', form))
    data |= dict(re.findall(r'<textarea[^>]*?name="(\w+)"[^>]*>([^<]*)</textarea>', form))
    data["category_id"] = re.search(r'<option value="([^"]*)" selected', form)[1]
    assert (data["minimum_value"], data["maximum_value"], data["target_price"]) == ("200.5", "10000", "1000")
    assert "Changes saved" in _after(shop, shop.post("/prices/p/gpu-x/settings", data=data))
    with session_scope() as db:
        q = db.get(QueryObject, "gpu-x")
        assert (q.content, q.minimum_value, q.maximum_value, q.target_price) == ("RTX 5080", 200.5, 10000, 1000)
        assert (q.include, q.exclude, q.category_id, q.dynamic_band) == (["GeForce"], ["Ti"], "gpu", False)


def test_saving_settings_stores_every_field(shop):
    r = shop.post("/prices/p/gpu-x/settings", data={
        "content": "RTX 5080 Super", "category_id": "", "include": "GeForce\n\nGeForce\n16GB ", "exclude": "",
        "minimum_value": "", "maximum_value": "2500", "target_price": "", "dynamic_band": "on"})
    assert r.status_code == 303 and r.location.endswith("/prices/p/gpu-x/settings")
    with session_scope() as db:
        q = db.get(QueryObject, "gpu-x")
        assert (q.content, q.category_id, q.include, q.exclude) == ("RTX 5080 Super", None, ["GeForce", "16GB"], [])
        assert (q.minimum_value, q.maximum_value, q.target_price, q.dynamic_band) == (0.0, 2500, None, True)


def test_refused_settings_leave_the_product_as_it_was(shop):
    r = shop.post("/prices/p/gpu-x/settings", data={"content": "Changed", "minimum_value": "900", "maximum_value": "100"})
    assert r.status_code == 400
    html = r.get_data(as_text=True)
    assert "The highest price has to be above the lowest price" in html
    assert 'value="Changed"' in html and 'value="900"' in html  # what was typed is still in the form
    assert "<h1>RTX 5080</h1>" in html or ">RTX 5080</h1>" in html  # the page is still about the stored product
    with session_scope() as db:
        q = db.get(QueryObject, "gpu-x")
        assert (q.content, q.minimum_value, q.maximum_value) == ("RTX 5080", 200.5, 10000)


def test_settings_show_the_band_in_use_and_what_the_category_adds(shop):
    with session_scope() as db:
        c = db.get(Category, "gpu")
        c.extra_exclude, c.maximum_value_ceiling = ["broken", "Ti"], 5000
        _run(db, "gpu-x", "a", 1, 900)
    html = _html(shop, "/prices/p/gpu-x/settings")
    rail = html[html.index("<h2>Band in use</h2>"):]
    assert "Alpha" in rail and "to $5,000" in rail and "$10,000" not in rail
    assert 'Narrowed by the limits of <a href="/prices/categories/gpu">GPUs</a>' in rail
    also = rail[rail.index("<h2>Also left out</h2>"):].split("</section>")[0]
    assert "broken" in also and ">Ti<" not in also and "Ti," not in also  # only what the category adds


def test_settings_show_each_vendors_band_when_it_follows_the_price(shop):
    """The checkbox turns the option on; the side column then shows the band each vendor's next run gets."""
    with session_scope() as db:
        for hours, median in ((3, 240), (2, 260), (1, 250)):
            _run(db, "gpu-x", "a", hours, median)
    assert 'name="dynamic_band" checked' not in _html(shop, "/prices/p/gpu-x/settings")
    shop.post("/prices/p/gpu-x/settings", data={"content": "RTX 5080", "dynamic_band": "on", "minimum_value": "100",
                                                "maximum_value": "2000", "category_id": "gpu"})
    html = _html(shop, "/prices/p/gpu-x/settings")
    assert re.search(r'<input type="checkbox" name="dynamic_band"[^>]* checked', html)
    rail = html[html.index("<h2>Band in use</h2>"):].split("</section>")[0]
    assert "follows each vendor" in rail and "Alpha" in rail
    assert "from its median of $250 over the last" in rail and "$175 to $750" in rail


def test_run_now_covers_every_vendor_once(shop, fake_redis):
    said = _after(shop, shop.post("/prices/p/gpu-x/run"))
    assert "RTX 5080: run queued at Alpha and Beta" in said
    said = _after(shop, shop.post("/prices/p/gpu-x/run"))  # still open: must not queue a second copy
    assert "RTX 5080 already has a run open at every vendor" in said
    with session_scope() as db:
        assert sorted(j.vendor_id for j in db.query(Job)) == ["a", "b"]  # not the vendor that is off
    assert fake_redis.xlen("scrape.jobs") == 2


def test_run_now_uses_the_options_of_the_products_own_schedule(shop, fake_redis):
    with session_scope() as db:
        db.add(Schedule(id=7, vendor_id="a", query_object_id="gpu-x", cron="0 */6 * * *", options={"max_pages": 2}))
    shop.post("/prices/p/gpu-x/run")
    with session_scope() as db:
        jobs = {j.vendor_id: j for j in db.query(Job)}
        assert jobs["a"].schedule_id == 7 and jobs["b"].schedule_id is None
        assert jobs["a"].scheduled_by == "panel:run-product"


def test_run_now_does_not_redirect_off_site(shop):
    r = shop.post("/prices/p/gpu-x/run", data={"next": "//evil.test/"})
    assert r.location.endswith("/prices/p/gpu-x")


def test_run_now_says_when_the_queue_cannot_be_reached(shop, monkeypatch):
    def down(*a, **k):
        raise ConnectionError("redis is down")

    monkeypatch.setattr("orchestrator.queue.build_redis", down)
    said = _after(shop, shop.post("/prices/p/gpu-x/run"))
    assert "The run could not be started" in said
    with session_scope() as db:
        assert db.query(Job).count() == 0


def test_applying_left_out_phrases_says_how_many_listings_it_hid(shop):
    with session_scope() as db:
        _listing(db, 1, title="RTX 5080 Ti Founders")
        _listing(db, 2, title="RTX 5080 Founders")
    said = _after(shop, shop.post("/prices/p/gpu-x/apply-exclusions"))
    assert "1 stored listing hidden and taken out of the prices" in said
    said = _after(shop, shop.post("/prices/p/gpu-x/apply-exclusions"))
    assert "No stored listing contains a phrase that is left out" in said
    with session_scope() as db:
        assert [t.title for t in db.query(TrackedListing).filter_by(hidden=True)] == ["RTX 5080 Ti Founders"]


def test_deleting_a_product_says_what_went_with_it(shop):
    with session_scope() as db:
        db.add(Schedule(vendor_id="a", query_object_id="gpu-x", cron="0 */6 * * *"))
    r = shop.post("/prices/p/gpu-x/delete")
    assert r.status_code == 303 and r.location.endswith("/prices")
    assert "RTX 5080 deleted, along with 1 schedule" in _html(shop, r.location)


# ---- one product ----


def _history():
    with session_scope() as db:
        _run(db, "gpu-x", "a", 24 * 60, 1200, low=1100)
        _run(db, "gpu-x", "a", 24 * 9, 1000, low=950)
        _run(db, "gpu-x", "a", 1, 900, low=850)
        _run(db, "gpu-x", "b", 2, 1100, low=1050)
        _listing(db, 5), _listing(db, 2), _listing(db, 9, vendor="b", listing_type="auction", last_price=20.0)


def test_product_page_shows_the_price_the_vendors_and_the_cheapest_listings(shop):
    _history()
    html = _html(shop, "/prices/p/gpu-x")
    assert '<span class="tag big">$1,000</span>' in html and "Median across 2 vendors" in html  # median of 900 and 1,100
    by_vendor = html[html.index("<h2>By vendor</h2>"):].split("</table>")[0]
    assert by_vendor.index("Alpha") < by_vendor.index("Beta")
    assert '<span class="tag">$900</span>' in by_vendor and '<span class="tag">$1,100</span>' in by_vendor
    assert 'href="/fleet/vendors/a"' in by_vendor
    # cheapest to buy now leaves the auction out; the lowest ever is across every run
    figs = html[html.index('<div class="figs">'):].split("</div>\n\n")[0]
    assert "$102" in figs and "$850" in figs and "across 4 runs" in figs
    assert html.count('class="tag big"') == 1


def test_product_chart_covers_the_period_asked_for(shop):
    """30 days by default; the pills change it, and the table under the chart holds the same runs."""
    _history()

    def runs(url: str) -> int:
        html = _html(shop, url)
        table = html[html.index("The same numbers as a table"):].split("</table>")[0]
        return table.count("<tr>") - 1

    assert runs("/prices/p/gpu-x") == 3
    assert runs("/prices/p/gpu-x?range=7") == 2
    assert runs("/prices/p/gpu-x?range=all") == 4 == runs("/prices/p/gpu-x?range=90")
    assert runs("/prices/p/gpu-x?range=junk") == 3
    html = _html(shop, "/prices/p/gpu-x?range=7")
    assert '<a class="pill" href="/prices/p/gpu-x?range=7#chart" aria-current="true">7 days</a>' in html
    # one line per vendor in a stable order, then the cheapest to buy anywhere
    legend = html[html.index('<div class="legend"'):].split("</div>")[0]
    assert re.findall(r"</i>([A-Za-z]+)", legend) == ["Alpha", "Beta", "Lowest"]


def test_product_chart_says_so_when_the_period_has_no_run(shop):
    with session_scope() as db:
        _run(db, "gpu-x", "a", 24 * 60, 1200)
    html = _html(shop, "/prices/p/gpu-x?range=7")
    assert "No run in this period has a price. Try a longer one." in html
    assert "It has not run yet" not in html


def test_a_run_left_out_of_the_trend_is_listed_but_not_drawn(shop):
    with session_scope() as db:
        _run(db, "gpu-x", "a", 5, 900)
        job = _run(db, "gpu-x", "a", 1, 90)
        db.flush()
        db.query(PriceObservation).filter_by(job_id=job).one().excluded = True
    html = _html(shop, "/prices/p/gpu-x")
    assert "Left out of the trend" in html
    assert '<span class="tag big">$900</span>' in html
    drawn = json.loads(unescape(re.search(r"data-chart='([^']*)'", html)[1]))
    assert [(s["name"], [p[1] for p in s["points"]]) for s in drawn["series"]] == [("Alpha", [900.0]), ("Lowest", [900.0])]


def test_product_page_shows_what_needs_a_look_and_what_runs_it(shop):
    with session_scope() as db:
        db.add(Schedule(id=1, vendor_id="a", query_object_id="gpu-x", cron="0 */6 * * *", enabled=False))
        db.add(CategorySchedule(id=1, category_id="gpu", vendor_id=None, cron="0 4 * * 1"))
        job = _run(db, "gpu-x", "a", 1, 900)
        for n in range(5):
            db.add(Anomaly(dedupe_key=str(n), kind="move", severity="med", title=f"Median moved {n}", summary="s",
                           vendor_id="a", query_object_id="gpu-x", job_id=job, details={},
                           detected_at=NOW - timedelta(minutes=n)))
    html = _html(shop, "/prices/p/gpu-x")
    look = html[html.index("<h2>Needs a look</h2>"):].split("</section>")[0]
    assert look.count('class="look') == 3 and "2 more to review" in look
    assert 'href="/activity/review?product=gpu-x"' in look
    assert 'action="/act"' in look or "name=\"key\"" in look  # settling them is the attention system's form
    rail = html[html.index("<h2>Schedule</h2>"):].split("</section>")[0]
    assert "switched off" in rail and 'action="/activity/schedules/product/1/run"' in rail
    assert 'action="/activity/schedules/category/1/run"' in rail and "in GPUs" in rail
    assert 'href="/activity/schedules?product=gpu-x"' in rail


def test_product_listings_start_with_the_cheapest(shop):
    with session_scope() as db:
        _listing(db, 5), _listing(db, 2), _listing(db, 9, last_price=None)
    assert _titles(_html(shop, "/prices/p/gpu-x/listings")) == ["Card 2", "Card 5", "Card 9"]
    assert _titles(_html(shop, "/prices/p/gpu-x/listings?sort=price_desc")) == ["Card 5", "Card 2", "Card 9"]


def test_product_listings_tell_what_the_latest_run_left_out(shop):
    with session_scope() as db:
        _run(db, "gpu-x", "a", 9, 900)
        job = _run(db, "gpu-x", "a", 1, 900)
        db.add(DroppedListing(job_id="gpu-x-a-9", title="Old drop", reason="Price 12.0 not greater than minimum 200.5"))
        db.add(DroppedListing(job_id=job, title="RTX 5080 Ti box only", reason="Price 12.0 not greater than minimum 200.5"))
    html = _html(shop, "/prices/p/gpu-x/listings")
    assert "1 listing left out by the latest run, and why" in html
    assert "RTX 5080 Ti box only" in html and "Old drop" not in html
    assert f'href="/activity/runs/{job}"' in html
    assert ">$12 is at or below your minimum of $200<" in html  # the reason is in words


# ---- listings ----


def test_listings_are_counted_filtered_and_paged_in_full(shop):
    with session_scope() as db:
        for h in (1, 2, 3):
            _run(db, "gpu-x", "a", h, 100)
        for n in range(130):
            _listing(db, n)
        for n in range(200, 240):
            _listing(db, n, seen_hours=5)  # missed two clean runs
        _listing(db, 999, hidden=True)
        _listing(db, 1, vendor="b", seen_hours=500)  # a vendor with no second run proves nothing
    first = _html(shop, "/prices/listings")
    for words in ("For sale <span>131</span>", "Ended or sold <span>40</span>", "Hidden by you <span>1</span>"):
        assert words in first
    assert "Page 1 of 2 · 131 listings" in first and 'href="/prices/listings?page=2"' in first
    second = _html(shop, "/prices/listings?page=2")
    assert "Page 2 of 2" in second
    assert len(_titles(first)) == 100 and len(_titles(first) + _titles(second)) == 131
    assert _titles(_html(shop, "/prices/listings?q=card+23&state=all")) != []
    assert len(_titles(_html(shop, "/prices/listings?state=ended"))) == 40
    assert _titles(_html(shop, "/prices/listings?state=hidden")) == ["Card 999"]
    assert _titles(_html(shop, "/prices/listings?vendor=b")) == ["Card 1"]
    html = _html(shop, "/prices/listings?q=100%25")  # % is not a wildcard
    assert "No listings match" in html and "Clear the filters" in html
    assert _html(shop, "/prices/listings?page=junk&sort=junk&state=junk")
    # the tab carries how many are for sale
    assert re.search(r'Listings <span class="lbl">131</span>', first)


def test_listings_filter_by_product_and_kind(shop):
    with session_scope() as db:
        db.add(QueryObject(id="gpu-y", content="RX 9070"))
        _listing(db, 1, listing_type="auction"), _listing(db, 2, listing_type="buy_now"), _listing(db, 3, qid="gpu-y")
        _listing(db, 4, qid="gone")  # its product was deleted
    assert _titles(_html(shop, "/prices/listings?product=gpu-y")) == ["Card 3"]
    assert _titles(_html(shop, "/prices/listings?type=auction")) == ["Card 1"]
    assert _titles(_html(shop, "/prices/listings?type=buy_now&sort=price_asc")) == ["Card 2"]
    html = _html(shop, "/prices/listings?sort=price_asc")
    assert _titles(html) == ["Card 1", "Card 2", "Card 3", "Card 4"]
    assert '<a href="/prices/p/gpu-y">RX 9070</a>' in html and "a deleted product" in html
    # paging and the state pills keep the filters
    assert 'href="/prices/listings?product=gpu-y&amp;state=ended"' in _html(shop, "/prices/listings?product=gpu-y")


def test_listing_page_shows_its_history(shop):
    with session_scope() as db:
        _run(db, "gpu-x", "a", 30, 900)
        _run(db, "gpu-x", "a", 1, 900)
        t = _listing(db, 5, first_price=200.0, last_price=150.0, observations_count=2, listing_type="buy_now",
                     title="RTX 5080 Founders <b>", link="https://v.test/item/5?session=1")
        db.flush()
        db.add_all([
            ListingPricePoint(tracked_listing_id=t.id, job_id="gpu-x-a-30", observed_at=NOW - timedelta(hours=30),
                              price=200.0, title="RTX 5080 Founders"),
            ListingPricePoint(tracked_listing_id=t.id, job_id="gpu-x-a-1", observed_at=NOW - timedelta(hours=1),
                              price=150.0, title="RTX 5080 Founders <b>"),
        ])
        tid = t.id
    html = _html(shop, f"/prices/listings/{tid}")
    assert "RTX 5080 Founders &lt;b&gt;" in html and "Founders <b>" not in html
    assert '<span class="tag big">$150</span>' in html and "For sale" in html and "Buy now" in html
    assert '<a href="/prices/p/gpu-x">RTX 5080</a>' in html and 'href="/prices/p/gpu-x/listings"' in html
    table = html[html.index("<h2>Runs it appeared in</h2>"):].split("</table>")[0]
    assert table.index("$150") < table.index("$200") and "25.0%" in table and "first seen" in table
    assert 'href="/activity/runs/gpu-x-a-1"' in table and "Retitled" in table
    assert "data-chart" in html or "<svg" in html
    assert 'href="https://v.test/item/5?session=1" target="_blank" rel="noopener noreferrer">Open at Alpha' in html
    assert f'action="/prices/listings/{tid}/hide"' in html and f'action="/prices/listings/{tid}/delete"' in html


def test_listing_page_of_a_listing_seen_once_or_whose_product_is_gone(shop):
    with session_scope() as db:
        t = _listing(db, 5, qid="gone", vendor="zz")
        db.flush()
        tid = t.id
    html = _html(shop, f"/prices/listings/{tid}")
    assert "A deleted product" in html and "No sightings stored" in html and "Seen once so far" in html
    r = shop.post(f"/prices/listings/{tid}/delete")
    assert r.status_code == 303 and r.location.endswith("/prices/listings")


def test_hiding_a_listing_can_be_undone_from_its_page(shop):
    with session_scope() as db:
        t = _listing(db, 5)
        db.flush()
        tid = t.id
    said = _after(shop, shop.post(f"/prices/listings/{tid}/hide"))
    assert "Listing hidden. It no longer counts towards any price." in said
    assert "Hidden by you" in said and f'action="/prices/listings/{tid}/unhide"' in said
    assert _titles(_html(shop, "/prices/p/gpu-x/listings")) == []
    said = _after(shop, shop.post(f"/prices/listings/{tid}/unhide", data={"next": "/prices/p/gpu-x/listings"}))
    assert "Listing shown again" in said and _titles(said) == ["Card 5"]
    said = _after(shop, shop.post(f"/prices/listings/{tid}/delete"))
    assert "Listing deleted with its price history" in said and _titles(said) == []
    with session_scope() as db:
        assert db.query(TrackedListing).count() == 0


# ---- categories ----


def test_adding_a_category(shop):
    r = shop.post("/prices/categories/new", data={"name": "Graphics cards", "extra_exclude": "broken\nfor parts",
                                                  "minimum_value_floor": "50", "notes": "desktop only"})
    assert r.status_code == 303 and r.location.endswith("/prices/categories/graphics-cards")
    assert "Graphics cards added" in _html(shop, r.location)
    with session_scope() as db:
        c = db.get(Category, "graphics-cards")
        assert (c.name, c.extra_exclude, c.notes) == ("Graphics cards", ["broken", "for parts"], "desktop only")
        assert (c.minimum_value_floor, c.maximum_value_ceiling) == (50, None)
    # the same name again gets its own address; "new" is never one
    assert shop.post("/prices/categories/new", data={"name": "Graphics cards"}).location.endswith("/graphics-cards-2")
    assert shop.post("/prices/categories/new", data={"name": "New"}).location.endswith("/prices/categories/new-2")
    assert _html(shop, "/prices/categories/new-2")


@pytest.mark.parametrize(("data", "says"), [
    ({"name": ""}, "Give the category a name"),
    ({"name": "X", "minimum_value_floor": "500", "maximum_value_ceiling": "100"}, "has to be above"),
    ({"name": "X", "maximum_value_ceiling": "-1"}, "below zero"),
    ({"name": "X", "id": "gpu"}, "already a category"),
    ({"name": "X", "id": "new"}, "can&#39;t be used as a short name"),
    ({"name": "X", "id": "a b"}, "can only use letters"),
])
def test_a_refused_category_comes_back_as_typed(shop, data, says):
    r = shop.post("/prices/categories/new", data={"notes": "typed notes"} | data)
    assert r.status_code == 400
    html = r.get_data(as_text=True)
    assert says in html and "typed notes" in html
    with session_scope() as db:
        assert db.query(Category).count() == 1


def test_category_page_saves_and_refuses(shop):
    html = _html(shop, "/prices/categories/gpu")
    assert 'href="/prices/p/gpu-x"' in html and "A category of 1 product" in html
    assert 'href="/prices/categories/gpu/export.csv"' in html and 'href="/prices/export.csv?category=gpu"' in html
    assert "Nothing runs the category as a whole" in html
    r = shop.post("/prices/categories/gpu", data={"name": "Graphics", "extra_exclude": "broken", "notes": "n",
                                                  "minimum_value_floor": "", "maximum_value_ceiling": "5000"})
    assert r.status_code == 303 and r.location.endswith("/prices/categories/gpu")
    assert "Changes saved" in _html(shop, r.location)
    r = shop.post("/prices/categories/gpu", data={"name": "", "notes": "kept"})
    assert r.status_code == 400 and "Give the category a name" in r.get_data(as_text=True)
    with session_scope() as db:
        c = db.get(Category, "gpu")
        assert (c.name, c.extra_exclude, c.maximum_value_ceiling, c.notes) == ("Graphics", ["broken"], 5000, "n")


def test_category_applies_its_phrases_to_stored_listings(shop):
    with session_scope() as db:
        db.get(Category, "gpu").extra_exclude = ["broken"]
        _listing(db, 1, title="RTX 5080 broken fan")
        _listing(db, 2, title="RTX 5080 sealed")
    said = _after(shop, shop.post("/prices/categories/gpu/apply-exclusions"))
    assert "1 stored listing hidden across 1 product" in said
    assert "No stored listing contains" in _after(shop, shop.post("/prices/categories/gpu/apply-exclusions"))


def test_deleting_a_category_keeps_its_products(shop):
    with session_scope() as db:
        db.add(CategorySchedule(id=1, category_id="gpu", vendor_id=None, cron="0 4 * * 1"))
        db.add(Schedule(id=1, vendor_id="a", query_object_id="gpu-x", cron="0 */6 * * *"))
    html = _html(shop, "/prices/categories/gpu")
    assert "Delete the category GPUs and its 1 schedule? Its 1 product is kept without a category." in html
    assert 'action="/activity/schedules/category/1/run"' in html
    r = shop.post("/prices/categories/gpu/delete")
    assert r.status_code == 303 and r.location.endswith("/prices")
    assert "GPUs deleted. Its products are kept, without a category." in _html(shop, r.location)
    with session_scope() as db:
        assert db.get(Category, "gpu") is None and db.get(QueryObject, "gpu-x").category_id is None
        assert db.query(CategorySchedule).count() == 0 and db.query(Schedule).count() == 1


# ---- downloads ----


def test_downloads_are_named_after_what_they_hold(shop):
    _history()
    for url, name in (("/prices/export.csv", "prices-all.csv"), ("/prices/export.json?category=gpu", "prices-gpu.json"),
                      ("/prices/export.csv?category_id=gpu", "prices-gpu.csv"),
                      ("/prices/p/gpu-x/export.csv", "runs-gpu-x.csv"),
                      ("/prices/categories/gpu/export.json", "runs-gpu.json")):
        r = shop.get(url)
        assert r.status_code == 200 and f'filename="{name}"' in r.headers["Content-Disposition"], url
    row = shop.get("/prices/export.json").get_json()[0]
    assert row == {"id": "gpu-x", "content": "RTX 5080", "category_id": "gpu", "category": "GPUs", "latest_price": 1000,
                   "change_pct": row["change_pct"], "observations": 4, "vendors": 2, "active_listings": 3}
    lines = shop.get("/prices/p/gpu-x/export.csv").get_data(as_text=True).strip().splitlines()
    assert lines[0] == ("observed_at,observed_date,vendor_id,query_object_id,job_id,status,price_low,price_mean,"
                        "price_median,listings_found,listings_kept")
    assert len(lines) == 5 and ",1200.0," in lines[1]  # oldest first


# ---- cost per frame ----


def test_cost_per_frame_recompute_needs_a_vendor_and_says_what_changed(shop):
    said = _after(shop, shop.post("/prices/cost-per-frame/recompute", data={"vendor": "a"}))
    assert "Prices worked out again from the stored listings: 0 runs changed" in said
    assert shop.post("/prices/cost-per-frame/recompute").status_code == 303  # no vendor named: nothing to do


def test_cost_per_frame_refresh_reports_a_failed_fetch(shop):
    r = shop.post("/prices/cost-per-frame/refresh", data={"next": "/prices/cost-per-frame?res=4k"})
    assert r.status_code == 303 and r.location.endswith("/prices/cost-per-frame?res=4k")
    assert "The benchmarks could not be fetched: RuntimeError: no network in tests" in _html(shop, r.location)


# ---- form reading ----


@pytest.mark.parametrize(("name", "category", "expected"), [
    ("RTX 5090", "gpu", "gpu-rtx-5090"), ("  Ryzen 7 9800X3D!  ", None, "ryzen-7-9800x3d"), ("***", None, "product"),
])
def test_a_products_address_is_made_from_its_name(db_session, name, category, expected):
    assert forms.new_product_id(db_session, name, category) == expected


def test_stored_numbers_reappear_as_they_were_typed():
    q = QueryObject(id="x", content="X", minimum_value=0.0, maximum_value=10000.0, target_price=199.99)
    v = forms.product_values(q)
    assert (v["minimum_value"], v["maximum_value"], v["target_price"]) == ("", "10000", "199.99")
