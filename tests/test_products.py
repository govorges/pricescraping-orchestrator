from __future__ import annotations

from datetime import datetime, timezone

from orchestrator.db import session_scope
from orchestrator.models import (
    Category,
    CategorySchedule,
    Job,
    QueryObject,
    Schedule,
    TrackedListing,
    Vendor,
)

VENDOR_CONFIG = {
    "metadata": {"name": "eBay US"},
    "url": {"start": "https://www.ebay.com/sch/i.html?_nkw="},
    "selectors": {
        "listings": "li.s-card",
        "price": {"css_selector": ".p", "type": "price", "required": True},
    },
}


def _seed():
    with session_scope() as db:
        db.add(Vendor(identifier="usa_ebay", name="eBay US", config=VENDOR_CONFIG))
        db.add(Category(id="gpu", name="GPUs"))
        db.add(QueryObject(id="gpu-rtx-5090", content="RTX 5090", category_id="gpu"))
        db.add(QueryObject(id="cpu-9800x3d", content="9800X3D"))
        db.add(Schedule(id=1, vendor_id="usa_ebay", query_object_id="gpu-rtx-5090", cron="0 */6 * * *"))
        db.add(CategorySchedule(id=1, category_id="gpu", vendor_id=None, cron="0 4 * * 1"))


def test_products_list_shows_schedule_state(client):
    """Each product row links to its product page; one nothing schedules says so and links to where a schedule is made."""
    _seed()
    html = client.get("/prices").get_data(as_text=True)
    assert '<a href="/prices/p/gpu-rtx-5090">RTX 5090</a>' in html
    # cpu-9800x3d has no schedule and no category schedule
    row = html[html.index('data-text="9800X3D cpu-9800x3d"'):]
    row = row[: row.index("</tr>")]
    assert '<a href="/activity/schedules?product=cpu-9800x3d">Not scheduled</a>' in row
    # gpu-rtx-5090 has its own schedule and its category's
    row = html[html.index('data-text="RTX 5090 gpu-rtx-5090"'):]
    row = row[: row.index("</tr>")]
    assert "Not scheduled" not in row and "in " in row
    # the category's schedule is on its heading, with a button that runs it
    assert 'action="/activity/schedules/category/1/run"' in html


def test_products_list_filters_by_category(client):
    """?category= keeps one category's products and marks its pill; ``-`` keeps the ones in no category."""
    _seed()
    html = client.get("/prices?category=gpu").get_data(as_text=True)
    assert '<a class="pill" href="/prices?category=gpu" aria-current="true">GPUs <span>1</span></a>' in html
    assert 'data-text="RTX 5090 gpu-rtx-5090"' in html and 'data-text="9800X3D cpu-9800x3d"' not in html
    assert 'href="/prices/new?category=gpu"' in html  # adding from here starts in this category
    html = client.get("/prices?category=-").get_data(as_text=True)
    assert 'data-text="9800X3D cpu-9800x3d"' in html and 'data-text="RTX 5090 gpu-rtx-5090"' not in html


def test_product_tabs_render_and_mark_the_current_one(client):
    """Overview, Listings and Settings all render inside the product frame, each marking itself as the current tab."""
    _seed()
    for path in ("", "/listings", "/settings"):
        r = client.get(f"/prices/p/gpu-rtx-5090{path}")
        assert r.status_code == 200, path
        html = r.get_data(as_text=True)
        assert f'<a href="/prices/p/gpu-rtx-5090{path}" aria-current="page">' in html
        assert html.count('aria-current="page"') == 2  # the section in the nav and this tab
        assert 'aria-label="Breadcrumb"' in html and '<a href="/prices?category=gpu">GPUs</a>' in html


def test_listings_tab_shows_the_products_tracked_listings(client):
    """The Listings tab lists this product's tracked listings and none from other products."""
    _seed()
    now = datetime.now(timezone.utc)
    with session_scope() as db:
        for qid, title in [("gpu-rtx-5090", "ASUS RTX 5090 Astral"), ("cpu-9800x3d", "Ryzen 7 9800X3D tray")]:
            db.add(TrackedListing(vendor_id="usa_ebay", query_object_id=qid, canonical_url=f"https://x/{qid}",
                                  title=title, first_seen_at=now, last_seen_at=now, last_price=100.0))
    html = client.get("/prices/p/gpu-rtx-5090/listings").get_data(as_text=True)
    assert "ASUS RTX 5090 Astral" in html
    assert "Ryzen 7 9800X3D tray" not in html


def test_settings_tab_lists_direct_and_category_schedules(client):
    """Settings shows what runs the product: its own schedule and the one it gets from its category,
    each in words with a Run button that returns here, and a link to where schedules are changed."""
    _seed()
    html = client.get("/prices/p/gpu-rtx-5090/settings").get_data(as_text=True)
    rail = html[html.index("<h2>Schedule</h2>"):]
    assert 'href="/activity/schedules?product=gpu-rtx-5090"' in rail
    assert 'title="0 */6 * * * (UTC)"' in rail and 'title="0 4 * * 1 (UTC)"' in rail
    assert 'action="/activity/schedules/product/1/run"' in rail
    assert 'action="/activity/schedules/category/1/run"' in rail
    assert rail.count('name="next" value="/prices/p/gpu-rtx-5090/settings"') == 2
    assert "in GPUs" in rail  # the category schedule says where it comes from
    # a product nothing schedules says so instead
    html = client.get("/prices/p/cpu-9800x3d/settings").get_data(as_text=True)
    assert "Nothing runs it on a schedule" in html and ">Add a schedule</a>" in html


def test_run_now_returns_to_the_page_it_was_pressed_on(client, fake_redis):
    """Run now queues the product at the vendor; a local `next` path is honoured, anything pointing
    off-site falls back to the product's page."""
    _seed()
    r = client.post("/prices/p/gpu-rtx-5090/run", data={"next": "/prices/p/gpu-rtx-5090/settings"})
    assert r.status_code == 303 and r.headers["Location"].endswith("/prices/p/gpu-rtx-5090/settings")
    with session_scope() as db:
        assert [(j.vendor_id, j.query_object_id) for j in db.query(Job).all()] == [("usa_ebay", "gpu-rtx-5090")]
    assert "RTX 5090: run queued at eBay US" in client.get(r.headers["Location"]).get_data(as_text=True)

    r = client.post("/prices/p/gpu-rtx-5090/run", data={"next": "//evil.example/x"})
    assert r.headers["Location"].endswith("/prices/p/gpu-rtx-5090")
    # the first run is still open, so nothing is queued twice
    with session_scope() as db:
        assert db.query(Job).count() == 1
    assert "already has a run open at every vendor" in client.get(r.headers["Location"]).get_data(as_text=True)
    assert client.post("/prices/p/nope/run").status_code == 404


def test_run_now_with_no_vendor_switched_on_says_so(client, fake_redis):
    """With every vendor switched off there is nowhere to run it, and the page says that instead of failing."""
    _seed()
    with session_scope() as db:
        db.get(Vendor, "usa_ebay").enabled = False
    r = client.post("/prices/p/gpu-rtx-5090/run")
    assert r.status_code == 303
    assert "No vendor is switched on" in client.get(r.headers["Location"]).get_data(as_text=True)
    with session_scope() as db:
        assert db.query(Job).count() == 0


def test_create_lands_on_the_product_and_update_on_its_settings(client):
    """Creating a product goes straight to its page (to run or schedule it); saving the form stays on Settings."""
    _seed()
    r = client.post("/prices/new", data={"id": "gpu-rx-9070", "content": "RX 9070"})
    assert r.status_code == 303 and r.headers["Location"].endswith("/prices/p/gpu-rx-9070")
    r = client.post("/prices/p/gpu-rx-9070/settings", data={"content": "RX 9070 XT"})
    assert r.status_code == 303 and r.headers["Location"].endswith("/prices/p/gpu-rx-9070/settings")
    with session_scope() as db:
        assert db.get(QueryObject, "gpu-rx-9070").content == "RX 9070 XT"
    r = client.post("/prices/p/gpu-rx-9070/delete")
    assert r.status_code == 303 and r.headers["Location"].endswith("/prices")


def test_deleting_a_product_deletes_its_schedules(client):
    """The product's own schedules go with it (SQLite ignores the FK cascade), while category schedules stay."""
    _seed()
    html = client.get("/prices/p/gpu-rtx-5090/settings").get_data(as_text=True)
    assert "Delete RTX 5090 and its 1 schedule? This can&#39;t be undone." in html  # the button names what goes
    r = client.post("/prices/p/gpu-rtx-5090/delete")
    assert r.headers["Location"].endswith("/prices")
    with session_scope() as db:
        assert db.get(QueryObject, "gpu-rtx-5090") is None
        assert db.query(Schedule).count() == 0
        assert db.query(CategorySchedule).count() == 1


def test_api_delete_also_deletes_the_products_schedules(client):
    """DELETE /api/v1/query-objects/<id> removes its schedules the same way the dashboard does."""
    _seed()
    assert client.delete("/api/v1/query-objects/gpu-rtx-5090").status_code == 204
    with session_scope() as db:
        assert db.query(Schedule).filter_by(query_object_id="gpu-rtx-5090").count() == 0
