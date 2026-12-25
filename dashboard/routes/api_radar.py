"""Under the Radar pilot: serve cached editorial or discovery picks.

GET /api/radar is strictly read-only and NEVER invokes a model. When a fresh
editorial pass exists in ``radar_cache`` (and ``?mode=discovery`` is not
requested), it serves those 0-3 curated cards with zero DuckDB queries.
Otherwise it falls back to deterministic discovery with Main Stories excluded,
bounded by a short in-process cache keyed on ``data_version``.

POST /api/radar requires the host-local worker token (``X-GDELT-Briefing-Token``)
and runs the bounded single-call editorial stage, closing DuckDB before model I/O.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone

import duckdb
from flask import Blueprint, jsonify, request

from articles import _data_version
from briefing_access import worker_authorized
from db import get_db
from pipeline.prewarm_briefings import radar_prewarm_due
from radar_discovery import discover
from radar_editorial import generate_editorial, main_story_exclusions, read_radar_cache
from views import UNDER_THE_RADAR_VIEWS

bp = Blueprint("api_radar", __name__)
log = logging.getLogger("dashboard.api_radar")

RADAR_PICKS = 3
_DISCOVERY_TTL_S = 300
_DISCOVERY_CACHE_MAX = 16
_discovery_lock = threading.Lock()
_discovery_cache: dict[tuple, tuple[float, dict]] = {}


def _clear_discovery_cache() -> None:
    """Clear the in-process discovery cache (primarily for tests)."""
    with _discovery_lock:
        _discovery_cache.clear()


def _discovery_payload(view_id: str) -> dict | None:
    main_links, main_titles, main_gen_at = main_story_exclusions(view_id)
    cache_key = (view_id, _data_version(), main_gen_at)
    now_mono = time.monotonic()

    with _discovery_lock:
        cached = _discovery_cache.get(cache_key)
        if cached and (now_mono - cached[0]) < _DISCOVERY_TTL_S:
            return cached[1]

    con = get_db()
    if con is None:
        return None
    try:
        as_of = datetime.now(timezone.utc)
        candidates = discover(con, view_id, as_of, main_links, main_titles)[:RADAR_PICKS]
    except duckdb.Error as exc:
        log.warning("radar discovery failed for view=%r: %s", view_id, exc)
        return None
    finally:
        con.close()

    picks = [{
        "title": c["title"],
        "url": c["link"],
        "outlet": c["outlet"],
        "estimated_original_reports": c["estimated_original_reports"],
    } for c in candidates]
    payload = {
        "view": view_id,
        "mode": "discovery",
        "picks": picks,
        "count": len(picks),
    }

    with _discovery_lock:
        if len(_discovery_cache) >= _DISCOVERY_CACHE_MAX:
            oldest = min(_discovery_cache, key=lambda k: _discovery_cache[k][0])
            _discovery_cache.pop(oldest, None)
        _discovery_cache[cache_key] = (now_mono, payload)
    return payload


def _pick_payload(view_id: str, *, force_mode: str | None = None) -> dict | None:
    if force_mode != "discovery":
        editorial = read_radar_cache(view_id)
        if editorial is not None:
            return {
                "view": editorial["view"],
                "mode": "editorial",
                "picks": editorial["picks"],
                "count": editorial["count"],
                "generated_at": editorial["generated_at"],
            }
        if force_mode == "editorial":
            return {
                "view": view_id,
                "mode": "editorial",
                "picks": [],
                "count": 0,
                "generated_at": None,
            }
    return _discovery_payload(view_id)


@bp.route("/api/radar", methods=["GET", "POST"])
def api_radar():
    view_id = (request.args.get("view") or "").strip()
    if view_id not in UNDER_THE_RADAR_VIEWS:
        return jsonify({"error": "Not an Under the Radar pilot view"}), 404

    if request.method == "POST":
        if not worker_authorized(request.headers):
            return jsonify({"error": "Scheduled generation authorization required"}), 403
        prewarm = request.args.get("prewarm") == "1"
        refresh = request.args.get("refresh") == "1"
        if prewarm and not refresh:
            cached = read_radar_cache(view_id, max_age_s=None)
            if cached and not radar_prewarm_due(cached.get("generated_at")):
                return jsonify({
                    "view": cached["view"],
                    "mode": "editorial",
                    "picks": cached["picks"],
                    "count": cached["count"],
                    "generated_at": cached["generated_at"],
                    "candidate_count": cached.get("candidate_count", 0),
                    "cached": True,
                    "last_attempt_outcome": "skipped_fresh",
                })
        try:
            result = generate_editorial(view_id)
        except duckdb.Error as exc:
            log.warning("radar editorial db busy for view=%r: %s", view_id, exc)
            return jsonify({
                "view": view_id,
                "error": "database busy",
                "last_attempt_outcome": "failed:db_busy",
            }), 503
        except Exception as exc:
            log.warning("radar editorial generation failed for view=%r: %s", view_id, exc)
            code = "db_busy" if "DuckDB unavailable" in str(exc) else "editorial"
            return jsonify({
                "view": view_id,
                "error": "editorial generation failed",
                "last_attempt_outcome": f"failed:{code}",
            }), 503
        return jsonify({
            "view": result["view"],
            "mode": "editorial",
            "picks": result["picks"],
            "count": result["count"],
            "generated_at": result["generated_at"],
            "candidate_count": result["candidate_count"],
            "cached": False,
            "last_attempt_outcome": "ok",
        })

    mode = (request.args.get("mode") or "").strip().lower() or None
    if mode not in (None, "editorial", "discovery"):
        return jsonify({"error": "Invalid radar mode"}), 400
    payload = _pick_payload(view_id, force_mode=mode)
    if payload is None:
        return jsonify({"view": view_id, "picks": [], "count": 0, "error": "unavailable"}), 503
    return jsonify(payload)
