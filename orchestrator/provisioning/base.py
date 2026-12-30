"""Provider-agnostic node provisioning interface.

A *node* is a scalable unit of worker capacity. On SaladCloud it is a container
group; locally it is a set of labelled Docker containers on this machine. Both
join the same Redis consumer group, so scaling a node = changing how many worker
consumers exist.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from orchestrator.provisioning.progress import Reporter


class ProvisioningError(RuntimeError):
    """Raised when a provider call fails (daemon down, API error, unknown id)."""


@dataclass
class NodeSpec:
    image: str
    replicas: int = 1
    env: dict[str, str] = field(default_factory=dict)
    cpu: int | None = None
    memory_mb: int | None = None
    gpu_class: str | None = None
    name: str | None = None
    target: str | None = None  # which machine, for providers that manage several
    refresh_image: bool = False  # pull even if the machine has the image, in case the tag moved


@dataclass
class NodeInfo:
    id: str
    provider: str
    status: str
    replicas_desired: int
    replicas_running: int
    image: str
    meta: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "provider": self.provider,
            "status": self.status,
            "replicas_desired": self.replicas_desired,
            "replicas_running": self.replicas_running,
            "image": self.image,
            "meta": self.meta,
        }


@dataclass
class Machine:
    """A Docker host workers can be put on, as its own Docker daemon describes it."""

    name: str
    ok: bool = True
    error: str = ""  # why it could not be asked, when not ``ok``
    cpus: int = 0
    memory_bytes: int = 0  # all of it; Docker does not say how much is free
    arch: str = ""
    os: str = ""
    docker_version: str = ""
    containers_running: int = 0


@dataclass
class WorkerContainer:
    """One worker container and what it is using right now."""

    node_id: str
    name: str
    id: str = ""  # Docker's; its first 12 characters are the hostname, which a worker reports in under
    machine: str = ""
    state: str = ""  # Docker's: running, exited, restarting, ...
    since: str = ""  # Docker's own words, e.g. "Up 3 days"
    image: str = ""
    cpu_percent: float | None = None  # of one core; None when it could not be read
    memory_bytes: int | None = None
    memory_limit: int | None = None


@dataclass
class ImageState:
    """Whether a machine already has an image, and whether it could fetch it."""

    present: bool = False
    size_bytes: int = 0
    created: datetime | None = None
    registry_login: bool | None = None  # a stored login covers this image; None = not applicable


class Provisioner(ABC):
    provider: str = "base"
    # The fewest replicas autoscaling may leave. 1 where a node *is* its containers: at zero
    # nothing would be left to find it by, and it could never be scaled up again.
    min_replicas: int = 1
    # The steps ``create_node`` reports, in order (see ``progress``).
    add_steps: tuple[str, ...] = ("create",)
    # Whether ``update_node`` exists: pull the image again and replace the containers.
    can_update: bool = False

    @abstractmethod
    def create_node(self, spec: NodeSpec, report: Reporter | None = None) -> NodeInfo: ...

    @abstractmethod
    def list_nodes(self) -> list[NodeInfo]: ...

    @abstractmethod
    def scale(self, node_id: str, replicas: int) -> NodeInfo: ...

    @abstractmethod
    def delete_node(self, node_id: str) -> None: ...

    def targets(self) -> list[str]:
        """Machines a node can be placed on; empty when there is no choice to make."""
        return []

    def update_node(self, node_id: str, image: str | None = None, report: Reporter | None = None) -> NodeInfo:
        """Pull the node's image again (or ``image``) and replace its containers one by one."""
        raise ProvisioningError("this provider cannot update a node in place")

    def machines(self) -> list[Machine]:
        """The machines behind ``targets``, described. Empty when the provider hides them."""
        return []

    def containers(self) -> list[WorkerContainer]:
        """Every worker container this provider started, with its current usage."""
        return []

    def image_state(self, image: str, target: str | None = None) -> ImageState | None:
        """Whether ``target`` has ``image``. None when the provider cannot tell."""
        return None

    def logs(self, node_id: str, tail: int = 20) -> dict[str, str]:
        """The last lines each of the node's containers wrote, by container name."""
        return {}

    def restart(self, node_id: str) -> int:
        """Restart the node's containers. Returns how many."""
        raise ProvisioningError("this provider cannot restart a node")

    def close(self) -> None:  # noqa: B027 - optional cleanup hook, not abstract
        pass
