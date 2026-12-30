"""Fleet: machines and workers as the provider reports them, adding workers and following
the work, vendor setup, and storage. The provider is the stand-in Portainer."""

from __future__ import annotations

import time

import httpx
import pytest

from orchestrator import dbadmin
from orchestrator.db import session_scope
from orchestrator.models import Node, ProvisionOp, Vendor
from orchestrator.panel import fleet
from orchestrator.provisioning import NodeSpec, operations
from orchestrator.provisioning.portainer import PortainerProvider
from tests.test_provisioning_portainer import FakePortainer

CONFIG = {"url": {"start": "https://v.test/?q="}, "selectors": {"listings": "li"}}


@pytest.fixture
def server(settings, monkeypatch, fake_redis):
    server = FakePortainer()
    settings.provider, settings.portainer_url, settings.portainer_api_key = "portainer", "https://p.test/", "key"
    settings.provision_report_timeout_s = 0

    def provider(s):
        client = httpx.Client(base_url="https://p.test/api", headers={"X-API-Key": "key"}, transport=httpx.MockTransport(server))
        return PortainerProvider(s, client=client)

    monkeypatch.setattr("orchestrator.provisioning.get_provisioner", provider)
    monkeypatch.setattr(operations, "REPORT_POLL_S", 0.01)
    fleet.forget_live()
    yield server
    fleet.forget_live()


def _html(client, url: str, **kw) -> str:
    r = client.get(url, **kw)
    assert r.status_code == 200, (url, r.status_code)
    return r.get_data(as_text=True)


def _part(client, url: str, page: str = "/fleet") -> str:
    """A piece of ``page``, asked for the way the page asks for it."""
    return _html(client, url, headers={"HX-Request": "true", "HX-Current-URL": f"http://localhost{page}"})


def _post(client, url: str, data: dict | None = None) -> str:
    r = client.post(url, data=data or {}, follow_redirects=True)
    assert r.status_code == 200, (url, r.status_code)
    return r.get_data(as_text=True)


def _add(settings, **spec) -> ProvisionOp:
    """Add workers and wait for the work to end, the way the background thread does it."""
    with session_scope() as db:
        op = operations.start(db, settings, "add", NodeSpec(**{"image": "w:1", "target": "n1", **spec}), in_thread=False)
        op_id = op.id
    operations.run(op_id, settings)
    fleet.forget_live()
    with session_scope() as db:
        op = db.get(ProvisionOp, op_id)
        db.expunge(op)
    return op


def _settled(op_id: str, timeout_s: float = 10) -> str:
    """Wait for an operation started by a page (in its own thread) to end; its last state."""
    until = time.monotonic() + timeout_s
    while time.monotonic() < until:
        with session_scope() as db:
            status = db.get(ProvisionOp, op_id).status
        if status != "running":
            return status
        time.sleep(0.02)
    raise AssertionError(f"operation {op_id} is still running")


# ---- overview -----------------------------------------------------------------------------


def test_overview_shows_each_machine_and_what_its_workers_are_doing(client, settings, server, fake_redis):
    _add(settings, name="rack", replicas=2)
    page = _html(client, "/fleet")
    assert "rack" in page and "0 <small>of 2</small>" in page  # drawn at once, from the database and the queue
    live = _part(client, "/fleet/live")
    assert "n1" in live and "n2" in live and "4 cores, aarch64" in live and "8.0 GB" in live
    assert live.count("Running, not reporting in") == 2

    fake_redis.set(f"{settings.job_stream}.online:id1", "rack")  # a worker names itself after its container
    live = _part(client, "/fleet/live")
    assert live.count("Running, not reporting in") == 1 and "1 of 2 online" in live
    assert "700 MB" not in live or "of 1.0 GB" in live  # memory use is shown against the worker's limit


def test_overview_still_opens_when_the_provider_does_not_answer(client, settings, server):
    _add(settings, name="rack")
    server.offline = {7, 8}
    fleet.forget_live()
    assert "rack" in _html(client, "/fleet")
    live = _part(client, "/fleet/live")
    assert "rack" in live and "4 cores" not in live


def test_workers_this_panel_did_not_start_are_listed_apart(client, settings, server, fake_redis):
    fake_redis.set(f"{settings.job_stream}.online:laptop-1", "laptop")
    live = _part(client, "/fleet/live")
    assert "laptop" in live and "not started from here" in live


def test_scale_restart_and_remove(client, settings, server):
    _add(settings, name="rack")
    assert "rack now has 3 workers" in _post(client, "/fleet/workers/rack/scale", {"replicas": "3"})
    assert len(server.containers[7]) == 3
    assert "whole number" in _post(client, "/fleet/workers/rack/scale", {"replicas": "-1"})
    assert "Restarted 3 workers of rack" in _post(client, "/fleet/workers/rack/restart")
    assert len(server.restarted) == 3
    assert "rack is removed" in _post(client, "/fleet/workers/rack/remove")
    assert server.containers[7] == {}
    with session_scope() as db:
        assert db.get(Node, "rack") is None


def test_a_vendor_is_paused_and_resumed_from_the_overview(client, fake_redis):
    with session_scope() as db:
        db.add(Vendor(identifier="a", name="Alpha", config=CONFIG))
    assert "Alpha is paused" in _post(client, "/fleet/vendors/a/toggle")
    assert "Alpha is on again" in _post(client, "/fleet/vendors/a/toggle")
    assert "no longer exists" in _post(client, "/fleet/vendors/zzz/toggle")


# ---- adding workers -----------------------------------------------------------------------


def test_the_form_says_what_is_known_before_starting(client, settings, server):
    page = _html(client, "/fleet/workers/new?target=n1&image=w:1")
    assert "n1" in page and "n2" in page and 'value="w:1"' in page
    assert "ORCHESTRATOR_TOKEN" in page and settings.ingest_token not in page  # what a worker is given, secrets hidden
    has = _html(client, "/fleet/workers/check?target=n1&image=w:1")
    lacks = _html(client, "/fleet/workers/check?target=n1&image=reg.test:5000/w:2")
    assert has != lacks and "4 cores" in has


def test_adding_a_worker_from_the_form_can_be_followed_to_its_end(client, settings, server):
    r = client.post("/fleet/workers/new", data={"target": "n2", "image": "reg.test:5000/w:2", "name": "rack", "replicas": "2"})
    assert r.status_code == 303 and "/fleet/provision/" in r.headers["Location"]
    op_id = r.headers["Location"].rsplit("/", 1)[1]
    assert _settled(op_id) == "unconfirmed"  # nothing reports in here
    page = _html(client, f"/fleet/provision/{op_id}")
    assert "Started, but not heard from" in page and "Pull the image" in page and "rack" in page
    assert "connected to redis" in page  # what the workers themselves printed
    assert "hx-trigger" not in _part(client, f"/fleet/provision/{op_id}/progress", f"/fleet/provision/{op_id}")  # it has ended: no more asking
    assert len(server.containers[8]) == 2 and server.pulls == [(8, "reg.test:5000/w:2")]
    assert "Add 2 workers" in _html(client, "/fleet")  # and it is in Fleet's recent changes


def test_a_running_operation_keeps_asking_and_can_be_stopped(client, settings, server):
    with session_scope() as db:
        op_id = operations.start(db, settings, "add", NodeSpec(image="w:1", name="rack", target="n1"), in_thread=False).id
    progress = _part(client, f"/fleet/provision/{op_id}/progress", f"/fleet/provision/{op_id}")
    assert "hx-trigger" in progress and "Starting" in progress
    assert "Follow it" in _html(client, "/fleet")
    again = client.post("/fleet/workers/new", data={"target": "n1", "image": "w:1", "name": "rack"}, follow_redirects=True)
    assert "already being worked on" in again.get_data(as_text=True)
    assert "Stopping" in _post(client, f"/fleet/provision/{op_id}/stop")
    operations.run(op_id, settings)
    assert "Stopped" in _html(client, f"/fleet/provision/{op_id}") and server.containers[7] == {}


def test_a_failed_pull_says_why_and_can_be_tried_again(client, settings, server):
    op = _add(settings, name="rack", image="nope:1")
    assert op.status == "failed"
    page = _html(client, f"/fleet/provision/{op.id}")
    assert "Failed while" in page and "refused to hand out nope:1" in page and "Try again" in page
    r = client.post(f"/fleet/provision/{op.id}/again")
    new_id = r.headers["Location"].rsplit("/", 1)[1]
    assert r.status_code == 303 and new_id != op.id and _settled(new_id) == "failed"


def test_updating_pulls_the_image_again(client, settings, server):
    _add(settings, name="rack")
    r = client.post("/fleet/workers/rack/update", data={"image": "reg.test:5000/w:2"})
    assert r.status_code == 303
    op_id = r.headers["Location"].rsplit("/", 1)[1]
    _settled(op_id)
    page = _html(client, f"/fleet/provision/{op_id}")
    assert "the image of rack" in page and (7, "reg.test:5000/w:2") in server.pulls


def test_what_cannot_be_started_is_refused_on_the_form(client, settings, server):
    assert "at least one worker" in _post(client, "/fleet/workers/new", {"image": "w:1", "replicas": "0"})
    assert client.get("/fleet/provision/nothing", headers={"Accept": "text/html"}).status_code == 404
    with session_scope() as db:
        assert db.query(ProvisionOp).count() == 0


# ---- vendor setup -------------------------------------------------------------------------


def test_a_vendor_is_set_up_changed_and_deleted_from_its_form(client, fake_redis):
    form = {
        "identifier": "usa_shop", "name": "Shop", "enabled": "on", "url_start": "https://shop.test/s?q=", "listings": "li.item",
        "field": ["0", "1"], "field_name_0": "title", "field_css_0": "h3", "field_type_0": "text", "field_required_0": "on",
        "field_name_1": "price", "field_css_1": ".p", "field_type_1": "price",
        "challenge_markers": "captcha\nare you human", "page_param": "page",
    }
    assert "Shop is set up" in _post(client, "/fleet/vendors/new", form)
    with session_scope() as db:
        config = db.get(Vendor, "usa_shop").config
    assert config["selectors"]["title"] == {"css_selector": "h3", "type": "text", "required": True}
    assert config["challenge_markers"] == ["captcha", "are you human"] and config["url"]["pagination"]["param"] == "page"
    assert "already a vendor" in _post(client, "/fleet/vendors/new", form)
    assert "short id" in _post(client, "/fleet/vendors/new", {**form, "identifier": " "})

    page = _html(client, "/fleet/vendors/usa_shop")
    assert 'value="li.item"' in page and "are you human" in page
    assert "could not be read" in _post(client, "/fleet/vendors/usa_shop", {"config_json": "{nope"})
    assert "not usable" in _post(client, "/fleet/vendors/usa_shop", {"config_json": '{"selectors": {}}'})
    assert "Shop is saved" in _post(client, "/fleet/vendors/usa_shop", {**form, "listings": "div.row"})
    with session_scope() as db:
        v = db.get(Vendor, "usa_shop")
        assert v.config["selectors"]["listings"] == "div.row" and v.enabled
    assert "Shop" in _html(client, "/fleet/vendors")
    assert "Shop is deleted" in _post(client, "/fleet/vendors/usa_shop/delete")
    assert client.get("/fleet/vendors/usa_shop", headers={"Accept": "text/html"}).status_code == 404


# ---- storage ------------------------------------------------------------------------------


def test_backups_are_written_downloaded_and_deleted(client, fake_redis):
    assert "is written" in _post(client, "/fleet/storage/backup")
    name = dbadmin.list_backups(client.application.config["SETTINGS"])[0].name
    assert name in _html(client, "/fleet/storage")
    r = client.get(f"/fleet/storage/backups/{name}")
    assert r.status_code == 200 and r.data[:15] == b"SQLite format 3"
    r.close()
    assert client.get("/fleet/storage/backups/..%2Ftest.db").status_code == 404  # only files of the backups folder
    assert "no longer exists" in _html(client, "/fleet/storage/backups/other.db", follow_redirects=True)
    assert f"Backup {name} is deleted" in _post(client, f"/fleet/storage/backups/{name}/delete")
    assert "no longer exists" in _post(client, f"/fleet/storage/backups/{name}/delete")


def test_pruning_refuses_anything_recent(client, fake_redis):
    assert "Nothing newer than 7 days" in _post(client, "/fleet/storage/prune", {"older_than_days": "3"})
    assert "whole days" in _post(client, "/fleet/storage/prune", {"older_than_days": "soon"})
    assert "Deleted 0 run records" in _post(client, "/fleet/storage/prune", {"older_than_days": "30"})
    assert "compacted" in _post(client, "/fleet/storage/tidy")


def test_workers_already_on_a_machine_are_listed_without_asking(client, settings, server):
    _add(settings, name="rack", replicas=2)
    with session_scope() as db:  # as if this database had never heard of them
        db.delete(db.get(Node, "rack"))
    fleet.forget_live()
    assert "rack" not in _html(client, "/fleet")
    live = _part(client, "/fleet/live")
    assert "rack" in live and live.count("Running, not reporting in") == 2
    with session_scope() as db:
        assert db.get(Node, "rack").replicas_desired == 2


def test_a_button_in_the_refreshed_part_of_fleet_comes_back_to_fleet(client, settings, server):
    """Seen on a real deployment: "Check again" sits in the part of Fleet that the page fetches for
    itself, and it sent the person to that bare part instead of back to the page."""
    live = _part(client, "/fleet/live")
    assert "Check again" in live and 'name="next" value="/fleet"' in live
    assert 'value="/fleet/live' not in live

    # from a page with a question in its address, the question is kept
    headers = {"HX-Request": "true", "HX-Current-URL": "http://cm4-n1:8000/fleet?x=1"}
    assert 'name="next" value="/fleet?x=1"' in _html(client, "/fleet/live", headers=headers)
    # an address that is not a path on this site is not passed on
    headers["HX-Current-URL"] = "http://cm4-n1:8000//elsewhere.test/x"
    assert "elsewhere.test" not in _html(client, "/fleet/live", headers=headers)


def test_a_part_of_a_page_opened_by_itself_goes_to_its_page(client, settings, server):
    r = client.get("/fleet/live")
    assert r.status_code == 302 and r.headers["Location"] == "/fleet"

    with session_scope() as db:
        op_id = operations.start(db, settings, "add", NodeSpec(image="w:1", name="rack", target="n1"), in_thread=False).id
    r = client.get(f"/fleet/provision/{op_id}/progress")
    assert r.status_code == 302 and r.headers["Location"] == f"/fleet/provision/{op_id}"
