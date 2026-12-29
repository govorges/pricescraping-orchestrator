"""Category-scoped observations: ``?category_id=`` on the observations API."""

from __future__ import annotations

from datetime import datetime, timezone

from orchestrator.db import session_scope
from orchestrator.models import Category, PriceObservation, QueryObject

VENDOR = "usa_ebay"


def _obs(db, *, qid, observed_at=None):
    at = observed_at or datetime.now(timezone.utc)
    db.add(
        PriceObservation(
            vendor_id=VENDOR, query_object_id=qid, observed_date=at.date(), observed_at=at,
            job_id=f"j-{qid}", status="ok", price_median=100.0,
        )
    )


def test_observations_api_filters_by_category(client):
    """category_id resolves to every query object in that category, not just an exact query_object_id match."""
    with session_scope() as db:
        db.add(Category(id="gpu", name="GPUs"))
        db.add(QueryObject(id="gpu-rtx-5090", content="RTX 5090", category_id="gpu"))
        db.add(QueryObject(id="cpu-9800x3d", content="9800X3D"))
        _obs(db, qid="gpu-rtx-5090")
        _obs(db, qid="cpu-9800x3d")

    r = client.get("/api/v1/observations?category_id=gpu")
    assert r.status_code == 200
    rows = r.get_json()
    assert {row["query_object_id"] for row in rows} == {"gpu-rtx-5090"}


def test_observations_api_unknown_category_returns_empty(client):
    """An unknown category_id returns an empty list rather than erroring or ignoring the filter."""
    r = client.get("/api/v1/observations?category_id=does-not-exist")
    assert r.status_code == 200
    assert r.get_json() == []
