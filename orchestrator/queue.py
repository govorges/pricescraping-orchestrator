"""Redis Streams producer + observability.

The orchestrator is a *producer* on ``JOB_STREAM`` and a *reader* of the
dead-letter stream. It never joins the ``workers`` consumer group — that belongs
to the workers (``pricescraping-worker/worker/consumer.py``).
"""

from __future__ import annotations

import json
from typing import Any

import redis

from orchestrator.logging import get_logger
from orchestrator.settings import Settings, get_settings

log = get_logger("orchestrator.queue")

CONSUMER_ONLINE_MS = 120_000


def build_redis(settings: Settings | None = None) -> redis.Redis:
    settings = settings or get_settings()
    # Bounded waits: every panel page asks for queue stats, and must not hang with Redis.
    return redis.Redis.from_url(
        settings.redis_url, decode_responses=True, socket_connect_timeout=3, socket_timeout=10
    )


def enqueue(payload: dict[str, Any], *, client: redis.Redis | None = None,
            settings: Settings | None = None) -> str:
    """``XADD`` a job payload. Returns the stream message id."""
    settings = settings or get_settings()
    client = client or build_redis(settings)
    msg_id = client.xadd(settings.job_stream, {"payload": json.dumps(payload)})
    log.info("enqueued job %s as %s", payload.get("job_id"), msg_id)
    return msg_id


def delete_message(msg_id: str, *, client: redis.Redis | None = None,
                   settings: Settings | None = None) -> int:
    """``XDEL`` one entry from the job stream. Returns how many were removed (0 or 1).

    A worker that has already claimed the entry keeps its pending reference, but
    ``XREADGROUP`` will never hand a deleted entry to a consumer.
    """
    settings = settings or get_settings()
    client = client or build_redis(settings)
    try:
        return int(client.xdel(settings.job_stream, msg_id) or 0)
    except redis.ResponseError:
        return 0


def _pending(client: redis.Redis, settings: Settings) -> dict[str, str]:
    """message id -> consumer, for messages a worker has claimed and not finished."""
    try:
        rows = client.xpending_range(
            settings.job_stream, settings.consumer_group, min="-", max="+", count=10_000
        )
    except redis.ResponseError:  # no stream or no group yet
        return {}
    return {r["message_id"]: r["consumer"] for r in rows}


def stream_jobs(*, client: redis.Redis | None = None, settings: Settings | None = None) -> dict[str, dict]:
    """Every job on the queue: job id -> ``{msg_id, attempt, consumer}``. ``consumer`` is None
    until a worker picks the job up."""
    settings = settings or get_settings()
    client = client or build_redis(settings)
    out: dict[str, dict] = {}
    entries = client.xrange(settings.job_stream)
    pending = _pending(client, settings)
    for msg_id, fields in entries:
        try:
            payload = json.loads(fields.get("payload", ""))
            job_id, attempt = payload["job_id"], int(payload.get("attempt", 1))
        except (ValueError, KeyError, TypeError):
            continue  # malformed; a worker will dead-letter it
        out[job_id] = {"msg_id": msg_id, "attempt": attempt, "consumer": pending.get(msg_id)}
    return out


def purge_queue(*, client: redis.Redis | None = None, settings: Settings | None = None) -> int:
    """Remove every entry no worker has claimed. Returns the count removed."""
    settings = settings or get_settings()
    client = client or build_redis(settings)
    ids = [mid for mid, _ in client.xrange(settings.job_stream)]
    pending = _pending(client, settings)
    ids = [mid for mid in ids if mid not in pending]
    return int(client.xdel(settings.job_stream, *ids) or 0) if ids else 0


def delete_deadletter(ids: list[str] | None = None, *, client: redis.Redis | None = None,
                      settings: Settings | None = None) -> int:
    """Remove these dead-letter entries, or all of them. Returns the count removed."""
    settings = settings or get_settings()
    client = client or build_redis(settings)
    if ids is None:
        ids = [mid for mid, _ in client.xrange(settings.deadletter_stream)]
    return int(client.xdel(settings.deadletter_stream, *ids) or 0) if ids else 0


def online_workers(*, client: redis.Redis | None = None, settings: Settings | None = None) -> dict[str, str]:
    """Every worker that has announced itself lately: consumer name -> the node it runs on."""
    settings = settings or get_settings()
    client = client or build_redis(settings)
    prefix = f"{settings.job_stream}.online:"
    keys = sorted(client.scan_iter(match=f"{prefix}*", count=500))
    if not keys:
        return {}
    return {key.removeprefix(prefix): node or "" for key, node in zip(keys, client.mget(keys), strict=True)}


def stream_stats(*, client: redis.Redis | None = None, settings: Settings | None = None) -> dict:
    """Queue depth / consumer group / pending / dead-letter snapshot for the panel."""
    settings = settings or get_settings()
    client = client or build_redis(settings)

    try:
        depth = client.xlen(settings.job_stream)
    except redis.ResponseError:
        depth = 0

    # Workers announce themselves with an expiring key. The group's own list is only a
    # supplement: it keeps crashed workers for good and, before Redis 7.2, leaves out idle ones.
    prefix = f"{settings.job_stream}.online:"
    online = {key.removeprefix(prefix) for key in client.scan_iter(match=f"{prefix}*", count=500)}
    groups: list[dict] = []
    pending = 0
    try:
        for g in client.xinfo_groups(settings.job_stream):
            groups.append(
                {
                    "name": g.get("name"),
                    "consumers": g.get("consumers", 0),
                    "pending": g.get("pending", 0),
                    "lag": g.get("lag"),
                }
            )
        online |= {
            c["name"] for c in client.xinfo_consumers(settings.job_stream, settings.consumer_group)
            if c["idle"] < CONSUMER_ONLINE_MS
        }
        pending = int(client.xpending(settings.job_stream, settings.consumer_group)["pending"] or 0)
    except redis.ResponseError:  # no stream or no group yet
        pass

    try:
        deadletter = client.xlen(settings.deadletter_stream)
    except redis.ResponseError:
        deadletter = 0

    return {
        "stream": settings.job_stream,
        "depth": depth,  # everything on the stream, including what workers are busy with
        "waiting": max(depth - pending, 0),
        "pending": pending,
        "consumers": len(online),
        "groups": groups,
        "deadletter": deadletter,
    }


def read_deadletter(count: int = 50, *, client: redis.Redis | None = None,
                    settings: Settings | None = None) -> list[dict]:
    """Most-recent-first dead-letter entries. Each item: id / reason / job_id / payload."""
    settings = settings or get_settings()
    client = client or build_redis(settings)
    out: list[dict] = []
    try:
        entries = client.xrevrange(settings.deadletter_stream, count=count)
    except redis.ResponseError:
        return out
    for msg_id, fields in entries:
        payload_raw = fields.get("payload", "")
        job_id = None
        try:
            job_id = json.loads(payload_raw).get("job_id")
        except (json.JSONDecodeError, AttributeError):
            pass
        out.append(
            {
                "id": msg_id,
                "reason": fields.get("reason", ""),
                "original_id": fields.get("original_id", ""),
                "job_id": job_id,
                "payload": payload_raw,
            }
        )
    return out
