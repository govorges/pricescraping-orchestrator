"""Panel access: optional password, and refusal of cross-site form posts.

The ingest endpoint has its own bearer token and ``/healthz`` must work for container health
checks, so neither goes through here.
"""

from __future__ import annotations

import hmac
from urllib.parse import urlsplit

from flask import Flask, Response, current_app, jsonify, request

from orchestrator.logging import get_logger
from orchestrator.settings import Settings

log = get_logger("orchestrator.security")

_OPEN_ENDPOINTS = {"healthz", "ingest.ingest_scrape_result"}


def same(a: str, b: str) -> bool:
    """Constant-time comparison that accepts non-ASCII input."""
    return hmac.compare_digest(a.encode(), b.encode())


def _cross_site() -> bool:
    """Would this request let another website act with the visitor's credentials? Browsers send
    ``Origin`` with every POST; scripts and curl don't, and carry no ambient credentials."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return False
    origin = request.headers.get("Origin")
    return bool(origin) and urlsplit(origin).netloc != request.host


def _is_reviewer(settings: Settings) -> bool:
    """A reviewer from outside (another Claude) showing REVIEW_TOKEN. It opens the review API and
    nothing else."""
    if not settings.review_token or not (request.blueprint == "review_api"):
        return False
    header = request.headers.get("Authorization", "")
    return header.startswith("Bearer ") and same(header[7:], settings.review_token)


def _guard():
    if request.endpoint in _OPEN_ENDPOINTS:
        return None
    settings: Settings = current_app.config["SETTINGS"]
    reviewer = _is_reviewer(settings)
    if settings.panel_password and not reviewer:
        auth = request.authorization
        ok = (
            auth is not None and auth.type == "basic"
            and same(auth.username or "", settings.panel_username)
            and same(auth.password or "", settings.panel_password)
        )
        if not ok:
            return Response(
                "Sign in to use the panel.\n", 401,
                {"WWW-Authenticate": 'Basic realm="pricescraping", charset="UTF-8"'},
            )
    if _cross_site():
        return jsonify({"error": "cross-site request refused"}), 403
    return None


def init_security(app: Flask, settings: Settings) -> None:
    app.before_request(_guard)
    if not settings.panel_password:
        log.warning("PANEL_PASSWORD is not set: anyone who can reach this port can use the panel")
    if settings.ingest_token == "dev-token":
        log.warning("INGEST_TOKEN is still the development default; set your own before exposing this")
