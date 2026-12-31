"""HTML page routes: index (SSR first paint), sitemap/robots, service worker,
search, event detail, about."""

import copy
import html
import json
import re
import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import duckdb
from flask import Blueprint, render_template, current_app, g, request, Response

import reader_store
import rolling_now
from pipeline import reader_publication
from db import get_db, _arm_statement_timeout
from views import UNDER_THE_RADAR_VIEWS, VIEWS, find_view

bp = Blueprint("pages", __name__)

CANON_BASE = "https://gdeltmonitor.com"

SITE_TITLE = "GDELT Monitor"
SITE_DESC = (
    "Read the latest world news and daily recaps by topic. Follow citations "
    "from each AI briefing to the original reporting."
)

_VALID_HOURS = {"3", "6", "24", "72", "168", "720"}
# A saved event this recent is served without opening DuckDB.
HOT_EVENT_S = 120

# Generation-keyed in-process LRU cache for isolated-reader /event/<cluster_id>.
# Auto-invalidates the moment current.json switches to a new publication generation.
_EVENT_PUB_CACHE_MAX = 256
_EVENT_PUB_CACHE: OrderedDict = OrderedDict()
_EVENT_PUB_LOCK = threading.Lock()


def clear_event_pub_cache():
    with _EVENT_PUB_LOCK:
        _EVENT_PUB_CACHE.clear()


def _event_pub_get(key):
    with _EVENT_PUB_LOCK:
        hit = _EVENT_PUB_CACHE.get(key)
        if hit is None:
            return None
        _EVENT_PUB_CACHE.move_to_end(key)
        return copy.deepcopy(hit)


def _event_pub_put(key, value):
    with _EVENT_PUB_LOCK:
        _EVENT_PUB_CACHE[key] = copy.deepcopy(value)
        _EVENT_PUB_CACHE.move_to_end(key)
        while len(_EVENT_PUB_CACHE) > _EVENT_PUB_CACHE_MAX:
            _EVENT_PUB_CACHE.popitem(last=False)


def _resolve_view_hours():
    """(view dict | None, hours int) from the request URL, defaulted like the
    client: curated view's default_hours, else the briefing's 24h window."""
    view_id = (request.args.get("view") or "").strip()
    view = find_view(view_id) if view_id else None
    requested = request.args.get("hours")
    if requested in _VALID_HOURS:
        hours = int(requested)
    else:
        # The briefing covers 24h; the feed defaults to the same window so the
        # page does not describe stories the article list is hiding.
        hours = (view.get("default_hours") if view else None) or 24
    return view, hours


_SSR_STALE_MAX_S = 900  # one ingest cycle — never serve older than the last but one


def _published_feed():
    """Page one through the feed API, in the current canonical request; None when it has none."""
    from routes.api_feed import api_articles
    try:
        g._req_phases = getattr(g, "_req_phases", {})
        response = current_app.make_response(api_articles())
        data = response.get_json(silent=True)
    except Exception:
        current_app.logger.warning("front page feed unavailable", exc_info=True)
        return None
    return data if response.status_code == 200 and data and data.get("articles") else None


def _ssr_feed(view_id, hours):
    """Page 1 of the feed straight from the warmed in-process cache.

    Cache hit or nothing: this path must NEVER open the pipeline database or
    trigger a recompute (issue #6); only a published copy may be read here. The probe request context mirrors the
    exact query string the client and pipeline/warm_feed.py send, so the key
    lands on the warmed entry.

    A miss is normal right after ingest: the cache key carries data_version, so
    a new cycle invalidates every entry at once and warm_feed refills them on its
    next 2-minute run. During that gap we serve the previous cycle's payload for
    the same view rather than dropping to the client shell (2026-11-14). The
    fallback is bounded to one ingest cycle, so a stale render cannot outlive the
    data it describes.
    """
    from articles import _FEED_TTL_S, _feed_cache, _feed_cache_key
    qs = f"hours={hours}&match_types=legal&en_only=1&page=1&per_page=50"
    if view_id:
        qs += f"&view={view_id}"
    try:
        with current_app.test_request_context(f"/api/articles?{qs}"):
            key = _feed_cache_key()
            name = reader_store.feed_name(request.args)
            cached = _feed_cache.get(key)
            # A published copy is cheap to read: a cold front page asks it now.
            if name and reader_publication.configured_root() and not (cached and cached[0] > time.time()):
                data = _published_feed()
                if data:
                    return data
        now = time.time()
        hit = _feed_cache.get(key)
        if hit and hit[0] > now:
            data = json.loads(hit[1])
            if data.get("articles"):
                return data
        suffix = "|" + key.partition("|")[2]
        best_written, best_payload = None, None
        for cached_key, (expiry, payload) in list(_feed_cache.items()):
            if not cached_key.endswith(suffix):
                continue
            written = expiry - _FEED_TTL_S
            if now - written > _SSR_STALE_MAX_S:
                continue
            if best_written is None or written > best_written:
                best_written, best_payload = written, payload
        if best_payload is None:
            saved = reader_store.load("feed", name)
            return dict(saved[0], snapshot_age_s=saved[1]) if saved else None
        data = json.loads(best_payload)
        return data if data.get("articles") else None
    except Exception:
        return None


_MD_LINK = re.compile(r"\[([^\]\n]+)\]\((/(?!/)[^\s)\"']*)\)")
_MD_BOLD = re.compile(r"\*\*([^*]+)\*\*")
_MD_ITAL = re.compile(r"\*([^*\n]+)\*")
_MD_LI = re.compile(r"^(?:[-*•‣▪–]|\d+[.)])\s+(.*)$")
_MD_H = re.compile(r"^#{1,4}\s+(.*)$")
_MD_CITE = re.compile(r"\[([0-9]+)\]")
_CITE_FORBIDDEN = re.compile(r"""[\x00-\x20\x7f-\x9f\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"'<>\\]""")
_CITE_ABSOLUTE = re.compile(
    r"https?://(?:[^/?#@]*@)?(?:\[[0-9a-f:.]+\]|[^:/?#@\[\]]+)(?::[0-9]*)?(?:[/?#]|$)",
    re.IGNORECASE | re.ASCII,
)


def _safe_citation_link(link):
    if not isinstance(link, str) or not link or _CITE_FORBIDDEN.search(link):
        return False
    return (link.startswith("/") and not link.startswith("//")) or bool(_CITE_ABSOLUTE.match(link))


def _passage_cite(number, passages):
    links = []
    for passage in passages:
        if not isinstance(passage, dict) or not _safe_citation_link(passage.get("url")):
            continue
        text = passage.get("text")
        if isinstance(text, str) and text.strip():
            url = html.escape(passage["url"], quote=True)
            links.append(f'<span>{html.escape(text)} <a href="{url}" target="_blank" '
                         'rel="noopener">Read report</a></span>')
    if not links:
        return ""
    target = "passage-" + uuid.uuid4().hex
    return (f'<sup class="cite"><button popovertarget="{target}" '
            f'aria-label="Evidence for source {number}">{number}</button></sup>'
            f'<span class="citation-passage" id="{target}" popover>{"".join(links)}</span>')


def _md_inline(s, sources):
    """Inline markdown + [N] citations. Mirrors _mdInline/linkifyCitations in
    static/js/markdown.js — the SSR paint and the client re-render must be the
    same HTML, or the briefing visibly reflows a beat after load."""
    s = html.escape(s, quote=False)
    s = _MD_LINK.sub(r'<a href="\2">\1</a>', s)
    s = _MD_BOLD.sub(r"<strong>\1</strong>", s)
    s = _MD_ITAL.sub(r"<em>\1</em>", s)

    def cite(m):
        if not isinstance(sources, list):
            return m.group(0)
        gated = bool(sources and isinstance(sources[0], dict) and "passages" in sources[0])
        digits = m.group(1).lstrip("0")
        if not digits or len(digits) > len(str(len(sources))):
            return "" if gated else m.group(0)
        idx = int(digits) - 1
        src = sources[idx] if idx < len(sources) else None
        if gated:
            passages = src.get("passages") if isinstance(src, dict) else None
            return _passage_cite(digits, passages) if isinstance(passages, list) else ""
        if not isinstance(src, dict) or not _safe_citation_link(src.get("link")):
            return m.group(0)
        count = src.get("n_sources")
        cnt = (
            f" · {int(count)} articles"
            if type(count) in (int, float) and 1 < count <= 2**53 - 1 and count == int(count)
            else ""
        )
        outlet, title = src.get("outlet"), src.get("title")
        tip = html.escape(
            (outlet if isinstance(outlet, str) and outlet else "source") + cnt
            + (f" — {title}" if isinstance(title, str) and title else ""),
            quote=True,
        )
        link = html.escape(src["link"], quote=True)
        return (f'<sup class="cite"><a href="{link}" target="_blank" '
                f'rel="noopener" title="{tip}">{m.group(1)}</a></sup>')

    return _MD_CITE.sub(cite, s)


_TEMPORAL_BADGE_RE = re.compile(
    r"\[(NEW|ONGOING(?: · [^\]]+)?|REPORTED [A-Z]{3} \d{1,2}|"
    r"MATERIAL UPDATE(?: · [^\]]+)?|"
    r"YESTERDAY · [^\]]+|EVENT [A-Z]{3} \d{1,2} · [^\]]+|"
    r"FOLLOW-UP COVERAGE|PRIOR COVERAGE)\]"
)
_CITE_REF_RE = re.compile(r'<sup class="cite"><(?:a|button)\b[^>]*>(\d+)</(?:a|button)></sup>')


def _temporal_tone(label):
    if label == "NEW":
        return "new"
    if label.startswith("MATERIAL UPDATE"):
        return "update"
    if label.startswith("ONGOING"):
        return "ongoing"
    return "prior"


def _fallback_temporal_tip(label, src):
    n_src = src.get("n_sources") if isinstance(src, dict) else None
    cov = f" across {int(n_src)} articles" if isinstance(n_src, int) and n_src > 1 else ""
    fs = str((src or {}).get("first_seen") or "")
    fs_fmt = ""
    if len(fs) >= 8 and fs[:8].isdigit():
        try:
            fs_fmt = datetime.strptime(fs[:8], "%Y%m%d").strftime("%b %d, %Y").replace(" 0", " ")
        except ValueError:
            fs_fmt = ""
    has_event = isinstance((src or {}).get("event_url"), str) and str(src["event_url"]).startswith("/event/")
    click = "Click to open the full event page." if has_event else "Click to open the source article."
    if label.startswith("ONGOING") and fs_fmt:
        return f"Continuation of an event first tracked {fs_fmt}{cov}. {click}"
    if label.startswith("MATERIAL UPDATE") and fs_fmt:
        return f"Material update to an event first tracked {fs_fmt}{cov}. {click}"
    if label == "NEW":
        return f"New story first tracked within the last 24 hours{cov}. {click}"
    if fs_fmt:
        return f"Continued coverage of an event tracked since {fs_fmt}{cov}. {click}"
    return f"{label}{cov}. {click}"


def _linkify_temporal_badge(li_html, sources):
    """Turn a server-rendered [ONGOING · SINCE DEC 21] tag inside an <li> into a
    clickable pill linking to /event/<cluster_id> with a plain-English hover tooltip.
    Mirrors _linkifyTemporalBadges in static/js/markdown.js."""
    if not isinstance(sources, list) or not sources:
        return li_html
    m_badge = _TEMPORAL_BADGE_RE.search(li_html)
    if not m_badge:
        return li_html
    m_cite = _CITE_REF_RE.search(li_html)
    src = None
    if m_cite:
        idx = int(m_cite.group(1)) - 1
        if 0 <= idx < len(sources) and isinstance(sources[idx], dict):
            src = sources[idx]
    label = m_badge.group(1)
    tone = _temporal_tone(label)
    tip = (src.get("temporal_tooltip") if isinstance(src, dict) else None) or _fallback_temporal_tip(label, src or {})
    href = None
    if isinstance(src, dict):
        for cand in (src.get("event_url"), src.get("link")):
            if _safe_citation_link(cand):
                href = cand
                break
    suffix = ""
    if tone == "ongoing" and href:
        if href.startswith("/event/"):
            suffix = " · Event"
        elif href.startswith(("http://", "https://")):
            suffix = " · Source"
    label += suffix
    tip_attr = html.escape(tip, quote=True)
    aria = html.escape(f"{label} — {tip}", quote=True)
    if href:
        ext = '' if href.startswith('/') else ' target="_blank" rel="noopener"'
        badge = (
            f'<a class="temporal-badge tb-{tone}" href="{html.escape(href, quote=True)}"'
            f'{ext} data-tip="{tip_attr}" aria-label="{aria}">{label}</a>'
        )
    else:
        badge = f'<span class="temporal-badge tb-{tone}" data-tip="{tip_attr}">{label}</span>'
    return li_html[:m_badge.start()] + badge + li_html[m_badge.end():]


_WRITTEN_MARKERS = ("[ONGOING] ", "· Covered ", "· Last coverage ")


def _zoned_line(li_html, sources, zone):
    """Show a server-written UTC coverage date in the reader's zone. Mirrors _zonedLines in markdown.js."""
    cites = re.findall(r'>(\d+)</(?:a|button)></sup>|\[(\d+)\]', li_html)
    number = int(cites[-1][0] or cites[-1][1]) if cites else 0
    if not isinstance(sources, list) or not 0 < number <= len(sources):
        return li_html
    src = sources[number - 1]
    if not isinstance(src, dict) or not (src.get("carried") or src.get("earlier") or src.get("supporting")):
        return li_html
    try:
        seen = datetime.strptime(str(int(src.get("latest_seen"))), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return li_html
    written = f"{seen:%b} {seen.day}, {seen:%H:%M} UTC"
    local = seen.astimezone(ZoneInfo(zone))
    year = "" if local.year == datetime.now(ZoneInfo(zone)).year else f"{local.year}, "
    shown = f"{local:%b} {local.day}, {year}{local:%H:%M} {local:%Z}"
    for marker in _WRITTEN_MARKERS:
        if marker + written in li_html:
            return li_html.replace(
                marker + written,
                f'{marker}<time class="zoned-time" datetime="{seen:%Y-%m-%dT%H:%M:%S}.000Z">{shown}</time>', 1)
    return li_html


def _render_briefing_markdown(text, sources, zone=None):
    """Render stored briefing markdown to the same HTML markdown.js produces.

    Shared by the dashboard's Now first paint and the Daily Recap archive page,
    so both surfaces show identical citations and structure.
    """
    from briefing import _normalize_text

    out, items, para = [], [], []

    def flush_para():
        if para:
            out.append(f"<p>{_md_inline(' '.join(para), sources)}</p>")
            para.clear()

    def flush_list():
        if items:
            out.append("<ul>" + "".join(items) + "</ul>")
            items.clear()

    for line in _normalize_text(text).splitlines():
        line = line.strip()
        if not line:
            flush_para(); flush_list()
            continue
        m = _MD_LI.match(line)
        if m:
            flush_para()
            rendered = _md_inline(m.group(1), sources)
            if zone:
                rendered = _zoned_line(rendered, sources, zone)
            rendered = _linkify_temporal_badge(rendered, sources)
            items.append(f"<li>{rendered}</li>")
            continue
        m = _MD_H.match(line)
        if m:
            flush_para(); flush_list()
            out.append(f"<h4>{_md_inline(m.group(1), sources)}</h4>")
            continue
        flush_list()
        para.append(line)
    flush_para(); flush_list()
    return "".join(out) if out else None


def _now_html(view_id, zone=None):
    """Cached Now briefing rendered to HTML. Read-only — never generates.

    Returns (html_or_None, generated_at_or_None).
    """
    from _paths import DATA_DIR
    from briefing import now_cache_key, read_briefing_cache
    import story_context
    cached = read_briefing_cache(now_cache_key(view_id))
    if not cached or not cached[0]:
        return None, None
    age_s = (datetime.utcnow()
             - datetime.strptime(cached[2], "%Y-%m-%d %H:%M:%S")).total_seconds()
    if age_s > 48 * 3600:
        return None, None
    briefing_text, _ = story_context.resolve_now_briefing(DATA_DIR, view_id, cached[0])
    briefing_text = rolling_now.restore_cached_headlines(briefing_text, cached[3])
    return _render_briefing_markdown(briefing_text, cached[3], zone), cached[2]


def _briefing_html(view_id, hours):
    """Legacy window briefing renderer, kept for old links. Read-only."""
    from briefing import read_briefing_cache
    cached = read_briefing_cache(f"{view_id or '_all'}:{hours}")
    if not cached or not cached[0]:
        return None, None
    age_s = (datetime.utcnow()
             - datetime.strptime(cached[2], "%Y-%m-%d %H:%M:%S")).total_seconds()
    if age_s > 48 * 3600:
        return None, None
    return _render_briefing_markdown(cached[0], cached[3]), cached[2]


CLOCK_ZONES = {
    "UTC": "UTC", "America/New_York": "US Eastern", "America/Chicago": "US Central",
    "America/Denver": "US Mountain", "America/Los_Angeles": "US Pacific",
    "Europe/London": "London", "Europe/Berlin": "Berlin", "Asia/Tokyo": "Tokyo",
    "Asia/Shanghai": "Shanghai", "Asia/Kolkata": "India",
}
DEFAULT_CLOCK_ZONE = "America/New_York"


def _feed_groups(cards, hours, zone):
    """Keep first-seen group order and rank within groups, like renderFeed."""
    groups = {}
    local_zone = ZoneInfo(zone)
    for rank, card in enumerate(cards):
        try:
            # The feed serializes UTC crawl times as naive ISO strings.
            stamp = datetime.fromisoformat(card.get("timestamp") or "")
        except ValueError:
            label = "Time unavailable"
        else:
            local = stamp.replace(tzinfo=timezone.utc).astimezone(local_zone)
            label = local.date().isoformat()
            if hours <= 24:
                offset = local.strftime("%z")
                label += f" {local:%H}:00 UTC{offset[:3]}:{offset[3:]}"
        groups.setdefault(label, []).append(dict(card, feed_rank=rank))
    return groups.items()


def _latest_daily_tab_date(view_id):
    """Short 'Dec 25' label for the newest ready Daily Recap of view_id (read-only SQLite)."""
    try:
        from briefing import daily_archive_page as _archive_page
        page = _archive_page(view_id or "", 1)
        dates = page.get("dates") or []
        if not dates:
            return None
        dt = datetime.strptime(dates[0], "%Y-%m-%d")
        return f"{dt.strftime('%b')} {dt.day}"
    except Exception:
        return None


@bp.route("/")
def index():
    view, hours = _resolve_view_hours()
    view_id = view["id"] if view else ""
    initial_view = view_id
    if request.args.get("view", "").strip().startswith("custom-"):
        from articles import _resolve_view
        initial_view = (_resolve_view(request) or {}).get("id", "")

    # SSR only for the clean shareable shapes the cache is warmed for:
    # curated views / global, English, page 1. Anything else (custom pills,
    # en_only=0, extra filters) falls back to the client-rendered shell.
    ssr_ok = (
        (view is not None or not request.args.get("view"))
        and request.args.get("en_only") != "0"
        and not any(request.args.get(k) for k in (
            "q", "person", "org", "location", "theme", "domain", "outlet",
            "language", "date_from", "date_to", "page"))
    )
    # The warmed feed is ranked. Everything fetches individual articles by date.
    date_order = (request.args.get("order") == "date"
                  or request.args.get("sort") in ("oldest", "newest", "recent"))
    feed = _ssr_feed(view_id, hours) if ssr_ok and not date_order else None
    zone = request.cookies.get("dashClockTz")
    if zone not in CLOCK_ZONES:
        zone = DEFAULT_CLOCK_ZONE
    briefing, briefing_generated_at = _now_html(view_id, zone) if ssr_ok else (None, None)

    req_view_raw = (request.args.get("view") or "").strip()
    req_tab = (request.args.get("tab") or "").strip().lower()
    radar_view_ok = (
        (not req_view_raw or (view is not None and view["id"] in UNDER_THE_RADAR_VIEWS))
        and initial_view in UNDER_THE_RADAR_VIEWS
        and not initial_view.startswith("custom-")
    )
    ssr_tab = "radar" if req_tab == "radar" and radar_view_ok else "latest"

    if view:
        page_title = (
            f"Under the Radar · {view['name']} — {SITE_TITLE}"
            if ssr_tab == "radar"
            else f"{view['name']} — {SITE_TITLE}"
        )
        meta_desc = f"{view['description']} Read the latest briefing, daily recaps and source articles."
        canonical = f"{CANON_BASE}/?view={view['id']}"
    else:
        page_title = (
            f"Under the Radar — {SITE_TITLE}"
            if ssr_tab == "radar"
            else f"World news — {SITE_TITLE}"
        )
        meta_desc = SITE_DESC
        canonical = f"{CANON_BASE}/"

    now_utc = datetime.now(timezone.utc)
    local = now_utc.astimezone(ZoneInfo(zone))
    ssr_clock = f"{local:%a, %b} {local.day}, {local.year} · {local:%H:%M %Z}"
    ssr_clock_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    response = current_app.make_response(render_template(
        "index.html",
        clock_zones=CLOCK_ZONES,
        clock_zone=zone,
        ssr_clock=ssr_clock,
        ssr_clock_iso=ssr_clock_iso,
        ssr_groups=_feed_groups((feed or {}).get("articles") or [], hours, zone),
        page_title=page_title,
        meta_desc=meta_desc,
        canonical=canonical,
        og_image=f"{CANON_BASE}/static/og-card.png",
        ssr_articles=(feed or {}).get("articles"),
        ssr_total=(feed or {}).get("total"),
        ssr_snapshot_age_s=(feed or {}).get("snapshot_age_s"),
        ssr_snap_key=f"snap2:feed:{view_id}|{hours}|1|importance|coverage|groups" if feed else None,
        ssr_briefing=briefing,
        ssr_briefing_key=f"{view_id}|now",
        ssr_briefing_generated_at=briefing_generated_at,
        ssr_view=initial_view,
        ssr_view_name=view["name"] if view else None,
        ssr_tab=ssr_tab,
        ssr_daily_date=_latest_daily_tab_date(view_id) if ssr_ok else None,
        radar_views=UNDER_THE_RADAR_VIEWS,
        ssr_hours=hours,
    ))
    response.vary.add("Cookie")
    return response


# --- Daily Recap archive -----------------------------------------------------

def _view_label(view_id):
    view = find_view(view_id) if view_id else None
    return view["name"] if view else "Global News"


@bp.route("/daily")
def daily_archive_page():
    """Date-based archive of canonical Daily Recaps, filtered by view.

    Read-only: visiting this page never generates a recap.
    """
    view_id = (request.args.get("view") or "").strip()
    before = (request.args.get("before") or "").strip() or None
    from briefing import daily_archive_page as archive_page
    from pipeline.prewarm_briefings import CURATED_VIEWS
    selected = view_id if "view" in request.args else None
    page = archive_page(selected, 90, before)
    rows = page["rows"]

    def _href(recap_date, vid):
        return f"/daily/{recap_date}" + (f"?view={vid}" if vid else "")

    groups = {}
    for r in rows:
        vid = "" if r["view_id"] == "_all" else r["view_id"]
        groups.setdefault(r["recap_date"], []).append(
            {"view": vid, "label": _view_label(vid), "article_count": r.get("article_count"),
             "href": _href(r["recap_date"], vid)})
    days = []
    for date, recaps in groups.items():
        label = datetime.strptime(date, "%Y-%m-%d").strftime("%A, %B %d, %Y").replace(" 0", " ")
        days.append({"date": date, "label": label, "views": recaps})
    views = [{"id": "", "name": "Global"}]
    for vid in CURATED_VIEWS:
        if not vid:
            continue
        views.append({"id": vid, "name": _view_label(vid)})
    return render_template(
        "daily_archive.html",
        view_id=view_id,
        selected=selected,
        views=views,
        view_label=_view_label(view_id),
        days=days,
        total=len(rows),
        date_count=len(page["dates"]),
        has_more=page["has_more"],
        next_before=page["next_before"],
        canonical=f"{CANON_BASE}/daily" + (f"?view={view_id}" if selected is not None else ""),
    )


@bp.route("/daily/<recap_date>")
def daily_recap_page(recap_date):
    """Stable, shareable dated route for one canonical Daily Recap.

    Read-only. A missing date is a 404 that says so and links to the archive —
    it never triggers generation.
    """
    from briefing import daily_cache_key, daily_bounds, get_daily_state, read_briefing_cache

    view_id = (request.args.get("view") or "").strip()
    try:
        start_ts, end_ts, _start, _end = daily_bounds(recap_date)
    except ValueError as exc:
        return render_template(
            "daily_recap.html", recap_date=recap_date, recap=None, view_id=view_id,
            view_label=_view_label(view_id), error=str(exc),
            canonical=f"{CANON_BASE}/daily/{recap_date}",
        ), 404

    cached = read_briefing_cache(daily_cache_key(view_id, recap_date))
    state = get_daily_state(view_id, recap_date) or {}
    if not cached:
        return render_template(
            "daily_recap.html", recap_date=recap_date, recap=None, view_id=view_id,
            view_label=_view_label(view_id),
            error="No recap is available for this date and topic.",
            state=state.get("state"),
            canonical=f"{CANON_BASE}/daily/{recap_date}" + (f"?view={view_id}" if view_id else ""),
        ), 404

    briefing, article_count, generated_at, sources, meta = cached
    # The page masthead already renders the writer's title line.
    first, _, rest = briefing.lstrip().partition("\n")
    if first.strip() == f"## {_view_label(view_id)} — Daily Recap, {recap_date}":
        briefing = rest
    recap = {
        "html": _render_briefing_markdown(briefing, sources) or "",
        "article_count": article_count,
        "generated_at": generated_at,
        "utc_start": start_ts,
        "utc_end": end_ts,
        "model": (meta.get("model") or "").rsplit("/", 1)[-1],
        "n_candidates": meta.get("n_candidates"),
        "sources": sources,
    }
    return render_template(
        "daily_recap.html", recap_date=recap_date, recap=recap, view_id=view_id,
        view_label=_view_label(view_id), error=None, state=state.get("state"),
        canonical=f"{CANON_BASE}/daily/{recap_date}" + (f"?view={view_id}" if view_id else ""),
    )


# --- sitemap + robots --------------------------------------------------------

_sitemap_cache = {"at": 0.0, "xml": None}
_SITEMAP_TTL_S = 3600


def _w3c(ts):
    """YYYYMMDDHHMMSS bigint -> W3C datetime, or None."""
    if not ts:
        return None
    s = str(int(ts)).zfill(14)
    try:
        return f"{s[0:4]}-{s[4:6]}-{s[6:8]}T{s[8:10]}:{s[10:12]}:00+00:00"
    except Exception:
        return None


@bp.route("/sitemap.xml")
def sitemap():
    now = time.time()
    if _sitemap_cache["xml"] and now - _sitemap_cache["at"] < _SITEMAP_TTL_S:
        return Response(_sitemap_cache["xml"], mimetype="application/xml")

    from articles import _data_version
    try:
        version = int(_data_version())
        feed_mod = (datetime.utcfromtimestamp(version).strftime(
            "%Y-%m-%dT%H:%M:%S+00:00") if version > 0 else None)
    except Exception:
        feed_mod = None

    entries = [(f"{CANON_BASE}/", feed_mod, "hourly", "1.0")]
    for v in VIEWS:
        entries.append((f"{CANON_BASE}/?view={v['id']}", feed_mod, "hourly", "0.8"))
    for path in ("/about", "/methodology", "/daily", "/search", "/sec-analysis"):
        entries.append((f"{CANON_BASE}{path}", None, "monthly", "0.3"))

    # /sec-analysis is a search form until it is given a ticker, so the bare URL
    # shows a crawler nothing. Seed the handful the page itself suggests; the store
    # holds 17,934 filers and listing them would be sitemap spam, not coverage.
    from routes.sec_analysis import SUGGESTED
    for tick, _name in SUGGESTED:
        entries.append((f"{CANON_BASE}/sec-analysis?ticker={tick}", None, "weekly", "0.4"))

    # Recent event permalinks: substantial (size>=3), newest first, capped.
    con = get_db()
    if con is not None:
        try:
            rows = con.execute(
                "SELECT cluster_id, latest_seen FROM clusters "
                "WHERE size >= 3 ORDER BY latest_seen DESC LIMIT 500"
            ).fetchall()
            for cid, latest in rows:
                entries.append((f"{CANON_BASE}/event/{cid}", _w3c(latest), None, "0.5"))
        except Exception:
            pass
        finally:
            try: con.close()
            except Exception: pass

    parts = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for loc, lastmod, changefreq, priority in entries:
        e = [f"<loc>{html.escape(loc)}</loc>"]
        if lastmod:
            e.append(f"<lastmod>{lastmod}</lastmod>")
        if changefreq:
            e.append(f"<changefreq>{changefreq}</changefreq>")
        if priority:
            e.append(f"<priority>{priority}</priority>")
        parts.append("<url>" + "".join(e) + "</url>")
    parts.append("</urlset>")
    xml = "\n".join(parts)

    _sitemap_cache.update(at=now, xml=xml)
    return Response(xml, mimetype="application/xml")


@bp.route("/robots.txt")
def robots():
    return Response(
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /admin\n"
        "Disallow: /login\n"
        "Disallow: /api/\n"
        f"Sitemap: {CANON_BASE}/sitemap.xml\n",
        mimetype="text/plain",
    )


@bp.route("/googlecd0185132db2bdea.html")
def google_site_verification():
    return Response(
        "google-site-verification: googlecd0185132db2bdea.html",
        mimetype="text/html",
    )


@bp.route("/sw.js")
def service_worker():
    """Serve the service worker from root scope so it controls the whole site."""
    from flask import send_from_directory
    resp = send_from_directory(current_app.static_folder, "sw.js", mimetype="application/javascript")
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-cache"  # so SW updates propagate immediately
    return resp


@bp.route("/search")
def search_page():
    """Standalone semantic search interface."""
    return render_template("search.html")


def _fmt_event_ts(ts):
    """Format a YYYYMMDDHHMMSS bigint as a readable UTC string."""
    if not ts:
        return ""
    s = str(int(ts)).zfill(14)
    try:
        return datetime(int(s[0:4]), int(s[4:6]), int(s[6:8]),
                        int(s[8:10]), int(s[10:12])).strftime("%b %d, %Y %H:%M UTC")
    except Exception:
        return ""


@bp.route("/event/<cluster_id>")
def event_detail(cluster_id):
    """Persistent, shareable event intelligence page.

    Renders from the denormalized members_json snapshot (so links survive
    pruning), enriched with gal_recent descriptions, article_tags topics,
    verified briefing synthesis from users.db, and optional official primary
    records from knowledge_graph.db. Zero extra LLM calls.
    """
    from _paths import DATA_DIR
    import event_context as ec
    from models import get_user_db
    from social_store import published_context, record_visit

    con = cancel = None
    row = None
    library_unavailable = missing = False
    snapshot_age = None
    enriched_topics = []
    members = []
    related_events = []
    from_view_arg = (request.args.get("from") or "").strip()
    saved = reader_store.load("event", cluster_id)
    pub_root = reader_publication.configured_root()
    pub_gen = reader_publication.generation(pub_root) if pub_root else None
    pub_cache_key = (str(pub_root.resolve()), pub_gen, cluster_id, from_view_arg) if (pub_root and pub_gen) else None
    pub_cached = _event_pub_get(pub_cache_key) if pub_cache_key else None

    # A published copy can change at any moment and is cheap to open, so saved snapshots
    # never bypass it; repeat hits within the same immutable generation use _EVENT_PUB_CACHE.
    hot = bool(saved) and saved[1] < HOT_EVENT_S and not saved[0].get("prefetched") and not pub_root
    if pub_cached is not None:
        row, members, enriched_topics, related_events = pub_cached
        cid, rep_url, title, image, size, first_seen, latest_seen, mjson = row
    else:
        try:
            if not hot:
                # With a saved copy to fall back on, do not wait for a busy library.
                con = get_db(max_retries=1) if saved else get_db()
                library_unavailable = con is None
            if con is not None:
                cancel = _arm_statement_timeout(con, 6)
                row = con.execute(
                    "SELECT cluster_id, rep_url, title, image, size, first_seen, latest_seen, members_json "
                    "FROM clusters WHERE cluster_id = ?",
                    [cluster_id],
                ).fetchone()
                missing = not row
                if row:
                    cid, rep_url, title, image, size, first_seen, latest_seen, mjson = row
                    members = json.loads(mjson) if mjson else []
                    members, enriched_topics = ec.enrich_members_and_topics(con, cid, members)
                related_events = ec.load_related_events(
                    DATA_DIR, cluster_id, duckdb_con=con, from_view=from_view_arg
                )
        except duckdb.Error:
            current_app.logger.warning("Event lookup failed for %s", cluster_id, exc_info=True)
            library_unavailable = True
        finally:
            if cancel is not None:
                cancel()
            if con is not None:
                con.close()

    # A saved row stands in when it is fresh or the library cannot answer; never for a live "not found".
    use_saved = pub_cached is None and bool(saved) and (hot or library_unavailable and not row and not missing)
    if use_saved:
        cid, rep_url, title, image, size, first_seen, latest_seen, mjson = saved[0]["row"]
        row = saved[0]["row"]
        members = json.loads(mjson)
        enriched_topics = list(saved[0].get("topics") or [])
        if not hot:
            snapshot_age = saved[1]
    elif pub_cached is None and row and not library_unavailable:
        if pub_cache_key:
            _event_pub_put(pub_cache_key, (tuple(row), members, enriched_topics, related_events))
        public = [m for m in members if isinstance(m, dict)
                  and str(m.get("url", "")).startswith(("https://", "http://"))]
        reader_store.save("event", cluster_id, {
            "row": [cid, rep_url, title, image, size, first_seen, latest_seen,
                    json.dumps(public, default=str)],
            "topics": [{"id": t["id"], "name": t["name"]} for t in enriched_topics],
        })
    elif missing:
        reader_store.forget("event", cluster_id)

    if not related_events and (use_saved or library_unavailable):
        related_events = ec.load_related_events(
            DATA_DIR, cluster_id, duckdb_con=None, from_view=from_view_arg
        )

    try:
        social = published_context(cluster_id)
    except Exception:
        social = None
    archived = False
    if not row and social:
        try:
            members = json.loads(social["members_json"])
        except (KeyError, TypeError, ValueError):
            members = []
        if isinstance(members, list):
            members = [m for m in members if isinstance(m, dict)
                       and str(m.get("url", "")).startswith(("https://", "http://"))]
        else:
            members = []
        if members:
            archived = True
            cid, rep_url, image, size = cluster_id, None, None, len(members)
            title, first_seen, latest_seen = social["title"], social["first_seen"], social["latest_seen"]
    if not row and not archived:
        back_link = ec.resolve_back_link(request.args.get("from"), request.referrer)
        if library_unavailable:
            return render_template("event_detail.html", cluster=None, back_link=back_link, unavailable=True,
                                   error="Event evidence is temporarily unavailable."), 503, {"Retry-After": "15"}
        return render_template("event_detail.html", cluster=None, back_link=back_link,
                               error="Event not found"), 404

    analytics = ec.build_timeline_analytics(
        members, rep_url=rep_url, first_seen=first_seen, latest_seen=latest_seen
    )
    member_urls = {m["url"] for m in analytics["members_chrono"]}
    if rep_url:
        member_urls.add(rep_url)

    briefing_ctx = None
    unfolded = []
    has_ai_sequence = False
    uc = None
    try:
        uc = get_user_db()
        briefing_ctx = ec.load_briefing_context(uc, cid, member_urls)
        unfolded, has_ai_sequence = ec.build_unfolded_sequence(analytics["days"], uc, cid)
    except Exception:
        briefing_ctx = None
    finally:
        if uc is not None:
            try:
                uc.close()
            except Exception:
                pass

    primary_records = ec.load_primary_records(DATA_DIR, cid)
    back_link = ec.resolve_back_link(request.args.get("from"), request.referrer)

    # Merge any briefing-featured views into topic pills if article_tags aged out
    topic_ids = {t["id"] for t in enriched_topics}
    if briefing_ctx:
        for fv in briefing_ctx.get("featured_views") or []:
            if fv["id"] and fv["id"] not in topic_ids:
                enriched_topics.append({"id": fv["id"], "name": fv["name"]})
                topic_ids.add(fv["id"])

    display_title = ec.pick_display_title(
        title, analytics["members_chrono"], briefing_ctx=briefing_ctx
    )
    cluster = {
        "id": cid,
        "rep_url": rep_url,
        "title": display_title,
        "image": image,
        "size": max(int(size or 0), len(analytics["members_chrono"])),
        "shown_count": len(analytics["members_chrono"]),
        "first_seen": analytics["first_seen_fmt"] or _fmt_event_ts(first_seen),
        "latest_seen": analytics["latest_seen_fmt"] or _fmt_event_ts(latest_seen),
        "first_seen_iso": analytics["first_seen_iso"],
        "latest_seen_iso": analytics["latest_seen_iso"],
        "span_text": analytics["span_text"],
        "unique_outlets": analytics["unique_outlets"],
        "unique_headline_count": analytics["unique_headline_count"],
        "collapsed_count": analytics["collapsed_count"],
        "top_outlets": analytics["top_outlets"],
        "days": analytics["days"],
        "milestones": analytics["milestones"],
        "members": analytics["members_latest"],
        "members_chrono": analytics["members_chrono"],
        "topics": enriched_topics,
    }
    try:
        record_visit(cluster_id, request.args.get("src", ""), method=request.method, headers=request.headers)
    except Exception:
        pass  # Attribution must never make an evidence page fail.
    return render_template(
        "event_detail.html",
        cluster=cluster,
        social=social,
        briefing_ctx=briefing_ctx,
        primary_records=primary_records,
        related_events=related_events,
        unfolded=unfolded,
        has_ai_sequence=has_ai_sequence,
        back_link=back_link,
        error=None,
        archived=archived,
        snapshot_age_s=snapshot_age,
        canonical=f"{CANON_BASE}/event/{cid}",
        og_image=f"{CANON_BASE}/static/og-card.png",
    )



# ── documentation facts ──────────────────────────────────────────────────────
# /about and /methodology make concrete claims — model names, event limits, cache
# windows, scoring weights, how many pills exist. Every one of those was hand-copied
# prose duplicating a constant in code, and on 2026-08-02 six of them were found
# wrong across three pages at once (GLM-4.7, Gemini 2.5 Flash, OpenRouter, "top 50
# events", "45 minutes", "a few built-in views" when there were 16). Inject them from
# the source of truth instead, so the pages cannot drift again.
def _doc_facts():
    facts = {}
    try:
        from briefing import BRIEFING_MODEL, DAILY_MAX_ITEMS, NOW_LOOKBACK_H
        from briefing import NOW_GLOBAL_LIMIT, NOW_TOPIC_LIMIT
        from briefing_evidence import MAX_STORIES
        from pipeline.prewarm_briefings import (
            CADENCE_HOURS, DAILY_LAG_S, PRIORITY_VIEWS, SECONDARY_CADENCE_HOURS,
        )
        from routes.api_briefing import NOW_WINDOW_H, NOW_WIDENED_H

        facts["model"] = BRIEFING_MODEL.rsplit("/", 1)[-1]
        facts["priority_views"] = [_view_label(v) for v in PRIORITY_VIEWS]
        facts["now_cadence_h"] = CADENCE_HOURS
        facts["secondary_cadence_h"] = SECONDARY_CADENCE_HOURS
        facts["now_lookback_h"] = NOW_LOOKBACK_H
        facts["now_window_h"] = NOW_WINDOW_H
        facts["now_widened_h"] = NOW_WIDENED_H
        facts["now_max_items"] = MAX_STORIES
        facts["now_global_candidates"] = NOW_GLOBAL_LIMIT
        facts["now_topic_candidates"] = NOW_TOPIC_LIMIT
        facts["daily_max_items"] = DAILY_MAX_ITEMS
        facts["daily_lag_min"] = DAILY_LAG_S // 60
    except Exception:
        pass
    try:
        from importance import (
            IMP_MIN_SPAN_H, IMP_TAU_HOURS, IMP_W_COVERAGE, IMP_W_VELOCITY, IMP_W_RECENCY,
        )
        facts["w_coverage"] = IMP_W_COVERAGE
        facts["w_velocity"] = IMP_W_VELOCITY
        facts["w_recency"] = IMP_W_RECENCY
        facts["velocity_min_minutes"] = round(IMP_MIN_SPAN_H * 60)
        facts["recency_decay_h"] = IMP_TAU_HOURS
    except Exception:
        pass
    try:
        facts["n_views"] = len(VIEWS)
        by_group = {}
        for v in VIEWS:
            by_group.setdefault(v.get("group", "Other"), []).append(v)
        facts["view_groups"] = by_group
    except Exception:
        pass
    # The judge and writer have independently configured gateway aliases.
    try:
        import sys as _sys
        from pathlib import Path as _Path
        _repo = str(_Path(__file__).resolve().parent.parent.parent)
        if _repo not in _sys.path:
            _sys.path.insert(0, _repo)
        from pipeline.pill_eval import JUDGE_MODEL
        facts["judge_model"] = JUDGE_MODEL.rsplit("/", 1)[-1]
    except Exception:
        pass
    facts.update(_pill_precision_facts())
    facts.update(_briefing_support_facts())
    facts.update(_storage_facts())
    return facts


# Precision claims on /methodology are the ones most likely to rot, because they
# are measurements rather than constants — and stale ones are worse than none:
# the "75-94%" figure survived six weeks during which the judge was not running
# at all. Read them from the newest pill_eval report so the page states what was
# last actually measured. Omit scores if no measurements are available.
def _pill_precision_facts(report_dir=None):
    out = {}
    try:
        from _paths import DATA_DIR
        from pipeline.pill_eval import PILL_INTENTS
        reports = sorted((report_dir or DATA_DIR / "pill_eval").glob("*.json"))
        names = {v["tag_category"]: v["name"] for v in VIEWS if v.get("tag_category")}
        latest = {}
        for path in reports:
            data = json.loads(path.read_text(encoding="utf-8"))
            ran = (data.get("ran_at") or "")[:10]
            for row in data.get("results", []):
                cat = row.get("category")
                if row.get("precision") is None or cat not in PILL_INTENTS or cat == "fda":
                    continue
                # The newest file is often a one-pill regional audit. Replace
                # each category independently instead of hiding every other pill.
                latest[cat] = {
                    "category": cat,
                    "name": names.get(cat, cat.replace("__v2", "").replace("_", " ").title()),
                    "precision": row["precision"],
                    "pct": f"{round(row['precision'] * 100)}%",
                    "n": row.get("sampled") or data.get("n"),
                    "date": ran,
                }
        if not latest:
            return out
        rows = sorted(latest.values(), key=lambda r: r["category"])
        vals = sorted(r["precision"] for r in rows)
        mid = len(vals) // 2
        median = vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2
        pct = lambda v: f"{round(v * 100)}%"
        out.update({
            "eval_rows": rows,
            "eval_min": pct(vals[0]), "eval_max": pct(vals[-1]),
            "eval_median": pct(median), "eval_pills": len(vals),
            "eval_date": max(r["date"] for r in rows),
        })
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return out


def _briefing_support_facts():
    out = {}
    try:
        from eval.briefing_audit import run, store
        ev = store.eval_db_ro()
        try:
            report = run.report(30, ev)
        finally:
            ev.close()
        supported = report["supported"]
        if supported["rate"] is not None:
            out.update({
                "briefing_support_pct": f"{supported['rate'] * 100:.1f}%",
                "briefing_support_n": report["factual_sentences"],
                "briefing_support_briefings": report["briefings"],
                "briefing_support_days": report["window_days"],
                "briefing_support_judge": report["judge_version"],
            })
    except Exception:
        # A documentation page must not fall over when the optional eval store
        # is absent; the template says unavailable rather than inventing a rate.
        pass
    return out


def _storage_facts():
    out = {}
    con = get_db()
    if con is None:
        return out
    try:
        if reader_publication.configured_root():
            gkg = reader_publication.read_precomputed(con, "stats")["gkg"]
            earliest, latest = gkg[1], gkg[2]
        else:
            earliest, latest = con.execute('SELECT min("V1DATE"), max("V1DATE") FROM gkg').fetchone()
        if earliest and latest:
            first = datetime.strptime(str(earliest), "%Y%m%d%H%M%S")
            last = datetime.strptime(str(latest), "%Y%m%d%H%M%S")
            out.update({
                "storage_days": (last.date() - first.date()).days + 1,
                "storage_earliest": first.strftime("%Y-%m-%d"),
                "storage_latest": last.strftime("%Y-%m-%d"),
            })
    except (ValueError, TypeError, duckdb.Error):
        # A new database may not have a GKG table yet.
        pass
    finally:
        con.close()
    return out


@bp.route("/about")
def about():
    return render_template("about.html", **_doc_facts())


@bp.route("/methodology")
def methodology():
    """Transparency: the logic behind everything the dashboard displays."""
    return render_template("methodology.html", **_doc_facts())
