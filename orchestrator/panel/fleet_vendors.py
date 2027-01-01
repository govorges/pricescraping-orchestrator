"""Fleet: setting up vendors.

A vendor is searched one of two ways, chosen on its page: a worker reads its search page
(where the page is, and how to read a page of results), or the orchestrator asks its API
(where to ask, how to sign in, and how to read the answer). Both halves of a setup are kept,
so switching back is one click."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import httpx
from flask import abort, flash, redirect, render_template, request, url_for
from sqlalchemy import func, select

from orchestrator import get_db
from orchestrator.db import session_scope
from orchestrator.models import Job, Vendor
from orchestrator.panel import attention, pulled, runview
from orchestrator.panel.fleet import bp, tabs, vendor_rows
from orchestrator.panel.shell import asked_by_page, reload_schedules, render, settings
from orchestrator.pull import config as setup
from orchestrator.pull import search, template, usage
from orchestrator.pull.errors import LimitReached
from orchestrator.schemas import QueryObject as QuerySnapshot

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


# The API form's starting point for a new vendor: one field per thing every listing needs.
DEFAULT_API_FIELDS = (
    {"name": "title", "path": "", "type": "text", "required": True, "ignore": False, "map": ""},
    {"name": "link", "path": "", "type": "link", "required": True, "ignore": False, "map": ""},
    {"name": "price", "path": "", "type": "price", "required": True, "ignore": False, "map": ""},
)
DEFAULT_PARAMS = ({"name": "q", "value": "{{query}}"},)
SIGN_INS = (
    ("none", "No sign-in"),
    ("client_credentials", "A token, from an ID and a secret"),
    ("header", "A fixed key in a header"),
)


def _lines(form, name: str) -> list[str]:
    return [x.strip() for x in (form.get(name) or "").splitlines() if x.strip()]


def _text(form, name: str) -> str:
    return (form.get(name) or "").strip()


def _whole(form, name: str) -> int | None:
    try:
        return int(_text(form, name))
    except ValueError:
        return None


def _scrape_from_form(form) -> dict:
    """The scraping half of a setup: where the search page is and how a page is read."""
    selectors: dict = {"listings": _text(form, "listings")}
    # one set of inputs per row, numbered, so a checkbox always belongs to its own row
    for i in form.getlist("field"):
        name, css = _text(form, f"field_name_{i}"), _text(form, f"field_css_{i}")
        if not name or not css:
            continue
        selector: dict = {"css_selector": css, "type": form.get(f"field_type_{i}") or "text"}
        if form.get(f"field_required_{i}"):
            selector["required"] = True
        if form.get(f"field_ignore_{i}"):
            selector["ignore_filter"] = True
        selectors[name] = selector
    half: dict = {"url": {"start": _text(form, "url_start"), "end": _text(form, "url_end")}, "selectors": selectors}
    if _text(form, "preload"):
        half["preload"] = _text(form, "preload")
    for key in ("challenge_markers", "no_results_markers"):
        if _lines(form, key):
            half[key] = _lines(form, key)
    if param := _text(form, "page_param"):
        half["url"]["pagination"] = {
            "param": param, "start": form.get("page_start", 1, type=int), "step": form.get("page_step", 1, type=int),
        }
    return half


def _pairs(form, rows: str, name_key: str, value_key: str) -> list[tuple[str, str]]:
    out = []
    for i in form.getlist(rows):
        name, value = _text(form, f"{name_key}_{i}"), _text(form, f"{value_key}_{i}")
        if name and value:
            out.append((name, value))
    return out


def _map_from_text(text: str) -> dict[str, str]:
    """``AUCTION=auction, FIXED_PRICE=buy_now`` as a mapping, in the order written."""
    out: dict[str, str] = {}
    for part in text.replace("\n", ",").split(","):
        theirs, sep, ours = part.partition("=")
        if sep and theirs.strip() and ours.strip():
            out[theirs.strip()] = ours.strip()
    return out


def _api_from_form(form) -> dict:
    """The API half of a setup: where to ask, how to sign in, how to read the answer."""
    params: dict[str, str | list[str]] = {}
    for name, value in _pairs(form, "param", "param_name", "param_value"):
        # rows with the same name are parts of one value, sent joined with commas
        if name in params:
            params[name] = [*([params[name]] if isinstance(params[name], str) else params[name]), value]
        else:
            params[name] = value
    request_: dict = {"url": _text(form, "api_url"), "params": params}
    if headers := dict(_pairs(form, "header", "header_name", "header_value")):
        request_["headers"] = headers
    for key in ("page_size", "max_calls", "max_offset"):
        if (n := _whole(form, f"api_{key}")) is not None:
            request_[key] = n

    kind = form.get("api_auth") or "none"
    auth: dict = {"kind": kind}
    wanted = {"client_credentials": ("token_url", "scope", "client_id_env", "client_secret_env"),
              "header": ("header", "prefix", "key_env")}.get(kind, ())
    for key in wanted:
        # a prefix such as "Bearer " ends in a space that matters
        value = (form.get(f"api_{key}") or "") if key == "prefix" else _text(form, f"api_{key}")
        if value:
            auth[key] = value

    fields = []
    for i in form.getlist("afield"):
        name, path = _text(form, f"afield_name_{i}"), _text(form, f"afield_path_{i}")
        if not name or not path:
            continue
        one: dict = {"name": name, "path": path, "type": form.get(f"afield_type_{i}") or "text"}
        if form.get(f"afield_required_{i}"):
            one["required"] = True
        if form.get(f"afield_ignore_{i}"):
            one["ignore_filter"] = True
        if mapping := _map_from_text(_text(form, f"afield_map_{i}")):
            one["map"] = mapping
        fields.append(one)
    response: dict = {"items": _text(form, "api_items"), "fields": fields}
    if _text(form, "api_total"):
        response["total"] = _text(form, "api_total")

    limits: dict = {}
    if (n := _whole(form, "api_per_day")) is not None:
        limits["per_day"] = n
    if _text(form, "api_timezone"):
        limits["timezone"] = _text(form, "api_timezone")
    if (n := _whole(form, "api_min_gap_ms")) is not None:
        limits["min_gap_ms"] = n
    api: dict = {"auth": auth, "request": request_, "response": response}
    if limits:
        api["limits"] = limits
    return api


def config_from_form(form, stored: dict | None = None) -> dict:
    """A vendor's setup from the form, or from the JSON box if it was filled in.

    The form holds both halves of a setup. The half for the way the vendor is searched is
    always taken from the form. The other half is taken from the form if it was filled in,
    and otherwise kept as ``stored`` has it, so a setup never loses the way back. The same
    goes for JSON: a half it does not mention stays."""
    stored = stored or {}
    raw = _text(form, "config_json")
    if raw:
        config = json.loads(raw)
        if not isinstance(config, dict):
            raise ValueError("the JSON must be an object")
        if not any(k in config for k in setup.SCRAPE_KEYS):
            config.update({k: stored[k] for k in setup.SCRAPE_KEYS if k in stored})
        if "api" not in config and "api" in stored:
            config["api"] = stored["api"]
        return config
    mode = "api" if form.get("mode") == "api" else "scrape"
    meta = {k: v for k in ("name", "homepage", "color") if (v := _text(form, k))}
    config: dict = {"metadata": meta}
    if mode == "api":
        config["mode"] = "api"

    if mode == "scrape" or _text(form, "url_start") or _text(form, "listings"):
        config.update(_scrape_from_form(form))
    else:
        config.update({k: stored[k] for k in setup.SCRAPE_KEYS if k in stored})
    if mode == "api" or _text(form, "api_url"):
        config["api"] = _api_from_form(form)
    elif "api" in stored:
        config["api"] = stored["api"]

    if _lines(form, "strip_phrases"):
        config["strip_phrases"] = _lines(form, "strip_phrases")
    return config


def fields_of(config: dict) -> list[dict]:
    """The config's field selectors as rows for the form."""
    rows = [
        {"name": name, "css": sel.get("css_selector", ""), "type": sel.get("type", "text"),
         "required": bool(sel.get("required")), "ignore": bool(sel.get("ignore_filter"))}
        for name, sel in (config.get("selectors") or {}).items() if name != "listings" and isinstance(sel, dict)
    ]
    return rows or [dict(f) for f in DEFAULT_FIELDS]


def api_form(config: dict) -> dict:
    """The API half of a setup as the form shows it: plain values, and rows for the tables."""
    api = config.get("api") if isinstance(config.get("api"), dict) else {}
    request_, response = api.get("request") or {}, api.get("response") or {}
    params = []
    for name, value in (request_.get("params") or {}).items():
        params.extend({"name": name, "value": v} for v in (value if isinstance(value, list) else [value]))
    fields = [
        {"name": f.get("name", ""), "path": f.get("path", ""), "type": f.get("type", "text"),
         "required": bool(f.get("required")), "ignore": bool(f.get("ignore_filter")),
         "map": ", ".join(f"{k}={v}" for k, v in (f.get("map") or {}).items())}
        for f in response.get("fields") or [] if isinstance(f, dict)
    ]
    return {
        "request": request_, "response": response, "auth": api.get("auth") or {}, "limits": api.get("limits") or {},
        "params": params or [dict(p) for p in DEFAULT_PARAMS],
        "headers": [{"name": k, "value": v} for k, v in (request_.get("headers") or {}).items()],
        "fields": fields or [dict(f) for f in DEFAULT_API_FIELDS],
    }


def _plain(exc: ValueError) -> str:
    """What is wrong with a setup, without pydantic's framing around it."""
    errors = getattr(exc, "errors", None)
    if not callable(errors):
        return str(exc)
    said = []
    for e in errors(include_url=False)[:3]:
        where = " → ".join(str(x) for x in e.get("loc", ()) if x not in ("api",))
        what = e.get("msg", "").removeprefix("Value error, ")
        said.append(f"{where}: {what}" if where else what)
    return "; ".join(said)


class Refused(ValueError):
    """The posted setup cannot be used. ``typed`` is what the form's fields held, so the form
    can come back with it instead of the stored setup; None when the JSON box was used, which
    comes back as it was typed."""

    def __init__(self, message: str, typed: dict | None = None):
        super().__init__(message)
        self.typed = typed


def _read(identifier: str, stored: dict | None = None) -> dict:
    """The validated setup from the posted form. Raises :class:`Refused` with a message to show."""
    try:
        config = config_from_form(request.form, stored)
    except json.JSONDecodeError as exc:
        raise Refused(f"The JSON could not be read: {exc}") from exc
    except ValueError as exc:
        raise Refused(f"That setup is not usable: {_plain(exc)}") from exc
    try:
        setup.check(identifier, config)
    except ValueError as exc:  # pydantic's ValidationError is one
        raise Refused(f"That setup is not usable: {_plain(exc)}", None if request.form.get("config_json", "").strip() else config) from exc
    return config


def _env_set(name: str) -> bool:
    """Whether a vendor's variable has a value. Only ever answers for ``VENDOR_`` names."""
    return name.startswith(setup.SECRET_PREFIX) and bool(os.environ.get(name, "").strip())


def _form_page(vendor: Vendor | None, typed: dict | None = None, **extra):
    """The vendor form. ``typed`` is a setup the form just refused, shown in place of the stored one."""
    config = typed if typed is not None else (vendor.config if vendor else {}) or {}
    return render(
        "panel/fleet/vendor.html", section="fleet", tabs=tabs(), vendor=vendor, config=config,
        mode=setup.mode_of(config), fields=fields_of(config), field_types=FIELD_TYPES,
        api=api_form(config), sign_ins=SIGN_INS, placeholders=template.NAMES,
        env_set=_env_set, error_words=runview.error_words,
        pulled=pulled.facts(get_db(), vendor) if vendor else None, **extra,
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
    except Refused as exc:
        flash(str(exc), "error")
        return _form_page(None, typed=exc.typed)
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
    return _vendor_page(db, v)


def _vendor_page(db, v: Vendor, typed: dict | None = None):
    identifier = v.identifier
    since = datetime.now(timezone.utc) - timedelta(days=7)
    health = next((r for r in vendor_rows(db) if r["vendor"].identifier == identifier), None)
    errors = db.execute(
        select(Job.error_type, func.count(), func.max(Job.result_at))
        .where(Job.vendor_id == identifier, Job.created_at >= since, Job.status.in_(("error", "dead")))
        .group_by(Job.error_type).order_by(func.count().desc())
    ).all()
    latest = db.scalars(select(Job).where(Job.vendor_id == identifier).order_by(Job.created_at.desc()).limit(6)).all()
    return _form_page(
        v, typed, health=health, errors=errors, runs=runview.describe_all(db, latest),
        items=attention.collect(db, settings(), vendor_id=identifier),
    )


@bp.post("/fleet/vendors/<identifier>")
def update_vendor(identifier: str):
    db = get_db()
    v = db.get(Vendor, identifier)
    if v is None:
        abort(404)
    try:
        config = _read(identifier, v.config)
    except Refused as exc:
        flash(str(exc), "error")
        return _vendor_page(db, v, typed=exc.typed)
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


@bp.post("/fleet/vendors/try")
def try_vendor():
    """Ask an API once with the setup on the form, saved or not, and show what came back:
    the first listings as the setup reads them, and the first one as the API sent it."""
    identifier = _text(request.form, "identifier") or _text(request.form, "vendor_id")
    stored = (v.config if identifier and (v := get_db().get(Vendor, identifier)) else None) or {}
    words = _text(request.form, "try_words")
    out: dict = {"words": words, "error": "", "kind": "", "outcome": None, "used": None}
    try:
        if not words:
            raise ValueError("Type some search words to try the setup with.")
        form = request.form.copy()
        form["mode"] = "api"  # trying the API half, whichever way the vendor is searched today
        config = config_from_form(form, stored)
        vendor = setup.parse(identifier or "untitled", config)
    except json.JSONDecodeError as exc:
        out["error"] = f"The JSON could not be read: {exc}"
    except ValueError as exc:
        out["error"] = _plain(exc)
    else:
        limits = vendor.api.limits

        def count() -> None:
            # a trial is a call like any other; an unsaved vendor has no id to count under
            if not identifier:
                return
            with session_scope() as db:
                if usage.of(db, identifier, limits).spent:
                    raise LimitReached("Today's calls are used up, so nothing was asked.")
                usage.add(db, identifier, limits)

        query = QuerySnapshot(
            id="try", Content=words,
            MinimumValue=request.form.get("try_min", type=float) or 0.0,
            MaximumValue=request.form.get("try_max", type=float),
        )
        with httpx.Client(timeout=settings().api_timeout_s, follow_redirects=False) as http:
            outcome = search.run(vendor, query, http, max_calls=1, filtered=False, before_call=count)
        out["outcome"] = outcome
        if outcome.error is not None:
            out["kind"], out["error"] = runview.error_words(outcome.error.type)[1], str(outcome.error)
        if identifier:
            out["used"] = usage.of(get_db(), identifier, limits)
        out["first_item"] = json.dumps(outcome.first_item, indent=2, ensure_ascii=False) if outcome.first_item is not None else ""
    if asked_by_page():
        return render_template("panel/fleet/_try.html", **out)
    return render("panel/fleet/try.html", section="fleet", tabs=tabs(), **out)
