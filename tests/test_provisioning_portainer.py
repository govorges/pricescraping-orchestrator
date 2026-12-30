"""PortainerProvider against an in-memory stand-in for Portainer's Docker proxy."""

from __future__ import annotations

import base64
import json
import re

import httpx
import pytest

from orchestrator.provisioning import NodeSpec, ProvisioningError, get_provisioner
from orchestrator.provisioning.portainer import PortainerProvider


class FakePortainer:
    def __init__(self) -> None:
        self.envs = {7: "n1", 8: "n2"}
        self.containers: dict[int, dict[str, dict]] = {7: {}, 8: {}}
        self.images = {7: {"w:1"}, 8: {"w:1"}}
        self.registry = {"reg.test:5000/w:2"}
        self.private = {"ghcr.io/me/w:1": 4}  # image -> id of the registry login it needs
        self.offline: set[int] = set()
        self.fail_start = False
        self.pull_events: list[dict] | None = None  # what a pull streams; None = two plain lines
        self.pulls: list[tuple[int, str]] = []
        self.restarted: list[str] = []
        self._n = 0

    def __call__(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["X-API-Key"] == "key"
        path, q = req.url.path, req.url.params
        if path == "/api/endpoints":
            envs = [{"Id": i, "Name": n, "Type": 2} for i, n in self.envs.items()]
            return httpx.Response(200, json=[*envs, {"Id": 1, "Name": "k8s", "Type": 5}])
        if path.endswith("/registries"):
            return httpx.Response(200, json=[{"Id": 3, "URL": "ghcr.io"}, {"Id": 4, "URL": "ghcr.io/me"}, {"Id": 5, "URL": "docker.io"}])
        env, rest = re.fullmatch(r"/api/endpoints/(\d+)/docker(/.*)", path).groups()
        env = int(env)
        if env in self.offline:
            return httpx.Response(502, json={"message": "unreachable"})
        mine = self.containers[env]
        if rest == "/info":
            return httpx.Response(200, json={
                "Name": self.envs[env], "NCPU": 4, "MemTotal": 8 * 2**30, "Architecture": "aarch64",
                "OperatingSystem": "Debian", "ServerVersion": "27.1", "ContainersRunning": len(mine),
            })
        if rest.startswith("/images/") and rest.endswith("/json"):
            image = rest[len("/images/"):-len("/json")]
            if image not in self.images[env]:
                return httpx.Response(404, json={"message": "No such image"})
            return httpx.Response(200, json={"Id": f"sha256:{image}", "Size": 500_000_000, "Created": "2026-12-01T10:00:00Z"})
        if rest == "/containers/json":
            assert json.loads(q["filters"]) == {"label": ["orchestrator.managed=true"]}
            return httpx.Response(200, json=[
                {"Id": i, "Names": [f"/{c['name']}"], "Image": c["Image"], "Labels": c["Labels"], "State": c["State"],
                 "Status": "Up 3 days", "ImageID": c.get("ImageID", f"sha256:{c['Image']}")}
                for i, c in mine.items()
            ])
        if rest == "/containers/create":
            body = json.loads(req.content)
            if body["Image"] not in self.images[env]:
                return httpx.Response(404, json={"message": "No such image"})
            self._n += 1
            mine[f"id{self._n}"] = {**body, "name": q["name"], "State": "created"}
            return httpx.Response(201, json={"Id": f"id{self._n}"})
        if rest == "/images/create":
            stream = {"content-type": "application/json"}  # what Docker calls its line-by-line progress
            image = f"{q['fromImage']}:{q['tag']}"
            if need := self.private.get(image):
                auth = json.loads(base64.b64decode(req.headers.get("X-Registry-Auth", "e30=")))
                if auth != {"registryId": need}:
                    return httpx.Response(500, json={"message": "unauthorized"})
                self.registry.add(image)
            else:
                assert "X-Registry-Auth" not in req.headers
            if image not in self.registry:
                return httpx.Response(200, headers=stream, text='{"status":"Pulling"}\r\n{"error":"pull access denied"}')
            self.images[env].add(image)
            self.pulls.append((env, image))
            if self.pull_events is not None:
                return httpx.Response(200, headers=stream, text="".join(json.dumps(e) + "\r\n" for e in self.pull_events))
            return httpx.Response(200, headers=stream, text='{"status":"Pulling"}\r\n{"status":"Downloaded"}\r\n')
        cid, action = re.fullmatch(r"/containers/(\w+)(/\w+)?", rest).groups()
        if action == "/stats":
            return httpx.Response(200, json={
                "cpu_stats": {"cpu_usage": {"total_usage": 300}, "system_cpu_usage": 2000, "online_cpus": 4},
                "precpu_stats": {"cpu_usage": {"total_usage": 100}, "system_cpu_usage": 1000},
                "memory_stats": {"usage": 700 * 2**20, "limit": 2**30, "stats": {"inactive_file": 100 * 2**20}},
            })
        if action == "/logs":
            line = b"connected to redis\n"
            return httpx.Response(200, content=b"\x01\x00\x00\x00" + len(line).to_bytes(4, "big") + line)
        if action == "/restart":
            self.restarted.append(cid)
            return httpx.Response(204)
        if req.method == "DELETE":
            assert q["v"] == "true"  # else every removed worker leaves a volume behind
            del mine[cid]
            return httpx.Response(204)
        if action == "/start":
            if self.fail_start:
                return httpx.Response(500, json={"message": "no space left"})
            mine[cid]["State"] = "running"
            return httpx.Response(204)
        c = mine[cid]
        return httpx.Response(200, json={"Config": {"Image": c["Image"], "Env": c["Env"]}, "HostConfig": c["HostConfig"]})


@pytest.fixture
def server():
    return FakePortainer()


@pytest.fixture
def provider(settings, server):
    settings.portainer_url, settings.portainer_api_key = "https://p.test/", "key"
    client = httpx.Client(
        base_url="https://p.test/api", headers={"X-API-Key": "key"}, transport=httpx.MockTransport(server)
    )
    return PortainerProvider(settings, client=client)


def test_create_places_workers_on_the_chosen_machine(provider, server):
    info = provider.create_node(NodeSpec(image="w:1", replicas=2, name="rack", target="n2", memory_mb=1024))
    assert (info.replicas_running, info.meta["environment"]) == (2, "n2")
    assert info.meta["containers"] == ["pricescraping-worker-rack-0", "pricescraping-worker-rack-1"]
    [first, _] = server.containers[8].values()
    assert "NODE_NAME=rack" in first["Env"] and "ORCHESTRATOR_TOKEN=test-token" in first["Env"]
    assert first["HostConfig"]["Memory"] == 1024 * 1024 * 1024 and first["HostConfig"]["Init"] is True


def test_without_a_target_the_least_busy_machine_is_used(provider, server):
    provider.create_node(NodeSpec(image="w:1", replicas=1, name="a", target="n1"))
    info = provider.create_node(NodeSpec(image="w:1", replicas=1))
    assert info.meta["environment"] == "n2" and info.id.startswith("n2-")
    assert provider.targets() == ["n1", "n2"]


def test_scaling_keeps_image_limits_and_extra_env(provider, server, settings):
    provider.create_node(NodeSpec(image="w:1", replicas=1, name="a", target="n1", memory_mb=700,
                                  env={"MAX_PAGES": "4"}))
    settings.ingest_token = "rotated"
    assert provider.scale("a", 3).replicas_running == 3
    newest = list(server.containers[7].values())[-1]
    assert newest["Image"] == "w:1" and newest["HostConfig"]["Memory"] == 700 * 1024 * 1024
    assert "MAX_PAGES=4" in newest["Env"]
    assert "ORCHESTRATOR_TOKEN=rotated" in newest["Env"]  # current settings, not a stale copy

    info = provider.scale("a", 1)
    assert info.meta["containers"] == ["pricescraping-worker-a-0"]
    assert provider.scale("a", 0).replicas_desired == 1


def test_missing_image_is_pulled(provider, server):
    provider.create_node(NodeSpec(image="reg.test:5000/w:2", name="a", target="n1"))
    assert "reg.test:5000/w:2" in server.images[7]


def test_private_image_uses_the_login_stored_in_portainer(provider, server):
    provider.create_node(NodeSpec(image="ghcr.io/me/w:1", name="a", target="n1"))
    assert "ghcr.io/me/w:1" in server.images[7]


def test_unpullable_image_is_explained(provider):
    with pytest.raises(ProvisioningError, match="pull access denied"):
        provider.create_node(NodeSpec(image="nope", name="a"))


def test_container_that_cannot_start_is_cleaned_up(provider, server):
    provider._run_one(7, "other", NodeSpec(image="w:1"), 0)
    server.fail_start = True
    with pytest.raises(ProvisioningError, match="no space left"):
        provider.create_node(NodeSpec(image="w:1", name="a", target="n1"))
    assert [c["name"] for c in server.containers[7].values()] == ["pricescraping-worker-other-0"]


def test_one_offline_machine_does_not_hide_the_other(provider, server):
    provider.create_node(NodeSpec(image="w:1", name="a", target="n1"))
    server.offline = {8}
    assert [n.id for n in provider.list_nodes()] == ["a"]
    server.offline = {7, 8}
    with pytest.raises(ProvisioningError):
        provider.list_nodes()


def test_environment_allow_list(provider, settings):
    settings.portainer_environments = "n2"
    assert provider.targets() == ["n2"]
    settings.portainer_environments = "elsewhere"
    with pytest.raises(ProvisioningError, match="no usable"):
        provider.targets()


@pytest.mark.parametrize("spec", [
    {"name": "a/../b"}, {"target": "n9"}, {"replicas": 0},
])
def test_bad_requests_are_refused(provider, spec):
    with pytest.raises(ProvisioningError):
        provider.create_node(NodeSpec(**{"image": "w:1", **spec}))


def test_delete_and_duplicates(provider, server):
    provider.create_node(NodeSpec(image="w:1", name="a"))
    with pytest.raises(ProvisioningError, match="already exists"):
        provider.create_node(NodeSpec(image="w:1", name="a"))
    provider.delete_node("a")
    assert provider.list_nodes() == []
    with pytest.raises(ProvisioningError, match="unknown node"):
        provider.delete_node("a")


def test_provider_needs_configuration(settings):
    settings.provider = "portainer"
    with pytest.raises(ProvisioningError, match="PORTAINER_URL"):
        get_provisioner(settings)
