"""Fleet: setting up vendors (where to search and how to read a results page)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from flask import abort, flash, redirect, request, url_for
from sqlalchemy import func, select

from orchestrator import get_db
from orchestrator.models import Job, Vendor
from orchestrator.panel import attention, runview
from orchestrator.panel.fleet import bp, tabs, vendor_rows
from orchestrator.panel.shell import reload_schedules, render, settings
from orchestrator.schemas import VendorConfig

# How a field's text is read from a listing.
FIELD_TYPES = (
    ("text", "Text"),
    ("link", "Link, made absolute"),
    ("image", "Image address"),
    ("price", "Price"),
    ("additive_price", "Amount added to the price, such as shipping"),
    ("misc_price", "Amount kept aside, not added"),
)
DEFAULT_FIELDS = (
    {"name": "title", "css": "", "type": "text", "required": True, "ignore": False},
    {"name": "link", "css": "", "type": "link", "required": True, "ignore": False},
    {"name": "price", "css": "", "type": "price", "required": True, "ignore": False},
)


def _lines(form, name: str) -> list[str]:
    return [x.strip() for x in (form.get(name) or "").splitlines() if x.strip()]


def config_from_form(form) -> dict:
    """A vendor config from the setup form, or from the JSON box if it was filled in."""
    raw = (form.get("config_json") or "").strip()
    if raw:
        config = json.loads(raw)
        if not isinstance(config, dict):
            raise ValueError("the JSON must be an object")
        return config
    selectors: dict = {"listings": (form.get("listings") or "").strip()}
    # one set of inputs per row, numbered, so a checkbox always belongs to its own row
    for i in form.getlist("field"):
        name, css = (form.get(f"field_name_{i}") or "").strip(), (form.get(f"field_css_{i}") or "").strip()
        if not name or not css:
            continue
        selector: dict = {"css_selector": css, "type": form.get(f"field_type_{i}") or "text"}
        if form.get(f"field_required_{i}"):
            selector["required"] = True
        if form.get(f"field_ignore_{i}"):
            selector["ignore_filter"] = True
        selectors[name] = selector
    meta = {k: v.strip() for k in ("name", "homepage", "color") if (v := form.get(k) or "").strip()}
    config: dict = {
        "metadata": meta,
        "url": {"start": (form.get("url_start") or "").strip(), "end": (form.get("url_end") or "").strip()},
        "selectors": selectors,
    }
    if (form.get("preload") or "").strip():
        config["preload"] = form["preload"].strip()
    for key in ("strip_phrases", "challenge_markers", "no_results_markers"):
        if _lines(form, key):
            config[key] = _lines(form, key)
    if param := (form.get("page_param") or "").strip():
        config["url"]["pagination"] = {
            "param": param, "start": form.get("page_start", 1, type=int), "step": form.get("page_step", 1, type=int),
        }
    return config


def fields_of(config: dict) -> list[dict]:
    """The config's field selectors as rows for the form."""
    rows = [
        {"name": name, "css": sel.get("css_selector", ""), "type": sel.get("type", "text"),
         "required": bool(sel.get("required")), "ignore": bool(sel.get("ignore_filter"))}
        for name, sel in (config.get("selectors") or {}).items() if name != "listings" and isinstance(sel, dict)
    ]
    return rows or [dict(f) for f in DEFAULT_FIELDS]


def _read(identifier: str) -> dict:
    """The validated config from the posted form. Raises ValueError with a message to show."""
    try:
        config = config_from_form(request.form)
        VendorConfig.model_validate({"identifier": identifier, **config})
    except json.JSONDecodeError as exc:
        raise ValueError(f"The JSON could not be read: {exc}") from exc
    except ValueError as exc:  # pydantic's ValidationError is one
        raise ValueError(f"That setup is not usable: {exc}") from exc
    return config


def _form_page(vendor: Vendor | None, **extra):
    config = vendor.config if vendor else {}
    return render(
        "panel/fleet/vendor.html", section="fleet", tabs=tabs(), vendor=vendor, config=config or {},
        fields=fields_of(config or {}), field_types=FIELD_TYPES, **extra,
    )


@bp.get("/fleet/vendors")
def vendors():
    return render("panel/fleet/vendors.html", section="fleet", tabs=tabs(), rows=vendor_rows(get_db()))


@bp.get("/fleet/vendors/new")
def new_vendor():
    return _form_page(None)


@bp.post("/fleet/vendors/new")
def create_vendor():
    db = get_db()
    identifier = (request.form.get("identifier") or "").strip()
    if not identifier:
        flash("Give the vendor a short id, such as usa_ebay", "error")
        return redirect(url_for("fleet.new_vendor"), 303)
    if db.get(Vendor, identifier):
        flash(f"There is already a vendor with the id {identifier}", "error")
        return redirect(url_for("fleet.new_vendor"), 303)
    try:
        config = _read(identifier)
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("fleet.new_vendor"), 303)
    name = (request.form.get("name") or "").strip() or config.get("metadata", {}).get("name") or identifier
    db.add(Vendor(identifier=identifier, name=name, enabled=request.form.get("enabled") == "on", config=config))
    db.commit()
    flash(f"{name} is set up", "ok")
    return redirect(url_for("fleet.vendor", identifier=identifier), 303)


@bp.get("/fleet/vendors/<identifier>")
def vendor(identifier: str):
    db = get_db()
    v = db.get(Vendor, identifier)
    if v is None:
        abort(404)
    since = datetime.now(timezone.utc) - timedelta(days=7)
    health = next((r for r in vendor_rows(db) if r["vendor"].identifier == identifier), None)
    errors = db.execute(
        select(Job.error_type, func.count(), func.max(Job.result_at))
        .where(Job.vendor_id == identifier, Job.created_at >= since, Job.status.in_(("error", "dead")))
        .group_by(Job.error_type).order_by(func.count().desc())
    ).all()
    latest = db.scalars(select(Job).where(Job.vendor_id == identifier).order_by(Job.created_at.desc()).limit(6)).all()
    return _form_page(
        v, health=health, errors=errors, runs=runview.describe_all(db, latest),
        items=attention.collect(db, settings(), vendor_id=identifier),
    )


@bp.post("/fleet/vendors/<identifier>")
def update_vendor(identifier: str):
    db = get_db()
    v = db.get(Vendor, identifier)
    if v is None:
        abort(404)
    try:
        config = _read(identifier)
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("fleet.vendor", identifier=identifier), 303)
    v.config = config
    v.name = (request.form.get("name") or "").strip() or v.name
    v.enabled = request.form.get("enabled") == "on"
    db.commit()
    flash(f"{v.name or identifier} is saved", "ok")
    return redirect(url_for("fleet.vendor", identifier=identifier), 303)


@bp.post("/fleet/vendors/<identifier>/delete")
def delete_vendor(identifier: str):
    db = get_db()
    v = db.get(Vendor, identifier)
    if v is not None:
        name = v.name or identifier
        db.delete(v)
        db.commit()
        reload_schedules()  # its schedules went with it
        flash(f"{name} is deleted, with its schedules", "ok")
    return redirect(url_for("fleet.vendors"), 303)
