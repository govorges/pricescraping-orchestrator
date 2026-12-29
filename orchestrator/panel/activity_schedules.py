"""Schedules as the Schedules page lists and edits them: product schedules and category
schedules side by side, and the form that makes or changes either kind."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone

from croniter import croniter
from sqlalchemy import select
from sqlalchemy.orm import Session

from orchestrator.models import Category, CategorySchedule, QueryObject, Schedule, Vendor
from orchestrator.panel.upcoming import Upcoming, upcoming

MODELS = {"product": Schedule, "category": CategorySchedule}

# (cron, label): the cadences offered before "something else"
PRESETS = (
    ("*/15 * * * *", "Every 15 minutes"),
    ("0 * * * *", "Every hour"),
    ("0 */6 * * *", "Every 6 hours"),
    ("0 9 * * *", "Every day at 09:00 UTC"),
    ("0 9 * * 1", "Every Monday at 09:00 UTC"),
)
# options with a field of their own; the rest are edited as JSON
COUNT_OPTIONS = (("max_listings", "listings"), ("max_pages", "result pages"))


@dataclass
class Row:
    up: Upcoming  # how it reads in a list
    source: Schedule | CategorySchedule

    @property
    def key(self) -> str:
        return f"{self.up.kind}:{self.up.id}"

    @property
    def vendor_off(self) -> bool:
        """Its vendor is paused, so it is skipped even while switched on."""
        return self.source.vendor is not None and not self.source.vendor.enabled

    @property
    def extra_options(self) -> str:
        """Its options other than the counted ones, as the JSON the form edits."""
        rest = {k: v for k, v in (self.source.options or {}).items() if k not in dict(COUNT_OPTIONS)}
        return json.dumps(rest, indent=2) if rest else ""

    @property
    def preset(self) -> bool:
        return self.source.cron in dict(PRESETS)


def get(db: Session, kind: str, sid: int) -> Schedule | CategorySchedule | None:
    model = MODELS.get(kind)
    return db.get(model, sid) if model else None


def rows(db: Session, *, product: QueryObject | None = None, category: Category | None = None) -> list[Row]:
    """Every schedule, those that are on first (soonest first), then the ones switched off.
    With ``product``: the schedules that run it. With ``category``: its own schedules and
    those of its products."""
    sources: dict[tuple[str, int], Schedule | CategorySchedule] = {}
    for kind, model in MODELS.items():
        sources |= {(kind, s.id): s for s in db.scalars(select(model))}
    out = [Row(u, sources[u.kind, u.id]) for u in upcoming(db, product=product, include_off=True)]
    if category is not None:
        out = [r for r in out if _category_of(r.source) == category.id]
    late = datetime.max.replace(tzinfo=timezone.utc)
    return sorted(out, key=lambda r: (not r.up.enabled, r.up.at or late, r.up.what.lower()))


def _category_of(s: Schedule | CategorySchedule) -> str | None:
    return s.category_id if isinstance(s, CategorySchedule) else s.query_object.category_id


def find(listed: list[Row], key: str) -> Row | None:
    return next((r for r in listed if r.key == key), None)


def describe(s: Schedule | CategorySchedule) -> str:
    """"RTX 5090 at eBay US", "Graphics cards at every vendor"."""
    if isinstance(s, Schedule):
        return f"{s.query_object.content or s.query_object_id} at {s.vendor.name or s.vendor_id}"
    return f"{s.category.name or s.category_id} at {(s.vendor.name or s.vendor_id) if s.vendor else 'every vendor'}"


# ---- reading the form ---------------------------------------------------------------------
# Each reader raises ValueError with a sentence for the person when the form can't be used.


def read_cron(form) -> str:
    cron = (form.get("cron") or "").strip()
    if cron == "custom":
        cron = (form.get("cron_custom") or "").strip()
    if not cron:
        raise ValueError("Say how often it should run.")
    if not croniter.is_valid(cron):
        raise ValueError(f"“{cron}” is not a cron expression. It takes five fields, such as 0 */6 * * *.")
    return cron


def read_options(form) -> dict:
    raw = (form.get("options") or "").strip()
    try:
        options = json.loads(raw) if raw else {}
    except json.JSONDecodeError as exc:
        raise ValueError(f"The extra options are not valid JSON: {exc}") from None
    if not isinstance(options, dict):
        raise ValueError('The extra options must be a JSON object, such as {"headless": true}.')
    for key, noun in COUNT_OPTIONS:
        value = (form.get(key) or "").strip()
        if not value:
            continue
        if not value.isdigit() or int(value) < 1:
            raise ValueError(f"The most {noun} per run must be a whole number, 1 or more.")
        options[key] = int(value)
    return options


def create(db: Session, form) -> list[Schedule | CategorySchedule]:
    """Add what the new-schedule form asks for. A product with no vendor chosen gets one
    schedule for each vendor that is on. The caller commits."""
    cron, options = read_cron(form), read_options(form)
    common = {"name": (form.get("name") or "").strip(), "cron": cron, "options": options,
              "enabled": form.get("enabled") in ("on", "1")}
    vendor_id = form.get("vendor_id") or None
    if vendor_id and db.get(Vendor, vendor_id) is None:
        raise ValueError("That vendor no longer exists.")
    made: list[Schedule | CategorySchedule]
    if form.get("kind") == "category":
        category = db.get(Category, form.get("category_id") or "")
        if category is None:
            raise ValueError("Choose the category to run.")
        made = [CategorySchedule(category_id=category.id, vendor_id=vendor_id, **common)]
    else:
        product = db.get(QueryObject, form.get("query_object_id") or "")
        if product is None:
            raise ValueError("Choose the product to run.")
        vendors = [vendor_id] if vendor_id else list(
            db.scalars(select(Vendor.identifier).where(Vendor.enabled).order_by(Vendor.identifier)))
        if not vendors:
            raise ValueError("No vendor is switched on, so there is nowhere to run it.")
        made = [Schedule(query_object_id=product.id, vendor_id=v, **common) for v in vendors]
    db.add_all(made)
    db.flush()
    return made


def update(row: Schedule | CategorySchedule, form) -> None:
    """Change what the form sent and leave the rest: the on/off button sends only ``enabled``.
    The caller commits."""
    if (form.get("cron") or "").strip():
        row.cron = read_cron(form)
    if "options" in form or any(key in form for key, _ in COUNT_OPTIONS):
        row.options = read_options(form)
    if "name" in form:
        row.name = form["name"].strip()
    if "enabled" in form:
        row.enabled = form["enabled"] in ("1", "on")


def next_runs(cron: str, n: int = 3) -> list[datetime]:
    """The next few times a cron expression fires; empty when it isn't one."""
    if not croniter.is_valid(cron or ""):
        return []
    it = croniter(cron, datetime.now(timezone.utc))
    return [it.get_next(datetime) for _ in range(n)]
