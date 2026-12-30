"""Feed + stats + facets API routes."""

import json
import logging
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import duckdb
from flask import Blueprint, request, jsonify, g
from flask_login import current_user

import discovery
import reader_store
from _paths import DATA_DIR
from views import VIEWS, find_view
from pipeline import topic_activity
from models import get_user_db, get_user_pills
from db import get_db, _arm_statement_timeout, _hours_cutoff
from parsers import (
    parse_enhanced_list, parse_locations, format_timestamp, time_ago,
)
from articles import (
    GlobalCandidatesUnavailable, _api_articles_inner, _feed_cache, _feed_cache_key, _data_version, _BOOT_ID,
    _FEED_TTL_S, _FEED_CACHE_MAX, _parse_date_filters, GAL_COLS, _gal_table,
)

bp = Blueprint("api_feed", __name__)


@bp.route("/api/semantic_search")
def api_semantic_search():
    """Semantic search over the pre-embedded article corpus.

    Query params:
        q: query text (required)
        hours: relative time window (e.g. 24, 168)
        date_from: YYYY-MM-DD
        date_to: YYYY-MM-DD
        domain: filter by source domain (ILIKE substring)
        language: e.g. 'en'
        page, per_page: pagination (default 1, 25)
        k: candidates to retrieve from FAISS (default 2000)

    Returns ranked results with similarity scores. Public — no auth required.
    """
    import semantic_search

    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify({"error": "Missing q parameter"}), 400
    if len(q) > 500:
        return jsonify({"error": "Query too long (max 500 chars)"}), 400

    try:
        page = max(1, int(request.args.get("page", 1)))
        per_page = max(1, min(100, int(request.args.get("per_page", 25))))
        # Default 2000, not 500. This is a search-then-filter design: FAISS
        # ranks globally and the time window is applied afterwards, so a narrow
        # window keeps only the candidates that happen to fall inside it. At
        # k=500 an hours=24 query returned ONE result - it looked broken while
        # working as designed. Measured 2026-07-26: k=100 -> k=2000 costs 0.03s
        # (FAISS is ~90ms flat regardless) and returns 3.5x more results.
        k = max(per_page * page, min(2000, int(request.args.get("k", 2000))))
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid pagination params"}), 400

    # Get top-K candidates from FAISS
    t0 = time.time()
    try:
        candidates = semantic_search.search(q, k=k)
    except Exception as e:
        return jsonify({"error": f"Search backend error: {e}"}), 503
    t_faiss = time.time() - t0

    if not candidates:
        return jsonify({
            "query": q, "articles": [], "total": 0,
            "page": page, "per_page": per_page, "pages": 0,
            "timing_ms": {"faiss": int(t_faiss * 1000)},
        })

    # Build a lookup of url -> score for ranking after DuckDB join
    score_by_url = {url: score for url, score in candidates}
    candidate_urls = list(score_by_url.keys())

    # Filters other than the URL list: built once, reused for every chunk.
    conds = []
    filt_params = []
    bounds = []

    hours, df, dt = _parse_date_filters(request)
    if hours:
        cutoff = _hours_cutoff(hours)
        conds.append("crawled_at >= ?")
        filt_params.append(cutoff)
        bounds.append(cutoff)
    if df is not None:
        conds.append("crawled_at >= ?")
        filt_params.append(df)
        bounds.append(df)
    if dt is not None:
        conds.append("crawled_at <= ?")
        filt_params.append(dt)

    domain = (request.args.get("domain") or "").strip()
    if domain:
        conds.append("domain ILIKE ?")
        filt_params.append(f"%{domain}%")

    language = (request.args.get("language") or "").strip()
    if language:
        conds.append("language = ?")
        filt_params.append(language)

    # Query DuckDB for full article metadata
    con = get_db()
    if con is None:
        return jsonify({"error": "Database busy"}), 503

    # Route to gal_recent when the window allows; this path used to hardcode
    # `FROM gal` (23.7M rows) regardless of window.
    tbl = _gal_table(con, cutoff=max(bounds) if bounds else None)

    # On the full gal table an IN list over ~500 URLs can flip the planner
    # into hash-building the 24M-row side, which OOMs the connection's
    # memory_limit (observed 2026-07-28: k=2000 unbounded -> "failed to pin
    # block", 500 on every default search; k=500 fine; gal_recent fine at any
    # k). k=2000 exists for narrow windows, and those route to gal_recent —
    # so keep it there, and cap the lookup at the top-500 candidates whenever
    # we fall back to gal.
    if tbl == "gal" and len(candidate_urls) > 500:
        candidate_urls = [url for url, _ in candidates[:500]]

    # ONE query with the (possibly capped) IN list. Chunking this at 500 (the
    # CLAUDE.md point-lookup rule) is wrong here and was measurably slower:
    # that rule covers the two-step cache->IN pattern in _fetch_gal_view,
    # where the cache does the narrowing. Here the candidate list is ALREADY
    # bounded, so splitting it just turns one scan into ceil(k/500) scans.
    # Measured on prod 2026-07-26, db ms at k=500/1000/2000:
    #   single IN : 485 / 543 / 559     chunked at 500: 489 / 1006 / 1991
    ph = ",".join(["?"] * len(candidate_urls))
    where = " AND ".join([f"url IN ({ph})"] + conds)

    cancel = _arm_statement_timeout(con)
    t1 = time.time()
    try:
        rows = con.execute(
            f"SELECT {GAL_COLS} FROM {tbl} WHERE {where}",
            candidate_urls + filt_params,
        ).fetchall()
    except Exception as e:
        return jsonify({"error": f"DB query error: {e}"}), 500
    finally:
        try: cancel()
        except Exception: pass
        try: con.close()
        except Exception: pass
    t_db = time.time() - t1

    # Build result list, ranked by similarity score
    cols = ["url", "crawled_at", "domain", "outlet_name", "title",
            "image", "description", "language"]
    articles = []
    for row in rows:
        d = dict(zip(cols, row))
        d["score"] = score_by_url.get(d["url"], 0.0)
        ts = format_timestamp(d.get("crawled_at"))
        d["crawled_at_iso"] = ts.isoformat() if ts else None
        d["time_ago"] = time_ago(ts) if ts else None
        articles.append(d)
    articles.sort(key=lambda a: a["score"], reverse=True)

    total = len(articles)
    pages = (total + per_page - 1) // per_page
    start = (page - 1) * per_page
    page_articles = articles[start:start + per_page]

    return jsonify({
        "query": q,
        "articles": page_articles,
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": pages,
        "k_searched": k,
        "gal_table": tbl,
        "timing_ms": {
            "faiss": int(t_faiss * 1000),
            "db": int(t_db * 1000),
        },
    })


def _reader_views():
    """Apply the same ownership boundary to pills and their aggregates."""
    views = list(VIEWS)
    if current_user.is_authenticated:
        for pill in get_user_pills(current_user.id):
            job_status = pill.get("job_status", "queued")
            pill_type = pill.get("pill_type", "keyword")
            entry = {
                "id": f"custom-{pill['id']}",
                "name": pill["name"],
                "description": f"Custom pill: {pill['name']}",
                "kind": "tag_match",
                "tag_category": f"custom_{pill['id']}",
                "default_hours": 24,
                "group": "My Pills",
                "custom": True,
                "pill_id": pill["id"],
                "pill_type": pill_type,
                "job_status": job_status,
                "article_count": pill.get("article_count", 0),
            }
            if pill_type == "semantic":
                entry["description_text"] = pill.get("description_text", "")
                entry["similarity_threshold"] = pill.get("similarity_threshold", 0.55)
            views.append(entry)
    return views


@bp.route("/api/topic_activity")
def api_topic_activity():
    hours, start, end = _parse_date_filters(request)
    if hours is not None and not 1 <= hours <= 1440:
        return jsonify(error="Invalid time window"), 400
    try:
        data = topic_activity.snapshot()
        now = datetime.utcnow()
        # Static data sets declare themselves; their windows end at the snapshot.
        if data.get("frozen_preview") is True:
            now = datetime.fromisoformat(data["generated_at"].replace("Z", "+00:00")
                                         ).astimezone(timezone.utc).replace(tzinfo=None)
    except (OSError, ValueError):
        return jsonify(error="Topic activity unavailable"), 503
    if hours or (start is None and end is None):
        start = topic_activity.stamp(now - timedelta(hours=hours or 24))
    start = start or 0
    end = end or topic_activity.stamp(now)
    if end < start:
        return jsonify(error="Invalid date range"), 400
    views = _reader_views()
    topics = topic_activity.signals(data, views, start, end, now)
    payload = {"topics": topics, "generated_at": data["generated_at"]}
    if data.get("frozen_preview") is True:
        payload["frozen_preview"] = True
    if request.args.get("hourly") == "1":
        payload["hourly_start"] = topic_activity.add_hourly(data, views, topics)
    response = jsonify(payload)
    response.headers["Cache-Control"] = "private, no-store"
    return response


# Server temporal codes that the Topics explorer may label.
_PREVIEW_SECTIONS = {
    "BROKE_IN_WINDOW": "NEW",
    "MATERIAL_UPDATE": "ONGOING",
    "ONGOING": "ONGOING",
}


@bp.route("/api/topic_previews")
def api_topic_previews():
    """Headlines already chosen for each public topic's cached Now briefing."""
    keys = {"now:" + v["id"]: v["id"] for v in VIEWS if not v.get("custom")}
    con = get_user_db()
    try:
        columns = {row[1] for row in con.execute("PRAGMA table_info(briefing_cache)")}
        # A quiet edition's picks are earlier coverage, not what the topic is developing.
        current = (" AND NOT coalesce(CASE WHEN json_valid(meta_json) "
                   "THEN json_extract(meta_json, '$.quiet') END, 0)") if "meta_json" in columns else ""
        rows = con.execute(
            "SELECT cache_key, generated_at, sources_json FROM briefing_cache "
            "WHERE cache_key IN (" + ",".join("?" for _ in keys) + ")" + current,
            tuple(keys),
        ).fetchall()
    finally:
        con.close()
    topics = {}
    for row in rows:
        try:
            generated = datetime.fromisoformat(row["generated_at"].replace("Z", "+00:00"))
            # briefing_cache stores naive UTC.
            if generated.tzinfo is None:
                generated = generated.replace(tzinfo=timezone.utc)
            age = datetime.now(timezone.utc) - generated
            if not timedelta(0) <= age <= timedelta(hours=24):
                continue
            sources = json.loads(row["sources_json"])
            if not isinstance(sources, list):
                continue
        except (AttributeError, ValueError, TypeError):
            continue
        stories = []
        seen = set()
        for s in sources:
            # Carried stories are context, not what the topic is developing.
            if (not isinstance(s, dict) or not s.get("chosen") or s.get("carried")
                    or not isinstance(s.get("title"), str)):
                continue
            title = s["title"].strip()[:240]
            cluster = s.get("cluster_id") if isinstance(s.get("cluster_id"), str) else ""
            identity = cluster or title.casefold()
            if not title or identity in seen:
                continue
            seen.add(identity)
            section = s.get("section")
            section = _PREVIEW_SECTIONS.get(section, "") if isinstance(section, str) else ""
            stories.append(dict(title=title, cluster=cluster, section=section))
        if stories:
            topics[keys[row["cache_key"]]] = dict(
                age_minutes=int(age.total_seconds() // 60), stories=stories[:30])
    response = jsonify(topics=topics)
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.route("/api/discovery")
def api_discovery():
    """Offline cross-topic search. The index exists only where it has been built."""
    q = (request.args.get("q") or "").strip()
    if not 3 <= len(q) <= 80 or "\x00" in q or not any(c.isalnum() for c in q):
        response, status = jsonify(error="Enter 3 to 80 characters"), 400
    else:
        try:
            response, status = jsonify(discovery.search(DATA_DIR, q)), 200
        except (sqlite3.Error, OSError, TypeError, ValueError):
            logging.getLogger(__name__).warning("Discovery search failed", exc_info=True)
            response, status = jsonify(error="Search is unavailable"), 503
    response.headers["Cache-Control"] = "private, no-store"
    return response, status


@bp.route("/api/views")
def api_views():
    return jsonify({
        "views": _reader_views(),
        "authenticated": current_user.is_authenticated,
        "user": {
            "display_name": current_user.display_name,
            "is_admin": current_user.is_admin,
        } if current_user.is_authenticated else None,
    })


@bp.route("/api/pill_info/<view_id>")
def api_pill_info(view_id):
    """Return what a pill is filtering on — keywords, themes, company
    patterns. Transparency endpoint so users can see the criteria."""
    view = find_view(view_id)
    if not view:
        return jsonify({"error": "Unknown view"}), 404

    info = {"id": view_id, "name": view["name"], "kind": view["kind"]}

    if view["kind"] == "fda_match":
        info["description"] = "Matches articles mentioning FDA-registered medical device companies by name."
        info["source"] = "fda_companies table (from FDA device registration database)"
        con = get_db()
        if con:
            try:
                sample = con.execute(
                    "SELECT firm_name FROM fda_companies ORDER BY product_count DESC LIMIT 20"
                ).fetchall()
                info["sample_companies"] = [r[0] for r in sample]
                info["total_companies"] = con.execute(
                    "SELECT count(*) FROM fda_companies"
                ).fetchone()[0]
            finally:
                con.close()

    elif view["kind"] == "tag_match":
        cat = view.get("tag_category", "")
        info["description"] = view.get("description", "")
        try:
            import importlib, sys
            # repo root = routes/ -> dashboard/ -> repo (this broke silently
            # when the route moved from dashboard/app.py into dashboard/routes/)
            repo_root = str(Path(__file__).resolve().parent.parent.parent)
            if repo_root not in sys.path:
                sys.path.insert(0, repo_root)
            tagger = importlib.import_module("pipeline.tagger")
            cat_conf = tagger.CATEGORIES.get(cat, {})
            info["keywords"] = sorted(cat_conf.get("keywords", []))
            info["gkg_theme_prefixes"] = cat_conf.get("gkg_theme_prefixes", [])
            info["scan_description"] = cat_conf.get("scan_description", False)
            from pipeline.pill_eval import JUDGE_MODEL
            from pipeline.pill_judge import intent_for
            # The semantic search description and the judge's criteria differ.
            criteria = intent_for(cat)
            if cat_conf.get("description") and criteria:
                info["judge_criteria"] = criteria
                info["judge_model"] = JUDGE_MODEL.rsplit("/", 1)[-1]
                info["judge_strict"] = bool(cat_conf.get("judge_strict"))
                info["neg_criteria"] = cat_conf.get("neg_description")
            if cat_conf.get("candidate_source") == "fda_match_cache":
                info["candidate_source"] = "name matches against FDA-registered device companies"
        except Exception as e:
            info["keywords"] = []
            info["error_detail"] = str(e)[:120]

    return jsonify(info)


FEATURED_EVENTS = 12


def _featured_events(con, resp):
    """Rows for the front page's events, so they can be kept before anyone asks."""
    data = resp.get_json(silent=True) if getattr(resp, "status_code", None) == 200 else None
    ids = list(dict.fromkeys(
        a["cluster_id"] for a in (data or {}).get("articles", []) if a.get("cluster_id")))[:FEATURED_EVENTS]
    if not ids:
        return []
    try:
        return con.execute(
            "SELECT cluster_id, rep_url, title, image, size, first_seen, latest_seen, members_json "
            f"FROM clusters WHERE cluster_id IN ({', '.join('?' * len(ids))})", ids).fetchall()
    except duckdb.Error:
        logging.getLogger("dashboard.requests").warning("featured events not prefetched", exc_info=True)
        return []


def _keep_featured(rows):
    """Plain copies without descriptions or topics; a saved page already there is richer."""
    for row in rows:
        if not reader_store.load("event", row[0]):
            reader_store.save("event", row[0], {"row": list(row), "prefetched": True})


@bp.route("/api/articles")
def api_articles():
    """Main API endpoint for article list with filtering.

    Query strategy:
    - If any entity-only filter is set (person/org/theme/location/tone) → GKG only.
    - Otherwise → UNION GKG + GAL, dedup by URL (prefer GKG), sort by date desc.
    """
    from flask import Response
    now = time.time()
    custom_view = request.args.get("view", "").strip().startswith("custom-")
    key = None if custom_view else _feed_cache_key()
    # warm=1 (used by pipeline/warm_feed.py) forces a recompute + re-store so the
    # cache stays warm; it does NOT affect the cache key (not in _FEED_KEYS), so
    # the page's normal request hits the freshly-stored entry.
    warming = request.args.get("warm") == "1"
    hit = _feed_cache.get(key) if key is not None else None
    if hit and hit[0] > now and not warming:
        g._req_phases["feed_cache"] = 0.0  # mark a cache hit in the log
        return Response(hit[1], mimetype="application/json")

    name = reader_store.feed_name(request.args)

    # The last good copy of a public feed; a warm call must see the failure.
    found = reader_store.load("feed", name) if name and not warming else None

    def _saved():
        if not found:
            return None
        data, age = found
        return (jsonify(dict(data, snapshot_age_s=age)), 200,
                {"Cache-Control": "no-store", "X-Snapshot-Age": str(age)})

    def _unavailable(message):
        return _saved() or (jsonify({
            "error": message, "articles": [], "total": 0, "page": 1, "per_page": 50, "pages": 0}), 503)

    con = get_db(max_retries=1) if found else get_db()
    if con is None:
        return _unavailable("Database is busy (backfill in progress). Try again shortly.")

    # The company-news lookup is secondary and must not hold the library for long.
    cancel_timeout = (_arm_statement_timeout(con, 4) if request.args.get("linked_headlines") == "1"
                      else _arm_statement_timeout(con))
    failure, featured = None, []
    try:
        resp = _api_articles_inner(con)
        if key is not None and getattr(resp, "status_code", 200) == 200:
            _feed_cache[key] = (now + _FEED_TTL_S, resp.get_data())
            if len(_feed_cache) > _FEED_CACHE_MAX:
                _feed_cache.pop(min(_feed_cache, key=lambda k: _feed_cache[k][0]), None)
        if warming and name == ":24":
            featured = _featured_events(con, resp)
    except GlobalCandidatesUnavailable:
        failure = 'Global articles temporarily unavailable. Try again shortly.'
    except duckdb.InterruptException:
        failure = "Query timed out server-side. Try a narrower time window."
    except (duckdb.IOException, duckdb.OutOfMemoryException) as exc:
        failure = "Article database temporarily unavailable."
        logging.getLogger("dashboard.requests").warning("feed query failed: %s", type(exc).__name__)
    finally:
        try: cancel_timeout()
        except Exception: pass
        try: con.close()
        except Exception: pass
    # DuckDB is closed before the small store is touched.
    if failure:
        return _unavailable(failure)
    if name and getattr(resp, "status_code", None) == 200:
        reader_store.save("feed", name, resp.get_json(silent=True))
    _keep_featured(featured)
    return resp


_stats_cache = {"at": 0.0, "data": None, "version": None}
_STATS_TTL_S = 1800  # fallback only — data_version is the real invalidator (see _feed_cache_key)



@bp.route("/api/warmstate")
def api_warmstate():
    """Process identity + feed-cache occupancy, for pipeline/warm_feed.py.

    Deliberately touches no database: /api/stats can return 503 while DuckDB is
    busy, and a warm loop that can't tell "cache is cold" from "stats is busy"
    is worse than no probe at all.
    """
    return jsonify({"boot": _BOOT_ID, "entries": len(_feed_cache)})

@bp.route("/api/stats")
def api_stats():
    """Reading feed stats alongside the legacy combined GKG/GAL counters."""
    now = time.time()
    version = _data_version()
    if (_stats_cache["data"] and _stats_cache["version"] == version
            and now - _stats_cache["at"] < _STATS_TTL_S):
        return jsonify(_stats_cache["data"])
    con = get_db()
    if con is None:
        return jsonify({"error": "Database busy", "total_articles": 0, "sources": 0, "latest_ago": "loading..."}), 503
    try:
        # GKG side — primary metadata (earliest/latest come from here)
        gkg_row = con.execute("""
            SELECT count(*), min("V1DATE"), max("V1DATE"),
                   count(DISTINCT "V2SOURCECOMMONNAME")
            FROM gkg
        """).fetchone()
        # Only GAL is browsable in the article feed. Its range can differ from GKG.
        try:
            gal_row = con.execute(
                "SELECT count(*), max(crawled_at), count(DISTINCT domain), min(crawled_at) FROM gal"
            ).fetchone()
        except Exception:
            gal_row = (0, None, 0, None)
    finally:
        con.close()

    latest_dt = format_timestamp(gkg_row[2])
    earliest_dt = format_timestamp(gkg_row[1])
    # Prefer whichever corpus has the newer article for "latest" display.
    gal_earliest = format_timestamp(gal_row[3])
    gal_latest = format_timestamp(gal_row[1])
    if gal_latest and (not latest_dt or gal_latest > latest_dt):
        latest_dt = gal_latest

    data = {
        "total_articles": gkg_row[0] + gal_row[0],
        "gkg_articles": gkg_row[0],
        "gal_articles": gal_row[0],
        "gal_earliest_date": gal_earliest.strftime("%Y-%m-%d") if gal_earliest else None,
        "gal_latest_date": gal_latest.strftime("%Y-%m-%d") if gal_latest else None,
        "gal_latest_ago": time_ago(gal_latest),
        "earliest": str(gkg_row[1]),
        "latest": str(gkg_row[2]),
        "earliest_date": earliest_dt.strftime("%Y-%m-%d") if earliest_dt else None,
        "latest_date": latest_dt.strftime("%Y-%m-%d") if latest_dt else None,
        "earliest_display": earliest_dt.strftime("%b %d, %Y") if earliest_dt else None,
        "latest_display": latest_dt.strftime("%b %d, %Y %H:%M UTC") if latest_dt else None,
        "latest_ago": time_ago(latest_dt),
        "sources": gkg_row[3] + gal_row[2],
        "gkg_sources": gkg_row[3],
        "gal_sources": gal_row[2],
    }
    _stats_cache["at"] = now
    _stats_cache["data"] = data
    _stats_cache["version"] = version
    return jsonify(data)


@bp.route("/api/perf", methods=["POST"])
def api_perf():
    """Receive RUM beacons (real-user front-end timings) and store a capped log."""
    try:
        from models import get_user_db
        payload = request.get_json(force=True, silent=True) or {}
        samples = payload.get("samples") or []
        if not samples:
            return ("", 204)
        ts = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        rows = []
        for s in samples[:40]:
            try:
                rows.append((
                    ts, str(s.get("metric", ""))[:40], float(s.get("value") or 0),
                    str(s.get("view") or "")[:60], int(s.get("hours") or 0),
                ))
            except (TypeError, ValueError):
                continue
        if rows:
            uc = get_user_db()
            uc.executemany(
                "INSERT INTO perf_samples (ts, metric, value, view, hours) VALUES (?, ?, ?, ?, ?)",
                rows,
            )
            # keep the table bounded (~last 20k samples)
            uc.execute("DELETE FROM perf_samples WHERE id < (SELECT max(id) - 20000 FROM perf_samples)")
            uc.commit()
            uc.close()
    except Exception:
        pass
    return ("", 204)



# ── visitor notes ────────────────────────────────────────────────────────────
# A public, unauthenticated box on /about. Public write endpoints attract spam,
# so: a honeypot field bots fill and humans never see, a per-IP hourly cap, hard
# length limits, and a bounded table. The IP is stored only as a salted hash —
# enough to rate-limit, not enough to identify anyone.
_NOTE_MAX = 2000
_NOTE_PER_IP_HOUR = 3


def _note_ip_hash():
    import hashlib
    ip = (request.headers.get("CF-Connecting-IP")
          or request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
          or request.remote_addr or "?")
    # Salt rotates daily, so the hash cannot link a visitor across days.
    salt = datetime.utcnow().strftime("%Y-%m-%d")
    return hashlib.sha256(f"{salt}:{ip}".encode()).hexdigest()[:32]


@bp.route("/api/note", methods=["POST"])
def api_note():
    """Accept a short note from a visitor on the About page."""
    from models import get_user_db
    payload = request.get_json(force=True, silent=True) or {}

    # Honeypot: a hidden field. Anything that fills it is not a person.
    if (payload.get("website") or "").strip():
        return jsonify({"ok": True}), 200          # lie politely to the bot

    note = (payload.get("note") or "").strip()
    contact = (payload.get("contact") or "").strip()[:200]
    if not note:
        return jsonify({"ok": False, "error": "empty"}), 400
    if len(note) > _NOTE_MAX:
        return jsonify({"ok": False, "error": "too long"}), 400

    iph = _note_ip_hash()
    try:
        uc = get_user_db()
        uc.execute("""CREATE TABLE IF NOT EXISTS visitor_notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, note TEXT,
            contact TEXT, ip_hash TEXT, ua TEXT, seen INTEGER DEFAULT 0)""")
        recent = uc.execute(
            "SELECT count(*) FROM visitor_notes WHERE ip_hash = ? "
            "AND ts >= datetime('now','-1 hour')", (iph,)).fetchone()[0]
        if recent >= _NOTE_PER_IP_HOUR:
            uc.close()
            return jsonify({"ok": False, "error": "rate"}), 429
        uc.execute(
            "INSERT INTO visitor_notes (ts, note, contact, ip_hash, ua) "
            "VALUES (?, ?, ?, ?, ?)",
            (datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"), note[:_NOTE_MAX],
             contact, iph, (request.headers.get("User-Agent") or "")[:200]))
        uc.execute("DELETE FROM visitor_notes WHERE id < "
                   "(SELECT max(id) - 5000 FROM visitor_notes)")
        uc.commit()
        uc.close()
    except Exception:
        return jsonify({"ok": False, "error": "server"}), 500
    return jsonify({"ok": True}), 200


# Facets cache for GAL — refreshed lazily with a 10-min TTL.
_facets_cache = {"at": 0.0, "data": None}
_FACETS_TTL_S = 600
_FACETS_MEMORY_LIMIT = "4GB"
req_log = logging.getLogger("dashboard.requests")


def _query_gal_facets(con):
    """Build the complete facet payload, or raise without a partial result."""
    # Top 30 languages by count. Limit to those with meaningful volume.
    lang_rows = con.execute("""
        SELECT COALESCE(NULLIF(language, ''), NULL) AS lang, count(*) AS n
        FROM gal
        WHERE lang IS NOT NULL
        GROUP BY lang
        HAVING n >= 1000
        ORDER BY n DESC
        LIMIT 30
    """).fetchall()
    outlet_rows = con.execute("""
        SELECT outlet_name, count(*) AS n
        FROM gal
        WHERE outlet_name IS NOT NULL AND length(outlet_name) > 0
        GROUP BY outlet_name
        ORDER BY n DESC
        LIMIT 100
    """).fetchall()
    total = con.execute("SELECT count(*) FROM gal").fetchone()[0]
    return {
        "languages": [
            {"code": r[0], "name": _LANG_NAMES.get(r[0], r[0]), "count": r[1]}
            for r in lang_rows
        ],
        "top_outlets": [{"name": r[0], "count": r[1]} for r in outlet_rows],
        "total": total,
    }


@bp.route("/api/gal_facets")
def api_gal_facets():
    """Return language and top-outlet facets for the GAL source. Cached
    for 10 minutes to avoid repeated count-distinct queries."""
    now = time.time()
    if _facets_cache["data"] and now - _facets_cache["at"] < _FACETS_TTL_S:
        return jsonify(_facets_cache["data"])

    con = get_db()
    if con is None:
        return jsonify({"error": "Database busy"}), 503
    try:
        # Only these two cold, full-corpus scans get more headroom. Keep the
        # tighter default on every feed connection.
        con.execute(f"SET memory_limit='{_FACETS_MEMORY_LIMIT}'")
        data = _query_gal_facets(con)
    except Exception:
        # The scheduled task discards Flask's stderr; retain the real DuckDB
        # failure beside the request's 500 timing for the next diagnosis.
        req_log.exception("GET /api/gal_facets query failed")
        raise
    finally:
        con.close()

    _facets_cache["at"] = now
    _facets_cache["data"] = data
    return jsonify(data)


# Minimal ISO-code → human label map for the language dropdown. Covers the
# top languages found in GAL. Unknown codes fall back to the raw code.
_LANG_NAMES = {
    "en": "English", "es": "Spanish", "de": "German", "it": "Italian",
    "zh": "Chinese", "zh-Hant": "Chinese (Traditional)",
    "ru": "Russian", "tr": "Turkish", "el": "Greek",
    "fr": "French", "ar": "Arabic", "pt": "Portuguese",
    "vi": "Vietnamese", "ja": "Japanese", "ro": "Romanian",
    "id": "Indonesian", "uk": "Ukrainian", "et": "Estonian",
    "ko": "Korean", "sr": "Serbian", "pl": "Polish",
    "sq": "Albanian", "da": "Danish", "hi": "Hindi",
    "hr": "Croatian", "nl": "Dutch", "sv": "Swedish",
    "cs": "Czech", "fi": "Finnish", "no": "Norwegian",
    "bg": "Bulgarian", "sk": "Slovak", "he": "Hebrew",
    "th": "Thai", "fa": "Persian", "hu": "Hungarian",
}


@bp.route("/api/top_entities")
def api_top_entities():
    """Top persons, orgs, themes, locations for filter suggestions."""
    con = get_db()
    if con is None:
        return jsonify({"error": "Database busy"}), 503
    hours = request.args.get("hours", 24, type=int)
    cutoff = datetime.utcnow() - timedelta(hours=hours)
    cutoff_ts = int(cutoff.strftime("%Y%m%d%H%M%S"))

    # Sample recent articles and extract top entities
    rows = con.execute("""
        SELECT "V2ENHANCEDPERSONS", "V2ENHANCEDORGANIZATIONS",
               "V2ENHANCEDTHEMES", "V2ENHANCEDLOCATIONS", "V2SOURCECOMMONNAME"
        FROM gkg
        WHERE "V1DATE" >= ?
        ORDER BY "V1DATE" DESC
        LIMIT 2000
    """, [cutoff_ts]).fetchall()

    persons = {}
    orgs = {}
    themes = {}
    locations = {}
    sources = {}

    for row in rows:
        for name in parse_enhanced_list(row[0]):
            persons[name] = persons.get(name, 0) + 1
        for name in parse_enhanced_list(row[1]):
            orgs[name] = orgs.get(name, 0) + 1
        for name in parse_enhanced_list(row[2]):
            # Clean up theme names for display
            themes[name] = themes.get(name, 0) + 1
        for loc in parse_locations(row[3]):
            locations[loc["name"]] = locations.get(loc["name"], 0) + 1
        if row[4]:
            sources[row[4]] = sources.get(row[4], 0) + 1

    def top_n(d, n=20):
        return [{"name": k, "count": v} for k, v in
                sorted(d.items(), key=lambda x: -x[1])[:n]]

    con.close()
    return jsonify({
        "persons": top_n(persons),
        "organizations": top_n(orgs),
        "themes": top_n(themes),
        "locations": top_n(locations),
        "sources": top_n(sources),
    })
