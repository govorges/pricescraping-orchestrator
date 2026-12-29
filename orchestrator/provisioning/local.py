"""LocalProvider — worker capacity as labelled Docker containers on this host.

Talks to the local Docker daemon via the ``docker`` SDK. Every container it
starts carries two labels:

* ``orchestrator.managed=true``
* ``orchestrator.node_id=<node id>``

so ``list_nodes`` / ``scale`` / ``delete_node`` can find and count them without
any external bookkeeping. Scaling a node to N means "make the number of running
containers with that ``node_id`` equal to N".
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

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
    explain_pull_error,
    split_image,
    usage_from_stats,
)
from orchestrator.settings import Settings, get_settings

log = get_logger("orchestrator.provisioning.local")

def _up_for(started_at: str) -> str:
    """Docker's "Up 3 days", from a container's start time; the SDK only gives the time."""
    try:
        began = datetime.fromisoformat(started_at.replace("Z", "+00:00")[:26] + "+00:00" if "." in started_at else started_at.replace("Z", "+00:00"))
    except ValueError:
        return ""
    minutes = int((datetime.now(timezone.utc) - began).total_seconds() // 60)
    for size, word in ((1440, "day"), (60, "hour"), (1, "minute")):
        if minutes >= size:
            n = minutes // size
            return f"Up {n} {word}{'s' if n != 1 else ''}"
    return "Up less than a minute"


_MANAGED = "orchestrator.managed"
_NODE_ID = "orchestrator.node_id"


class LocalProvider(Provisioner):
    provider = "local"
    add_steps = ("check", "pull", "start")
    can_update = True

    def __init__(self, settings: Settings | None = None, *, client=None) -> None:
        self._settings = settings or get_settings()
        self._client = client
        if self._client is None:
            try:
                import docker

                self._client = docker.from_env()
            except Exception as exc:  # noqa: BLE001
                raise ProvisioningError(
                    f"cannot reach the Docker daemon: {exc}. Is Docker Desktop running?"
                ) from exc

    # ---- helpers ----

    def _containers_for(self, node_id: str):
        containers = self._client.containers.list(
            all=True, filters={"label": [f"{_MANAGED}=true", f"{_NODE_ID}={node_id}"]}
        )
        # deterministic order so scale-down removes the highest-indexed replicas
        return sorted(containers, key=lambda c: c.name)

    def _all_managed(self):
        return self._client.containers.list(all=True, filters={"label": f"{_MANAGED}=true"})

    def _env_for(self, spec: NodeSpec, node_id: str) -> dict[str, str]:
        # NODE_NAME lets a worker report which orchestrator Node it belongs to
        # in its scrape results (see ScrapeResult.worker.node) -- without this
        # the worker falls back to its container hostname, which never matches
        # a Node.id and makes any per-node "jobs / min" figure impossible.
        return {**self._settings.worker_base_env(), "NODE_NAME": node_id, **spec.env}

    def _network_arg(self) -> str | None:
        """Return the configured network if it exists, else None (default bridge)."""
        net = self._settings.worker_network
        if not net:
            return None
        try:
            if self._client.networks.list(names=[net]):
                return net
        except Exception:  # noqa: BLE001
            return net
        log.warning("network %r not found; starting worker on the default bridge", net)
        return None

    def _remove_quietly(self, name: str) -> None:
        try:
            self._client.containers.get(name).remove(force=True)
        except Exception:  # noqa: BLE001
            pass

    def _has_image(self, image: str) -> bool | None:
        """Whether this machine has ``image``; None when that can't be asked."""
        try:
            self._client.images.get(image)
        except AttributeError:
            return None  # test fake without an images API
        except Exception:  # noqa: BLE001 - docker.errors.ImageNotFound / APIError
            return False
        return True

    def _pull(self, image: str, report: Reporter) -> PullProgress:
        repo, tag = split_image(image)
        progress = PullProgress()
        try:
            for event in self._client.api.pull(repo, tag=tag or None, stream=True, decode=True):
                progress.feed(event)
                report.pull(event)
                report.check_cancelled()
        except Cancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - docker.errors.APIError and friends
            progress.error = progress.error or str(exc)
        if progress.error:
            raise ProvisioningError(
                f"{explain_pull_error(progress.error, image)}\n"
                f"If the image is only built on this machine, build it first:\n"
                f"    docker build -t {image} ../pricescraping-worker"
            )
        return progress

    def _fetch(self, image: str, refresh: bool, report: Reporter) -> None:
        """The pull step: skipped when this machine has the image, unless a fresh copy is wanted."""
        present = self._has_image(image)
        if present is None or (present and not refresh):
            report.skip("pull", "this machine already has it")
            return
        report.begin("pull")
        try:
            progress = self._pull(image, report)
        except Cancelled:
            raise
        except ProvisioningError as exc:
            if not present:
                raise
            report.note(str(exc))
            report.finish("pull", "could not check for a newer copy, so the one on this machine is used")
            return
        report.finish("pull", progress.status or "pulled")

    def _check(self, report: Reporter) -> None:
        report.begin("check")
        [machine] = self.machines() or [Machine(name="this machine")]
        if not machine.ok:
            raise ProvisioningError(f"Docker on this machine does not answer: {machine.error}")
        memory = f", {machine.memory_bytes / 2**30:.1f} GB memory" if machine.memory_bytes else ""
        cores = f": {machine.cpus} cores" if machine.cpus else ""
        report.finish("check", f"Docker {machine.docker_version or 'here'} answers{cores}{memory}")

    def _run_one(self, node_id: str, spec: NodeSpec, index: int) -> None:
        name = f"pricescraping-worker-{node_id}-{index}"
        log.info("starting worker container %s", name)
        try:
            self._client.containers.run(
                spec.image,
                detach=True,
                name=name,
                environment=self._env_for(spec, node_id),
                network=self._network_arg(),
                labels={_MANAGED: "true", _NODE_ID: node_id},
                restart_policy={"Name": "unless-stopped"},
                init=True,  # reap the browser's child processes
            )
        except Exception as exc:  # noqa: BLE001 - clean up a partially-created container
            self._remove_quietly(name)
            raise ProvisioningError(f"could not start worker container {name}: {exc}") from exc

    @staticmethod
    def _node_info(node_id: str, containers, image: str, desired: int | None = None) -> NodeInfo:
        running = [c for c in containers if getattr(c, "status", "") == "running"]
        img = image or (
            containers[0].image.tags[0] if containers and containers[0].image.tags else ""
        )
        return NodeInfo(
            id=node_id,
            provider="local",
            status="running" if running else ("stopped" if containers else "empty"),
            replicas_desired=len(containers) if desired is None else desired,
            replicas_running=len(running),
            image=img,
            meta={"containers": [c.name for c in containers]},
        )

    # ---- Provisioner API ----

    def create_node(self, spec: NodeSpec, report: Reporter | None = None) -> NodeInfo:
        report = report or Reporter()
        node_id = spec.name or f"local-{uuid.uuid4().hex[:8]}"
        if self._containers_for(node_id):
            raise ProvisioningError(f"node '{node_id}' already exists")
        self._check(report)
        self._fetch(spec.image, spec.refresh_image, report)
        replicas = max(spec.replicas, 0)
        report.begin("start")
        try:
            for i in range(replicas):
                report.check_cancelled()
                self._run_one(node_id, spec, i)
                report.update("start", f"{i + 1} of {replicas}")
        except ProvisioningError:
            for c in self._containers_for(node_id):  # don't leave half a node behind
                c.remove(force=True)
            raise
        report.finish("start", f"{replicas} running")
        return self._node_info(node_id, self._containers_for(node_id), spec.image, spec.replicas)

    def update_node(self, node_id: str, image: str | None = None, report: Reporter | None = None) -> NodeInfo:
        report = report or Reporter()
        containers = self._containers_for(node_id)
        if not containers:
            raise ProvisioningError(f"unknown node '{node_id}'")
        image = image or (containers[0].image.tags[0] if containers[0].image.tags else self._settings.worker_image)
        self._check(report)
        before = getattr(containers[0].image, "id", None)
        self._fetch(image, True, report)
        try:
            after = self._client.images.get(image).id
        except Exception:  # noqa: BLE001
            after = None
        if before and after == before and all(getattr(c.image, "id", None) == before for c in containers):
            report.skip("replace", "the image has not changed, so the workers were left running")
            return self._node_info(node_id, containers, image)
        report.begin("replace")
        spec = NodeSpec(image=image, replicas=len(containers))
        for i, c in enumerate(containers):
            report.check_cancelled()  # between containers, so a worker is never left removed
            tail = c.name.rsplit("-", 1)[-1]
            c.remove(force=True)
            self._run_one(node_id, spec, int(tail) if tail.isdigit() else i)
            report.update("replace", f"{i + 1} of {len(containers)}")
        report.finish("replace", f"{len(containers)} replaced")
        return self._node_info(node_id, self._containers_for(node_id), image)

    # ---- what the machine and containers look like ----

    def machines(self) -> list[Machine]:
        try:
            info = self._client.info()
        except AttributeError:
            return []  # test fake without an info API
        except Exception as exc:  # noqa: BLE001
            return [Machine(name="this machine", ok=False, error=str(exc))]
        return [Machine(
            name=info.get("Name") or "this machine", cpus=info.get("NCPU") or 0,
            memory_bytes=info.get("MemTotal") or 0, arch=info.get("Architecture") or "",
            os=info.get("OperatingSystem") or "", docker_version=info.get("ServerVersion") or "",
            containers_running=info.get("ContainersRunning") or 0,
        )]

    def containers(self) -> list[WorkerContainer]:
        machine = next((m.name for m in self.machines()), "this machine")
        out = []
        for c in sorted(self._all_managed(), key=lambda c: c.name):
            attrs = getattr(c, "attrs", None) or {}
            w = WorkerContainer(
                node_id=c.labels.get(_NODE_ID, "unknown"), name=c.name, id=getattr(c, "id", "") or "", machine=machine,
                state=getattr(c, "status", ""), since=_up_for((attrs.get("State") or {}).get("StartedAt", "")),
                image=c.image.tags[0] if c.image.tags else "",
            )
            if w.state == "running" and hasattr(c, "stats"):
                try:
                    w.cpu_percent, w.memory_bytes, w.memory_limit = usage_from_stats(c.stats(stream=False))
                except Exception as exc:  # noqa: BLE001
                    log.warning("no stats for %s: %s", c.name, exc)
            out.append(w)
        return out

    def image_state(self, image: str, target: str | None = None) -> ImageState | None:  # noqa: ARG002
        try:
            found = self._client.images.get(image)
        except AttributeError:
            return None
        except Exception:  # noqa: BLE001
            return ImageState()
        attrs = getattr(found, "attrs", None) or {}
        state = ImageState(present=True, size_bytes=attrs.get("Size") or 0)
        try:
            state.created = datetime.fromisoformat(str(attrs.get("Created", "")).replace("Z", "+00:00")[:32])
        except ValueError:
            pass
        return state

    def logs(self, node_id: str, tail: int = 20) -> dict[str, str]:
        out = {}
        for c in self._containers_for(node_id):
            try:
                out[c.name] = c.logs(tail=tail).decode("utf-8", "replace").strip()
            except Exception:  # noqa: BLE001
                continue
        return out

    def restart(self, node_id: str) -> int:
        containers = self._containers_for(node_id)
        if not containers:
            raise ProvisioningError(f"unknown node '{node_id}'")
        for c in containers:
            c.restart()
        return len(containers)

    def list_nodes(self) -> list[NodeInfo]:
        by_node: dict[str, list] = {}
        for c in self._all_managed():
            nid = c.labels.get(_NODE_ID, "unknown")
            by_node.setdefault(nid, []).append(c)
        return [self._node_info(nid, cs, "") for nid, cs in sorted(by_node.items())]

    def scale(self, node_id: str, replicas: int) -> NodeInfo:
        replicas = max(int(replicas), 0)
        containers = self._containers_for(node_id)
        if not containers and replicas == 0:
            raise ProvisioningError(f"unknown node '{node_id}'")

        image = (
            containers[0].image.tags[0]
            if containers and containers[0].image.tags
            else self._settings.worker_image
        )
        spec = NodeSpec(image=image, replicas=replicas)

        current = len(containers)
        if replicas > current:
            used = {
                int(c.name.rsplit("-", 1)[-1])
                for c in containers
                if c.name.rsplit("-", 1)[-1].isdigit()
            }
            idx = 0
            for _ in range(replicas - current):
                while idx in used:
                    idx += 1
                self._run_one(node_id, spec, idx)
                used.add(idx)
        elif replicas < current:
            for c in containers[replicas:]:
                log.info("removing worker container %s", c.name)
                c.remove(force=True)

        return self._node_info(node_id, self._containers_for(node_id), image, replicas)

    def delete_node(self, node_id: str) -> None:
        containers = self._containers_for(node_id)
        if not containers:
            raise ProvisioningError(f"unknown node '{node_id}'")
        for c in containers:
            c.remove(force=True)
