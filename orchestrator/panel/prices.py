"""Placeholder until the section is written."""

from flask import Blueprint

bp = Blueprint("prices", __name__)


@bp.get("/prices")
def index(**_):
    return "not built yet", 501


@bp.get("/prices/p/<qid>")
def product(**_):
    return "not built yet", 501


@bp.get("/prices/p/<qid>/listings")
def product_listings(**_):
    return "not built yet", 501


@bp.get("/prices/p/<qid>/settings")
def product_settings(**_):
    return "not built yet", 501


@bp.get("/prices/listings")
def listings(**_):
    return "not built yet", 501


@bp.get("/prices/listings/<int:tracked_id>")
def listing(**_):
    return "not built yet", 501


@bp.get("/prices/cost-per-frame")
def cost_per_frame(**_):
    return "not built yet", 501


@bp.get("/prices/new")
def new_product(**_):
    return "not built yet", 501


@bp.get("/prices/categories/<cid>")
def category(**_):
    return "not built yet", 501


@bp.get("/prices/categories/new")
def new_category(**_):
    return "not built yet", 501
