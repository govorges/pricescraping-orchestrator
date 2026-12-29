"""PortainerProvider — worker containers on the Docker hosts a Portainer server manages.

Suits a cluster of small machines (e.g. SOQuartz modules) that each run a Portainer agent: the
orchestrator needs one API key instead of a Docker socket on every host. A node is a set of
containers on **one** Portainer environment, found again by the same labels
:class:`~orchestrator.provisioning.local.LocalProvider` uses.

Give it the access token of a non-admin Portainer user who can only reach the environments meant
for workers. Workers run on other machines than Redis and the orchestrator, so
``WORKER_ENV_REDIS_URL`` and ``WORKER_ENV_ORCHESTRATOR_BASE_URL`` must be addresses those machines
can reach, not compose service names.
"""

from __future__ import annotations

import base64
import json
import re
import uuid
from typing import Any

import httpx

from orchestrator.logging import get_logger
from orchestrator.provisioning.base import NodeInfo, NodeSpec, Provisioner, ProvisioningError
from orchestrator.settings import Settings, get_settings

log = get_logger("orchestrator.provisioning.portainer")

_MANAGED = "orchestrator.managed"
_NODE_ID = "orchestrator.node_id"
_DOCKER_TYPES = {1, 2, 4}  # local Docker, agent, edge agent
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")


class _NotFound(ProvisioningError):
    pass


class PortainerProvider(Provisioner):
    provider = "portainer"

    def __init__(self, settings: Settings | None = None, *, client: httpx.Client | None = None) -> None:
        self._settings = s = settings or get_settings()
        if not (s.portainer_url and s.portainer_api_key):
            raise ProvisioningError("the Portainer provider needs PORTAINER_URL and PORTAINER_API_KEY")
        self._client = client or httpx.Client(
            base_url=f"{s.portainer_url.rstrip('/')}/api",
            headers={"X-API-Key": s.portainer_api_key},
            verify=s.portainer_verify_tls,
            # an unreachable Portainer should say so quickly, not hang the Worker nodes page
            timeout=httpx.Timeout(30.0, connect=5.0),
        )

    def close(self) -> None:
        self._client.close()

    # ---- HTTP ----

    def _request(self, method: str, path: str, **kw: Any) -> Any:
        try:
            resp = self._client.request(method, path, **kw)
        except httpx.HTTPError as exc:
            raise ProvisioningError(f"cannot reach Portainer: {exc}") from exc
        if resp.status_code >= 400:
            error = _NotFound if resp.status_code == 404 else ProvisioningError
            raise error(f"Portainer {method} {path} -> HTTP {resp.status_code} {resp.text[:300]}")
        try:
            return resp.json()
        except ValueError:  # empty, or a pull's progress: one JSON object per line
            return resp.text

    def _docker(self, env_id: int, method: str, path: str, **kw: Any) -> Any:
        return self._request(method, f"/endpoints/{env_id}/docker{path}", **kw)

    # ---- environments ----

    def _environments(self) -> dict[int, str]:
        wanted = {x.strip() for x in self._settings.portainer_environments.split(",") if x.strip()}
        found = {
            e["Id"]: e["Name"]
            for e in self._request("GET", "/endpoints", params={"excludeSnapshots": "true"})
            if e.get("Type") in _DOCKER_TYPES and (not wanted or e["Name"] in wanted or str(e["Id"]) in wanted)
        }
        if not found:
            raise ProvisioningError("Portainer shows no usable Docker environment for this API key")
        return found

    def targets(self) -> list[str]:
        return sorted(self._environments().values())

    # ---- containers ----

    def _by_node(self) -> dict[str, tuple[int, str, list[dict]]]:
        """node id -> (environment id, environment name, containers)."""
        nodes: dict[str, tuple[int, str, list[dict]]] = {}
        errors: list[ProvisioningError] = []
        environments = self._environments()
        for env_id, env_name in environments.items():
            try:
                containers = self._docker(
                    env_id, "GET", "/containers/json",
                    params={"all": "true", "filters": json.dumps({"label": [f"{_MANAGED}=true"]})},
                )
            except ProvisioningError as exc:
                # one powered-off machine must not hide the others
                log.warning("environment %s is unreachable: %s", env_name, exc)
                errors.append(exc)
                continue
            for c in containers:
                node_id = c["Labels"].get(_NODE_ID, "unknown")
                nodes.setdefault(node_id, (env_id, env_name, []))[2].append(c)
        if len(errors) == len(environments):
            raise errors[0]
        for _, _, containers in nodes.values():
            containers.sort(key=lambda c: self._index(c))
        return nodes

    def _find(self, node_id: str) -> tuple[int, str, list[dict]]:
        node = self._by_node().get(node_id)
        if node is None:
            raise ProvisioningError(f"unknown node '{node_id}'")
        return node

    @staticmethod
    def _index(container: dict) -> int:
        tail = container["Names"][0].rsplit("-", 1)[-1]
        return int(tail) if tail.isdigit() else 0

    @staticmethod
    def _node_info(node_id: str, env_name: str, containers: list[dict], desired: int | None = None) -> NodeInfo:
        running = sum(1 for c in containers if c.get("State") == "running")
        return NodeInfo(
            id=node_id,
            provider="portainer",
            status="running" if running else ("stopped" if containers else "empty"),
            replicas_desired=len(containers) if desired is None else desired,
            replicas_running=running,
            image=containers[0]["Image"] if containers else "",
            meta={"environment": env_name, "containers": [c["Names"][0].lstrip("/") for c in containers]},
        )

    def _run_one(self, env_id: int, node_id: str, spec: NodeSpec, index: int) -> None:
        host_config: dict[str, Any] = {"RestartPolicy": {"Name": "unless-stopped"}, "Init": True}
        if spec.memory_mb:
            host_config["Memory"] = spec.memory_mb * 1024 * 1024
        if spec.cpu:
            host_config["NanoCpus"] = spec.cpu * 10**9
        env = {**self._settings.worker_base_env(), "NODE_NAME": node_id, **spec.env}
        body = {
            "Image": spec.image,
            "Env": [f"{k}={v}" for k, v in env.items()],
            "Labels": {_MANAGED: "true", _NODE_ID: node_id},
            "HostConfig": host_config,
        }
        name = {"name": f"pricescraping-worker-{node_id}-{index}"}
        try:
            created = self._docker(env_id, "POST", "/containers/create", params=name, json=body)
        except _NotFound:
            self._pull(env_id, spec.image)
            created = self._docker(env_id, "POST", "/containers/create", params=name, json=body)
        try:
            self._docker(env_id, "POST", f"/containers/{created['Id']}/start")
        except ProvisioningError:
            self._remove(env_id, created["Id"])
            raise

    def _pull(self, env_id: int, image: str) -> None:
        repo, tag = (image.rsplit(":", 1) if ":" in image.rsplit("/", 1)[-1] else (image, "latest"))
        log.info("pulling %s on environment %s", image, env_id)
        # Docker answers 200 before pulling; a failure is only reported inside the stream.
        output = self._docker(
            env_id, "POST", "/images/create", params={"fromImage": repo, "tag": tag}, timeout=900.0,
            headers=self._registry_auth(env_id, image),
        )
        if '"error"' in str(output):
            raise ProvisioningError(
                f"image {image!r} is neither on that machine nor pullable: {str(output).strip()[-300:]}"
            )

    def _registry_auth(self, env_id: int, image: str) -> dict[str, str]:
        """Point Portainer at the registry login it stores for this image, if any. The password
        never comes here: Portainer swaps the id for it on the way to Docker."""
        best: dict[str, Any] = {}
        for registry in self._request("GET", f"/endpoints/{env_id}/registries") or []:
            url = registry.get("URL", "").removeprefix("https://").rstrip("/")
            if url and image.startswith(f"{url}/") and len(url) > len(best.get("url", "")):
                best = {"id": registry["Id"], "url": url}
        if not best:
            return {}
        return {"X-Registry-Auth": base64.b64encode(json.dumps({"registryId": best["id"]}).encode()).decode()}

    def _remove(self, env_id: int, container_id: str) -> None:
        # "v" takes the worker's anonymous spool volume along; nothing would ever use it again
        self._docker(env_id, "DELETE", f"/containers/{container_id}", params={"force": "true", "v": "true"})

    # ---- Provisioner API ----

    def create_node(self, spec: NodeSpec) -> NodeInfo:
        if spec.replicas < 1:
            raise ProvisioningError("a Portainer node needs at least one replica to exist")
        if spec.name and not _NAME_RE.fullmatch(spec.name):
            raise ProvisioningError("node names may only contain letters, digits, '.', '_' and '-'")
        nodes = self._by_node()
        environments = self._environments()
        if spec.target:
            env_id = next((i for i, name in environments.items() if spec.target in (name, str(i))), None)
            if env_id is None:
                raise ProvisioningError(f"unknown Portainer environment {spec.target!r}")
        else:  # the machine with the fewest workers
            load = dict.fromkeys(environments, 0)
            for owner, _, containers in nodes.values():
                load[owner] += len(containers)
            env_id = min(load, key=lambda i: (load[i], environments[i]))
        node_id = spec.name or f"{environments[env_id]}-{uuid.uuid4().hex[:6]}"
        if node_id in nodes:
            raise ProvisioningError(f"node '{node_id}' already exists")
        try:
            for i in range(spec.replicas):
                self._run_one(env_id, node_id, spec, i)
        except ProvisioningError:
            # don't leave half a node behind for the operator to find and delete
            for c in self._by_node().get(node_id, (0, "", []))[2]:
                self._remove(env_id, c["Id"])
            raise
        _, env_name, containers = self._find(node_id)
        return self._node_info(node_id, env_name, containers, spec.replicas)

    def list_nodes(self) -> list[NodeInfo]:
        return [self._node_info(nid, name, cs) for nid, (_, name, cs) in sorted(self._by_node().items())]

    def scale(self, node_id: str, replicas: int) -> NodeInfo:
        """At least one container always remains: they are the only record of the node."""
        replicas = max(int(replicas), 1)
        env_id, _, containers = self._find(node_id)
        used = {self._index(c) for c in containers}
        for c in containers[replicas:]:
            self._remove(env_id, c["Id"])
        if replicas > len(containers):
            spec = self._spec_like(env_id, containers[0]["Id"])
            free = (i for i in range(replicas + len(used)) if i not in used)
            for _ in range(replicas - len(containers)):
                self._run_one(env_id, node_id, spec, next(free))
        _, env_name, containers = self._find(node_id)
        return self._node_info(node_id, env_name, containers, replicas)

    def _spec_like(self, env_id: int, container_id: str) -> NodeSpec:
        """New replicas match the existing ones: same image, limits and extra environment."""
        c = self._docker(env_id, "GET", f"/containers/{container_id}/json")
        host = c.get("HostConfig") or {}
        env = dict(e.split("=", 1) for e in c["Config"].get("Env") or [] if "=" in e)
        # what this orchestrator sets itself must follow its current settings
        env = {k: v for k, v in env.items() if k not in self._settings.worker_base_env()}
        return NodeSpec(
            image=c["Config"]["Image"], env=env,
            memory_mb=(host.get("Memory") or 0) // (1024 * 1024) or None,
            cpu=(host.get("NanoCpus") or 0) // 10**9 or None,
        )

    def delete_node(self, node_id: str) -> None:
        env_id, _, containers = self._find(node_id)
        for c in containers:
            self._remove(env_id, c["Id"])
