"""AI briefing + FDA events API routes.

Two products are generated (2026-11-25): Now (per view, ~3h cadence) and the
canonical Daily Recap (per view, per completed UTC day). GET is always
cache-only. Generation is a POST with the host-local worker token and is gated
by the CURATED_VIEWS allow-list. Legacy per-window briefings are read-only.
"""

import json
import logging
import os
import re
import threading
from datetime import datetime, timedelta, timezone

from flask import Blueprint, request, jsonify
from briefing_access import parse_key, worker_authorized

import time as _time

import briefing_entailment
import fda_notices
import global_editor
import rolling_now
import briefing_evidence
import now_integrity
import fulltext_fetch
from briefing_evidence import (
    organize_daily_sections,
    stamp_daily_temporal_badges,
    temporal_display,
    temporal_label,
    temporal_tooltip,
)

from db import get_db
from pipeline.prewarm_briefings import CADENCE_HOURS, fresh_s, next_run_at, now_ttl_s, prewarm_due
from briefing import (
    NOW_EARLIER_LIMIT,
    desk_history,
    BRIEFING_MODEL,
    _build_daily_prompt, _chat, _daily_fulltext,
    _fetch_daily_events, _fetch_now_events, _ts_dt,
    _normalize_daily,
    _select_events, previous_now, _utc_stamp,
    claim_daily_generation, daily_archive_page, daily_bounds, daily_period_label,
    finish_daily_generation, get_daily_state, get_now_state, now_cache_key,
    daily_cache_key, read_briefing_cache, record_now_attempt,
    _generate_briefing,
    BriefingGenerationError, get_briefing_attempt,
    record_briefing_history, update_threads_async,
    should_update_threads,
    NOW_FRESH_S, DAILY_MAX_ITEMS,
    PRODUCT_NOW, PRODUCT_DAILY, PRODUCT_WINDOW,
)

bp = Blueprint("api_briefing", __name__)
log = logging.getLogger(__name__)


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


def _next_now_run(view_id=None, generated_at=None):
    """The next slot this view may refresh, as a UTC stamp, or None.

    Priority views are due every slot; secondary views only every second slot,
    so promising the next slot would be a countdown to nothing.
    """
    try:
        from pipeline.prewarm_briefings import next_eligible_at
        nxt = next_eligible_at(view_id, generated_at, datetime.utcnow())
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

def _shown_coverage(candidate, ev, field="latest_coverage"):
    """Three members, always including the report that supports a change."""
    members = list(candidate.get(field) or [])
    url = ev.get("change_url")
    if url:
        every = (candidate.get("new_coverage") or []) + (candidate.get("latest_coverage") or [])
        proof = [m for m in every if m.get("url") == url][:1]
        members = proof + [m for m in members if m.get("url") != url]
    return members[:3]


def _now_sources_payload(candidates, selected, evidence, window_start, now=None):
    """Every candidate, numbered in the space the writer was shown.

    ``chosen``/``section``/``discovery`` are what let the ⓘ panel explain why a
    story is in the briefing and why another was passed over, without a second
    model call. ``section`` carries the SERVER's temporal label, not the
    writer's opinion, so the panel cannot disagree with the rendered text.
    """
    chosen = {c["n"]: c for c in selected}
    progressions = {}
    if chosen:
        try:
            from models import get_user_db
            from pipeline import event_timeline as et
            uc = get_user_db()
            try:
                for c in chosen.values():
                    cid = c.get("cluster_id")
                    if cid:
                        prog = et.latest_ai_progression(uc, cid)
                        if prog:
                            progressions[cid] = prog
            finally:
                uc.close()
        except Exception:
            progressions = {}
    payload = []
    for c in candidates:
        n = c["n"]
        ev = evidence.get(n) or {}
        cid = c.get("cluster_id")
        label = temporal_label(chosen[n], ev, window_start, now=now) if n in chosen else None
        display = temporal_display(chosen[n], ev, window_start, now=now) if n in chosen else None
        tooltip = (
            temporal_tooltip(
                chosen[n], ev, window_start, now=now,
                latest_progression=progressions.get(cid),
            )
            if n in chosen else None
        )
        event_url = f"/event/{cid}" if cid else c.get("link")
        payload.append({
            "n": n,
            "link": c.get("link"),
            "cluster_id": cid,
            "event_url": event_url,
            "outlet": c.get("outlet"),
            "title": c.get("title"),
            "n_sources": c.get("n_sources", 1),
            "report_label": c.get("report_label"),
            "chosen": n in chosen,
            "section": label,
            "temporal_display": display,
            "temporal_tooltip": tooltip,
            "event_date": ev.get("event_date"),
            "event_date_evidence": ev.get("event_date_evidence"),
            "coverage_role": ev.get("coverage_role"),
            "first_seen": str(c.get("first_seen") or "") or None,
            "latest_seen": str(c.get("latest_seen") or "") or None,
            "discovery": label or ("undated" if c.get("_undated") else None),
            "new_coverage_count": len(c.get("new_coverage") or []),
            "evidence": [m.get("url") for m in _shown_coverage(c, ev, "new_coverage")],
            "new_fact": ev.get("material_change"),
            "salience": ev.get("salience"),
            "uncertainty": ev.get("uncertainty"),
            "description": c.get("description"),
            "change_url": ev.get("change_url"),
            "relevance": ev.get("relevance"),
            "impact": ev.get("impact"),
            "reach": ev.get("reach"),
            "url": c.get("url"),
            "undated": bool(c.get("_undated")),
            "latest_coverage": [
                {"url": m.get("url"), "title": m.get("title") or "",
                 "outlet": m.get("outlet") or "",
                 "description": m.get("description") or "",
                 "crawled_at": m.get("crawled_at")}
                for m in _shown_coverage(c, ev)
            ],
        })
    return payload


OFFICIAL_NOTICES_VIEW = "fda-agency"


def _official(view_id, meta):
    return ({"official_notices": meta["official_notices"]}
            if view_id == OFFICIAL_NOTICES_VIEW and meta.get("official_notices") else {})


def _now_payload(view_id, cached, stale):
    from _paths import DATA_DIR
    import story_context
    meta = cached[4]
    briefing_text, _ = story_context.resolve_now_briefing(DATA_DIR, view_id, cached[0])
    briefing_text = rolling_now.restore_cached_headlines(briefing_text, cached[3])
    return {
        "product": PRODUCT_NOW,
        "briefing": briefing_text,
        "sources": cached[3],
        "article_count": cached[1],
        "generated_at": cached[2],
        "generated_age_s": _now_age_s(cached[2]),
        "cache_ttl_s": now_ttl_s(view_id),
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
        "current_freshness_failed": bool(meta.get("current_freshness_failed")),
        "counts": meta.get("counts") or {"new": 0, "material": 0, "continuing": 0},
        **_official(view_id, meta),
        **_now_freshness_fields(view_id, _next_now_run(view_id, cached[2])),
    }


def _sse_now(payload):
    from flask import Response

    def stream():
        clean = {k: v for k, v in payload.items() if k not in ("briefing", "sources")}
        clean["done"] = True
        if payload.get("briefing") is not None:
            yield f"data: {json.dumps({'sources': payload.get('sources') or []})}\n\n"
            yield (f"data: {json.dumps({'text': payload['briefing'], 'cached': True, 'done': False, 'stale': payload.get('stale'), 'generated_at': payload.get('generated_at'), 'article_count': payload.get('article_count'), 'cache_ttl_s': payload.get('cache_ttl_s'), 'candidate_observed_at': payload.get('candidate_observed_at'), 'baseline_observed_at': payload.get('baseline_observed_at'), 'baseline_generated_at': payload.get('baseline_generated_at'), 'baseline_kind': payload.get('baseline_kind'), 'asof_reason': payload.get('asof_reason'), 'delta_mode': payload.get('delta_mode'), 'delta_comprehensive': payload.get('delta_comprehensive'), 'quiet': payload.get('quiet'), 'current_freshness_failed': payload.get('current_freshness_failed'), 'counts': payload.get('counts'), 'next_eligible_at': payload.get('next_eligible_at'), 'last_attempt_at': payload.get('last_attempt_at'), 'last_attempt_outcome': payload.get('last_attempt_outcome'), 'consecutive_failures': payload.get('consecutive_failures')})}\n\n")
        yield f"data: {json.dumps(clean)}\n\n"

    return Response(stream(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no"})


_MEMORY_FIELDS = ("n", "link", "cluster_id", "title", "headline", "text", "description",
                  "evidence", "change_url", "new_fact", "latest_seen")


def _memory(records):
    """Just enough of published items to recognise them again."""
    return [dict({k: r[k] for k in _MEMORY_FIELDS if r.get(k)},
                 latest_coverage=[{"url": m.get("url"), "title": m.get("title")}
                                  for m in r.get("latest_coverage") or []])
            for r in records]


def _told(record):
    headline = (record.get("headline") or record.get("title") or "").strip()[:110]
    text = (record.get("text") or "").strip()[:200]
    return f"{headline}: {text}" if headline and text else headline


PUBLICATION_MEMORY_H = 72
PUBLICATION_MEMORY_MAX = 120


def _stamp_age_h(stamp):
    try:
        then = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None
    return (datetime.utcnow() - then).total_seconds() / 3600.0


def _fingerprint(record, at):
    """What it takes to recognise a published story again, without its coverage."""
    urls = [record.get("change_url"), *(record.get("evidence") or []),
            *(m.get("url") for m in record.get("latest_coverage") or [])]
    fingerprint = {"at": at, "link": record.get("link"), "cluster_id": record.get("cluster_id"),
                   "title": (record.get("title") or "")[:160],
                   "headline": (record.get("headline") or "")[:110],
                   "new_fact": (record.get("new_fact") or "")[:200],
                   "evidence": list(dict.fromkeys(u for u in urls if u))[:10]}
    return {k: v for k, v in fingerprint.items() if v}


def _recent_publications(prev):
    """Fingerprints of what this view showed in the last 72 hours."""
    meta = prev.get("meta") or {}
    entries = meta.get("recent_publications")
    if entries is None:
        entries = [_fingerprint(r, prev.get("generated_at")) for r in
                   now_integrity.published(prev.get("sources"), meta.get("payload"))]
    recent = []
    for entry in entries:
        age = _stamp_age_h(entry.get("at"))
        if age is not None and 0 <= age <= PUBLICATION_MEMORY_H:
            recent.append(entry)
    return recent[-PUBLICATION_MEMORY_MAX:]


def _publications(history, shown, at):
    """History plus this edition. Only a supported update moves a story's publication time."""
    entries = [dict(entry) for entry in history]
    for record in shown:
        new = _fingerprint(record, at)
        old = next((e for e in entries if now_integrity.same_event(e, new)), None)
        if old is None:
            entries.append(new)
            continue
        urls = list(dict.fromkeys((new.get("evidence") or []) + (old.get("evidence") or [])))[:10]
        if record.get("change_url"):
            # A supported update is a new publication: its wording and time replace the old.
            entries.remove(old)
            entries.append(dict(new, evidence=urls))
        else:
            old["evidence"] = urls
    return entries[-PUBLICATION_MEMORY_MAX:]


def _continuity_context(view_id, hours, with_decisions=False):
    """(headline list, generated_at, published records, recent fingerprints, rolling stories).

    The first three describe the briefing this one continues. A quiet edition
    showed nothing new, so it hands on the last substantive one with that
    edition's own timestamp, or nothing if there was none.

    A briefing older than the product's own window is not a baseline. After the
    25 Nov outage the newest readable briefing is four days old, so every story
    would look new and the change section would list the whole briefing; that is
    worse than admitting there is nothing to compare against. Returns
    ``(None, generated_at, [], ...)`` so the meta can still show what it declined to use.
    Fingerprints only recognise repeats; they are never a comparison baseline.
    ``with_decisions`` appends the last run's editorial judgements.
    """
    try:
        prev = previous_now(view_id)
    except BriefingGenerationError:
        raise
    extra = ((prev or {}).get("meta") or {}).get("editorial_memory") or {}
    extra = (extra,) if with_decisions else ()
    if not prev or not prev.get("generated_at"):
        return (None, None, [], [], [], *extra)
    history = _recent_publications(prev)
    meta = prev.get("meta") or {}
    rolling = meta.get("rolling_stories") or []
    if meta.get("quiet") or meta.get("context_only"):
        memory = meta.get("last_substantive") or {}
        generated, records = memory.get("generated_at"), memory.get("published") or []
    else:
        generated = prev["generated_at"]
        records = now_integrity.published(prev.get("sources"), meta.get("payload"))
    age_h = _stamp_age_h(generated)
    if age_h is None or not 0 <= age_h <= max(2 * hours, 6):
        return (None, generated, [], history, rolling, *extra)
    # Kept in step: the model refers to these records by their number in the list.
    records = [r for r in records if _told(r)]
    told = [_told(r) for r in records]
    return ((told or None), generated, records, history, rolling, *extra)


NOW_WINDOW_H = briefing_evidence.WINDOW_HOURS
# One widening step for feeds with no coverage inside the window. The rendered
# heading states the window that was actually used, so a quiet feed is never
# described as if the last 24 hours produced anything.
NOW_WIDENED_H = 72


def _evidence_chat(prompt, max_tokens, temperature):
    """The pipeline's only path to a model, kept thin so tests can replace it."""
    # The fact and writer calls over a full pool can outlast the default.
    return _chat(prompt, max_tokens=max_tokens, temperature=temperature,
                 timeout=300 if max_tokens >= 9000 else 180)


def _source_freshness(url):
    """Page-publication-date check for one URL (the pipeline owns the policy)."""
    from article_freshness import evaluate_source_freshness
    return evaluate_source_freshness(url)


def _earlier_pool(events, known, core_from, oldest, first_number):
    """Reports last seen before the current window, distinct from everything already on the page."""
    pool = []
    # The dedicated, age-balanced retrieval goes first.
    for event in sorted(events, key=lambda e: not e.get("_history")):
        seen = _ts_dt(event.get("latest_seen"))
        if (event.get("_history_failed") or len(pool) >= NOW_EARLIER_LIMIT or not seen or not oldest <= seen < core_from
                or not (event.get("link") or event.get("url"))
                or any(now_integrity.redundant_link(event, other) for other in known + pool)
                or any(event.get("url") and event["url"] in (other.get("url"), other.get("link"))
                       for other in known + pool)):
            continue
        pool.append(dict(event, n=first_number + len(pool)))
    return pool


def _source_excerpt(url):
    """The opening of a page the freshness check just read; never a new request."""
    from article_freshness import source_excerpt
    return source_excerpt(url)


def _restore_carried_events(sources):
    """Keep citations on the publisher; only route badges to extant event pages."""
    carried = [s for s in sources if s.get('carried') and isinstance(s.get('cluster_id'), str)
               and re.fullmatch(r'[A-Za-z0-9_-]+', s['cluster_id'])]
    if not carried:
        return
    try:
        con = get_db(max_retries=1)
        if con is None:
            return
        try:
            ids = sorted({s['cluster_id'] for s in carried})
            found = {row[0] for row in con.execute(
                'SELECT cluster_id FROM clusters WHERE cluster_id IN (' + ','.join('?' for _ in ids) + ')',
                ids).fetchall()}
        finally:
            con.close()
    except Exception:
        log.warning('Carried event lookup unavailable; retaining publisher links', exc_info=True)
        return
    for s in carried:
        if s['cluster_id'] in found:
            s['event_url'] = '/event/' + s['cluster_id']


def _generate_now(view_id, trigger):
    """Generate one Now briefing through the evidence-first pipeline.

    Stage order matters for cost: the editorial pass is cheap and sees every
    candidate, consolidation runs only on what it picked, and the writer is the
    last call. See dashboard/briefing_evidence.py for the stage contracts.
    """
    hours = NOW_WINDOW_H
    previous_titles, previous_at, prior_items, history, rolling, decisions = _continuity_context(
        view_id, hours, with_decisions=True)
    candidate_observed_at = datetime.utcnow()
    events, view_name, view_desc = _fetch_now_events(view_id)
    # The wider agency retrieval feeds related reporting only; it is set aside before numbering.
    interest = [e for e in events if e.get("_interest_only")]
    events = [e for e in events if not e.get("_interest_only")]
    wider = [e for e in interest if not e.get("_interest_failed")]
    # Related reporting looks at everything fetched, before the desk filter and numbering.
    everything = events + wider if view_id in briefing_evidence._AGENCIES else []
    # Reports about a look-alike agency or product leave before anything is numbered.
    def in_scope(item):
        return briefing_evidence.in_desk_scope(view_id, item)

    fetched = len(events)
    events = [e for e in events if e.get("_history_failed") or in_scope(e)]
    kept_rolling = [r for r in rolling
                    if not isinstance(r, dict) or not isinstance(r.get("source"), dict) or in_scope(r["source"])]
    desk_filtered = {"candidates": fetched - len(events), "carried": len(rolling) - len(kept_rolling)}
    rolling = kept_rolling

    # The candidate pool is a 72h importance list; this briefing covers the
    # window, so a story whose coverage went quiet before it is out of scope.
    cutoff = candidate_observed_at - timedelta(hours=hours)
    fulltext = fulltext_fetch.enabled()
    core, extended = rolling_now.windows(view_id)
    windowed = [e for e in events if not e.get("_history")
                and cutoff <= (_ts_dt(e.get("latest_seen")) or datetime.min) <= candidate_observed_at]
    if not windowed and fulltext:
        # Full-text mode has no earlier-coverage review: a narrow curated feed with nothing
        # current widens once, and what turns up is listed as earlier coverage.
        hours = NOW_WIDENED_H
        widened_cutoff = candidate_observed_at - timedelta(hours=hours)
        windowed = [e for e in events if not e.get("_history")
                    and widened_cutoff <= (_ts_dt(e.get("latest_seen")) or datetime.min)
                    <= candidate_observed_at]
    for i, e in enumerate(windowed):
        e["n"] = i + 1
    # Stories the page has been keeping in view were seen too. They only mark repeats:
    # they come after the numbered items the model is shown and are never a baseline.
    on_page = [dict(r["source"], headline=r.get("headline"), text=r.get("text"))
               for r in rolling if isinstance(r, dict) and isinstance(r.get("source"), dict)]
    unavailable = not fulltext and any(e.get("_history_failed") for e in events)
    older = [] if fulltext or unavailable else _earlier_pool(
        events, windowed + on_page + history + prior_items, cutoff,
        candidate_observed_at - timedelta(hours=extended), len(windowed) + 1)

    t0 = _time.time()
    # Clues to what this desk covered before this week's baseline; never evidence, never required.
    archive = []
    history_status = 'skipped'
    if windowed and not fulltext:
        try:
            archive = desk_history(view_id, candidate_observed_at)
            history_status = 'ok'
        except Exception:
            history_status = 'unavailable'
            log.warning('Optional desk history unavailable', exc_info=True)
    try:
        result = briefing_evidence.generate(
            windowed, view_name, view_desc, hours, previous_titles, previous_at,
            chat=_evidence_chat, freshness=_source_freshness,
            now=candidate_observed_at, prior_items=prior_items + history + on_page,
            decisions=decisions, excerpt=_source_excerpt, archive=archive)
    except briefing_evidence.PipelineError as exc:
        raise BriefingGenerationError("now_pipeline", str(exc)) from exc
    except BriefingGenerationError:
        raise
    except Exception as exc:
        # Anything that is not a pipeline verdict — a gateway failure that
        # outlived its retries, a query error — must keep the previous briefing
        # and be recorded. It became a 500 on the page for a throttled call.
        raise BriefingGenerationError(
            "now_pipeline", f"{type(exc).__name__}: {str(exc)[:200]}") from exc

    briefing = result["briefing"]
    selected = result["selected"]
    evidence = {int(k): v for k, v in (result["evidence"] or {}).items()}
    pmeta = result["meta"]
    if unavailable:
        # Not having the older reporting is not the same as it holding nothing.
        earlier = []
        pmeta["earlier_review"] = {"status": "failed", "considered": 0, "accepted": [],
                                   "error": "earlier retrieval unavailable"}
    else:
        earlier = briefing_evidence.review_earlier(
            older, view_name, view_desc, core, extended, candidate_observed_at,
            _evidence_chat, _source_freshness, pmeta)
    if pmeta["earlier_review"]["status"] == "failed" and not selected:
        # Nothing current and no judgement on the rest: keep what the reader has.
        raise BriefingGenerationError("now_pipeline", "earlier coverage review failed with nothing current: "
                                      + pmeta["earlier_review"].get("error", ""))
    if pmeta.get('current_freshness_failed'):
        # Only a page whose own date was checked can stand in; several sources skip that check.
        earlier = [c for c in earlier if int(c.get('n_sources') or 1) == 1 and not c.get('_undated')]
    evidence.update({c["n"]: c["judged"] for c in earlier})
    window_start = result["window_start"]
    chosen = {c["n"] for c in selected}
    by_n = {c["n"]: c for c in windowed}
    labels = {
        n: temporal_label(by_n[n], evidence[n], window_start, now=candidate_observed_at)
        for n in chosen
    }

    # Map the pipeline's records onto the shapes the ⓘ panel already renders:
    # verdicts carry the section, gate rejections carry why a story was dropped.
    verdicts = []
    for v in pmeta.get("verdicts") or []:
        n = v["n"]
        if n in chosen:
            verdict = {
                "BROKE_IN_WINDOW": "new",
                "MATERIAL_UPDATE": "material",
                "PRIOR_EVENT_COVERAGE": "continuing",
                "ONGOING": "continuing",
            }[labels[n]]
        elif v.get("include"):
            continue  # dropped by the significance floor; listed as a gate reject
        else:
            verdict = "not_news"
        verdicts.append({"n": n, "verdict": verdict, "reason": v.get("reason"),
                         "title": v.get("title")})
    gate_rejected = (list(pmeta.get("freshness_rejected") or [])
                     + list(pmeta.get("gate_rejections") or []))
    # Approved and set aside for the page is not a rejection.
    explained = {r.get("n") for r in gate_rejected} | {
        n for field in ("context_ids", "supporting_ids") for n in pmeta.get(field) or []}
    for v in pmeta.get("verdicts") or []:
        if v.get("include") and v["n"] not in chosen and v["n"] not in explained:
            status = pmeta.get("fulltext", {}).get(str(v["n"]), {}).get("status")
            reason = ("insufficient full text" if status == "insufficient_bodies"
                      else "significance floor (salience below 3)")
            gate_rejected.append({"n": v["n"], "title": v.get("title"),
                                  "wanted": "included",
                                  "why": reason})

    temporal_counts = pmeta.get("counts") or {}
    meta = {
        "product": PRODUCT_NOW,
        "model": BRIEFING_MODEL,
        "pipeline": "evidence-first/v1",
        "window_hours": hours,
        "widened": hours != NOW_WINDOW_H,
        "n_candidates": (pmeta.get("n_candidates") or 0) + len(older),
        "n_sources": len(selected),
        "candidate_observed_at": _utc_stamp(candidate_observed_at),
        "baseline_generated_at": previous_at,
        # The freshness bar labels the baseline it compared against; for this
        # product that is the previous briefing, not a candidate cutoff.
        "baseline_observed_at": previous_at,
        "baseline_kind": "headlines" if previous_titles else "none",
        "asof_reason": None if previous_titles else "no_recent_previous",
        "delta_mode": "since" if previous_titles else "asof",
        "delta_comprehensive": bool(previous_titles),
        "quiet": bool(pmeta.get("quiet")),
        "change_rejections": pmeta.get("change_rejections") or [],
        "selection_reused": bool(pmeta.get("selection_reused")),
        "source_depth": pmeta.get("source_depth"),
        "desk_history_status": history_status,
        "desk_history_count": pmeta.get("desk_history_count", 0),
        "selection_review": pmeta.get("selection_review"),
        "impact_review": pmeta.get("impact_review"),
        "gate_rejections": pmeta.get("gate_rejections") or [],
        # Legacy keys the template/freshness line still reads, mapped onto the
        # server's labels so nothing in the UI has to change yet.
        "counts": {"new": temporal_counts.get("broke", 0),
                   "material": temporal_counts.get("material", 0),
                   "continuing": temporal_counts.get("ongoing", 0)
                                 + temporal_counts.get("prior_event", 0)},
        "temporal_counts": temporal_counts,
        "flags": pmeta.get("flags") or [],
        "problems": pmeta.get("problems") or [],
        "salience_floor_dropped": pmeta.get("salience_floor_dropped", 0),
        "stage": pmeta.get("stage") or {},
        "prompts": result.get("prompts") or {},
        "payload": result["payload"],
        "editor_selection": {
            "n_candidates": (pmeta.get("n_candidates") or 0) + len(older),
            "n_chosen": len(selected),
            "fell_back": False,
            "verdicts": verdicts,
            "rejected": gate_rejected,
            "counts": meta_counts(labels),
        },
        "continuity_titles": previous_titles or [],
        "threads_used": [],
        "briefing_chars": len(briefing),
        "cache_ttl_s": now_ttl_s(view_id),
        "elapsed_s": round(_time.time() - t0, 2),
    }
    if "fulltext" in pmeta:
        meta["fulltext"] = pmeta["fulltext"]
    # Kept for replay/audit parity with the previous product.
    meta["prompt"] = (meta["prompts"] or {}).get("writer")

    cache_key = now_cache_key(view_id)
    sources_payload = _now_sources_payload(
        windowed + older, selected, evidence, window_start, now=candidate_observed_at
    )
    # A quiet edition has no writer prose to check.
    if "fulltext" in pmeta and not meta["quiet"]:
        briefing, meta["entailment"] = briefing_entailment.gate(
            briefing, selected, sources_payload, _evidence_chat, result["payload"])
        briefing_entailment.accept_now(result["payload"], meta["entailment"])
        meta["briefing_chars"] = len(briefing)
    # What this edition itself published; stamped once the page is complete.
    shown = now_integrity.published(sources_payload, result["payload"])
    published_quiet = meta["quiet"]
    # Presentation only, after every check and memory above: keep earlier stories in view.
    meta["context_ids"] = pmeta.get("context_ids") or []
    meta["supporting_ids"] = pmeta.get("supporting_ids") or []
    meta["editorial_memory"] = pmeta.get("editorial_memory") or {}
    meta["desk_hours"] = [core, extended]
    meta["desk_filtered"] = desk_filtered
    if view_id in briefing_evidence._AGENCIES and not fulltext:
        native = [e for e in everything if not e.get("_interest_only") and not e.get("_history_failed")]
        meta["interest_retrieval"] = {
            "native": len(native),
            "extra": len({e["url"] for e in wider} - {e.get("url") for e in native}),
            "status": "ok" if len(wider) == len(interest)
                      else "partial" if any(e.get("_interest_partial") for e in interest) else "failed"}
    meta["earlier_review"] = pmeta["earlier_review"]
    meta["earlier_ids"] = [c["n"] for c in earlier]
    meta["earlier_searched"] = pmeta["earlier_review"]["status"] == "ok"
    meta["disqualified_ids"] = (list(pmeta.get("disqualified_ids") or [])
                                + [r.get("n") for r in pmeta.get("freshness_rejected") or []])
    meta["fulltext_mode"] = fulltext_fetch.enabled()
    edition_text = briefing
    briefing, sources_payload, meta = rolling_now.compose(
        briefing, sources_payload, meta, rolling, view_id, candidate_observed_at)
    if pmeta.get('current_freshness_failed'):
        # A page that just failed its date check does not return as related reporting.
        refused = {r.get("n") for r in pmeta.get("freshness_rejected") or []}
        failed = {e.get(key) for e in windowed if e["n"] in refused for key in ("url", "link")} - {None, ""}
        everything = [e for e in everything if e.get("url") not in failed and e.get("link") not in failed]
    if view_id in briefing_evidence._AGENCIES and not fulltext:
        related = briefing_evidence.review_related(
            view_id, everything, sources_payload, candidate_observed_at,
            _evidence_chat, _source_freshness, meta)
        if pmeta.get('current_freshness_failed'):
            related = [e for e in related if not e.get('_undated')]
        briefing, sources_payload, meta = rolling_now.add_related(briefing, sources_payload, meta, related)
    if pmeta.get('current_freshness_failed'):
        if not any(s.get('supporting') and (s.get('earlier') or s.get('related')) and not s.get('undated')
                   for s in sources_payload):
            raise BriefingGenerationError('now_pipeline', 'every selected story failed the source-freshness check')
        meta.update(current_freshness_failed=True, context_only=True, quiet=False)
        header, _, body = briefing.partition('\n')
        body = body[body.index('**'):] if '**' in body else body
        body = body.replace('**What matters now**', '**Still in focus**', 1)
        briefing = (header + '\n\nWe could not verify the dates of the latest reports. The coverage below is '
                             'background, not a new development.\n\n' + body.lstrip())
    from _paths import DATA_DIR
    wanted = os.environ.get('GDELT_DESK_OPENING') == '1' or (DATA_DIR / '.desk_opening_enabled').is_file()
    opening = briefing_evidence.desk_opening(sources_payload, meta, _evidence_chat) if wanted else ''
    if opening and '\n**' in briefing:
        meta['desk_opening'] = True
        at = briefing.index('\n**')
        briefing = briefing[:at].rstrip() + '\n\n**In context**\n\n' + opening + '\n' + briefing[at:]
    else:
        briefing = rolling_now.context_lead(briefing, sources_payload, meta)
    _restore_carried_events(sources_payload)
    if (not view_id and not meta.get('quiet') and not meta.get('current_freshness_failed')
            and (DATA_DIR / '.global_editor_enabled').is_file()):
        briefing, meta['global_editor'] = global_editor.enhance(
            briefing, sources_payload, selected, candidate_observed_at, _chat)
    meta["briefing_chars"] = len(briefing)
    if view_id == OFFICIAL_NOTICES_VIEW:
        # The agency's own announcements, listed beside the briefing and never part of it.
        try:
            meta["official_notices"] = fda_notices.notices(datetime.utcnow())
        except Exception:
            log.warning("official notices unavailable", exc_info=True)
            meta["official_notices"] = {"items": [], "status": "unavailable"}
    # The publication time: after every model call and page check.
    generated_at = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    if not published_quiet:
        meta["last_substantive"] = {"generated_at": generated_at, "published": _memory(shown)}
    else:
        meta["last_substantive"] = ({"generated_at": previous_at, "published": _memory(prior_items)}
                                    if previous_titles else {"generated_at": None, "published": []})
    # Whatever a widened search listed was replaced by carried stories, so it was not published.
    meta["recent_publications"] = (history if meta.get("context_only")
                                   else _publications(history, shown, generated_at))
    meta["elapsed_s"] = round(_time.time() - t0, 2)
    article_count = sum(1 for s in sources_payload if s.get("chosen"))
    from models import get_user_db
    uc = get_user_db()
    uc.execute(
        "INSERT OR REPLACE INTO briefing_cache "
        "(cache_key, briefing, article_count, generated_at, sources_json, meta_json, product) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (cache_key, briefing, article_count, generated_at,
         json.dumps(sources_payload), json.dumps(meta), PRODUCT_NOW),
    )
    uc.commit()
    uc.close()
    record_briefing_history(cache_key, view_id or "_all", 0, briefing,
                            json.dumps(sources_payload), article_count,
                            json.dumps(meta), generated_at, trigger=trigger,
                            product=PRODUCT_NOW)

    # Milestone B/C: optional story-aware enrichment (shadow or on) + durable
    # publication-history indexing (strictly after retrieval so no lookahead).
    try:
        from _paths import DATA_DIR
        from db import get_db
        from pipeline import story_memory as _sm
        import story_context as _sc

        sc_mode, sc_enabled = _sc.is_view_enabled(view_id)
        if sc_enabled and selected and not meta.get("context_only"):
            dcon = None
            live_checker = None
            try:
                dcon = get_db()
                live_checker = _sc.build_live_target_checker(dcon)
            finally:
                if dcon is not None:
                    dcon.close()
            _sc.enrich_now_edition(
                DATA_DIR,
                view_id=view_id,
                baseline_briefing=briefing,
                selected=selected,
                generated_at=generated_at,
                cutoff_at=candidate_observed_at,
                mode=sc_mode,
                is_live_target=live_checker,
                chat=_evidence_chat,
            )
        # Always index published editions into story_memory.db if the store exists
        # or story context is enabled, keeping durable history outside replace_graph.
        if sc_enabled or _sm.db_path(DATA_DIR).exists():
            sm_con = _sm.connect(DATA_DIR)
            try:
                _sm.create(sm_con)
                _sm.index_edition(
                    sm_con,
                    product=PRODUCT_NOW,
                    view_id=view_id,
                    generated_at=generated_at,
                    briefing_text=briefing,
                    sources=sources_payload,
                    meta=meta,
                    article_count=article_count,
                )
            finally:
                sm_con.close()
    except Exception:
        pass

    record_now_attempt(view_id, "ok", trigger=trigger)
    # A widened list that carried stories replaced was never shown.
    if should_update_threads(cache_key, trigger) and not meta.get("context_only"):
        update_threads_async(cache_key, [], edition_text)
    return briefing, sources_payload, generated_at, meta


def meta_counts(labels):
    """Section counts for the ⓘ panel, from the server's labels."""
    out = {"new": 0, "material": 0, "continuing": 0}
    mapping = {
        "BROKE_IN_WINDOW": "new",
        "MATERIAL_UPDATE": "material",
        "PRIOR_EVENT_COVERAGE": "continuing",
        "ONGOING": "continuing",
    }
    for label in labels.values():
        out[mapping.get(label, "continuing")] += 1
    return out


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
        stale = age_s is None or age_s >= now_ttl_s(view_id)

    if not is_worker:
        if not cached:
            payload = {
                "product": PRODUCT_NOW, "briefing": None, "sources": [],
                "error": "No Now briefing yet; the next scheduled update will write it",
                "view": view_id or None, "cached": False, "stale": True,
                **_now_freshness_fields(view_id, _next_now_run(view_id)),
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
            needs = prewarm_due(cached[2], view=view_id)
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
            "cache_ttl_s": now_ttl_s(view_id),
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
            "current_freshness_failed": bool(meta.get("current_freshness_failed")),
            "counts": meta.get("counts"),
            **_official(view_id, meta),
            **_now_freshness_fields(view_id, _next_now_run(view_id, generated_at)),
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
        "next_prewarm_at": next_run_at(CADENCE_HOURS).strftime("%Y-%m-%d %H:%M:%S"),
        "meta": {
            "model": meta.get("model"),
            "n_candidates": meta.get("n_candidates"),
            "n_sources": meta.get("n_sources"),
        },
    }


def _daily_sources_payload(events, selected, recap_date, *, user_db=None):
    """Build archive-safe temporal metadata + /event/<cluster_id> links for Daily Recap.

    Anchors every temporal label, badge, and hover card to the closed UTC day
    ``recap_date`` (00:00:00–23:59:59 UTC) so archived recaps remain accurate
    weeks later and never leak future developments into earlier dates.
    """
    day_start = datetime.strptime(recap_date, "%Y-%m-%d")
    day_end = day_start + timedelta(days=1) - timedelta(seconds=1)
    end_ts = int(day_end.strftime("%Y%m%d235959"))

    chosen_ns = {s.get("n") for s in (selected or []) if s.get("n")}
    progressions = {}
    cluster_ids = {
        s.get("cluster_id")
        for i, s in enumerate(events)
        if s.get("cluster_id") and ((not chosen_ns) or (i + 1) in chosen_ns or s.get("chosen"))
    }
    if cluster_ids:
        try:
            from models import get_user_db
            from pipeline import event_timeline as et
            uc = user_db or get_user_db()
            own_uc = user_db is None
            try:
                for cid in cluster_ids:
                    prog = et.latest_ai_progression(uc, cid, max_day=recap_date)
                    if prog:
                        progressions[cid] = prog
            finally:
                if own_uc:
                    uc.close()
        except Exception:
            progressions = {}

    payload = []
    for i, s in enumerate(events):
        n = s.get("n") or (i + 1)
        cid = s.get("cluster_id")
        ev_calc = dict(s)
        origin_fs = s.get("origin_first_seen") or s.get("first_seen")
        if origin_fs:
            ev_calc["first_seen"] = origin_fs
        raw_ls = s.get("latest_seen")
        try:
            ls_int = int(raw_ls) if raw_ls is not None and str(raw_ls).strip() else None
        except (TypeError, ValueError):
            ls_int = None
        if ls_int is not None and ls_int > end_ts:
            ev_calc["latest_seen"] = end_ts
        label = temporal_label(ev_calc, {}, day_start, now=day_end)
        display = temporal_display(ev_calc, {}, day_start, now=day_end)
        tooltip = temporal_tooltip(
            ev_calc, {}, day_start, now=day_end,
            latest_progression=progressions.get(cid),
            archive_safe=True,
        )
        event_url = f"/event/{cid}" if cid else s.get("link")
        is_chosen = (n in chosen_ns) if chosen_ns else bool(s.get("chosen"))
        payload.append({
            "n": n,
            "link": s.get("link"),
            "cluster_id": cid,
            "event_url": event_url,
            "outlet": s.get("outlet"),
            "title": s.get("title"),
            "n_sources": s.get("n_sources", 1),
            "report_label": s.get("report_label"),
            "chosen": is_chosen,
            "carryover": bool(s.get("carryover")),
            "section": label,
            "temporal_display": display,
            "temporal_tooltip": tooltip,
            "first_seen": str(origin_fs or "") or None,
            "latest_seen": str(ev_calc.get("latest_seen") or "") or None,
        })
    return payload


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
    use_fulltext = fulltext_fetch.enabled()
    selected, verdicts = _select_events(
        events, view_name, view_desc, 24, None,
        target=DAILY_MAX_ITEMS, fill=False, period_label=period, require_editor=use_fulltext)
    if not selected:
        raise BriefingGenerationError("insufficient_articles",
                                      "editor selected nothing for this day")

    if use_fulltext:
        selected, records = _daily_fulltext(selected, recap_date)
        if not selected:
            raise BriefingGenerationError("fulltext", fulltext_fetch.failure_detail(records))

    prompt = _build_daily_prompt(selected, view_name, view_desc, recap_date)
    t0 = _time.time()
    briefing = _normalize_daily(
        _generate_briefing(selected, view_name, view_desc, None, prompt=prompt),
        view_name, recap_date)
    if not briefing:
        raise BriefingGenerationError("empty_daily", "normalised to empty text")

    generated_at = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    cache_key = daily_cache_key(view_id, recap_date)
    sources_payload = _daily_sources_payload(events, selected, recap_date)
    daily_labels = {
        s["n"]: s["section"]
        for s in sources_payload
        if s.get("chosen") and s.get("section")
    }
    meta = {
        "product": PRODUCT_DAILY,
        "model": BRIEFING_MODEL,
        "prompt": prompt,
        "recap_date": recap_date,
        "utc_start": daily_bounds(recap_date)[0],
        "utc_end": daily_bounds(recap_date)[1],
        "n_candidates": len(events),
        "n_sources": len(selected),
        "counts": meta_counts(daily_labels),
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
    if use_fulltext:
        meta["fulltext"] = records
        briefing, meta["entailment"] = briefing_entailment.gate(
            briefing, selected, sources_payload, _chat,
            daily_header=f"## {view_name} — Daily Recap, {recap_date}")
    briefing = stamp_daily_temporal_badges(briefing, sources_payload)
    briefing = organize_daily_sections(briefing, sources_payload, recap_date)
    meta["briefing_chars"] = len(briefing)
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
    try:
        from _paths import DATA_DIR
        from pipeline import story_memory as _sm
        if _sm.db_path(DATA_DIR).exists():
            sm_con = _sm.connect(DATA_DIR)
            try:
                _sm.create(sm_con)
                _sm.index_edition(
                    sm_con,
                    product=PRODUCT_DAILY,
                    view_id=view_id,
                    generated_at=generated_at,
                    briefing_text=briefing,
                    sources=sources_payload,
                    meta=meta,
                    recap_date=recap_date,
                    article_count=len(selected),
                )
            finally:
                sm_con.close()
    except Exception:
        pass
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
    selected = view_id if "view" in request.args else None
    page = daily_archive_page(selected, limit, before)
    rows = page["rows"]

    def _href(recap_date, vid):
        return f"/daily/{recap_date}" + (f"?view={vid}" if vid else "")

    return jsonify({"view": selected,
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
    """Public briefing metadata. Full-text runs omit prompts containing
    publisher text or derived evidence.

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
    if "fulltext" in meta or meta.get("fulltext_mode"):
        sources = [{k: v for k, v in source.items() if k != "passages"} for source in sources]
    # Stored story copies are working memory, not edition metadata.
    meta = {k: v for k, v in meta.items() if k not in ("rolling_stories", "editorial_memory")}
    return jsonify({
        "product": product,
        "view": view_id or None,
        "hours": 0 if product != PRODUCT_WINDOW else hours,
        "generated_at": generated_at,
        "age_s": _now_age_s(generated_at),
        "article_count": article_count,
        "sources": sources,
        "meta": fulltext_fetch.public_meta(meta),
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


@bp.route("/api/pageview", methods=["POST"])
def api_pageview():
    """Record a lightweight, privacy-safe pageview. Fire-and-forget — the
    client sends this via sendBeacon and never waits for a response."""
    from models import get_user_db
    from pageviews import enforce_pageview_cap, ip_hash, referrer_host, route_pattern
    payload = request.get_json(force=True, silent=True) or {}
    uc = None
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
        now = datetime.now(timezone.utc)
        uc.execute(
            "INSERT INTO pageview_log "
            "(ts, path, view_id, hours, briefing_key, ip_hash, ua, screen_w, referrer, country, region, city, timezone, event_type) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                now.strftime("%Y-%m-%d %H:%M:%S"),
                route_pattern(payload.get("path")),
                (payload.get("view_id") or "")[:80],
                payload.get("hours"),
                (payload.get("briefing_key") or "")[:120],
                ip_hash(now.date()),
                (request.headers.get("User-Agent") or "")[:200],
                payload.get("screen_w"),
                referrer_host(payload.get("referrer")),
                (request.headers.get("CF-IPCountry") or "")[:10],
                (request.headers.get("CF-Region-Code") or "")[:20],
                (request.headers.get("CF-IPCity") or "")[:60],
                (payload.get("timezone") or "")[:60],
                event_type,
            ),
        )
        enforce_pageview_cap(uc)
        uc.commit()
    except Exception:
        pass  # never affect the user's experience
    finally:
        if uc is not None:
            uc.close()
    return jsonify({"ok": True})
