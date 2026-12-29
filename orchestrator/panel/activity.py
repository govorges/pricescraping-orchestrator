"""Placeholder until the section is written."""

from flask import Blueprint

bp = Blueprint("activity", __name__)


@bp.get("/activity")
def timeline(**_):
    return "not built yet", 501


@bp.get("/activity/runs/<job_id>")
def run(**_):
    return "not built yet", 501


@bp.get("/activity/review")
def review(**_):
    return "not built yet", 501


@bp.get("/activity/schedules")
def schedules(**_):
    return "not built yet", 501


@bp.get("/activity/rules")
def rules(**_):
    return "not built yet", 501


@bp.post("/activity/schedules/<kind>/<int:sid>/run")
def schedule_run(kind, sid):
    return "not built yet", 501
