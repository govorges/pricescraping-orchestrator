"""Downloads from the Prices section: the product list, a product's or category's run history,
and the cost-per-frame table, as CSV or JSON."""

from __future__ import annotations

import csv
import io
import json

from flask import Response, abort
from sqlalchemy import select
from sqlalchemy.orm import Session

from orchestrator import pricestats
from orchestrator.listing_activity import active_counts
from orchestrator.models import PriceObservation, QueryObject
from orchestrator.timeutil import iso_utc

PRODUCT_FIELDS = ["id", "content", "category_id", "category", "latest_price", "change_pct", "observations",
                  "vendors", "active_listings"]
RUN_FIELDS = ["observed_at", "observed_date", "vendor_id", "query_object_id", "job_id", "status", "price_low",
              "price_mean", "price_median", "listings_found", "listings_kept"]
COST_PER_FRAME_FIELDS = ["gpu", "brand", "query_id", "query", "price", "observed_at", "fps", "cost_per_frame",
                         "msrp", "msrp_cost_per_frame"]


def product_rows(db: Session, category_id: str | None = None) -> list[dict]:
    """One row per product: current price, change over 7 days, and how much stands behind it."""
    stmt = select(QueryObject).order_by(QueryObject.id)
    if category_id:
        stmt = stmt.where(QueryObject.category_id == category_id)
    products = db.scalars(stmt).all()
    figures = pricestats.summaries(db, [q.id for q in products] if category_id else None)
    for_sale = active_counts(db)
    rows = []
    for q in products:
        s = figures.get(q.id, {})
        rows.append({
            "id": q.id, "content": q.content or q.id, "category_id": q.category_id,
            "category": (q.category.name or q.category.id) if q.category else None,
            "latest_price": s.get("current"), "change_pct": s.get("change_7d"), "observations": s.get("runs", 0),
            "vendors": len(s.get("vendors", [])), "active_listings": for_sale.get(q.id, 0),
        })
    return rows


def run_rows(db: Session, product_ids: list[str]) -> list[dict]:
    """Every stored run summary of these products, oldest first."""
    if not product_ids:
        return []
    history = db.scalars(
        select(PriceObservation).where(PriceObservation.query_object_id.in_(product_ids))
        .order_by(PriceObservation.observed_at.asc())
    )
    return [{
        "observed_at": iso_utc(o.observed_at), "observed_date": o.observed_date.isoformat() if o.observed_date else None,
        "vendor_id": o.vendor_id, "query_object_id": o.query_object_id, "job_id": o.job_id, "status": o.status,
        "price_low": o.price_low, "price_mean": o.price_mean, "price_median": o.price_median,
        "listings_found": o.listings_found, "listings_kept": o.listings_kept, "excluded": bool(o.excluded),
    } for o in history]


def respond(fmt: str, fields: list[str], rows: list[dict], stem: str) -> Response:
    """``rows`` as a download. CSV carries ``fields`` as its columns; JSON carries each row whole."""
    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
        body, mimetype = buf.getvalue(), "text/csv"
    elif fmt == "json":
        body, mimetype = json.dumps(rows, indent=2, default=str), "application/json"
    else:
        abort(404)
    return Response(body, mimetype=mimetype, headers={"Content-Disposition": f'attachment; filename="{stem}.{fmt}"'})
