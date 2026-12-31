"""An API answer's items turned into listings, the way a worker turns a page into them.

The field types mean what they mean for a page (``pricescraping-worker/worker/search.py``):
``price`` is the listing's price, ``additive_price`` is added to it, ``misc_price`` is kept
beside it, and text fields are searched for the product's phrases unless told otherwise.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from orchestrator.listing_filter import QueryFilter
from orchestrator.pull.config import ApiField
from orchestrator.schemas import DroppedListingIn, ListingResultIn

_AMOUNT = re.compile(r"-?\d[\d,]*(?:\.\d+)?")
_MISSING = object()


def get_path(item: object, path: str) -> object:
    """The value at ``path`` in ``item``, or None if the path leads nowhere."""
    here = item
    for step in path.split("."):
        if isinstance(here, dict):
            here = here.get(step, _MISSING)
        elif isinstance(here, list) and step.lstrip("-").isdigit():
            index = int(step)
            here = here[index] if -len(here) <= index < len(here) else _MISSING
        else:
            return None
        if here is _MISSING:
            return None
    return here


def amount(value: object) -> float | None:
    """A number out of whatever an API sends for money: 12.5, "12.50", "$1,299.00", "Free"."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float):
        return float(value)
    text = str(value).strip()
    if re.match(r"\W*free\b", text, re.IGNORECASE):
        return 0.0
    match = _AMOUNT.search(text)
    return float(match.group().replace(",", "")) if match else None


def _text(value: object, mapping: dict[str, str]) -> str | None:
    values = value if isinstance(value, list) else [value]
    words = [" ".join(str(v).split()) for v in values if v is not None and not isinstance(v, dict | list)]
    words = [w for w in words if w]
    if not words:
        return None
    for theirs, ours in mapping.items():  # in the setup's order: the first word it knows wins
        if theirs in words:
            return ours
    return ", ".join(words)


def _address(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip().startswith(("http://", "https://")) else None


@dataclass
class Read:
    """What a set of items came to. ``seen`` carries listing addresses across pages."""

    found: int = 0
    listings: list[ListingResultIn] = field(default_factory=list)
    dropped: list[DroppedListingIn] = field(default_factory=list)
    seen: set[str] = field(default_factory=set)


def read_items(
    items: list,
    fields: list[ApiField],
    *,
    query_filter: QueryFilter | None,
    strip_phrases: list[str] = (),
    into: Read | None = None,
    limit: int | None = None,
) -> Read:
    """Read ``items`` into listings, leaving out what the product's filter rejects. Without
    a filter (trying a setup out) only items missing a required field are left out."""
    out = into or Read()
    by_name = {f.name: f for f in fields}

    def clean(text: str) -> str:
        for phrase in strip_phrases:
            text = text.replace(phrase, "")
        return text.strip()

    for item in items:
        if limit is not None and out.found >= limit:
            break
        data: dict[str, object] = {}
        price: float | None = None
        added = 0.0
        for f in fields:
            raw = get_path(item, f.path)
            if raw is None:
                continue
            if f.type == "text":
                value: object = _text(raw, f.map)
            elif f.type in ("link", "image"):
                value = _address(raw)
            else:
                value = amount(raw)
                if f.type == "price" and value is not None:
                    price = value
                elif f.type == "additive_price":
                    added += value or 0.0
            if value is not None:
                data[f.name] = value

        link = data.get("link")
        if isinstance(link, str):
            key = link.split("?", 1)[0]
            if key in out.seen:
                continue  # the same listing on a later page; not counted twice
            out.seen.add(key)
        out.found += 1

        title = data.get("title")
        title = clean(title) if isinstance(title, str) else None
        missing = [f.name for f in fields if f.required and data.get(f.name) is None]
        if not missing and price is None:
            missing = ["price"]
        if missing:
            out.dropped.append(DroppedListingIn(title=title, reason=f"missing required field(s): {', '.join(missing)}"))
            continue

        final = round(price + added, 2)
        if query_filter is not None:
            checked = [v for name, v in data.items()
                       if isinstance(v, str) and by_name[name].type == "text" and not by_name[name].ignore_filter]
            verdict = query_filter.is_valid_listing(checked, final)
            if verdict is not True:
                out.dropped.append(DroppedListingIn(title=title, reason=str(verdict)))
                continue

        for name, value in data.items():
            if isinstance(value, str) and by_name[name].type == "text":
                data[name] = clean(value)
        known = {"title", "link", "image"}
        out.listings.append(ListingResultIn(
            title=data.get("title") if isinstance(data.get("title"), str) else None,
            link=link if isinstance(link, str) else None,
            image=data.get("image") if isinstance(data.get("image"), str) else None,
            price=final,
            extra={k: v for k, v in data.items()
                   if k not in known and by_name[k].type not in ("price", "additive_price")},
        ))
    return out
