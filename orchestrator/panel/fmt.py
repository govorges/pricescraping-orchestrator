"""How the panel words money, times and sizes. Pure functions, also registered as Jinja filters
(see :mod:`orchestrator.panel.shell`), so a figure reads the same on every page."""

from __future__ import annotations

import re
from datetime import datetime, timezone

from orchestrator.timeutil import as_utc, iso_utc


def money(value) -> str:
    """$1,234 -- cents only where they matter, below $100."""
    if not isinstance(value, int | float):  # None, or a detail an old record lacks
        return "—"
    cents = abs(value) < 100 and round(value, 2) != round(value)
    return f"{'−' if value < 0 else ''}${abs(value):,.{2 if cents else 0}f}"


def span(seconds: float) -> str:
    """A length of time: 40 s, 12 min, 1 h 40, 3 d 4 h."""
    s = int(abs(seconds))
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min"
    if s < 86400:
        h, m = divmod(s // 60, 60)
        return f"{h} h {m:02d}" if m else f"{h} h"
    d, h = divmod(s // 3600, 24)
    return f"{d} d {h} h" if h and d < 7 else f"{d} d"


def _seconds_from_now(dt: datetime) -> float:
    return (as_utc(dt) - datetime.now(timezone.utc)).total_seconds()


def ago(dt: datetime | None) -> str:
    if dt is None:
        return "never"
    secs = -_seconds_from_now(dt)
    return "just now" if secs < 20 else f"{span(secs)} ago"


def until(dt: datetime | None) -> str:
    if dt is None:
        return "—"
    secs = _seconds_from_now(dt)
    return "now" if secs < 20 else f"in {span(secs)}"


def duration(ms: int | None) -> str:
    """How long a run took: 4.2 s, 48 s, 1 min 58."""
    if ms is None:
        return "—"
    s = ms / 1000
    if s < 10:
        return f"{s:.1f} s"
    return f"{s:.0f} s" if s < 60 else f"{int(s // 60)} min {int(s % 60):02d}"


def clock(dt: datetime | None) -> str:
    """A moment, in UTC: 14:38 today, otherwise 27 Dec 14:38. The page rewrites it in the
    viewer's own time zone (see ``when`` in ``_parts.html``)."""
    if dt is None:
        return "—"
    dt = as_utc(dt)
    today = dt.date() == datetime.now(timezone.utc).date()
    return f"{dt:%H:%M}" if today else f"{dt.day} {dt:%b %H:%M}"


def change(value: float | None, digits: int = 1) -> dict | None:
    """A percentage change as ``{"dir": "down" | "up" | "flat", "text": "↓ 6.2%"}``."""
    if value is None:
        return None
    if round(value, digits) == 0:
        return {"dir": "flat", "text": "no change"}
    return {"dir": "down" if value < 0 else "up", "text": f"{'↓' if value < 0 else '↑'} {abs(value):.{digits}f}%"}


def size(n: float | None) -> str:
    """Bytes as 612 MB / 1.3 GB."""
    if n is None:
        return "—"
    for unit, scale in (("GB", 1 << 30), ("MB", 1 << 20), ("KB", 1 << 10)):
        if n >= scale:
            v = n / scale
            return f"{v:.1f} {unit}" if v < 10 and unit == "GB" else f"{v:.0f} {unit}"
    return f"{int(n)} B"


def count(n: int, one: str, many: str | None = None) -> str:
    """1 run / 3 runs."""
    return f"{n:,} {one if n == 1 else (many or one + 's')}"


def spark(values: list[float], width: int = 84, height: int = 28) -> str:
    """``points`` for an SVG polyline that fits ``width`` x ``height`` with a 2px margin."""
    values = [v for v in values if v is not None]
    if len(values) < 2:
        return ""
    lo, hi = min(values), max(values)
    step = (width - 4) / (len(values) - 1)
    scale = (height - 6) / ((hi - lo) or 1)
    return " ".join(f"{2 + i * step:.1f},{height - 3 - (v - lo) * scale:.1f}" for i, v in enumerate(values))


_DAYS = {"0": "Sunday", "7": "Sunday", "1": "Monday", "2": "Tuesday", "3": "Wednesday", "4": "Thursday",
         "5": "Friday", "6": "Saturday", "1-5": "weekdays"}


def cron_words(expr: str) -> str:
    """Common cron shapes in words; anything else is returned as written. Times are UTC."""
    parts = (expr or "").split()
    if len(parts) != 5 or parts[2:4] != ["*", "*"]:
        return expr
    minute, hour, dow = parts[0], parts[1], parts[4]
    every = re.fullmatch(r"\*/(\d+)", minute)
    if every and hour == dow == "*":
        return f"every {every[1]} minutes"
    if not minute.isdigit():
        return expr
    if dow == "*":
        if hour == "*":
            return f"hourly at :{int(minute):02d}"
        if step := re.fullmatch(r"\*/(\d+)", hour):
            return f"every {step[1]} hours"
        if hour.isdigit():
            return f"daily at {int(hour):02d}:{int(minute):02d}"
    elif hour.isdigit() and dow in _DAYS:
        when = _DAYS[dow] if dow == "1-5" else f"{_DAYS[dow]}s"
        return f"{when} at {int(hour):02d}:{int(minute):02d}"
    return expr


def cron_next(expr: str) -> datetime | None:
    """When a cron expression fires next, or None if it isn't one."""
    from croniter import croniter

    return croniter(expr, datetime.now(timezone.utc)).get_next(datetime) if croniter.is_valid(expr or "") else None


def drop_reason(reason: str | None) -> str:
    """The worker's reason for leaving a listing out, in words."""
    r = reason or ""
    phrases = ", ".join(f"“{p}”" for p in re.findall(r"'([^']*)'", r) or re.findall(r'"([^"]*)"', r))
    if r.startswith("excluded_phrases_found"):
        return f"Contains {phrases}" if phrases else "Contains an excluded phrase"
    if r.startswith("phrases_not_found"):
        return f"Title lacks {phrases}" if phrases else "Title lacks the search phrase"
    if r.startswith("condition_for_parts"):
        return f"Sold for parts: {phrases}"
    if r.startswith("missing required field"):
        return f"No {r.split(':', 1)[-1].strip()} on the page"
    if m := re.match(r"Price ([\d.]+) (not greater|greater) than \w+ ([\d.]+)", r):
        side = "at or below your minimum" if m[2] == "not greater" else "above your maximum"
        return f"{money(float(m[1]))} is {side} of {money(float(m[3]))}"
    return r


def drop_group(reason: str | None) -> str:
    """A short label for why a listing was left out, so a run's drops can be summed up."""
    r = reason or ""
    if r.startswith("excluded_phrases_found"):
        return "excluded phrase"
    if r.startswith("phrases_not_found"):
        return "search phrase missing"
    if r.startswith("missing required field"):
        return "missing details"
    if r.startswith("condition_for_parts"):
        return "sold for parts"
    if "not greater than MinimumValue" in r:
        return "below your minimum price"
    if "MaximumValue" in r:
        return "above your maximum price"
    return r.split(":")[0][:40] or "other"


FILTERS = {
    "money": money, "span": span, "ago": ago, "until": until, "duration": duration, "clock": clock,
    "change": change, "size": size, "spark": spark, "cron_words": cron_words, "cron_next": cron_next,
    "drop_reason": drop_reason, "iso": iso_utc,
}
