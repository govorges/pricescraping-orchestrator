"""Fleet: where results are stored, and its backups."""

from __future__ import annotations

from flask import flash, redirect, request, send_file, url_for

from orchestrator import dbadmin, get_db
from orchestrator.panel import fmt
from orchestrator.panel.fleet import bp, storage_facts, tabs
from orchestrator.panel.shell import back, render, settings

# What each kind of table is, in the page's words.
KIND_WORDS = {"config": "Setup", "durable": "Kept for good", "ephemeral": "Pruned with age"}
TABLE_WORDS = {
    "vendor": "Vendors", "category": "Categories", "query_object": "Products", "schedule": "Product schedules",
    "category_schedule": "Category schedules", "job": "Run records", "price_observation": "Run summaries",
    "listing": "Listings seen, per run", "dropped_listing": "Listings left out, per run",
    "tracked_listing": "Tracked listings", "listing_price_point": "Price points",
    "anomaly": "Things flagged for review", "node": "Worker groups",
}
MIN_PURGE_DAYS = 7


@bp.get("/fleet/storage")
def storage():
    db = get_db()
    s = settings()
    return render(
        "panel/fleet/storage.html", section="fleet", tabs=tabs(), facts=storage_facts(db), info=dbadmin.db_info(s),
        counts=dbadmin.table_counts(db), backups=dbadmin.list_backups(s), kind_words=KIND_WORDS, table_words=TABLE_WORDS,
        min_purge_days=MIN_PURGE_DAYS,
    )


@bp.post("/fleet/storage/backup")
def backup():
    try:
        made = dbadmin.create_backup(settings())
    except ValueError as exc:
        flash(str(exc), "error")
    else:
        flash(f"Backup {made.name} is written ({fmt.size(made.size_bytes)})", "ok")
    return back(url_for("fleet.storage"))


@bp.get("/fleet/storage/backups/<name>")
def download_backup(name: str):
    folder = dbadmin.backups_dir(settings())
    target = (folder / name).resolve() if folder else None
    if target is None or target.parent != folder.resolve() or not target.exists():
        flash("That backup no longer exists", "error")
        return redirect(url_for("fleet.storage"), 303)
    return send_file(target, as_attachment=True, download_name=name)


@bp.post("/fleet/storage/backups/<name>/delete")
def delete_backup(name: str):
    if dbadmin.delete_backup(settings(), name):
        flash(f"Backup {name} is deleted", "ok")
    else:
        flash("That backup no longer exists", "error")
    return back(url_for("fleet.storage"))


@bp.post("/fleet/storage/tidy")
def tidy():
    """Give back the disk space deleted rows still hold."""
    try:
        dbadmin.vacuum(settings())
    except ValueError as exc:
        flash(str(exc), "error")
    else:
        flash("The database file is compacted", "ok")
    return back(url_for("fleet.storage"))


@bp.post("/fleet/storage/prune")
def prune():
    days = request.form.get("older_than_days", type=int)
    if days is None:
        flash("Give the age in whole days", "error")
    elif days < MIN_PURGE_DAYS:
        flash(f"Nothing newer than {MIN_PURGE_DAYS} days is deleted from here", "error")
    else:
        db = get_db()
        result = dbadmin.purge_old(db, older_than_days=days)
        db.commit()
        flash(
            f"Deleted {fmt.count(result['jobs_deleted'], 'run record')} and "
            f"{fmt.count(result['observations_deleted'], 'run summary', 'run summaries')} older than {days} days. "
            "Tracked listings and their price history were not touched", "ok",
        )
    return back(url_for("fleet.storage"))
