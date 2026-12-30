"""Entrypoint: ``python -m orchestrator [--scheduler] [--create-all] [--review]``.

``--scheduler`` runs the APScheduler loop in-process (run exactly one such
process). ``--create-all`` creates tables from the ORM metadata instead of
requiring ``alembic upgrade head`` — handy for the fastest local loop.
"""

from __future__ import annotations

import argparse

import waitress

from orchestrator import create_app
from orchestrator.db import create_all
from orchestrator.logging import get_logger
from orchestrator.settings import get_settings

log = get_logger("orchestrator.main")


def main() -> None:
    parser = argparse.ArgumentParser(prog="orchestrator")
    parser.add_argument("--scheduler", action="store_true", help="run the in-process scheduler")
    parser.add_argument("--create-all", action="store_true", help="create tables then serve")
    parser.add_argument("--review", action="store_true",
                        help="have Claude review what needs a look once, print its decisions, and exit")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args()

    settings = get_settings()
    if args.create_all:
        create_all()
        log.info("created tables for %s", settings.database_url)

    if args.review:
        raise SystemExit(review_once(create_app(settings)))

    app = create_app(settings, start_scheduler=args.scheduler)
    host, port = args.host or settings.host, args.port or settings.port
    log.info("serving on http://%s:%d", host, port)
    waitress.serve(app, host=host, port=port, threads=8, ident=None)


def review_once(app) -> int:
    """One pass of the built-in reviewer, in the foreground. Returns the exit status."""
    from sqlalchemy import select

    from orchestrator import get_db
    from orchestrator.models import ReviewDecision
    from orchestrator.review import claude, passes

    ok, why = claude.available(app.config["SETTINGS"])
    if not ok:
        print(why)
        return 2
    with app.test_request_context("/"):
        run = passes.start(app, trigger="cli", in_thread=False)
        if run is None:
            print("Nothing new to review.")
            return 0
        db = get_db()
        for d in db.scalars(select(ReviewDecision).where(ReviewDecision.run_id == run.id).order_by(ReviewDecision.id)):
            print(f"[{d.status}] {d.item_title}\n    {d.action_label}: {d.finding} {d.reasoning}")
            if d.next_step:
                print(f"    Next: {d.next_step}")
        if run.status == "failed":
            print(f"Stopped: {run.error}")
            return 1
    return 0


if __name__ == "__main__":
    main()
