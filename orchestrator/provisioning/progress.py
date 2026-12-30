"""What a provider says while it works, and how an image pull is followed.

A provider that is adding workers calls a :class:`Reporter` as it goes: ``begin`` and
``finish`` for each step, ``pull`` for every event Docker emits while pulling an image. The
default reporter ignores everything, so a provider can always call it. Who listens (and where
the progress ends up) is not the provider's business: see ``operations``.

The steps a provider may report, in order:

- ``check``   the machine answers, and whether it already has the image
- ``pull``    the image is fetched, layer by layer
- ``create``  the containers are created
- ``start``   the containers are started
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from orchestrator.provisioning.base import ProvisioningError


class Cancelled(ProvisioningError):
    """Someone asked for the work to stop. Providers clean up exactly as for any failure."""


class Reporter:
    """Told about progress. This one ignores it; subclasses record it."""

    def begin(self, step: str, detail: str = "") -> None:
        """``step`` has started."""

    def update(self, step: str, detail: str) -> None:
        """``step`` is still going; ``detail`` says how far it is."""

    def finish(self, step: str, detail: str = "") -> None:
        """``step`` is done."""

    def skip(self, step: str, detail: str = "") -> None:
        """``step`` was not needed."""

    def pull(self, event: dict[str, Any]) -> None:
        """One event from Docker's pull stream, as Docker sent it."""

    def note(self, line: str) -> None:
        """A line worth keeping in the operation's log."""

    def check_cancelled(self) -> None:
        """Raise :class:`Cancelled` if the work should stop. Called between pieces of work."""


# What Docker says about a layer, and where that puts it.
_LAYER_STATES = {
    "Pulling fs layer": "waiting",
    "Waiting": "waiting",
    "Downloading": "downloading",
    "Verifying Checksum": "downloaded",
    "Download complete": "downloaded",
    "Extracting": "extracting",
    "Pull complete": "ready",
    "Already exists": "ready",
}


@dataclass
class Layer:
    id: str
    state: str = "waiting"  # waiting | downloading | downloaded | extracting | ready
    current: int = 0  # bytes of the step it is in (download or extraction)
    total: int = 0  # 0 until Docker says how big the layer is
    present: bool = False  # it was on the machine already

    @property
    def downloaded(self) -> int:
        """Bytes of this layer that have arrived."""
        if self.present:
            return 0
        if self.state == "downloading":
            return self.current
        return self.total if self.state in ("downloaded", "extracting", "ready") else 0


@dataclass
class PullProgress:
    """Docker's pull stream, folded into the state of each layer."""

    layers: dict[str, Layer] = field(default_factory=dict)
    lines: list[str] = field(default_factory=list)  # the stream as text, repeats folded
    status: str = ""  # Docker's closing line, e.g. "Downloaded newer image for ..."
    digest: str = ""
    error: str = ""

    def feed(self, event: dict[str, Any]) -> None:
        if event.get("error"):
            self.error = str((event.get("errorDetail") or {}).get("message") or event["error"])
            self._line(self.error)
            return
        status = str(event.get("status") or "")
        layer_id = str(event.get("id") or "")
        state = _LAYER_STATES.get(status)
        if state and layer_id:
            layer = self.layers.setdefault(layer_id, Layer(layer_id))
            layer.state = state
            detail = event.get("progressDetail") or {}
            if state in ("downloading", "extracting"):
                layer.current = int(detail.get("current") or 0)
                if state == "downloading" and detail.get("total"):
                    layer.total = int(detail["total"])
            if status == "Already exists":
                layer.present = True
            progress = f"  {event['progress']}" if event.get("progress") else ""
            self._line(f"{layer_id}: {status}{progress}", key=layer_id)
            return
        if status.startswith("Digest: "):
            self.digest = status.removeprefix("Digest: ")
        elif status.startswith("Status: "):
            self.status = status.removeprefix("Status: ")
        if status:
            self._line(f"{layer_id}: {status}" if layer_id else status)

    def _line(self, text: str, key: str = "") -> None:
        # a layer's line is rewritten in place, the way a terminal shows a pull
        if key:
            for i in range(len(self.lines) - 1, -1, -1):
                if self.lines[i].startswith(f"{key}: "):
                    self.lines[i] = text
                    return
        self.lines.append(text)

    @property
    def ready(self) -> int:
        return sum(1 for layer in self.layers.values() if layer.state == "ready")

    @property
    def bytes_done(self) -> int:
        return sum(layer.downloaded for layer in self.layers.values())

    @property
    def bytes_known(self) -> int:
        """The size of every layer Docker has sized so far (those to download)."""
        return sum(layer.total for layer in self.layers.values() if not layer.present)

    @property
    def all_sized(self) -> bool:
        """Docker only sizes a layer when its download starts; until every layer is sized the
        total is a floor."""
        return all(layer.present or layer.total or layer.state == "ready" for layer in self.layers.values())

    def snapshot(self) -> dict[str, Any]:
        return {
            "layers": [
                {"id": layer.id[:12], "state": layer.state, "current": layer.current, "total": layer.total,
                 "present": layer.present}
                for layer in self.layers.values()
            ],
            "ready": self.ready,
            "count": len(self.layers),
            "bytes_done": self.bytes_done,
            "bytes_known": self.bytes_known,
            "all_sized": self.all_sized,
            "status": self.status,
            "digest": self.digest,
            "lines": self.lines[-60:],
        }


def split_image(image: str) -> tuple[str, str]:
    """``repo:tag`` -> (repo, tag); a registry port is not a tag."""
    if "@" in image:  # pinned by digest
        return image, ""
    if ":" in image.rsplit("/", 1)[-1]:
        repo, tag = image.rsplit(":", 1)
        return repo, tag
    return image, "latest"


def explain_pull_error(message: str, image: str) -> str:
    """Docker's reason a pull failed, with what it means in front."""
    low = message.lower()
    if "unauthorized" in low or "denied" in low or "authentication required" in low:
        meaning = f"The registry refused to hand out {image}: no stored login covers it, or the image does not exist"
    elif "manifest unknown" in low or "not found" in low:
        meaning = f"The registry has no image {image}: check the name and the tag"
    elif "no matching manifest" in low:
        meaning = f"{image} was not built for this machine's processor"
    elif "no space left" in low:
        meaning = "The machine's disk is full"
    elif any(word in low for word in ("timeout", "no such host", "dial tcp", "connection refused", "eof")):
        meaning = "The machine could not reach the registry"
    else:
        meaning = f"{image} could not be pulled"
    return f"{meaning}. Docker said: {message.strip()[:300]}"


def demux_logs(raw: bytes) -> str:
    """Docker's log stream as text. Without a terminal, Docker frames each chunk with an
    8-byte header (stream, 0, 0, 0, length); with one, it sends plain text."""
    out, i = [], 0
    while i + 8 <= len(raw) and raw[i] in (0, 1, 2) and raw[i + 1 : i + 4] == b"\x00\x00\x00":
        size = int.from_bytes(raw[i + 4 : i + 8], "big")
        out.append(raw[i + 8 : i + 8 + size])
        i += 8 + size
    data = b"".join(out) if out and i >= len(raw) else raw
    return data.decode("utf-8", "replace")


def usage_from_stats(stats: dict[str, Any]) -> tuple[float | None, int | None, int | None]:
    """(CPU as a percentage of one core, memory in use, memory limit) from Docker's stats."""
    cpu = None
    try:
        now, before = stats["cpu_stats"], stats["precpu_stats"]
        spent = now["cpu_usage"]["total_usage"] - before["cpu_usage"]["total_usage"]
        elapsed = now["system_cpu_usage"] - before["system_cpu_usage"]
        if elapsed > 0 and spent >= 0:
            cores = now.get("online_cpus") or len(now["cpu_usage"].get("percpu_usage") or []) or 1
            cpu = round(spent / elapsed * cores * 100, 1)
    except (KeyError, TypeError):
        pass
    memory = stats.get("memory_stats") or {}
    used = memory.get("usage")
    if used is not None:
        # the page cache is the kernel's to take back, so `docker stats` leaves it out too
        detail = memory.get("stats") or {}
        used = max(used - int(detail.get("inactive_file", detail.get("cache", 0)) or 0), 0)
    return cpu, used, memory.get("limit")
