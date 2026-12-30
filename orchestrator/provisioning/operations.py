"""Long-running work on worker capacity, recorded while it happens.

Adding workers means asking a machine, pulling an image, creating and starting containers, and
then waiting for the workers to report in. That takes from seconds to many minutes, so it does
not happen inside a web request: ``start`` writes a ``ProvisionOp`` row and hands the work to
a thread, the thread records every step in that row, and anything that wants to show progress
reads the row. Nothing here knows about pages.

Statuses: ``running``; then ``done`` (the workers reported in), ``unconfirmed`` (started, but
no worker reported in within the time allowed), ``failed``, ``canceled``, or ``interrupted``
(the process doing the work went away).
"""

from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from orchestrator import queue
from orchestrator.db import session_scope
from orchestrator.logging import get_logger
from orchestrator.models import Node, ProvisionOp
from orchestrator.provisioning.base import NodeInfo, NodeSpec, Provisioner, ProvisioningError
from orchestrator.provisioning.progress import Cancelled, PullProgress, Reporter
from orchestrator.provisioning.sync import open_provisioner, save_node
from orchestrator.settings import Settings

log = get_logger("orchestrator.provisioning.operations")

FINISHED = ("done", "unconfirmed", "failed", "canceled", "interrupted")
# A running operation whose row has not been touched for this long, and that this process is
# not working on, lost whoever was working on it.
STALE_AFTER = timedelta(minutes=5)
REPORT_POLL_S = 2.0
_WRITE_EVERY_S = 0.7  # a pull emits many events a second; the row is written this often
_SPEED_WINDOW_S = 10.0
_LOG_LINES = 200

_live: set[str] = set()  # operations a thread of this process is working on
_live_lock = threading.Lock()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _steps_for(kind: str, provisioner_steps: tuple[str, ...]) -> list[dict]:
    keys = (*provisioner_steps, "report") if kind == "add" else ("check", "pull", "replace", "report")
    return [{"key": key, "state": "waiting", "detail": "", "started": None, "ended": None} for key in keys]


# ---- starting, reading, stopping ----------------------------------------------------------


def start(db: Session, settings: Settings, kind: str, spec: NodeSpec, *, node_id: str | None = None,
          in_thread: bool = True) -> ProvisionOp:
    """Record a new operation and begin it. ``kind`` is ``add`` (``spec`` describes the new
    workers) or ``update`` (pull ``spec.image``, or the node's own image, and replace the
    containers of ``node_id``). Raises ``ProvisioningError`` if it can't be started."""
    if kind not in ("add", "update"):
        raise ValueError(f"unknown kind of operation: {kind}")
    name = node_id or spec.name
    if name:
        for other in active(db):
            if other.node_id == name:
                raise ProvisioningError(f"'{name}' is already being worked on")
    with open_provisioner(settings) as provisioner:  # fails here, not in the thread, if unusable
        if kind == "update" and not provisioner.can_update:
            raise ProvisioningError("this provider cannot update workers in place")
        steps = _steps_for(kind, provisioner.add_steps)
    op = ProvisionOp(
        id=uuid.uuid4().hex, kind=kind, node_id=name, provider=settings.provider, spec=asdict(spec),
        status="running", steps=steps, pull={}, log=[], created_at=_now(), updated_at=_now(),
    )
    db.add(op)
    db.commit()
    if in_thread:
        with _live_lock:
            _live.add(op.id)
        threading.Thread(target=run, args=(op.id, settings), name=f"provision-{op.id[:8]}", daemon=True).start()
    return op


def get(db: Session, op_id: str) -> ProvisionOp | None:
    """The operation, with ``interrupted`` written to it if its worker has gone away."""
    op = db.get(ProvisionOp, op_id)
    if op is not None:
        _settle_if_stale(op)
    return op


def active(db: Session) -> list[ProvisionOp]:
    """Operations still running, oldest first."""
    ops = db.scalars(select(ProvisionOp).where(ProvisionOp.status == "running").order_by(ProvisionOp.created_at)).all()
    for op in ops:
        _settle_if_stale(op)
    return [op for op in ops if op.status == "running"]


def recent(db: Session, limit: int = 10) -> list[ProvisionOp]:
    ops = db.scalars(select(ProvisionOp).order_by(ProvisionOp.created_at.desc()).limit(limit)).all()
    for op in ops:
        _settle_if_stale(op)
    return list(ops)


def _settle_if_stale(op: ProvisionOp) -> None:
    if op.status != "running" or op.id in _live:
        return
    touched = op.updated_at if op.updated_at.tzinfo else op.updated_at.replace(tzinfo=timezone.utc)
    if _now() - touched > STALE_AFTER:
        op.status, op.finished_at = "interrupted", _now()
        op.error = "The orchestrator restarted, or stopped, while this was under way"
        op.steps = [{**s, "state": "failed" if s["state"] == "running" else s["state"]} for s in op.steps]


def cancel(db: Session, op: ProvisionOp) -> None:
    """Ask a running operation to stop. It stops at its next safe point and cleans up."""
    if op.status == "running":
        op.cancel_requested = True
        db.commit()


def again(db: Session, settings: Settings, op: ProvisionOp, *, in_thread: bool = True) -> ProvisionOp:
    """Start the same work afresh, for an operation that did not succeed."""
    known = NodeSpec.__dataclass_fields__
    spec = NodeSpec(**{k: v for k, v in (op.spec or {}).items() if k in known})
    return start(db, settings, op.kind, spec, node_id=op.node_id if op.kind == "update" else None,
                 in_thread=in_thread)


# ---- recording ----------------------------------------------------------------------------


class Recorder(Reporter):
    """Writes what a provider reports into the operation's row."""

    def __init__(self, op_id: str) -> None:
        self.op_id = op_id
        self._pull = PullProgress()
        self._samples: deque[tuple[float, int]] = deque()  # (when, bytes arrived) for the speed
        self._dirty = False
        self._last_write = 0.0
        self._cancel = False
        self._steps: dict[str, str] = {}  # the states this recorder has set, to answer "was it skipped?"

    # -- what providers call --

    def begin(self, step: str, detail: str = "") -> None:
        self._set(step, "running", detail)

    def update(self, step: str, detail: str) -> None:
        self._set(step, "running", detail)

    def finish(self, step: str, detail: str = "") -> None:
        self._set(step, "done", detail)

    def skip(self, step: str, detail: str = "") -> None:
        self._set(step, "skipped", detail)

    def pull(self, event: dict[str, Any]) -> None:
        self._pull.feed(event)
        now = time.monotonic()
        self._samples.append((now, self._pull.bytes_done))
        while self._samples and now - self._samples[0][0] > _SPEED_WINDOW_S:
            self._samples.popleft()
        self._dirty = True
        if now - self._last_write >= _WRITE_EVERY_S:
            self._write()

    def note(self, line: str) -> None:
        self._write(lines=[line])

    def notes(self, lines: list[str]) -> None:
        if lines:
            self._write(lines=lines)

    def check_cancelled(self) -> None:
        if not self._cancel and time.monotonic() - self._last_write >= _WRITE_EVERY_S:
            self._write()  # also reads the flag
        if self._cancel:
            raise Cancelled("stopped on request")

    # -- what the runner calls --

    def state_of(self, step: str) -> str:
        return self._steps.get(step, "waiting")

    def settle(self, status: str, *, error: str = "", node_id: str | None = None) -> None:
        """Close the operation. Steps still open take the operation's fate."""
        closing = {"unconfirmed": "warn", "done": "done"}.get(status, status)
        self._write(status=status, error=error, node_id=node_id, close_open_as=closing)

    def set_node(self, node_id: str) -> None:
        self._write(node_id=node_id)

    # -- the one place the row is written --

    def _set(self, step: str, state: str, detail: str) -> None:
        self._steps[step] = state
        self._write(step=(step, state, detail))

    def _pull_snapshot(self) -> dict[str, Any]:
        snap = self._pull.snapshot()
        speed = 0.0
        if len(self._samples) >= 2:
            (t0, b0), (t1, b1) = self._samples[0], self._samples[-1]
            speed = max(b1 - b0, 0) / (t1 - t0) if t1 > t0 else 0.0
        left = snap["bytes_known"] - snap["bytes_done"]
        snap["speed"] = round(speed)
        snap["seconds_left"] = round(left / speed) if speed > 0 and left > 0 else None
        return snap

    def _write(self, *, step: tuple[str, str, str] | None = None, lines: list[str] | None = None,
               status: str | None = None, error: str = "", node_id: str | None = None,
               close_open_as: str | None = None) -> None:
        now = _now()
        stamp = now.isoformat()
        with session_scope() as db:
            op = db.get(ProvisionOp, self.op_id)
            if op is None:
                return
            self._cancel = self._cancel or bool(op.cancel_requested)
            steps = [dict(s) for s in op.steps]
            if step:
                key, state, detail = step
                for s in steps:
                    if s["key"] == key:
                        s["started"] = s["started"] or stamp
                        s["state"] = state
                        s["detail"] = detail or s["detail"]
                        s["ended"] = stamp if state != "running" else None
            if close_open_as:
                for s in steps:
                    if s["state"] == "running":
                        s["state"], s["ended"] = close_open_as, stamp
                    elif s["state"] == "waiting":
                        s["state"] = "skipped"
            op.steps = steps
            if self._dirty or self._pull.layers:
                op.pull = self._pull_snapshot()
                self._dirty = False
            if lines:
                op.log = [*op.log, *(f"{now:%H:%M:%S} {line}" for line in lines)][-_LOG_LINES:]
            if node_id:
                op.node_id = node_id
            if status:
                op.status, op.error, op.finished_at = status, error, now
            op.updated_at = now
        self._last_write = time.monotonic()


# ---- the work -----------------------------------------------------------------------------


def run(op_id: str, settings: Settings) -> None:
    """Do the operation. Everything that happens, including failure, ends up in its row."""
    with _live_lock:
        _live.add(op_id)
    recorder = Recorder(op_id)
    try:
        with session_scope() as db:
            op = db.get(ProvisionOp, op_id)
            if op is None or op.status != "running":
                return
            kind, node_id, spec_dict = op.kind, op.node_id, dict(op.spec or {})
        known = NodeSpec.__dataclass_fields__
        spec = NodeSpec(**{k: v for k, v in spec_dict.items() if k in known})
        _work(recorder, settings, kind, node_id, spec)
    except Exception as exc:  # noqa: BLE001 - whatever went wrong belongs in the row, not a dead thread
        log.exception("provisioning operation %s failed unexpectedly", op_id)
        try:
            recorder.settle("failed", error=f"Something unexpected went wrong: {exc}")
        except Exception:  # noqa: BLE001
            log.exception("could not record the failure of operation %s", op_id)
    finally:
        with _live_lock:
            _live.discard(op_id)


def _online(settings: Settings, node_id: str) -> set[str]:
    return {consumer for consumer, node in queue.online_workers(settings=settings).items() if node == node_id}


def _work(recorder: Recorder, settings: Settings, kind: str, node_id: str | None, spec: NodeSpec) -> None:
    created: NodeInfo | None = None
    try:
        with open_provisioner(settings) as provisioner:
            try:
                before = _online(settings, node_id) if node_id else set()
            except Exception:  # noqa: BLE001 - Redis being down is found out again when waiting
                before = set()
            try:
                if kind == "add":
                    created = info = provisioner.create_node(spec, recorder)
                    wanted = spec.replicas
                else:
                    info = provisioner.update_node(node_id or "", spec.image or None, recorder)
                    wanted = info.replicas_desired
                with session_scope() as db:
                    save_node(db, info)
                recorder.set_node(info.id)
                if kind == "update" and recorder.state_of("replace") == "skipped":
                    recorder.skip("report", "nothing was restarted")
                    recorder.settle("done")
                    return
                _await_workers(recorder, settings, provisioner, info.id, wanted, before)
            except Cancelled:
                if created is not None:  # stopped while waiting: take the new workers away again
                    provisioner.delete_node(created.id)
                    with session_scope() as db:
                        row = db.get(Node, created.id)
                        if row is not None:
                            db.delete(row)
                recorder.settle("canceled")
    except ProvisioningError as exc:
        recorder.settle("failed", error=str(exc))


def _await_workers(recorder: Recorder, settings: Settings, provisioner: Provisioner, node_id: str,
                   wanted: int, before: set[str]) -> None:
    """Wait for ``wanted`` workers of the node, other than those in ``before``, to report in."""
    recorder.begin("report", f"0 of {wanted} online")
    deadline = time.monotonic() + settings.provision_report_timeout_s
    seen = 0
    while True:
        recorder.check_cancelled()
        try:
            seen = len(_online(settings, node_id) - before)
        except Exception as exc:  # noqa: BLE001
            recorder.note(f"the queue could not be asked who is online: {exc}")
        if seen >= wanted:
            recorder.finish("report", f"{seen} of {wanted} online")
            recorder.settle("done")
            return
        recorder.update("report", f"{seen} of {wanted} online")
        if time.monotonic() >= deadline:
            break
        time.sleep(min(REPORT_POLL_S, max(deadline - time.monotonic(), 0.05)))
    # What the workers wrote is the quickest way to see why they are not reporting in.
    try:
        lines: list[str] = []
        for name, text in provisioner.logs(node_id, tail=15).items():
            lines += [f"--- last lines from {name} ---", *text.splitlines()]
        recorder.notes(lines)
    except ProvisioningError as exc:
        recorder.note(f"the workers' own logs could not be read: {exc}")
    waited = settings.provision_report_timeout_s
    recorder.settle(
        "unconfirmed",
        error=f"{'No worker' if not seen else f'Only {seen} of {wanted} workers'} reported in within "
              f"{waited} seconds of starting\n{_why_quiet(provisioner, node_id)}",
    )


def _why_quiet(provisioner: Provisioner, node_id: str) -> str:
    """What to tell the person about workers that started and were not heard from: whether
    their containers are still up, in Docker's own words when they are not."""
    left = "The containers were left in place. Their last lines are below."
    try:
        mine = [c for c in provisioner.containers() if c.node_id == node_id]
    except ProvisioningError:
        mine = []
    down = [c for c in mine if c.state != "running"]
    if down:
        said = "; ".join(f"{c.name}: {c.since or c.state}" for c in down[:3])
        return (f"{len(down)} of {len(mine)} {'is' if len(down) == 1 else 'are'} not staying up ({said}). "
                f"The image may not be a worker image, or it stops as it starts. {left}")
    return ("They are running. A worker reports in as soon as it reaches the queue, so this usually means "
            f"it cannot: check the Redis address workers are given. {left}")
