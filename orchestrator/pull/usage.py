"""Calls made of a vendor's API today, against its daily limit.

The count is ours: every request the orchestrator sends adds one. If the vendor says the
limit is reached before our count gets there (calls made elsewhere with the same key), the
day is marked spent and nothing more is asked until the next one.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.orm import Session

from orchestrator.models import ApiUsage
from orchestrator.pull.config import ApiLimits


def _zone(limits: ApiLimits):
    try:
        return ZoneInfo(limits.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def today(limits: ApiLimits, now: datetime | None = None) -> date:
    return (now or datetime.now(timezone.utc)).astimezone(_zone(limits)).date()


def next_day_at(limits: ApiLimits, now: datetime | None = None) -> datetime:
    """When the limit's day turns over, in UTC."""
    zone = _zone(limits)
    local = (now or datetime.now(timezone.utc)).astimezone(zone)
    midnight = datetime.combine(local.date() + timedelta(days=1), datetime.min.time(), tzinfo=zone)
    return midnight.astimezone(timezone.utc)


@dataclass
class Usage:
    calls: int
    per_day: int | None
    spent: bool  # nothing more may be asked today

    @property
    def left(self) -> int | None:
        if self.per_day is None:
            return None
        return 0 if self.spent else max(self.per_day - self.calls, 0)


def of(db: Session, vendor_id: str, limits: ApiLimits, now: datetime | None = None) -> Usage:
    row = db.get(ApiUsage, (vendor_id, today(limits, now)))
    calls = row.calls if row else 0
    said_so = bool(row and row.spent)
    return Usage(calls=calls, per_day=limits.per_day,
                 spent=said_so or (limits.per_day is not None and calls >= limits.per_day))


def _row(db: Session, vendor_id: str, limits: ApiLimits, now: datetime | None) -> ApiUsage:
    day = today(limits, now)
    row = db.get(ApiUsage, (vendor_id, day))
    if row is None:
        row = ApiUsage(vendor_id=vendor_id, day=day, calls=0, spent=False)
        db.add(row)
        db.flush()  # so a second look in the same session finds it, and does not make another
    return row


def add(db: Session, vendor_id: str, limits: ApiLimits, calls: int = 1, now: datetime | None = None) -> None:
    """Count ``calls`` requests. The caller commits."""
    row = _row(db, vendor_id, limits, now)
    row.calls = (row.calls or 0) + calls


def mark_spent(db: Session, vendor_id: str, limits: ApiLimits, now: datetime | None = None) -> None:
    """The vendor said the limit is reached. The caller commits."""
    _row(db, vendor_id, limits, now).spent = True
