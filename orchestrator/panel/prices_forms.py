"""Reading the product and category forms of the Prices section.

A form is read into the row (``apply_*``), checked (``*_problem`` returns a sentence for the
person, or None), and written back into the page as plain strings (``*_values``) so a form
that was refused comes back exactly as it was typed.
"""

from __future__ import annotations

import re

from sqlalchemy.orm import Session

from orchestrator.models import Category, QueryObject
from orchestrator.schemas import QueryObject as QuerySchema

# "new" is the address of the add-a-category page, so no category can be called that
RESERVED_CATEGORY_IDS = {"new"}
_ID_OK = re.compile(r"[A-Za-z0-9_.:@+~-]+")


def lines(form, name: str) -> list[str]:
    """A textarea with one phrase per line, without blanks or repeats."""
    out: list[str] = []
    for line in (form.get(name) or "").splitlines():
        if (phrase := line.strip()) and phrase not in out:
            out.append(phrase)
    return out


def number(form, name: str) -> float | None:
    """A number from the form; blank or unusable input counts as not set."""
    return form.get(name, type=float) if form.get(name) else None


def _plain(value: float | None) -> str:
    """A stored number as it should reappear in its field: 200.5, 10000, or nothing."""
    return "" if value is None else f"{value:.10g}"


def slug(text: str, fallback: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:100] or fallback


# ---- products -----------------------------------------------------------------------------


def new_product_id(db: Session, content: str, category_id: str | None) -> str:
    """``gpu-rtx-5090`` for "RTX 5090" in category ``gpu``, numbered if that is taken."""
    base = slug(f"{category_id or ''} {content}", "product")
    qid, n = base, 2
    while db.get(QueryObject, qid):
        qid, n = f"{base}-{n}", n + 1
    return qid


def product_id_problem(db: Session, qid: str) -> str | None:
    if not _ID_OK.fullmatch(qid):
        return "A short name can only use letters, digits and . _ - : @ + ~"
    if db.get(QueryObject, qid):
        return f"There is already a product with the short name “{qid}”. Leave it empty to have one made up."
    return None


def apply_product(q: QueryObject, form) -> None:
    q.content = (form.get("content") or "").strip()
    q.include = lines(form, "include")
    q.exclude = lines(form, "exclude")
    q.minimum_value = number(form, "minimum_value") or 0.0
    q.maximum_value = number(form, "maximum_value")
    q.category_id = form.get("category_id") or None
    q.dynamic_band = form.get("dynamic_band") == "on"
    q.target_price = number(form, "target_price") or None


def product_problem(q: QueryObject) -> str | None:
    """Why this product can't be saved, or None."""
    if not q.content:
        return "Give the product a name: it is what gets searched for at each vendor."
    if q.minimum_value < 0 or (q.maximum_value is not None and q.maximum_value < 0):
        return "The price band can't go below zero."
    if q.maximum_value is not None and q.maximum_value <= q.minimum_value:
        return "The highest price has to be above the lowest price."
    if q.target_price is not None and q.target_price < 0:
        return "The target price can't be below zero."
    try:
        QuerySchema.model_validate(q.snapshot())
    except ValueError as exc:
        return f"These settings can't be sent to a worker: {exc}"
    return None


def product_values(q: QueryObject | None = None, form=None) -> dict:
    """What the product form shows: the stored product, or what was just typed."""
    if form is not None:
        return {
            "id": (form.get("id") or "").strip(), "content": form.get("content", ""),
            "category_id": form.get("category_id", ""), "include": form.get("include", ""),
            "exclude": form.get("exclude", ""), "dynamic_band": form.get("dynamic_band") == "on",
            "minimum_value": form.get("minimum_value", ""), "maximum_value": form.get("maximum_value", ""),
            "target_price": form.get("target_price", ""),
        }
    if q is None:
        return {"id": "", "content": "", "category_id": "", "include": "", "exclude": "", "dynamic_band": False,
                "minimum_value": "", "maximum_value": "", "target_price": ""}
    return {
        "id": q.id, "content": q.content or "", "category_id": q.category_id or "",
        "include": "\n".join(q.include or []), "exclude": "\n".join(q.exclude or []),
        "dynamic_band": bool(q.dynamic_band), "minimum_value": _plain(q.minimum_value or None),
        "maximum_value": _plain(q.maximum_value), "target_price": _plain(q.target_price),
    }


# ---- categories ---------------------------------------------------------------------------


def new_category_id(db: Session, name: str) -> str:
    base = slug(name, "category")
    cid, n = base, 2
    while db.get(Category, cid) or cid in RESERVED_CATEGORY_IDS:
        cid, n = f"{base}-{n}", n + 1
    return cid


def category_id_problem(db: Session, cid: str) -> str | None:
    if not _ID_OK.fullmatch(cid):
        return "A short name can only use letters, digits and . _ - : @ + ~"
    if cid in RESERVED_CATEGORY_IDS:
        return f"“{cid}” can't be used as a short name. Pick another."
    if db.get(Category, cid):
        return f"There is already a category with the short name “{cid}”."
    return None


def apply_category(c: Category, form) -> None:
    c.name = (form.get("name") or "").strip()
    c.extra_exclude = lines(form, "extra_exclude")
    c.notes = form.get("notes", "")
    c.minimum_value_floor = number(form, "minimum_value_floor")
    c.maximum_value_ceiling = number(form, "maximum_value_ceiling")


def category_problem(c: Category) -> str | None:
    lo, hi = c.minimum_value_floor, c.maximum_value_ceiling
    if not c.name:
        return "Give the category a name."
    if (lo is not None and lo < 0) or (hi is not None and hi < 0):
        return "Price limits can't go below zero."
    if lo is not None and hi is not None and hi <= lo:
        return "The highest price has to be above the lowest price."
    return None


def category_values(c: Category | None = None, form=None) -> dict:
    if form is not None:
        return {"id": (form.get("id") or "").strip(), "name": form.get("name", ""),
                "extra_exclude": form.get("extra_exclude", ""), "notes": form.get("notes", ""),
                "minimum_value_floor": form.get("minimum_value_floor", ""),
                "maximum_value_ceiling": form.get("maximum_value_ceiling", "")}
    if c is None:
        return {"id": "", "name": "", "extra_exclude": "", "notes": "", "minimum_value_floor": "",
                "maximum_value_ceiling": ""}
    return {"id": c.id, "name": c.name or "", "extra_exclude": "\n".join(c.extra_exclude or []),
            "notes": c.notes or "", "minimum_value_floor": _plain(c.minimum_value_floor),
            "maximum_value_ceiling": _plain(c.maximum_value_ceiling)}
