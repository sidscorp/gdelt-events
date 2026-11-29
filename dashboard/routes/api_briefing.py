"""AI briefing + FDA events API routes.

Two products are generated (2026-11-25): Now (per view, ~3h cadence) and the
canonical Daily Recap (per view, per completed UTC day). GET is always
cache-only. Generation is a POST with the host-local worker token and is gated
by the CURATED_VIEWS allow-list. Legacy per-window briefings are read-only.
"""

import json
import re
import threading
import hashlib
from datetime import datetime, timedelta

from flask import Blueprint, request, jsonify
from briefing_access import parse_key, worker_authorized

import time as _time

from db import get_db
from pipeline.prewarm_briefings import fresh_s
from briefing import (
    BRIEFING_MODEL,
    _build_daily_prompt, _build_now_prompt,
    _fetch_daily_events, _fetch_now_events,
    _normalize_daily, _normalize_now, _quiet_now_briefing, _quiet_background,
    _select_events, _select_now, classify_now, previous_now, _utc_stamp,
    _frame_now_briefing,
    claim_daily_generation, daily_archive_page, daily_bounds, daily_period_label,
    finish_daily_generation, get_daily_state, get_now_state, now_cache_key,
    daily_cache_key, read_briefing_cache, record_now_attempt,
    _generate_briefing,
    BriefingGenerationError, get_briefing_attempt,
    get_threads, record_briefing_history, update_threads_async,
    should_update_threads, validate_now_output,
    NOW_FRESH_S, NOW_LOOKBACK_H, DAILY_MAX_ITEMS,
    PRODUCT_NOW, PRODUCT_DAILY, PRODUCT_WINDOW,
)

bp = Blueprint("api_briefing", __name__)


def _freshness_fields(view_id, hours, generated_at, next_at=None):
    """Attempt state for the reader's freshness line.

    ``next_eligible_at`` is the next *scheduled* run allowed to refresh this
    product — not ``generated_at + ttl``. For legacy window briefings it is
    None: no scheduled run warms those any more, so promising one would be a
    lie. Now passes the next cadence slot.

    Returns nulls rather than failing: an install with no recorded attempts, or
    an unreadable schedule, must still serve the briefing.
    """
    attempt = get_briefing_attempt(view_id, hours) or {}
    return {
        "last_attempt_at": attempt.get("last_attempt_at"),
        "last_attempt_outcome": attempt.get("last_attempt_outcome"),
        "consecutive_failures": int(attempt.get("consecutive_failures") or 0),
        "next_eligible_at": next_at,
    }


def _next_now_run():
    """The next cadence slot as a UTC stamp, or None. Never raises."""
    try:
        from pipeline.prewarm_briefings import next_run_at
        nxt = next_run_at(3, datetime.utcnow())
        return nxt.strftime("%Y-%m-%d %H:%M:%S") if nxt else None
    except Exception:
        return None


def _now_freshness_fields(view_id, next_at=None):
    attempt = get_now_state(view_id) or {}
    return {
        "last_attempt_at": attempt.get("last_attempt_at"),
        "last_attempt_outcome": attempt.get("last_attempt_outcome"),
        "consecutive_failures": int(attempt.get("consecutive_failures") or 0),
        "next_eligible_at": next_at,
    }


def _allowed_product_view(view_id):
    """Generation and reads are limited to the curated allow-list."""
    from pipeline.prewarm_briefings import CURATED_VIEWS
    return view_id in CURATED_VIEWS


def _clean_view_id(raw, *, required=False):
    view_id = (raw or "").strip()
    if view_id and not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", view_id):
        raise ValueError("Invalid briefing view")
    if required and not view_id:
        raise ValueError("view is required")
    return view_id


def _now_age_s(generated_at):
    try:
        return int((datetime.utcnow()
                    - datetime.strptime(generated_at, "%Y-%m-%d %H:%M:%S")).total_seconds())
    except (TypeError, ValueError):
        return None

# One scheduled generation at a time in the single Waitress process. Public
# requests never enter this guard or invoke the model. Multiple server processes
# require a shared lock before enabling generation on them.
_regen_lock = threading.Lock()
_regen_in_flight: set = set()


REGEN_MAX_CONCURRENT = 2


def _try_start_regen(cache_key: str) -> bool:
    """Acquire a regeneration slot. True if this caller should generate.

    Per cache key, with a small global cap. The previous rule was ONE global slot,
    so a generation that outlived its caller's timeout (prewarm aborts at its
    client timeout while the server keeps working) blocked every following combo
    with `failed:busy` -- 77 of 80 combos in nine minutes on 2026-11-23, and the
    reason region briefings sat a day or more old. Refusing the SAME key twice is
    still correct; the cap bounds concurrent model streams.
    """
    with _regen_lock:
        if cache_key in _regen_in_flight:
            return False
        if len(_regen_in_flight) >= REGEN_MAX_CONCURRENT:
            return False
        _regen_in_flight.add(cache_key)
        return True


def _finish_regen(cache_key: str):
    """Release regeneration slot."""
    with _regen_lock:
        _regen_in_flight.discard(cache_key)


@bp.route("/api/briefing", methods=["GET", "POST"])
def api_briefing():
    """Cache-only reads of retired per-window briefings.

    POST is refused. Window generation was retired on 2026-11-25 in favour of
    /api/now (coverage delta) and /api/daily (canonical completed-day recap).
    Every existing window cache and history row stays readable, so old links and
    the Bluesky reader keep working; nothing writes new ones.
    """
    from flask import Response

    try:
        view_id, hours = parse_key(request.args)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    stream = request.args.get("stream", "0") == "1"
    refresh = request.args.get("refresh") == "1"
    prewarm = request.args.get("prewarm") == "1"

    if (refresh or prewarm) and not worker_authorized(request.headers):
        return jsonify({"error": "Scheduled generation authorization required"}), 403
    if request.method == "POST":
        return jsonify({
            "error": "Window briefings are no longer generated; use /api/now or /api/daily",
            "product": PRODUCT_WINDOW,
        }), 400

    cache_key = f"{view_id or '_all'}:{hours}"
    cached = read_briefing_cache(cache_key)
    is_stale = True
    if cached:
        age_s = _now_age_s(cached[2])
        is_stale = age_s is None or age_s >= fresh_s(hours)

    freshness = _freshness_fields(view_id, hours, cached[2] if cached else None)
    payload = {
        "briefing": cached[0] if cached else None,
        "sources": cached[3] if cached else [],
        "article_count": cached[1] if cached else 0,
        "generated_at": cached[2] if cached else None,
        "cache_ttl_s": fresh_s(hours), "cached": bool(cached),
        "stale": is_stale, "view": view_id or None, "hours": hours,
        "product": PRODUCT_WINDOW,
        **freshness,
    }
    if not cached:
        payload["error"] = "No cached briefing for this retired window; use /api/now"
    if not stream:
        return jsonify(payload), (200 if cached else 503)

    def cached_stream():
        if cached:
            yield f"data: {json.dumps({'sources': cached[3]})}\n\n"
            yield (f"data: {json.dumps({'text': cached[0], 'cached': True, 'done': False, 'stale': is_stale, 'generated_at': cached[2], 'cache_ttl_s': fresh_s(hours), **freshness})}\n\n")
        terminal = {k: v for k, v in payload.items() if k not in ('briefing', 'sources')}
        terminal["done"] = True
        yield f"data: {json.dumps(terminal)}\n\n"

    return Response(cached_stream(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no"})


# ---------------------------------------------------------------------------
# Now
# ---------------------------------------------------------------------------

def _now_sources_payload(candidates, sections):
    """Every candidate, numbered in the same space the writer was shown.

    Extra per-row fields are the temporal classification and the validated
    evidence. They make the ⓘ panel and the audit able to see WHY a story was
    placed in a section, without a second LLM call.
    """
    chosen = {}
    for section, items in sections.items():
        for s in items:
            chosen[s["n"]] = s
    payload = []
    for i, s in enumerate(candidates):
        t = s.get("temporal") or {}
        detail = chosen.get(i + 1) or {}
        row = {
            "n": i + 1,
            "link": s["link"],
            "outlet": s.get("outlet"),
            "title": s.get("title"),
            "n_sources": s.get("n_sources", 1),
            "chosen": (i + 1) in chosen,
            "section": (chosen.get(i + 1) or {}).get("section"),
            "first_seen": t.get("first_seen_at"),
            "latest_seen": t.get("latest_seen_at"),
            "discovery": t.get("discovery"),
            "new_coverage_count": t.get("new_coverage_count", 0),
            "evidence": detail.get("evidence_urls") or [],
            "new_fact": detail.get("new_fact"),
            "description": detail.get("description"),
            "latest_coverage": [
                {"url": m.get("url"), "title": m.get("title") or "",
                 "outlet": m.get("outlet") or "",
                 "description": m.get("description") or ""}
                for m in (detail.get("latest_coverage") or [])[:3]
            ] if detail else [],
        }
        payload.append(row)
    return payload


def _now_payload(view_id, cached, stale):
    meta = cached[4]
    return {
        "product": PRODUCT_NOW,
        "briefing": cached[0],
        "sources": cached[3],
        "article_count": cached[1],
        "generated_at": cached[2],
        "generated_age_s": _now_age_s(cached[2]),
        "cache_ttl_s": NOW_FRESH_S,
        "cached": True,
        "stale": stale,
        "view": view_id or None,
        "candidate_observed_at": meta.get("candidate_observed_at"),
        "baseline_observed_at": meta.get("baseline_observed_at"),
        "baseline_generated_at": meta.get("baseline_generated_at"),
        "baseline_kind": meta.get("baseline_kind", "none"),
        "asof_reason": meta.get("asof_reason"),
        "delta_mode": meta.get("delta_mode", "asof"),
        "delta_comprehensive": bool(meta.get("delta_comprehensive")),
        "quiet": bool(meta.get("quiet")),
        "counts": meta.get("counts") or {"new": 0, "material": 0, "continuing": 0},
        **_now_freshness_fields(view_id, _next_now_run()),
    }


def _sse_now(payload):
    from flask import Response

    def stream():
        clean = {k: v for k, v in payload.items() if k not in ("briefing", "sources")}
        clean["done"] = True
        if payload.get("briefing") is not None:
            yield f"data: {json.dumps({'sources': payload.get('sources') or []})}\n\n"
            yield (f"data: {json.dumps({'text': payload['briefing'], 'cached': True, 'done': False, 'stale': payload.get('stale'), 'generated_at': payload.get('generated_at'), 'article_count': payload.get('article_count'), 'cache_ttl_s': payload.get('cache_ttl_s'), 'candidate_observed_at': payload.get('candidate_observed_at'), 'baseline_observed_at': payload.get('baseline_observed_at'), 'baseline_generated_at': payload.get('baseline_generated_at'), 'baseline_kind': payload.get('baseline_kind'), 'asof_reason': payload.get('asof_reason'), 'delta_mode': payload.get('delta_mode'), 'delta_comprehensive': payload.get('delta_comprehensive'), 'quiet': payload.get('quiet'), 'counts': payload.get('counts'), 'next_eligible_at': payload.get('next_eligible_at'), 'last_attempt_at': payload.get('last_attempt_at'), 'last_attempt_outcome': payload.get('last_attempt_outcome'), 'consecutive_failures': payload.get('consecutive_failures')})}\n\n")
        yield f"data: {json.dumps(clean)}\n\n"

    return Response(stream(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no"})


def _previous_baseline(prev):
    """(observed_cutoff, kind, previous_completion) for the previous Now.

    The cutoff is when the previous update FETCHED its candidates, stored as
    ``meta.candidate_observed_at``. Its ``generated_at`` is a completion stamp
    written minutes later; using it would drop coverage that arrived during the
    previous writer call. Rows written before this field existed are not usable
    as a delta baseline, so they fall back to a safe as-of update rather than
    repeating the gap.
    """
    if not prev:
        return None, "none", None
    generated = prev.get("generated_at")
    meta = prev.get("meta") or {}
    # Only this row's own observation time is a valid next baseline. Its
    # baseline_observed_at describes the PREVIOUS window, not this one.
    observed = meta.get("candidate_observed_at")
    if observed:
        try:
            return datetime.strptime(observed, "%Y-%m-%d %H:%M:%S"), "observed", generated
        except (TypeError, ValueError):
            pass
    return None, "legacy_missing_observed", generated


def _generate_now(view_id, trigger):
    """Generate one Now briefing. Raises BriefingGenerationError on failure."""
    prev = previous_now(view_id)
    baseline_dt, baseline_kind, prev_generated_at = _previous_baseline(prev)
    # Capture the observation cutoff BEFORE candidates are read. This is what
    # the next update compares against, so coverage arriving during this
    # writer call is new next time instead of silently disappearing.
    candidate_observed_at = datetime.utcnow()

    events, view_name, view_desc = _fetch_now_events(view_id)
    if len(events) < 1:
        raise BriefingGenerationError("insufficient_articles", "no candidate stories")
    mode = classify_now(events, baseline_dt, baseline_kind=baseline_kind)

    threads = get_threads(now_cache_key(view_id))
    sections, _verdicts, editor_meta = _select_now(
        events, view_name, view_desc, mode, threads)
    quiet = not any(sections.values())
    validation_flags = []

    if quiet:
        background = _quiet_background(events, _verdicts)
        sections["continuing"] = background
        editor_meta["counts"]["continuing"] = len(background)
        editor_meta["quiet_background"] = True

    if not any(sections.values()):
        # No defensible ongoing stories means no useful writer input. Keep the
        # compact, deterministic fallback genuinely model-free.
        prompt = None
        briefing = _quiet_now_briefing(view_name, mode, view_id=view_id)
        errors, validation_flags = validate_now_output(briefing, sections)
        if errors:
            raise BriefingGenerationError("now_validation",
                                          " | ".join(errors[:6]))
    else:
        prompt = _build_now_prompt(sections, view_name, view_desc, mode,
                                   datetime.utcnow(), threads=threads)
        t0 = _time.time()
        writer_prompt = prompt
        first_errors = []
        for attempt in range(2):
            briefing = _normalize_now(
                _generate_briefing([s for v in sections.values() for s in v],
                                   view_name, view_desc, None, prompt=writer_prompt),
                view_name)
            if not briefing:
                raise BriefingGenerationError("now_structure",
                                              "writer ignored the Now section structure")
            briefing = _frame_now_briefing(briefing, sections, mode)
            errors, validation_flags = validate_now_output(briefing, sections)
            if not errors:
                editor_meta["writer_retries"] = attempt
                if attempt:
                    editor_meta["writer_first_validation_errors"] = first_errors
                break
            if attempt == 0:
                # One bounded correction is allowed. It gets the original prompt
                # plus the deterministic errors, not the rejected prose, and is
                # never a silent rewrite or a second chance for an invalid body.
                first_errors = errors
                writer_prompt = (
                    prompt + "\n\nVALIDATION FAILURE: the previous response broke these "
                    "deterministic rules:\n- " + "\n- ".join(errors[:6]) +
                    "\nReturn a new complete briefing that follows the original instructions. "
                    "Include only nonempty sections and only the selected stories assigned to "
                    "each section. Do not add placeholders or thread-derived bullets."
                )
                continue
            raise BriefingGenerationError("now_validation",
                                          " | ".join(errors[:6]))
        editor_meta["elapsed_s"] = round(_time.time() - t0, 2)

    generated_at = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    selected = [s for v in sections.values() for s in v]
    sources_payload = _now_sources_payload(events, sections)
    meta = {
        "product": PRODUCT_NOW,
        "model": BRIEFING_MODEL,
        "prompt": prompt,
        "n_candidates": len(events),
        "n_sources": len(selected),
        "candidate_lookback_h": NOW_LOOKBACK_H,
        # The delta baseline is the previous CANDIDATE CUTOFF, not its
        # completion time. baseline_generated_at remains for continuity display.
        "candidate_observed_at": _utc_stamp(candidate_observed_at),
        "baseline_observed_at": mode.get("baseline_at"),
        "baseline_generated_at": prev_generated_at,
        "baseline_kind": mode.get("baseline_kind") or baseline_kind,
        "asof_reason": mode.get("asof_reason"),
        "delta_mode": mode.get("mode"),
        "delta_comprehensive": bool(mode.get("comprehensive")),
        "discovery_floor": mode.get("discovery_floor"),
        "quiet": quiet,
        "counts": editor_meta.get("counts"),
        "temporal_language_flags": validation_flags,
        "editor_selection": editor_meta,
        "continuity_titles": [
            (s.get("title") or "")[:110] for s in (prev or {}).get("sources", [])[:8]
        ] if prev else [],
        "threads_used": [
            {"title": t.get("title"), "first_seen": t.get("first_seen"),
             "summary": t.get("summary")}
            for t in (threads or []) if (t.get("status") or "active") == "active"
        ],
        "briefing_chars": len(briefing),
        "cache_ttl_s": NOW_FRESH_S,
    }
    cache_key = now_cache_key(view_id)
    from models import get_user_db
    uc = get_user_db()
    uc.execute(
        "INSERT OR REPLACE INTO briefing_cache "
        "(cache_key, briefing, article_count, generated_at, sources_json, meta_json, product) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (cache_key, briefing, len(selected), generated_at,
         json.dumps(sources_payload), json.dumps(meta), PRODUCT_NOW),
    )
    uc.commit()
    uc.close()
    record_briefing_history(cache_key, view_id or "_all", 0, briefing,
                            json.dumps(sources_payload), len(selected),
                            json.dumps(meta), generated_at, trigger=trigger,
                            product=PRODUCT_NOW)
    record_now_attempt(view_id, "ok", trigger=trigger)
    # A quiet update says nothing new about storylines; running the thread
    # updater on it would let "no changes" resolve or drop real threads.
    if not quiet and should_update_threads(cache_key, trigger):
        update_threads_async(cache_key, threads, briefing)
    return briefing, sources_payload, generated_at, meta


@bp.route("/api/now", methods=["GET", "POST"])
def api_now():
    """Now briefing: cache-only GET; token-gated scheduled POST generation."""
    try:
        view_id = _clean_view_id(request.args.get("view"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if not _allowed_product_view(view_id):
        return jsonify({"error": "Now briefings are limited to curated views"}), 404

    stream = request.args.get("stream", "0") == "1"
    refresh = request.args.get("refresh") == "1"
    prewarm = request.args.get("prewarm") == "1"
    is_worker = request.method == "POST"

    if is_worker and not worker_authorized(request.headers):
        return jsonify({"error": "Scheduled generation authorization required"}), 403
    if is_worker and not (refresh or prewarm):
        return jsonify({"error": "Unsupported scheduled generation request"}), 400

    cache_key = now_cache_key(view_id)
    cached = read_briefing_cache(cache_key)
    stale = True
    if cached:
        age_s = _now_age_s(cached[2])
        stale = age_s is None or age_s >= NOW_FRESH_S

    if not is_worker:
        if not cached:
            payload = {
                "product": PRODUCT_NOW, "briefing": None, "sources": [],
                "error": "No Now briefing yet; the next scheduled update will write it",
                "view": view_id or None, "cached": False, "stale": True,
                **_now_freshness_fields(view_id, _next_now_run()),
            }
            if stream:
                return _sse_now(payload)
            return jsonify(payload), 503
        payload = _now_payload(view_id, cached, stale)
        if stream:
            return _sse_now(payload)
        return jsonify(payload)

    # ── scheduled generation ──
    if cached and not refresh:
        if prewarm:
            from pipeline.prewarm_briefings import prewarm_due
            needs = prewarm_due(cached[2], 3)
        else:
            needs = stale
        if not needs:
            record_now_attempt(view_id, "skipped_fresh", trigger="prewarm")
            payload = _now_payload(view_id, cached, stale)
            payload["last_attempt_outcome"] = "skipped_fresh"
            return jsonify(payload)

    if not _try_start_regen(cache_key):
        record_now_attempt(view_id, "failed:busy", trigger="prewarm",
                           detail="another generation was in flight")
        if cached:
            payload = _now_payload(view_id, cached, True)
            payload["last_attempt_outcome"] = "failed:busy"
            return jsonify(payload)
        return jsonify({"product": PRODUCT_NOW, "briefing": None,
                        "error": "Generation in progress, no cache yet",
                        "last_attempt_outcome": "failed:busy"}), 503

    try:
        try:
            briefing, sources_payload, generated_at, meta = _generate_now(
                view_id, "prewarm")
        except BriefingGenerationError as exc:
            record_now_attempt(view_id, f"failed:{exc.code}", trigger="prewarm",
                               detail=exc.detail)
            if cached:
                payload = _now_payload(view_id, cached, True)
                payload["last_attempt_outcome"] = f"failed:{exc.code}"
                payload["last_attempt_detail"] = exc.detail
                payload["consecutive_failures"] = (_now_freshness_fields(view_id)
                                                   ["consecutive_failures"])
                return jsonify(payload)
            return jsonify({"product": PRODUCT_NOW, "briefing": None,
                            "error": "Briefing generation unavailable",
                            "last_attempt_outcome": f"failed:{exc.code}",
                            "last_attempt_detail": exc.detail}), 503
        return jsonify({
            "product": PRODUCT_NOW,
            "briefing": briefing,
            "sources": sources_payload,
            "article_count": len([s for s in sources_payload if s.get("chosen")]),
            "generated_at": generated_at,
            "cache_ttl_s": NOW_FRESH_S,
            "cached": False,
            "stale": False,
            "view": view_id or None,
            "candidate_observed_at": meta.get("candidate_observed_at"),
            "baseline_observed_at": meta.get("baseline_observed_at"),
            "baseline_generated_at": meta.get("baseline_generated_at"),
            "baseline_kind": meta.get("baseline_kind", "none"),
            "asof_reason": meta.get("asof_reason"),
            "delta_mode": meta.get("delta_mode"),
            "delta_comprehensive": bool(meta.get("delta_comprehensive")),
            "quiet": bool(meta.get("quiet")),
            "counts": meta.get("counts"),
            **_now_freshness_fields(view_id, _next_now_run()),
        })
    finally:
        _finish_regen(cache_key)


# ---------------------------------------------------------------------------
# Daily Recap
# ---------------------------------------------------------------------------

def _daily_payload(view_id, recap_date, cached, state=None):
    meta = cached[4]
    start_ts, end_ts, _start, _end = daily_bounds(recap_date)
    return {
        "product": PRODUCT_DAILY,
        "recap_date": recap_date,
        "utc_start": start_ts,
        "utc_end": end_ts,
        "period": daily_period_label(recap_date),
        "briefing": cached[0],
        "sources": cached[3],
        "article_count": cached[1],
        "generated_at": cached[2],
        "cached": True,
        "view": view_id or None,
        "canonical": True,
        "last_attempt_outcome": (state or {}).get("last_attempt_outcome"),
        "completed_at": (state or {}).get("completed_at"),
        "meta": {
            "model": meta.get("model"),
            "n_candidates": meta.get("n_candidates"),
            "n_sources": meta.get("n_sources"),
        },
    }


def _generate_daily(view_id, recap_date):
    """Generate the canonical recap for one completed UTC day.

    Never reads or writes Now state, the Now baseline, or story threads: a
    Daily generation must not advance or contaminate Now continuity.
    """
    events, view_name, view_desc = _fetch_daily_events(view_id, recap_date)
    if len(events) < 2:
        raise BriefingGenerationError("insufficient_articles",
                                      f"{len(events)} candidate articles in the day")
    period = daily_period_label(recap_date)
    selected, verdicts = _select_events(
        events, view_name, view_desc, 24, None,
        target=DAILY_MAX_ITEMS, fill=False, period_label=period)
    if not selected:
        raise BriefingGenerationError("insufficient_articles",
                                      "editor selected nothing for this day")

    prompt = _build_daily_prompt(selected, view_name, view_desc, recap_date)
    t0 = _time.time()
    briefing = _normalize_daily(
        _generate_briefing(selected, view_name, view_desc, None, prompt=prompt),
        view_name, recap_date)
    if not briefing:
        raise BriefingGenerationError("empty_daily", "normalised to empty text")

    generated_at = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    cache_key = daily_cache_key(view_id, recap_date)
    chosen_ns = {s.get("n") for s in selected}
    sources_payload = [
        {"n": i + 1, "link": s["link"], "outlet": s.get("outlet"),
         "title": s.get("title"), "n_sources": s.get("n_sources", 1),
         "chosen": (i + 1) in chosen_ns,
         "first_seen": s.get("first_seen"), "latest_seen": s.get("latest_seen")}
        for i, s in enumerate(events)
    ]
    meta = {
        "product": PRODUCT_DAILY,
        "model": BRIEFING_MODEL,
        "prompt": prompt,
        "recap_date": recap_date,
        "utc_start": daily_bounds(recap_date)[0],
        "utc_end": daily_bounds(recap_date)[1],
        "n_candidates": len(events),
        "n_sources": len(selected),
        "editor_selection": {
            "n_candidates": len(events),
            "n_chosen": len(selected),
            "verdicts": verdicts,
            "fell_back": not verdicts,
            "fill": False,
        },
        "threads_used": [],
        "elapsed_s": round(_time.time() - t0, 2),
        "briefing_chars": len(briefing),
    }
    from models import get_user_db
    uc = get_user_db()
    uc.execute(
        "INSERT OR REPLACE INTO briefing_cache "
        "(cache_key, briefing, article_count, generated_at, sources_json, meta_json, "
        " product, recap_date) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (cache_key, briefing, len(selected), generated_at,
         json.dumps(sources_payload), json.dumps(meta), PRODUCT_DAILY, recap_date),
    )
    uc.commit()
    uc.close()
    record_briefing_history(cache_key, view_id or "_all", 0, briefing,
                            json.dumps(sources_payload), len(selected),
                            json.dumps(meta), generated_at, trigger="prewarm",
                            product=PRODUCT_DAILY, recap_date=recap_date)
    return briefing, sources_payload, generated_at, meta


@bp.route("/api/daily", methods=["GET", "POST"])
def api_daily():
    """Daily Recap: cache-only GET (never generates); token-gated POST."""
    try:
        view_id = _clean_view_id(request.args.get("view"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if not _allowed_product_view(view_id):
        return jsonify({"error": "Daily recaps are limited to curated views"}), 404
    recap_date = (request.args.get("date") or "").strip()
    try:
        daily_bounds(recap_date)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    cache_key = daily_cache_key(view_id, recap_date)
    cached = read_briefing_cache(cache_key)
    state = get_daily_state(view_id, recap_date)

    if request.method == "POST":
        if not worker_authorized(request.headers):
            return jsonify({"error": "Scheduled generation authorization required"}), 403
        if request.args.get("refresh") == "1":
            return jsonify({"error": "Daily recaps are canonical and are not regenerated"}), 400
        if request.args.get("prewarm") != "1":
            return jsonify({"error": "Unsupported scheduled generation request"}), 400

    if request.method == "GET":
        if not cached:
            return jsonify({"product": PRODUCT_DAILY, "recap_date": recap_date,
                            "briefing": None,
                            "error": "No canonical recap for that date",
                            "state": (state or {}).get("state")}), 404
        return jsonify(_daily_payload(view_id, recap_date, cached, state))

    # POST: one canonical record. A ready row is served, never regenerated.
    claim = claim_daily_generation(view_id, recap_date, cache_key)
    if claim == "ready":
        # Re-read: this request read the cache BEFORE claiming, so its snapshot
        # can predate another worker's successful write. Deciding on that stale
        # snapshot used to flip a healthy ready row to failed (2026-11-25).
        latest = read_briefing_cache(cache_key)
        if latest:
            payload = _daily_payload(view_id, recap_date, latest,
                                     get_daily_state(view_id, recap_date))
            payload["last_attempt_outcome"] = "skipped_existing"
            return jsonify(payload)
        # Even after a fresh read the body is absent. Do not mutate the ready
        # row from a request that only observed the cache; surface the
        # inconsistency so an operator can repair it.
        return jsonify({"product": PRODUCT_DAILY, "recap_date": recap_date,
                        "briefing": None,
                        "error": "Canonical recap state is ready but its body is missing",
                        "state": "ready",
                        "last_attempt_outcome": "failed:missing_cache",
                        "last_attempt_detail": "ready state without a cached body"}), 503
    if claim == "busy":
        return jsonify({"product": PRODUCT_DAILY, "recap_date": recap_date,
                        "briefing": cached[0] if cached else None,
                        "error": "Another worker holds the Daily claim",
                        "last_attempt_outcome": "failed:busy"}), (200 if cached else 503)

    regen_key = f"daily:{cache_key}"
    if not _try_start_regen(regen_key):
        return jsonify({"product": PRODUCT_DAILY, "recap_date": recap_date,
                        "error": "Generation in progress",
                        "last_attempt_outcome": "failed:busy"}), 503
    try:
        try:
            briefing, sources_payload, generated_at, meta = _generate_daily(
                view_id, recap_date)
        except BriefingGenerationError as exc:
            outcome = f"failed:{exc.code}"
            finish_daily_generation(view_id, recap_date, outcome, exc.detail)
            return jsonify({"product": PRODUCT_DAILY, "recap_date": recap_date,
                            "briefing": None, "error": "Recap generation unavailable",
                            "last_attempt_outcome": outcome,
                            "last_attempt_detail": exc.detail}), 503
        finish_daily_generation(view_id, recap_date, "ok")
        return jsonify({
            "product": PRODUCT_DAILY,
            "recap_date": recap_date,
            "period": daily_period_label(recap_date),
            "briefing": briefing,
            "sources": sources_payload,
            "article_count": len([s for s in sources_payload if s.get("chosen")]),
            "generated_at": generated_at,
            "cached": False,
            "view": view_id or None,
            "canonical": True,
            "last_attempt_outcome": "ok",
        })
    finally:
        _finish_regen(regen_key)


@bp.route("/api/daily_archive")
def api_daily_archive():
    """Browse canonical recaps by date. Read-only — never generates.

    ``limit`` counts DATES (not view rows); ``before`` paginates to older dates.
    """
    try:
        view_id = _clean_view_id(request.args.get("view"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    try:
        limit = max(1, min(365, int(request.args.get("limit", 90))))
    except (TypeError, ValueError):
        limit = 90
    before = (request.args.get("before") or "").strip() or None
    page = daily_archive_page(view_id or None, limit, before)
    rows = page["rows"]

    def _href(recap_date, vid):
        return f"/daily/{recap_date}" + (f"?view={vid}" if vid else "")

    return jsonify({"view": view_id or None,
                    "recaps": [
                        {"recap_date": r["recap_date"],
                         "view": "" if r["view_id"] == "_all" else r["view_id"],
                         "generated_at": r.get("generated_at"),
                         "completed_at": r.get("completed_at"),
                         "article_count": r.get("article_count"),
                         "href": _href(r["recap_date"],
                                       "" if r["view_id"] == "_all" else r["view_id"])}
                        for r in rows],
                    "total": len(rows),
                    "dates": len(page["dates"]),
                    "has_more": page["has_more"],
                    "next_before": page["next_before"]})

@bp.route("/api/briefing_meta")
def api_briefing_meta():
    """Transparency: the exact inputs of the currently-cached briefing —
    model, verbatim prompt, ranked sources, temporal classification. Public.

    ``product`` selects Now (default hours ignored), Daily (date required) or a
    legacy window. Read-only.
    """
    view_id = (request.args.get("view") or "").strip()
    hours = request.args.get("hours", 24, type=int)
    product = (request.args.get("product") or PRODUCT_WINDOW).strip().lower()
    if product == PRODUCT_NOW:
        cache_key = now_cache_key(view_id)
    elif product == PRODUCT_DAILY:
        recap_date = (request.args.get("date") or "").strip()
        try:
            daily_bounds(recap_date)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        cache_key = daily_cache_key(view_id, recap_date)
    else:
        product = PRODUCT_WINDOW
        cache_key = f"{view_id or '_all'}:{hours}"

    cached = read_briefing_cache(cache_key)
    if not cached:
        return jsonify({"error": "No cached briefing for this product yet"}), 404
    briefing, article_count, generated_at, sources, meta = cached
    return jsonify({
        "product": product,
        "view": view_id or None,
        "hours": 0 if product != PRODUCT_WINDOW else hours,
        "generated_at": generated_at,
        "age_s": _now_age_s(generated_at),
        "article_count": article_count,
        "sources": sources,
        "meta": meta,
        "methodology": "/methodology",
    })


@bp.route("/api/fda_events")
def api_fda_events():
    """Recent FDA device regulatory events (recalls, 510k clearances, enforcement).

    Query params:
        days: how many days back to return (default 30, max 90)
        type: filter by event_type ('recall', '510k', 'enforcement')
        firm: case-insensitive substring filter on firm_name
    """
    try:
        days = max(1, min(90, int(request.args.get("days", 30))))
    except (TypeError, ValueError):
        days = 30
    event_type = (request.args.get("type") or "").strip().lower()
    firm = (request.args.get("firm") or "").strip()

    cutoff_date = int(
        (datetime.utcnow() - timedelta(days=days)).strftime("%Y%m%d")
    )

    con = get_db()
    if con is None:
        return jsonify({"error": "Database busy"}), 503
    try:
        conds = ["event_date >= ?"]
        params: list = [cutoff_date]
        if event_type in ("recall", "510k", "enforcement"):
            conds.append("event_type = ?")
            params.append(event_type)
        if firm:
            conds.append("firm_name ILIKE ?")
            params.append(f"%{firm}%")
        where = " AND ".join(conds)
        rows = con.execute(
            f"SELECT event_id, event_type, event_date, firm_name, "
            f"       product_description, recall_class, reason_for_recall, status "
            f"FROM fda_regulatory_events "
            f"WHERE {where} "
            f"ORDER BY event_date DESC "
            f"LIMIT 200",
            params,
        ).fetchall()
    except Exception as e:
        return jsonify({"error": f"DB error: {e}"}), 500
    finally:
        try: con.close()
        except Exception: pass

    events = []
    for r in rows:
        eid, etype, edate, fname, pdesc, rclass, reason, status = r
        events.append({
            "event_id": eid,
            "event_type": etype,
            "event_date": str(edate) if edate else None,
            "firm_name": fname,
            "product_description": pdesc,
            "recall_class": rclass,
            "reason_for_recall": reason,
            "status": status,
        })

    return jsonify({"events": events, "days": days, "total": len(events)})


@bp.route("/api/briefing_history")
def api_briefing_history():
    """Snapshot list for one (view, hours) combo — powers the briefing timeline.

    Pure metadata (id, time, count) so the strip is cheap; the full briefing
    body comes from /api/briefing_history/<id> on demand. History is recorded
    since 2026-07-26 and is dominated by prewarmed combos — that is why the
    UI lists rather than implying continuous coverage.
    """
    raw_view = (request.args.get("view") or "").strip()
    view_id = raw_view or "_all"   # global briefing is stored under '_all'
    try:
        hours = max(1, min(720, int(request.args.get("hours", 24) or 24)))
    except (TypeError, ValueError):
        hours = 24

    try:
        from models import get_user_db
        con = get_user_db()
        try:
            rows = con.execute(
                "SELECT id, generated_at, article_count, trigger "
                "FROM briefing_history WHERE view_id = ? AND hours = ? "
                "ORDER BY generated_at DESC LIMIT 60",
                (view_id, hours),
            ).fetchall()
        finally:
            con.close()
    except Exception as e:
        return jsonify({"snapshots": [], "error": str(e)}), 500

    snapshots = [
        {"id": r["id"], "generated_at": r["generated_at"],
         "article_count": r["article_count"], "trigger": r["trigger"]}
        for r in rows
    ]
    return jsonify({"view": raw_view, "hours": hours,
                    "snapshots": snapshots, "total": len(snapshots)})


@bp.route("/api/briefing_history/<int:bid>")
def api_briefing_history_item(bid):
    """One stored briefing, for the timeline view."""
    try:
        from models import get_user_db
        con = get_user_db()
        try:
            row = con.execute(
                "SELECT view_id, hours, generated_at, briefing, article_count, sources_json "
                "FROM briefing_history WHERE id = ?",
                (bid,),
            ).fetchone()
        finally:
            con.close()
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    if row is None:
        return jsonify({"error": "Not found"}), 404
    return jsonify({
        "id": bid,
        "view": "" if row["view_id"] == "_all" else row["view_id"],
        "hours": row["hours"],
        "generated_at": row["generated_at"],
        "briefing": row["briefing"],
        "article_count": row["article_count"],
        "sources": json.loads(row["sources_json"]) if row["sources_json"] else [],
    })


# --- Pageview tracking (privacy-safe: daily-salted IP hash, no raw IP) ---

PAGEVIEW_EVENT_TYPES = ("pageview", "feed_expand")


def _ip_hash():
    ip = (request.headers.get("CF-Connecting-IP")
          or request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
          or request.remote_addr or "?")
    # Static salt: same IP always maps to the same hash, so we can count
    # returning visitors across days. Never stores raw IP.
    return hashlib.sha256(f"gdelt-pageview:{ip}".encode()).hexdigest()[:32]


@bp.route("/api/pageview", methods=["POST"])
def api_pageview():
    """Record a lightweight, privacy-safe pageview. Fire-and-forget — the
    client sends this via sendBeacon and never waits for a response."""
    from models import get_user_db
    payload = request.get_json(force=True, silent=True) or {}
    try:
        uc = get_user_db()
        uc.execute("""CREATE TABLE IF NOT EXISTS pageview_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT DEFAULT (datetime('now')),
            path TEXT,
            view_id TEXT,
            hours INTEGER,
            briefing_key TEXT,
            ip_hash TEXT,
            ua TEXT,
            screen_w INTEGER,
            referrer TEXT,
            country TEXT,
            region TEXT,
            city TEXT,
            timezone TEXT
        )""")
        cols = {r[1] for r in uc.execute("PRAGMA table_info(pageview_log)")}
        for col, sql in [
            ("country", "ALTER TABLE pageview_log ADD COLUMN country TEXT"),
            ("region", "ALTER TABLE pageview_log ADD COLUMN region TEXT"),
            ("city", "ALTER TABLE pageview_log ADD COLUMN city TEXT"),
            ("timezone", "ALTER TABLE pageview_log ADD COLUMN timezone TEXT"),
        ]:
            if col not in cols:
                uc.execute(sql)
        if "event_type" not in cols:
            # dashboard.js beaconEvent() has sent {event_type: 'feed_expand'} here
            # since 09-19 and each one was stored as a pageview. Those beacons carry
            # no screen_w and real pageviews always do (0 such rows before 09-19),
            # so relabel them once when the column arrives.
            uc.execute("ALTER TABLE pageview_log ADD COLUMN event_type TEXT DEFAULT 'pageview'")
            uc.execute("UPDATE pageview_log SET event_type = 'feed_expand' "
                       "WHERE screen_w IS NULL AND ts >= '2026-09-19'")
        event_type = payload.get("event_type")
        event_type = event_type if event_type in PAGEVIEW_EVENT_TYPES else "pageview"
        uc.execute(
            "INSERT INTO pageview_log "
            "(ts, path, view_id, hours, briefing_key, ip_hash, ua, screen_w, referrer, country, region, city, timezone, event_type) "
            "VALUES (datetime('now'), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                (payload.get("path") or "")[:300],
                (payload.get("view_id") or "")[:80],
                payload.get("hours"),
                (payload.get("briefing_key") or "")[:120],
                _ip_hash(),
                (request.headers.get("User-Agent") or "")[:200],
                payload.get("screen_w"),
                (payload.get("referrer") or "")[:300],
                (request.headers.get("CF-IPCountry") or "")[:10],
                (request.headers.get("CF-Region-Code") or "")[:20],
                (request.headers.get("CF-IPCity") or "")[:60],
                (payload.get("timezone") or "")[:60],
                event_type,
            ),
        )
        uc.execute("DELETE FROM pageview_log WHERE id < "
                   "(SELECT max(id) - 100000 FROM pageview_log)")
        uc.commit()
        uc.close()
    except Exception:
        pass  # never affect the user's experience
    return jsonify({"ok": True})
