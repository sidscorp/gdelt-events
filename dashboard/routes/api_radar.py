"""Under the Radar pilot: serve discovery picks for the Now pane.

Read-only and deterministic — no model calls on a reader page visit. The
editorial stage (a scheduled model pass) will later replace these top-N picks
with curated 0–3 cards and add the "why it belongs here" line; until then the
pane shows the top discovery candidates, marked pilot.
"""
from datetime import datetime, timezone

from flask import Blueprint, jsonify, request

from db import get_db
from views import UNDER_THE_RADAR_VIEWS
from radar_discovery import discover

bp = Blueprint("api_radar", __name__)

RADAR_PICKS = 3


def _pick_payload(view_id):
    con = get_db()
    if con is None:
        return None
    try:
        as_of = datetime.now(timezone.utc)
        candidates = discover(con, view_id, as_of)[:RADAR_PICKS]
    finally:
        con.close()
    picks = [{
        "title": c["title"],
        "url": c["link"],
        "outlet": c["outlet"],
        "estimated_original_reports": c["estimated_original_reports"],
    } for c in candidates]
    return {"view": view_id, "picks": picks, "count": len(picks)}


@bp.route("/api/radar")
def api_radar():
    view_id = request.args.get("view") or ""
    if view_id not in UNDER_THE_RADAR_VIEWS:
        return jsonify({"error": "Not an Under the Radar pilot view"}), 404
    payload = _pick_payload(view_id)
    if payload is None:
        return jsonify({"view": view_id, "picks": [], "count": 0, "error": "unavailable"}), 503
    return jsonify(payload)
