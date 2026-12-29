"""Webhook alerts for things worth interrupting someone over.

One POST per event to ``ALERT_WEBHOOK_URL``, from a background thread so a slow receiver never
holds up ingest. The body carries the message as both ``text`` (Slack, Mattermost) and ``content``
(Discord), plus the structured fields for anything custom.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx

from orchestrator.logging import get_logger
from orchestrator.models import Anomaly, Job
from orchestrator.settings import Settings

log = get_logger("orchestrator.alerts")

_SEVERITIES = {"low": 0, "med": 1, "high": 2}
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="alerts")


def anomaly_event(a: Anomaly, product: str, settings: Settings) -> dict[str, Any] | None:
    """The alert for a newly raised anomaly, or None when it isn't worth one. A target price
    being met always is; anything else must reach ``ALERT_MIN_SEVERITY`` and still be open."""
    if a.kind != "target":
        if a.status != "open" or _SEVERITIES[a.severity] < _SEVERITIES[settings.alert_min_severity]:
            return None
    return _event(
        settings, kind=a.kind, severity=a.severity, title=f"{product}: {a.title}", summary=a.summary,
        path=f"/anomalies?id={a.id}&status={a.status}",
        product=a.query_object_id, vendor=a.vendor_id, link=(a.details or {}).get("link"),
    )


def dead_runs_event(jobs: list[Job], settings: Settings) -> dict[str, Any]:
    what = ", ".join(sorted({f"{j.query_object_id} at {j.vendor_id}" for j in jobs})[:5])
    return _event(
        settings, kind="dead_runs", severity="high",
        title=f"{len(jobs)} run{'s' if len(jobs) != 1 else ''} failed for good",
        summary=f"{what}. {jobs[0].error_message or ''}".strip(), path="/runs?status=dead",
    )


def _event(settings: Settings, *, title: str, summary: str, path: str, **fields: Any) -> dict[str, Any]:
    url = f"{settings.public_url.rstrip('/')}{path}" if settings.public_url else None
    link = fields.get("link")
    text = "\n".join(x for x in (title, summary, link, url) if x)
    return {"text": text, "content": text[:2000], "title": title, "summary": summary, "url": url, **fields}


def send(events: list[dict[str, Any]], settings: Settings) -> None:
    """Queue events for delivery. Does nothing unless a webhook is configured."""
    if settings.alert_webhook_url:
        for event in events:
            _pool.submit(_deliver, settings.alert_webhook_url, event)


def _deliver(url: str, event: dict[str, Any], *, attempts: int = 3, backoff_s: float = 2.0) -> bool:
    for attempt in range(1, attempts + 1):
        try:
            resp = httpx.post(url, json=event, timeout=10.0)
            if resp.is_success:
                return True
            problem = f"HTTP {resp.status_code}"
            if resp.status_code < 500 and resp.status_code != 429:
                break
        except httpx.HTTPError as exc:
            problem = type(exc).__name__  # never the URL: webhook URLs are secrets
        if attempt < attempts:
            time.sleep(backoff_s * attempt)
    log.warning("alert %r not delivered: %s", event["title"], problem)
    return False
