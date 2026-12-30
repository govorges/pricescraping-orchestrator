"""Cost per frame: a vendor's latest GPU prices divided by benchmark frame rates."""

from __future__ import annotations

from sqlalchemy import func, select

from orchestrator.benchmarks import gpu_brand, match_benchmark
from orchestrator.models import PriceObservation, QueryObject, Vendor
from orchestrator.timeutil import as_utc

PRICE_FIELDS = {"median": "price_median", "low": "price_low"}


def latest_prices(db, vendor_id: str, price_field: str) -> dict[str, tuple[float, object]]:
    """``{query_object_id: (price, observed_at)}`` from each query's most recent
    observation at this vendor that has a price."""
    col = getattr(PriceObservation, price_field)
    rows = db.execute(
        select(PriceObservation.query_object_id, col, PriceObservation.observed_at)
        .where(PriceObservation.vendor_id == vendor_id, col.is_not(None), PriceObservation.excluded.is_(False))
        .order_by(PriceObservation.observed_at.asc())
    ).all()
    return {qid: (price, as_utc(at)) for qid, price, at in rows}


def latest_run_times(db, vendor_id: str) -> dict[str, object]:
    """``{query_object_id: observed_at}`` of each query's newest run at this
    vendor, whatever its outcome -- to tell when the price shown comes from an
    older run because the newest one failed or had no usable price."""
    rows = db.execute(
        select(PriceObservation.query_object_id, func.max(PriceObservation.observed_at))
        .where(PriceObservation.vendor_id == vendor_id)
        .group_by(PriceObservation.query_object_id)
    ).all()
    return {qid: as_utc(at) for qid, at in rows}


def default_vendor(db, vendors: list[Vendor]) -> str | None:
    """The vendor with the most observations, so the page opens on a chart
    with something in it rather than the alphabetically-first empty one."""
    busiest = db.execute(
        select(PriceObservation.vendor_id, func.count())
        .group_by(PriceObservation.vendor_id)
        .order_by(func.count().desc())
    ).first()
    known = {v.identifier for v in vendors}
    if busiest and busiest[0] in known:
        return busiest[0]
    return vendors[0].identifier if vendors else None


def cost_per_frame_rows(db, bench_rows: list[dict], vendor_id: str, resolution: str,
                        price_field: str = "price_median") -> tuple[list[dict], list[QueryObject], list[dict]]:
    """Returns ``(rows, unmatched, unpriced)``:

    - ``rows``: priced + benchmarked GPUs, cheapest $/frame first;
    - ``unmatched``: query objects with a price here but no hierarchy entry;
    - ``unpriced``: hierarchy matches this vendor has no price for yet.
    """
    prices = latest_prices(db, vendor_id, price_field)
    newest_runs = latest_run_times(db, vendor_id)
    rows, unmatched, unpriced = [], [], []
    for q in db.scalars(select(QueryObject).order_by(QueryObject.id)).all():
        bench = match_benchmark(q.content or "", bench_rows)
        priced = prices.get(q.id)
        if bench is None:
            if priced:
                unmatched.append(q)
            continue
        fps = (bench.get("fps") or {}).get(resolution)
        if not fps:
            continue
        if not priced:
            unpriced.append({"query": q, "gpu": bench["name"]})
            continue
        price, at = priced
        msrp = bench.get("msrp")
        rows.append({
            "query_id": q.id,
            "query": q.content or q.id,
            "gpu": bench["name"],
            "brand": gpu_brand(bench["name"]) or gpu_brand(q.content or ""),
            "price": round(price, 2),
            "observed_at": at,
            # the newest run errored, was left out of trends, or had no price
            "from_older_run": bool(at and newest_runs.get(q.id) and newest_runs[q.id] > at),
            "fps": fps,
            "cost_per_frame": round(price / fps, 2),
            "msrp": msrp,
            "msrp_cost_per_frame": round(msrp / fps, 2) if msrp else None,
        })
    rows.sort(key=lambda r: r["cost_per_frame"])
    return rows, unmatched, unpriced
