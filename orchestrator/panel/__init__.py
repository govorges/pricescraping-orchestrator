"""The panel: four sections (Today, Prices, Activity, Fleet) in one shared frame.

- ``shell``      the frame: navigation, status strip, formatting, small helpers
- ``attention``  everything that needs a look, and the one endpoint that settles it
- ``review``     what Claude decided about each of those items (``orchestrator.review``)
- ``runview`` / ``upcoming`` / ``workers``  shared read models: how a run, a schedule and a
  worker are described wherever they appear
- ``today`` / ``prices`` / ``activity`` / ``fleet``  one module per section

Section modules use the shared ones and never each other; they link to each other only by
endpoint name.
"""

from __future__ import annotations

from flask import Flask, render_template


def register_panel(app: Flask) -> None:
    from orchestrator import bands
    from orchestrator.panel import (  # noqa: F401 - attention and today add routes to the shell
        activity,
        attention,
        fleet,
        prices,
        review,
        shell,
        today,
    )

    # the dynamic band's ratios, for help text that can't drift from the code
    app.jinja_env.globals["dynamic_band_rule"] = {
        "min_pct": round(bands.MIN_RATIO * 100), "max_x": f"{bands.MAX_RATIO:g}",
        "runs": bands.REFERENCE_RUNS, "min_runs": bands.MIN_REFERENCE_RUNS,
    }
    app.jinja_env.globals.update(shell.GLOBALS)
    app.jinja_env.globals.update(review.GLOBALS)
    app.register_blueprint(shell.bp)
    app.register_blueprint(prices.bp)
    app.register_blueprint(activity.bp)
    app.register_blueprint(fleet.bp)


def not_found():
    """The panel's own 'no such page', inside the frame."""
    return render_template("panel/not_found.html", section=""), 404
