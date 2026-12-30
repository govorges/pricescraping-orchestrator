"""Product-level price figures built from per-run medians, without mixing vendors."""

from __future__ import annotations

import statistics
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from orchestrator.models import PriceObservation
from orchestrator.timeutil import as_utc

# A vendor whose newest observation is this much older than the product's
# newest one has probably stopped being scraped; its last price no longer
# says anything about the product now.
STALE_VENDOR_DAYS = 30


def price_summary(points, now: datetime | None = None) -> dict:
    """Product-level price figures from ``(observed_at, median, vendor_id)``
    points, oldest first, without mixing vendors.

    Vendors price the same product differently (eBay used vs. Newegg new), so
    one series through every vendor's runs would swing with whichever vendor
    ran last. Each figure is built per vendor and then combined:

    - ``current``: median of each vendor's latest median (stale vendors left out);
    - ``change_7d`` / ``change_30d``: each vendor's % change against its own
      earlier price, averaged -- a vendor with a single run has no change yet;
    - ``volatility``: each vendor's standard deviation of its medians, averaged;
    - ``spark``: the last 14 medians of the vendor with the most runs.
    """
    now = now or datetime.now(timezone.utc)
    by_vendor: dict[str, list[tuple[datetime, float]]] = {}
    for at, median, vendor in points:
        if median is not None:
            by_vendor.setdefault(vendor, []).append((as_utc(at), median))
    if not by_vendor:
        return {"current": None, "change_7d": None, "change_30d": None,
                "volatility": None, "spark": [], "vendors_in_current": 0}

    newest = max(series[-1][0] for series in by_vendor.values())
    fresh = [series for series in by_vendor.values()
             if newest - series[-1][0] <= timedelta(days=STALE_VENDOR_DAYS)]

    def change_over(days: int) -> float | None:
        cutoff = now - timedelta(days=days)
        pcts = []
        for series in fresh:
            if len(series) < 2:
                continue
            past = [m for at, m in series if at <= cutoff]
            base = past[-1] if past else series[0][1]
            if base:
                pcts.append((series[-1][1] - base) / base * 100)
        return round(statistics.mean(pcts), 1) if pcts else None

    spreads = [statistics.pstdev([m for _, m in series]) for series in fresh if len(series) > 1]
    busiest = max(by_vendor.values(), key=len)
    return {
        "current": round(statistics.median(series[-1][1] for series in fresh), 2),
        "change_7d": change_over(7),
        "change_30d": change_over(30),
        "volatility": round(statistics.mean(spreads), 2) if spreads else None,
        "spark": [m for _, m in busiest[-14:]],
        "vendors_in_current": len(fresh),
    }


def summaries(db, product_ids: list[str] | None = None) -> dict[str, dict]:
    """:func:`price_summary` for every product (or just ``product_ids``) from one query, plus
    ``low`` (lowest listing price ever kept), ``runs`` and ``vendors``."""
    stmt = select(
        PriceObservation.query_object_id, PriceObservation.observed_at, PriceObservation.price_median,
        PriceObservation.vendor_id, PriceObservation.price_low,
    ).where(PriceObservation.excluded.is_(False)).order_by(PriceObservation.observed_at.asc())
    if product_ids is not None:
        stmt = stmt.where(PriceObservation.query_object_id.in_(product_ids or ["__none__"]))
    points: dict[str, list] = {}
    lows: dict[str, float] = {}
    for qid, at, median, vendor, low in db.execute(stmt):
        points.setdefault(qid, []).append((at, median, vendor))
        if low is not None:
            lows[qid] = min(low, lows.get(qid, low))
    now = datetime.now(timezone.utc)
    out = {}
    for qid, series in points.items():
        priced = [p for p in series if p[1] is not None]
        out[qid] = {**price_summary(priced, now), "low": lows.get(qid), "runs": len(priced),
                    "vendors": sorted({v for *_, v in priced})}
    return out
