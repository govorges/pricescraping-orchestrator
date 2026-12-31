"""Placeholders in a vendor's request: ``{{query}}``, ``{{price_min}}`` and the rest.

Double braces, because APIs use single ones in their own syntax (eBay's
``buyingOptions:{FIXED_PRICE}``).

A text with a placeholder that has no value is left out whole, so a product with no upper
price sends no price filter at all instead of a broken one. ``{{name|fallback}}`` uses the
fallback when there is no value; ``{{name|}}`` allows the value to be empty.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

# what a request can be filled with, and what each one is, for the form's helper text
NAMES: dict[str, str] = {
    "query": "the product's search words",
    "price_min": "the lower end of its price band",
    "price_max": "the upper end of its price band",
    "page_size": "listings per call",
    "offset": "how many listings to skip: 0, then one page more each call",
    "page": "the page number, from 1",
}

_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z_]+)\s*(?:\|([^{}]*))?\}\}")


def names_in(text: str) -> list[str]:
    return [m.group(1) for m in _PLACEHOLDER.finditer(text)]


def number(value: float | int | None) -> str | None:
    """A number as an address carries it: 200, not 200.0."""
    if value is None:
        return None
    return str(int(value)) if float(value).is_integer() else f"{value:.2f}".rstrip("0")


def fill(text: str, values: Mapping[str, object]) -> str | None:
    """``text`` with its placeholders filled in, or None if one of them has no value."""
    missing = False

    def one(match: re.Match[str]) -> str:
        nonlocal missing
        value, fallback = values.get(match.group(1)), match.group(2)
        if value is None or value == "":
            if fallback is None:
                missing = True
                return ""
            return fallback
        return str(value)

    out = _PLACEHOLDER.sub(one, text)
    return None if missing else out


def build_params(params: Mapping[str, str | list[str]], values: Mapping[str, object]) -> list[tuple[str, str]]:
    """The request's parameters. A list is sent as one value, its parts joined with commas;
    parts and parameters that could not be filled are left out."""
    out: list[tuple[str, str]] = []
    for name, value in params.items():
        if isinstance(value, list):
            parts = [p for p in (fill(part, values) for part in value) if p]
            if parts:
                out.append((name, ",".join(parts)))
        elif (filled := fill(value, values)) is not None:
            out.append((name, filled))
    return out
