"""Placeholder until the section is written."""

from flask import Blueprint

bp = Blueprint("fleet", __name__)


@bp.get("/fleet")
def index(**_):
    return "not built yet", 501


@bp.get("/fleet/vendors")
def vendors(**_):
    return "not built yet", 501


@bp.get("/fleet/vendors/<identifier>")
def vendor(**_):
    return "not built yet", 501


@bp.get("/fleet/storage")
def storage(**_):
    return "not built yet", 501


@bp.get("/fleet/workers/new")
def new_worker(**_):
    return "not built yet", 501


@bp.get("/fleet/provision/<op_id>")
def provision(**_):
    return "not built yet", 501
