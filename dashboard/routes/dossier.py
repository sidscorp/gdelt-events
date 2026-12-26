"""Prototype Two-Track Storyline Dossier routes (/dossier and /api/dossier).

Strictly read-only against data/knowledge_graph.db. Gracefully returns an empty
state if knowledge_graph.db has not been built yet.
"""
from __future__ import annotations

import sys
from pathlib import Path

from flask import Blueprint, jsonify, render_template, request

from _paths import DATA_DIR

_REPO = Path(__file__).resolve().parent.parent.parent
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from pipeline import graph_schema as gs  # noqa: E402

bp = Blueprint("dossier", __name__)


def _load_payload(stage: str | None = None, topic: str | None = None) -> dict:
    p = gs.db_path(DATA_DIR)
    if not p.exists():
        return {
            "dossiers": [],
            "summary": {
                "converged": 0, "uncovered_primary": 0,
                "edges_by_method": {}, "last_run": None,
            },
        }
    con = gs.connect(DATA_DIR, read_only=True)
    try:
        return gs.read_dossiers(con, stage=stage, topic=topic, limit=40)
    finally:
        con.close()


@bp.route("/dossier")
def dossier_page():
    stage = (request.args.get("stage") or "").strip() or None
    topic = (request.args.get("topic") or "").strip() or None
    data = _load_payload(stage=stage, topic=topic)
    return render_template(
        "dossier.html",
        dossiers=data["dossiers"],
        summary=data["summary"],
        active_stage=stage or "all",
        active_topic=topic or "",
    )


@bp.route("/api/dossier")
def api_dossier():
    stage = (request.args.get("stage") or "").strip() or None
    topic = (request.args.get("topic") or "").strip() or None
    return jsonify(_load_payload(stage=stage, topic=topic))
