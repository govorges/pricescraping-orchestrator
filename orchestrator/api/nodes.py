"""Node lifecycle API — list (reconciled), provision, scale, delete."""

from __future__ import annotations

from flask import Blueprint, current_app, jsonify, request
from sqlalchemy import select

from orchestrator import get_db
from orchestrator.logging import get_logger
from orchestrator.models import Node
from orchestrator.provisioning import NodeSpec, ProvisioningError
from orchestrator.provisioning.sync import open_provisioner, save_node, sync_nodes

log = get_logger("orchestrator.api.nodes")
bp = Blueprint("nodes", __name__, url_prefix="/api/v1/nodes")


def node_dict(n: Node) -> dict:
    return {
        "id": n.id,
        "provider": n.provider,
        "status": n.status,
        "replicas_desired": n.replicas_desired,
        "replicas_running": n.replicas_running,
        "image": n.image,
        "meta": n.meta,
        "created_at": n.created_at.isoformat() if n.created_at else None,
        "last_seen_at": n.last_seen_at.isoformat() if n.last_seen_at else None,
    }


def _settings():
    return current_app.config["SETTINGS"]


def _refresh_from_provider(db) -> None:
    """Best-effort: pull live node state into the DB before listing."""
    settings = _settings()
    try:
        with open_provisioner(settings) as provisioner:
            sync_nodes(db, provisioner.list_nodes(), settings.provider)
    except ProvisioningError as exc:
        log.warning("node list not refreshed: %s", exc)
        return
    db.commit()


@bp.get("")
def list_nodes():
    db = get_db()
    if request.args.get("refresh", "1") != "0":
        _refresh_from_provider(db)
    rows = db.scalars(select(Node).order_by(Node.id)).all()
    return jsonify([node_dict(n) for n in rows])


@bp.post("")
def create_node():
    body = request.get_json(silent=True) or {}
    settings = _settings()
    try:
        spec = NodeSpec(
            image=body.get("image") or settings.worker_image,
            replicas=int(body.get("replicas", 1)),
            env=body.get("env") or {},
            cpu=body.get("cpu"),
            memory_mb=body.get("memory_mb"),
            gpu_class=body.get("gpu_class"),
            name=body.get("name"),
            target=body.get("target"),
        )
    except (TypeError, ValueError):
        return jsonify({"error": "replicas must be a whole number"}), 400
    try:
        with open_provisioner(settings) as provisioner:
            info = provisioner.create_node(spec)
    except ProvisioningError as exc:
        return jsonify({"error": str(exc)}), 502
    db = get_db()
    row = save_node(db, info)
    db.commit()
    return jsonify(node_dict(row)), 201


@bp.post("/<node_id>/scale")
def scale_node(node_id: str):
    body = request.get_json(silent=True) or {}
    try:
        replicas = int(body["replicas"])
    except (KeyError, TypeError, ValueError):
        return jsonify({"error": "replicas is required and must be a whole number"}), 400
    try:
        with open_provisioner(_settings()) as provisioner:
            info = provisioner.scale(node_id, replicas)
    except ProvisioningError as exc:
        return jsonify({"error": str(exc)}), 502
    db = get_db()
    save_node(db, info)
    db.commit()
    return jsonify(info.as_dict())


@bp.delete("/<node_id>")
def delete_node(node_id: str):
    try:
        with open_provisioner(_settings()) as provisioner:
            provisioner.delete_node(node_id)
    except ProvisioningError as exc:
        return jsonify({"error": str(exc)}), 502
    db = get_db()
    if row := db.get(Node, node_id):
        db.delete(row)
        db.commit()
    return "", 204
