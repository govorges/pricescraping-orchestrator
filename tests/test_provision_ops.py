"""Adding and updating workers as recorded operations, against the stand-in Portainer."""

from __future__ import annotations

import httpx
import pytest

from orchestrator.models import Node, ProvisionOp
from orchestrator.provisioning import NodeSpec, ProvisioningError, operations
from orchestrator.provisioning.portainer import PortainerProvider
from orchestrator.provisioning.progress import (
    PullProgress,
    demux_logs,
    explain_pull_error,
    usage_from_stats,
)
from tests.test_provisioning_portainer import FakePortainer

LAYERS = [
    {"status": "Pulling from me/w", "id": "2"},
    {"status": "Already exists", "id": "aaaaaaaaaaaa"},
    {"status": "Pulling fs layer", "id": "bbbbbbbbbbbb"},
    {"status": "Pulling fs layer", "id": "cccccccccccc"},
    {"status": "Downloading", "id": "bbbbbbbbbbbb", "progressDetail": {"current": 40, "total": 100}, "progress": "[=> ] 40B/100B"},
    {"status": "Downloading", "id": "bbbbbbbbbbbb", "progressDetail": {"current": 100, "total": 100}},
    {"status": "Download complete", "id": "bbbbbbbbbbbb"},
    {"status": "Downloading", "id": "cccccccccccc", "progressDetail": {"current": 10, "total": 300}},
    {"status": "Extracting", "id": "bbbbbbbbbbbb", "progressDetail": {"current": 50, "total": 100}},
    {"status": "Pull complete", "id": "bbbbbbbbbbbb"},
]
DONE = [
    {"status": "Download complete", "id": "cccccccccccc"},
    {"status": "Pull complete", "id": "cccccccccccc"},
    {"status": "Digest: sha256:abc"},
    {"status": "Status: Downloaded newer image for reg.test:5000/w:2"},
]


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
    return server


def run(db_session, settings, spec, kind="add", node_id=None) -> ProvisionOp:
    op = operations.start(db_session, settings, kind, spec, node_id=node_id, in_thread=False)
    operations.run(op.id, settings)
    db_session.expire_all()
    return db_session.get(ProvisionOp, op.id)


def states(op) -> dict[str, str]:
    return {s["key"]: s["state"] for s in op.steps}


def test_pull_progress_follows_each_layer():
    p = PullProgress()
    for event in LAYERS:
        p.feed(event)
    assert (p.ready, len(p.layers)) == (2, 3)  # one was there already, one is pulled, one is downloading
    assert (p.bytes_done, p.bytes_known, p.all_sized) == (110, 400, True)
    assert p.lines[-2:] == ["bbbbbbbbbbbb: Pull complete", "cccccccccccc: Downloading"]  # a layer's line is rewritten
    for event in DONE:
        p.feed(event)
    assert p.ready == 3 and p.status.startswith("Downloaded newer image") and p.digest == "sha256:abc"
    p.feed({"error": "x", "errorDetail": {"message": "unauthorized: authentication required"}})
    assert "refused" in explain_pull_error(p.error, "ghcr.io/me/w:1")


def test_an_unsized_layer_makes_the_total_a_floor():
    p = PullProgress()
    for event in LAYERS[:5]:
        p.feed(event)
    assert not p.all_sized and p.bytes_known == 100


def test_adding_workers_records_every_step_and_waits_for_them(db_session, settings, server, fake_redis, monkeypatch):
    server.pull_events = LAYERS + DONE
    real = operations._online

    def workers_come_up(s, node_id):
        for i, _ in enumerate(server.containers[8]):  # each started container's worker reports in
            fake_redis.set(f"{settings.job_stream}.online:w-{i}", "rack")
        return real(s, node_id)

    monkeypatch.setattr(operations, "_online", workers_come_up)
    op = run(db_session, settings, NodeSpec(image="reg.test:5000/w:2", replicas=2, name="rack", target="n2"))
    assert op.status == "done" and op.node_id == "rack" and op.finished_at
    assert states(op) == {"check": "done", "pull": "done", "create": "done", "start": "done", "report": "done"}
    by_key = {s["key"]: s for s in op.steps}
    assert "4 cores" in by_key["check"]["detail"] and "does not have the image yet" in by_key["check"]["detail"]
    assert by_key["report"]["detail"] == "2 of 2 online" and by_key["pull"]["started"] and by_key["pull"]["ended"]
    assert (op.pull["ready"], op.pull["count"], op.pull["bytes_known"]) == (3, 3, 400)
    assert any("Pull complete" in line for line in op.pull["lines"])
    node = db_session.get(Node, "rack")
    assert (node.replicas_desired, node.meta["environment"]) == (2, "n2")


def test_an_image_already_on_the_machine_is_not_pulled(db_session, settings, server):
    op = run(db_session, settings, NodeSpec(image="w:1", replicas=1, name="rack", target="n1"))
    assert states(op)["pull"] == "skipped" and server.pulls == []


def test_workers_that_never_report_in_leave_it_unconfirmed_with_their_logs(db_session, settings, server):
    op = run(db_session, settings, NodeSpec(image="w:1", replicas=1, name="rack", target="n1"))
    assert op.status == "unconfirmed" and "No worker reported in" in op.error
    assert states(op)["report"] == "warn"
    assert any("connected to redis" in line for line in op.log)
    assert len(server.containers[7]) == 1  # they are left running: they may only be slow
    assert "They are running" in op.error and "check the Redis address" in op.error


def test_workers_that_do_not_stay_up_are_named_with_what_docker_says(db_session, settings, server, monkeypatch):
    real = PortainerProvider.containers

    def keeps_restarting(self):
        for c in server.containers[7].values():
            c["State"] = "restarting"
        return real(self)

    monkeypatch.setattr(PortainerProvider, "containers", keeps_restarting)
    op = run(db_session, settings, NodeSpec(image="w:1", replicas=1, name="rack", target="n1"))
    assert op.status == "unconfirmed" and "1 of 1 is not staying up (pricescraping-worker-rack-0: Up 3 days)" in op.error
    assert "may not be a worker image" in op.error and "They are running" not in op.error


def test_a_failed_pull_fails_the_operation_and_leaves_nothing(db_session, settings, server):
    op = run(db_session, settings, NodeSpec(image="nope:1", replicas=2, name="rack", target="n1"))
    assert op.status == "failed" and "refused to hand out nope:1" in op.error and "pull access denied" in op.error
    assert states(op) == {"check": "done", "pull": "failed", "create": "skipped", "start": "skipped", "report": "skipped"}
    assert server.containers[7] == {} and db_session.get(Node, "rack") is None


def test_stopping_during_the_pull_cancels(db_session, settings, server):
    server.pull_events = LAYERS + DONE
    op = operations.start(db_session, settings, "add", NodeSpec(image="reg.test:5000/w:2", name="rack", target="n1"), in_thread=False)
    operations.cancel(db_session, op)
    operations.run(op.id, settings)
    db_session.expire_all()
    op = db_session.get(ProvisionOp, op.id)
    assert op.status == "canceled" and server.containers[7] == {}
    assert states(op)["pull"] == "canceled" and states(op)["create"] == "skipped"


def test_stopping_while_waiting_takes_the_new_workers_away(db_session, settings, server, monkeypatch):
    settings.provision_report_timeout_s = 30
    op = operations.start(db_session, settings, "add", NodeSpec(image="w:1", name="rack", target="n1"), in_thread=False)
    real = operations._online

    def online_then_stop(s, node_id):
        if server.containers[7]:  # the containers exist: this is the wait
            with operations.session_scope() as db:
                db.get(ProvisionOp, op.id).cancel_requested = True
        return real(s, node_id)

    monkeypatch.setattr(operations, "_online", online_then_stop)
    monkeypatch.setattr(operations, "_WRITE_EVERY_S", 0)
    operations.run(op.id, settings)
    db_session.expire_all()
    assert db_session.get(ProvisionOp, op.id).status == "canceled"
    assert server.containers[7] == {} and db_session.get(Node, "rack") is None


def test_the_same_name_cannot_be_worked_on_twice(db_session, settings, server):
    operations.start(db_session, settings, "add", NodeSpec(image="w:1", name="rack"), in_thread=False)
    with pytest.raises(ProvisioningError, match="already being worked on"):
        operations.start(db_session, settings, "add", NodeSpec(image="w:1", name="rack"), in_thread=False)


def test_an_abandoned_operation_is_marked_interrupted(db_session, settings, server):
    op = operations.start(db_session, settings, "add", NodeSpec(image="w:1", name="rack"), in_thread=False)
    op.updated_at -= operations.STALE_AFTER * 2
    db_session.commit()
    assert operations.get(db_session, op.id).status == "interrupted"
    assert operations.active(db_session) == []


def test_updating_pulls_again_and_replaces_only_if_the_image_changed(db_session, settings, server, fake_redis):
    run(db_session, settings, NodeSpec(image="w:1", replicas=2, name="rack", target="n1"))
    server.registry.add("w:1")
    same = run(db_session, settings, NodeSpec(image=""), kind="update", node_id="rack")
    assert same.status == "done" and states(same) == {"check": "done", "pull": "done", "replace": "skipped", "report": "skipped"}
    before = set(server.containers[7])
    for c in server.containers[7].values():
        c["ImageID"] = "sha256:older"  # the tag has moved since these were started
    fake_redis.set(f"{settings.job_stream}.online:old-0", "rack")  # still listed from before: must not count
    changed = run(db_session, settings, NodeSpec(image=""), kind="update", node_id="rack")
    assert states(changed)["replace"] == "done" and changed.status == "unconfirmed"
    assert len(server.containers[7]) == 2 and not before & set(server.containers[7])


def test_trying_again_repeats_the_request(db_session, settings, server):
    failed = run(db_session, settings, NodeSpec(image="nope:1", replicas=2, name="rack", target="n1", memory_mb=512))
    server.registry.add("nope:1")
    op = operations.again(db_session, settings, failed, in_thread=False)
    assert op.id != failed.id and op.spec["memory_mb"] == 512 and op.spec["replicas"] == 2


def test_what_machines_and_containers_look_like(db_session, settings, server):
    run(db_session, settings, NodeSpec(image="w:1", replicas=1, name="rack", target="n1"))
    with operations.open_provisioner(settings) as p:
        [n1, n2] = p.machines()
        assert (n1.name, n1.cpus, n1.memory_bytes, n1.docker_version, n1.ok) == ("n1", 4, 8 * 2**30, "27.1", True)
        [c] = p.containers()
        assert (c.node_id, c.machine, c.state, c.since) == ("rack", "n1", "running", "Up 3 days")
        assert (c.cpu_percent, c.memory_bytes, c.memory_limit) == (80.0, 600 * 2**20, 2**30)
        here, away = p.image_state("w:1", "n1"), p.image_state("ghcr.io/me/w:1", "n1")
        assert here.present and here.size_bytes == 500_000_000 and here.created.year == 2026
        assert not away.present and away.registry_login is True
        assert p.restart("rack") == 1 and len(server.restarted) == 1
        server.offline.add(8)
        assert [m.ok for m in p.machines()] == [True, False]


def test_docker_helpers():
    framed = b"\x01\x00\x00\x00\x00\x00\x00\x03one" + b"\x02\x00\x00\x00\x00\x00\x00\x03two"
    assert demux_logs(framed) == "onetwo" and demux_logs(b"plain text\n") == "plain text\n"
    assert usage_from_stats({}) == (None, None, None)
