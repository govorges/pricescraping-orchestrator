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
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any

import httpx

from orchestrator.logging import get_logger
from orchestrator.provisioning.base import (
    ImageState,
    Machine,
    NodeInfo,
    NodeSpec,
    Provisioner,
    ProvisioningError,
    WorkerContainer,
)
from orchestrator.provisioning.progress import (
    Cancelled,
    PullProgress,
    Reporter,
    demux_logs,
    explain_pull_error,
    split_image,
    usage_from_stats,
)
from orchestrator.settings import Settings, get_settings

log = get_logger("orchestrator.provisioning.portainer")

_MANAGED = "orchestrator.managed"
_NODE_ID = "orchestrator.node_id"
_DOCKER_TYPES = {1, 2, 4}  # local Docker, agent, edge agent
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")


class _NotFound(ProvisioningError):
    pass


def _message(resp: httpx.Response) -> str:
    try:
        return str(resp.json().get("message") or resp.text)
    except (ValueError, AttributeError):
        return resp.text


def _describe(machine: Machine) -> str:
    memory = f"{machine.memory_bytes / 2**30:.1f} GB memory" if machine.memory_bytes else "memory unknown"
    cores = f"{machine.cpus} core{'s' if machine.cpus != 1 else ''}"
    return f"{machine.name} answers: {cores}, {memory}, Docker {machine.docker_version or 'version unknown'}"


class PortainerProvider(Provisioner):
    provider = "portainer"
    add_steps = ("check", "pull", "create", "start")
    can_update = True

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

    def _create_one(self, env_id: int, node_id: str, spec: NodeSpec, index: int) -> str:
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
        return created["Id"]

    def _start_one(self, env_id: int, container_id: str) -> None:
        try:
            self._docker(env_id, "POST", f"/containers/{container_id}/start")
        except ProvisioningError:
            self._remove(env_id, container_id)
            raise

    def _run_one(self, env_id: int, node_id: str, spec: NodeSpec, index: int) -> None:
        self._start_one(env_id, self._create_one(env_id, node_id, spec, index))

    def _pull(self, env_id: int, image: str, report: Reporter | None = None) -> PullProgress:
        """Pull ``image`` on that machine, passing each event Docker emits to ``report``."""
        report = report or Reporter()
        repo, tag = split_image(image)
        log.info("pulling %s on environment %s", image, env_id)
        progress = PullProgress()
        try:
            # Docker answers 200 before pulling; a failure is only reported inside the stream.
            with self._client.stream(
                "POST", f"/endpoints/{env_id}/docker/images/create", params={"fromImage": repo, "tag": tag},
                headers=self._registry_auth(env_id, image), timeout=httpx.Timeout(900.0, connect=5.0),
            ) as resp:
                if resp.status_code >= 400:
                    resp.read()
                    raise ProvisioningError(explain_pull_error(_message(resp), image))
                for line in resp.iter_lines():
                    if not line.strip():
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    progress.feed(event)
                    report.pull(event)
                    report.check_cancelled()  # leaving the block closes the stream, which stops the pull
        except httpx.HTTPError as exc:
            raise ProvisioningError(f"the connection to Portainer dropped during the pull: {exc}") from exc
        if progress.error:
            raise ProvisioningError(explain_pull_error(progress.error, image))
        return progress

    def _image(self, env_id: int, image: str) -> dict | None:
        """Docker's record of ``image`` on that machine, or None if it is not there."""
        try:
            return self._docker(env_id, "GET", f"/images/{image}/json")
        except _NotFound:
            return None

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

    def create_node(self, spec: NodeSpec, report: Reporter | None = None) -> NodeInfo:
        report = report or Reporter()
        if spec.replicas < 1:
            raise ProvisioningError("a Portainer node needs at least one replica to exist")
        if spec.name and not _NAME_RE.fullmatch(spec.name):
            raise ProvisioningError("node names may only contain letters, digits, '.', '_' and '-'")
        report.begin("check")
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
        env_name = environments[env_id]
        node_id = spec.name or f"{env_name}-{uuid.uuid4().hex[:6]}"
        if node_id in nodes:
            raise ProvisioningError(f"node '{node_id}' already exists")
        machine = self._machine(env_id, env_name)
        if not machine.ok:
            raise ProvisioningError(f"{env_name} does not answer: {machine.error}")
        present = self._image(env_id, spec.image) is not None
        report.finish("check", f"{_describe(machine)}; {'it has the image' if present else 'it does not have the image yet'}")
        self._fetch(env_id, spec.image, present, spec.refresh_image, report)
        created: list[str] = []
        try:
            report.begin("create")
            for i in range(spec.replicas):
                report.check_cancelled()
                created.append(self._create_one(env_id, node_id, spec, i))
                report.update("create", f"{i + 1} of {spec.replicas}")
            report.finish("create", f"{spec.replicas} on {env_name}")
            report.begin("start")
            for i, container_id in enumerate(created):
                report.check_cancelled()
                self._start_one(env_id, container_id)
                report.update("start", f"{i + 1} of {spec.replicas}")
            report.finish("start", f"{spec.replicas} running")
        except ProvisioningError:
            # don't leave half a node behind for the operator to find and delete
            for c in self._by_node().get(node_id, (0, "", []))[2]:
                self._remove(env_id, c["Id"])
            raise
        _, env_name, containers = self._find(node_id)
        return self._node_info(node_id, env_name, containers, spec.replicas)

    def _fetch(self, env_id: int, image: str, present: bool, refresh: bool, report: Reporter) -> None:
        """The pull step: skipped when the machine has the image, unless a fresh copy is wanted."""
        if present and not refresh:
            report.skip("pull", "the machine already has it")
            return
        report.begin("pull")
        try:
            progress = self._pull(env_id, image, report)
        except Cancelled:
            raise
        except ProvisioningError as exc:
            if not present:
                raise
            # the copy on the machine still works; only the check for a newer one failed
            report.note(str(exc))
            report.finish("pull", "could not check for a newer copy, so the one on the machine is used")
            return
        report.finish("pull", progress.status or "pulled")

    def update_node(self, node_id: str, image: str | None = None, report: Reporter | None = None) -> NodeInfo:
        report = report or Reporter()
        report.begin("check")
        env_id, env_name, containers = self._find(node_id)
        spec = self._spec_like(env_id, containers[0]["Id"])
        spec.image = image or spec.image
        machine = self._machine(env_id, env_name)
        if not machine.ok:
            raise ProvisioningError(f"{env_name} does not answer: {machine.error}")
        before = (self._image(env_id, spec.image) or {}).get("Id")
        report.finish("check", _describe(machine))
        self._fetch(env_id, spec.image, before is not None, True, report)
        if before and (self._image(env_id, spec.image) or {}).get("Id") == before \
                and all(c.get("ImageID") == before for c in containers):
            report.skip("replace", "the image has not changed, so the workers were left running")
            return self._node_info(node_id, env_name, containers)
        report.begin("replace")
        for i, c in enumerate(containers):
            report.check_cancelled()  # between containers, so a worker is never left removed
            self._remove(env_id, c["Id"])
            self._run_one(env_id, node_id, spec, self._index(c))
            report.update("replace", f"{i + 1} of {len(containers)}")
        report.finish("replace", f"{len(containers)} replaced")
        _, env_name, containers = self._find(node_id)
        return self._node_info(node_id, env_name, containers)

    # ---- what the machines and containers look like ----

    def _machine(self, env_id: int, name: str) -> Machine:
        try:
            info = self._docker(env_id, "GET", "/info")
        except ProvisioningError as exc:
            return Machine(name=name, ok=False, error=str(exc))
        return Machine(
            name=name, cpus=info.get("NCPU") or 0, memory_bytes=info.get("MemTotal") or 0,
            arch=info.get("Architecture") or "", os=info.get("OperatingSystem") or "",
            docker_version=info.get("ServerVersion") or "", containers_running=info.get("ContainersRunning") or 0,
        )

    def machines(self) -> list[Machine]:
        environments = sorted(self._environments().items(), key=lambda e: e[1])
        with ThreadPoolExecutor(max_workers=8) as pool:
            return list(pool.map(lambda e: self._machine(*e), environments))

    def containers(self) -> list[WorkerContainer]:
        found = [
            (env_id, env_name, node_id, c)
            for node_id, (env_id, env_name, containers) in sorted(self._by_node().items())
            for c in containers
        ]

        def describe(item: tuple[int, str, str, dict]) -> WorkerContainer:
            env_id, env_name, node_id, c = item
            out = WorkerContainer(
                node_id=node_id, name=c["Names"][0].lstrip("/"), id=c.get("Id") or "", machine=env_name,
                state=c.get("State") or "",
                since=c.get("Status") or "", image=c.get("Image") or "",
            )
            if out.state == "running":
                try:  # Docker samples twice, a second apart, to be able to give a CPU share
                    stats = self._docker(env_id, "GET", f"/containers/{c['Id']}/stats", params={"stream": "false"})
                    out.cpu_percent, out.memory_bytes, out.memory_limit = usage_from_stats(stats)
                except ProvisioningError as exc:
                    log.warning("no stats for %s: %s", out.name, exc)
            return out

        with ThreadPoolExecutor(max_workers=8) as pool:
            return list(pool.map(describe, found))

    def image_state(self, image: str, target: str | None = None) -> ImageState | None:
        environments = self._environments()
        env_id = next((i for i, name in environments.items() if target in (name, str(i))), None)
        if env_id is None:
            return None
        found = self._image(env_id, image)
        state = ImageState(registry_login=bool(self._registry_auth(env_id, image)) if "/" in image else None)
        if found:
            state.present, state.size_bytes = True, found.get("Size") or 0
            try:
                state.created = datetime.fromisoformat(str(found.get("Created", "")).replace("Z", "+00:00")[:32])
            except ValueError:
                pass
        return state

    def logs(self, node_id: str, tail: int = 20) -> dict[str, str]:
        env_id, _, containers = self._find(node_id)
        out: dict[str, str] = {}
        for c in containers:
            try:
                resp = self._client.get(
                    f"/endpoints/{env_id}/docker/containers/{c['Id']}/logs",
                    params={"stdout": "true", "stderr": "true", "tail": str(tail)},
                )
            except httpx.HTTPError:
                continue
            if resp.status_code < 400:
                out[c["Names"][0].lstrip("/")] = demux_logs(resp.content).strip()
        return out

    def restart(self, node_id: str) -> int:
        env_id, _, containers = self._find(node_id)
        for c in containers:
            self._docker(env_id, "POST", f"/containers/{c['Id']}/restart", timeout=60.0)
        return len(containers)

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
