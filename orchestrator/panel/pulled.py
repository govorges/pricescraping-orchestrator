"""Vendors the orchestrator asks itself, as the panel's pages show them.

Fleet lists them, a vendor's page details them and Today reports their problems; they get
the facts here so "312 of 5,000 calls today" is the same number on every page.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from orchestrator.models import Job, Vendor
from orchestrator.panel import fmt
from orchestrator.pull import auth, usage
from orchestrator.pull import config as setup


@dataclass
class Pulled:
    """An API vendor's standing right now."""

    vendor: Vendor
    host: str = ""  # where it is asked
    problem: str = ""  # why its setup cannot be used, if it cannot
    signs_in: str = "none"
    missing: list[str] = field(default_factory=list)  # variables its sign-in names that are not set
    calls: int = 0
    per_day: int | None = None
    left: int | None = None
    spent: bool = False
    resets_at: datetime | None = None
    waiting: int = 0  # runs waiting for the orchestrator to carry them out
    fields: int = 0

    @property
    def level(self) -> str:
        if self.problem or self.missing:
            return "crit"
        return "warn" if self.spent else "ok"

    @property
    def short(self) -> str:
        """The same in a narrow column: "312 of 5,000 calls today", "key not set"."""
        if self.problem:
            return "setup cannot be used"
        if self.missing:
            return "key not set"
        if self.spent:
            return f"no calls left, more {fmt.until(self.resets_at)}"
        return f"{self.calls:,} of {self.per_day:,} calls today" if self.per_day else f"{fmt.count(self.calls, 'call')} today"

    @property
    def words(self) -> str:
        """Its standing in a line: "312 of 5,000 calls today · 2 waiting"."""
        if self.problem:
            return "Its setup cannot be used"
        if self.missing:
            return f"{', '.join(self.missing)} not set"
        out = f"{self.calls:,} of {self.per_day:,} calls today" if self.per_day else f"{fmt.count(self.calls, 'call')} today"
        if self.spent:
            out += f", none left; starts over {fmt.until(self.resets_at)}"
        if self.waiting:
            out += f" · {self.waiting} waiting"
        return out


def facts(db: Session, vendor: Vendor, waiting: int | None = None) -> Pulled | None:
    """What there is to say about ``vendor`` as an API vendor; None if it is a scraping one."""
    if not vendor.pulled:
        return None
    out = Pulled(vendor=vendor)
    try:
        api = setup.parse(vendor.identifier, vendor.config).api
    except ValueError as exc:
        out.problem = str(exc).splitlines()[0][:200]
        return out
    out.host = urlsplit(api.request.url).hostname or ""
    out.signs_in, out.missing = api.auth.kind, auth.missing(api.auth)
    out.fields = len(api.response.fields)
    used = usage.of(db, vendor.identifier, api.limits)
    out.calls, out.per_day, out.left, out.spent = used.calls, used.per_day, used.left, used.spent
    out.resets_at = usage.next_day_at(api.limits)
    out.waiting = waiting if waiting is not None else db.scalar(
        select(func.count()).select_from(Job)
        .where(Job.vendor_id == vendor.identifier, Job.source == "api", Job.status == "queued")
    ) or 0
    return out


def all_facts(db: Session, vendors: list[Vendor]) -> dict[str, Pulled]:
    """:func:`facts` for every API vendor among ``vendors``, by id."""
    waiting = dict(db.execute(
        select(Job.vendor_id, func.count()).where(Job.source == "api", Job.status == "queued").group_by(Job.vendor_id)
    ).all())
    return {
        v.identifier: f for v in vendors
        if (f := facts(db, v, waiting=waiting.get(v.identifier, 0))) is not None
    }
