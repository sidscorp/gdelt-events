"""Enriched context loader for /event/<cluster_id>.

Assembles everything needed for the Tufte event intelligence page with zero
extra LLM calls:
  * DuckDB cluster metadata, member descriptions (from gal_recent), and topic
    pills (from article_tags -> VIEWS)
  * Deterministic coverage analytics: span, outlet diversity, daily volume
    histogram, chronological day buckets, and origin/peak/latest milestones
  * Verified briefing synthesis from users.db briefing_cache (what_happened,
    why_it_matters, salience, uncertainty, temporal status, featured views)
  * Optional authoritative primary records from data/knowledge_graph.db when
    present and matched to this cluster (gracefully omitted otherwise)
"""
from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from collections import Counter
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from pipeline.source_policy import AGGREGATORS, authority
from views import VIEWS, find_view
import wire_fingerprint as wf

_ROUNDUP_URL_RE = re.compile(
    r"/(?:up-first(?:-npr)?|morning-briefing|evening-briefing|5-things|five-things|"
    r"news-roundup|daily-digest|daily-roundup|what-to-know)(?:/|$|-)",
    re.IGNORECASE,
)
_ROUNDUP_TITLE_RE = re.compile(
    r"(?:\.\s+And,\s+|"
    r"\b(?:5|five|6|six|7|seven|10|ten)\s+things\s+to\s+know\b|"
    r"\b(?:morning|evening|daily|weekend|midday)\s+(?:briefing|roundup|digest|newsletter)\b|"
    r"\bwhat\s+to\s+know\s+(?:today|this\s+(?:morning|week|evening))\b|"
    r"\btop\s+(?:stories|headlines)\s+(?:of|for)\s+(?:the\s+day|today)\b|"
    r"\bup\s+first\s+briefing\b)",
    re.IGNORECASE,
)


def is_roundup_article(title: str | None, url: str | None = None) -> bool:
    """True for multi-topic digest/roundup articles (e.g. NPR Up First, 5 Things to Know)."""
    if url and _ROUNDUP_URL_RE.search(str(url)):
        return True
    if title and _ROUNDUP_TITLE_RE.search(str(title)):
        return True
    return False


def pick_display_title(
    raw_title: str | None,
    members: list[dict] | None,
    *,
    briefing_ctx: dict | None = None,
) -> str:
    """Return a clean single-topic event title when clusters.title is a multi-story roundup.

    Never alters underlying publisher headlines in the source timeline.
    """
    base = (raw_title or "").strip()
    if base and not is_roundup_article(base):
        return base
    # Prefer verified briefing headline when available and non-roundup
    if isinstance(briefing_ctx, dict):
        bh = (briefing_ctx.get("headline") or "").strip()
        if bh and not is_roundup_article(bh):
            return bh
    # Fall back to the cleanest non-roundup member title (prefer newest/non-domain outlet)
    candidates = [
        m for m in (members or [])
        if isinstance(m, dict)
        and (m.get("title") or "").strip()
        and not is_roundup_article(m.get("title"), m.get("url"))
    ]
    if candidates:
        candidates.sort(
            key=lambda m: (
                1 if (m.get("outlet") and "." not in str(m.get("outlet"))) else 0,
                int(m.get("crawled_at") or 0),
            ),
            reverse=True,
        )
        t = str(candidates[0]["title"]).strip()
        if " | " in t:
            t = t.rsplit(" | ", 1)[0].strip()
        return t
    return base or "(untitled event)"

UNCERTAINTY_LABELS = {
    "corroborated": "Corroborated across outlets",
    "single_source": "Single-outlet report",
    "party_claim": "Attributed party claim",
    "disputed": "Disputed reporting",
}

_CAT_TO_VIEW = {
    v["tag_category"]: {"id": v["id"], "name": v["name"]}
    for v in VIEWS
    if v.get("tag_category")
}


def _parse_ts(ts) -> datetime | None:
    if not ts:
        return None
    s = str(ts).strip()
    if s.isdigit():
        s = s.zfill(14)[:14]
        try:
            return datetime(
                int(s[0:4]), int(s[4:6]), int(s[6:8]),
                int(s[8:10]), int(s[10:12]), int(s[12:14]),
            )
        except ValueError:
            return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _fmt_utc_full(dt: datetime | None) -> str:
    if dt is None:
        return ""
    return f"{dt.strftime('%b')} {dt.day}, {dt.year} · {dt.strftime('%H:%M')} UTC"


def _fmt_day_label(dt: datetime) -> str:
    return f"{dt.strftime('%a, %b')} {dt.day}"


def _fmt_day_short(dt: datetime) -> str:
    return f"{dt.strftime('%b')} {dt.day}"


def _fmt_span(first_dt: datetime | None, latest_dt: datetime | None) -> str:
    if not first_dt or not latest_dt:
        return ""
    secs = max(0, int((latest_dt - first_dt).total_seconds()))
    if secs < 600:
        return "Single update"
    hours = secs // 3600
    mins = (secs % 3600) // 60
    if hours < 1:
        return f"{mins} min"
    if hours < 24:
        return f"{hours}h {mins}m" if mins else f"{hours}h"
    days = hours // 24
    rem_h = hours % 24
    return f"{days}d {rem_h}h" if rem_h else f"{days}d"


def _clean_outlet(member: dict) -> str:
    outlet = (member.get("outlet") or "").strip()
    dom = (member.get("domain") or "").strip().lower()
    if outlet and outlet.lower() not in ("unknown", "source"):
        return outlet
    if dom:
        return dom.removeprefix("www.")
    url = member.get("url") or ""
    host = urlparse(url).netloc.lower().removeprefix("www.")
    return host or "Source"


def resolve_back_link(from_view: str | None = None, referrer: str | None = None) -> dict:
    """Return a safe back link preserving the view the reader came from."""
    vid = (from_view or "").strip()
    if not vid and referrer:
        try:
            parsed = urlparse(referrer)
            qs = parse_qs(parsed.query)
            vid = (qs.get("view") or [""])[0].strip()
        except Exception:
            vid = ""
    if vid:
        v = find_view(vid)
        if v:
            return {"href": f"/?view={v['id']}", "label": f"Back to {v['name']}"}
    return {"href": "/", "label": "Back to Dashboard"}


def enrich_members_and_topics(
    con, cluster_id: str, members: list[dict]
) -> tuple[list[dict], list[dict]]:
    """Attach gal_recent descriptions and article_tags topics using an open DuckDB con."""
    # 1. Normalize descriptions already carried in members_json ("desc" or "description")
    # so we skip scanning daily gal_recent Parquet files when descriptions are present.
    missing_urls: list[str] = []
    seen_missing: set[str] = set()
    missing_times: list[int] = []
    all_have_ts = True
    for m in members:
        if not isinstance(m, dict):
            continue
        existing = m.get("description") or m.get("desc")
        if existing:
            m["description"] = " ".join(str(existing).split())[:260]
            continue
        # build_clusters.py always populates the "desc" key from gal.description,
        # so an explicit empty "desc" means gal already had no description.
        if "desc" in m:
            continue
        u = m.get("url")
        if u and u not in seen_missing and len(missing_urls) < 150:
            seen_missing.add(u)
            missing_urls.append(u)
            raw_ts = m.get("crawled_at")
            try:
                ts_int = int(raw_ts) if raw_ts is not None else 0
            except (TypeError, ValueError):
                ts_int = 0
            if ts_int >= 19000000000000:
                missing_times.append(ts_int)
            else:
                all_have_ts = False

    if con is None:
        return members, []

    desc_by_url: dict[str, str] = {}
    if missing_urls:
        try:
            ph = ",".join("?" for _ in missing_urls)
            if all_have_ts and missing_times:
                # Day-aligned bounds let DuckDB prune unrelated daily gal_recent Parquet partitions.
                lo = (min(missing_times) // 1000000) * 1000000
                hi = (max(missing_times) // 1000000) * 1000000 + 235959
                rows = con.execute(
                    f"SELECT url, description FROM gal_recent "
                    f"WHERE crawled_at >= ? AND crawled_at <= ? AND url IN ({ph}) AND description IS NOT NULL",
                    [lo, hi, *missing_urls],
                ).fetchall()
            else:
                rows = con.execute(
                    f"SELECT url, description FROM gal_recent WHERE url IN ({ph}) AND description IS NOT NULL",
                    missing_urls,
                ).fetchall()
            for u, d in rows:
                if u and d and u not in desc_by_url:
                    desc_by_url[u] = " ".join(str(d).split())[:260]
        except Exception:
            pass
    for m in members:
        if isinstance(m, dict) and not m.get("description") and m.get("url") in desc_by_url:
            m["description"] = desc_by_url[m["url"]]

    # 2. Topic pills from article_tags
    topics: list[dict] = []
    try:
        t_rows = con.execute(
            """
            SELECT t.category, count(DISTINCT t.article_id) AS n
            FROM article_tags t
            JOIN cluster_members m ON m.article_url = t.article_id
            WHERE m.cluster_id = ? AND t.source_type = 'gal'
            GROUP BY t.category
            ORDER BY n DESC
            LIMIT 8
            """,
            [cluster_id],
        ).fetchall()
        for cat, _n in t_rows:
            v = _CAT_TO_VIEW.get(cat)
            if v:
                topics.append(v)
    except Exception:
        pass
    return members, topics


_HEADLINE_PREFIX_RE = re.compile(
    r"^(?:breaking(?:\s+news)?|update(?:\s+\d+)?|live(?:\s+updates)?|watch|video|exclusive|opinion)\s*[:\-–—]\s*",
    re.IGNORECASE,
)
_HEADLINE_SUFFIX_SEP_RE = re.compile(r"\s+(?:\||::|—|–|-)\s+")
_DOTTED_ACRONYM_RE = re.compile(r"\b(?:[a-z]\.){2,}", re.IGNORECASE)
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_HEADLINE_STOPWORDS = frozenset({
    "a", "an", "the", "of", "in", "on", "at", "to", "for", "by", "from",
    "with", "as", "is", "are", "was", "were", "be", "and", "or", "that",
    "this", "its", "their", "his", "her",
})


def _strip_headline_chrome(title: str, outlet: str = "", domain: str = "") -> str:
    """Remove leading wire labels and trailing publisher suffixes for comparison only."""
    s = unicodedata.normalize("NFKC", (title or "").strip())
    s = _HEADLINE_PREFIX_RE.sub("", s).strip()
    parts = _HEADLINE_SUFFIX_SEP_RE.split(s)
    if len(parts) >= 2:
        tail = parts[-1].strip()
        head = " ".join(parts[:-1]).strip()
        if len(tail) <= 45 and len(head.split()) >= 3:
            tail_l = tail.casefold()
            outlet_l = (outlet or "").strip().casefold()
            dom_base = (domain or "").strip().casefold().removeprefix("www.").split(".")[0]
            tail_tokens = set(re.findall(r"[^\W_]+", tail_l))
            outlet_tokens = set(re.findall(r"[^\W_]+", outlet_l)) if outlet_l else set()
            is_brand_suffix = (
                bool(outlet_l and (tail_l in outlet_l or outlet_l in tail_l))
                or bool(dom_base and len(dom_base) >= 3 and dom_base in tail_l)
                or bool(tail_tokens and outlet_tokens and len(tail_tokens & outlet_tokens) >= 1
                        and len(tail_tokens) <= 4)
                or ("." in tail and " " not in tail)
            )
            if is_brand_suffix:
                s = head
    return s


def _headline_signature(article: dict):
    """Deterministic comparison signature for grouping duplicate/near-duplicate headlines."""
    stripped = _strip_headline_chrome(
        article.get("title") or "",
        article.get("outlet") or "",
        article.get("domain") or "",
    )
    collapsed = _DOTTED_ACRONYM_RE.sub(lambda m: m.group(0).replace(".", ""), stripped)
    norm = tuple(re.findall(r"[^\W_]+", collapsed.casefold()))
    content = tuple(t for t in norm if t not in _HEADLINE_STOPWORDS)
    content_set = frozenset(content)
    nums = frozenset(_NUMBER_RE.findall(collapsed))
    dom = (article.get("domain") or "").lower().removeprefix("www.")
    fp = wf._fingerprint(dom, {"title": stripped, "desc": article.get("description") or ""}) if dom else None
    return norm, content, content_set, nums, fp


def _headlines_similar(sig_a, sig_b, *, same_outlet: bool = False) -> bool:
    """True when two articles carry the same or a near-identical syndicated headline."""
    norm_a, content_a, set_a, nums_a, fp_a = sig_a
    norm_b, content_b, set_b, nums_b, fp_b = sig_b
    if not norm_a or not norm_b:
        return False
    # 1. Exact normalized headline match (after stripping outlet chrome and dotted acronyms)
    if norm_a == norm_b and (len(norm_a) >= 3 or (same_outlet and len(norm_a) >= 2)):
        return True
    # 2. Exact content-word sequence match (catches "US strike" vs "the U.S. strike")
    if content_a == content_b and len(content_a) >= 4:
        return True
    # 3. Shared wire fingerprint (identical title or corroborated summary shingles)
    if fp_a is not None and fp_b is not None and wf._same_report(fp_a, fp_b):
        return True
    # 4. Near-duplicate token overlap with strict numeric guard so distinct updates never merge
    if len(set_a) < 5 or len(set_b) < 5:
        return False
    if (nums_a or nums_b) and nums_a != nums_b:
        return False
    inter = len(set_a & set_b)
    if inter < 4:
        return False
    union = len(set_a | set_b)
    min_len = min(len(set_a), len(set_b))
    return (inter / union) >= 0.72 and (inter / min_len) >= 0.80


def _lead_rank(article: dict) -> tuple:
    """Canonical ordering within a duplicate headline group."""
    dom = (article.get("domain") or "").lower().removeprefix("www.")
    is_agg = any(dom == a or dom.endswith("." + a) for a in AGGREGATORS)
    try:
        ts = int(article.get("crawled_at") or 0)
    except (TypeError, ValueError):
        ts = 0
    return (
        1 if article.get("is_rep") else 0,
        0 if is_agg else 1,
        authority(dom),
        1 if article.get("description") else 0,
        1 if ts > 0 else 0,
        -ts,
        article.get("url") or "",
    )


def group_similar_headlines(articles: list[dict]) -> list[dict]:
    """Collapse exact and near-identical syndicated headlines within a day bucket.

    Compares each candidate only against a group's anchor signature (no A≈B≈C
    chaining), preserves every underlying article as an expandable sibling, and
    picks the most authoritative canonical lead per group.
    """
    raw_groups: list[tuple[tuple, str, list[dict]]] = []
    for art in articles:
        sig = _headline_signature(art)
        outlet_l = (art.get("outlet") or "").lower()
        matched_bucket = None
        for anchor_sig, anchor_outlet, members in raw_groups:
            if _headlines_similar(anchor_sig, sig, same_outlet=(outlet_l == anchor_outlet)):
                matched_bucket = members
                break
        if matched_bucket is not None:
            matched_bucket.append(art)
        else:
            raw_groups.append((sig, outlet_l, [art]))

    groups: list[dict] = []
    for _sig, _outlet, items in raw_groups:
        lead = max(items, key=_lead_rank)
        siblings = [a for a in items if a["url"] != lead["url"]]
        lead_outlet_l = (lead.get("outlet") or "").lower()
        sib_outlets = list(dict.fromkeys(
            s["outlet"] for s in siblings if s.get("outlet") and s["outlet"].lower() != lead_outlet_l
        ))
        same_outlet_only = bool(siblings) and not sib_outlets
        if len(sib_outlets) > 3:
            sib_preview = ", ".join(sib_outlets[:3]) + f" +{len(sib_outlets) - 3} more"
        else:
            sib_preview = ", ".join(sib_outlets)
        all_outlets = sorted({(a.get("outlet") or "").lower() for a in items if a.get("outlet")})
        search_blob = " ".join(
            f"{a.get('outlet', '')} {a.get('title', '')} {a.get('description', '')}"
            for a in items
        ).lower()
        groups.append({
            "lead": lead,
            "siblings": siblings,
            "count": len(items),
            "unique_outlets": len(all_outlets),
            "same_outlet_only": same_outlet_only,
            "sibling_outlets_preview": sib_preview,
            "is_origin": any(a.get("is_origin") for a in items),
            "is_rep": any(a.get("is_rep") for a in items),
            "all_outlets_pipe": "|" + "|".join(all_outlets) + "|",
            "search_blob": search_blob,
        })
    return groups


def build_timeline_analytics(
    members: list[dict], *, rep_url: str | None = None, first_seen=None, latest_seen=None
) -> dict:
    """Group members chronologically by UTC day and compute coverage stats & milestones."""
    # Deduplicate by URL while preserving richest record
    deduped: list[dict] = []
    seen_urls: set[str] = set()
    for raw in members:
        if not isinstance(raw, dict):
            continue
        url = (raw.get("url") or "").strip()
        if not url or not url.startswith(("https://", "http://")):
            continue
        if url in seen_urls:
            continue
        seen_urls.add(url)
        dt = _parse_ts(raw.get("crawled_at"))
        outlet = _clean_outlet(raw)
        dom = (raw.get("domain") or urlparse(url).netloc or "").lower().removeprefix("www.")
        deduped.append({
            "url": url,
            "title": (raw.get("title") or url).strip(),
            "description": (raw.get("description") or raw.get("desc") or "").strip(),
            "outlet": outlet,
            "domain": dom,
            "crawled_at": raw.get("crawled_at") or 0,
            "dt": dt,
            "iso": dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else "",
            "when": _fmt_utc_full(dt),
            "when_short": dt.strftime("%H:%M UTC") if dt else "",
            "day_key": dt.strftime("%Y-%m-%d") if dt else "undated",
            "is_rep": bool(rep_url and url == rep_url),
            "is_origin": False,
        })

    # Chronological sort (oldest -> newest)
    chrono = sorted(deduped, key=lambda m: (m["crawled_at"] or 0, m["url"]))
    if chrono:
        chrono[0]["is_origin"] = True

    first_dt = _parse_ts(first_seen) or (chrono[0]["dt"] if chrono else None)
    latest_dt = _parse_ts(latest_seen) or (chrono[-1]["dt"] if chrono else None)

    outlet_counts = Counter(m["outlet"] for m in chrono)
    top_outlets = [
        {"name": name, "count": cnt}
        for name, cnt in outlet_counts.most_common(10)
    ]

    # Group by UTC day
    buckets: dict[str, list[dict]] = {}
    for m in chrono:
        buckets.setdefault(m["day_key"], []).append(m)

    day_keys = sorted(k for k in buckets if k != "undated")
    if "undated" in buckets:
        day_keys.append("undated")

    max_day_count = max((len(buckets[k]) for k in day_keys), default=1) or 1
    peak_key = max(
        (k for k in day_keys if k != "undated"),
        key=lambda k: (len(buckets[k]), k),
        default=None,
    )

    days: list[dict] = []
    total_articles = len(chrono)
    total_unique_headlines = 0
    for idx, k in enumerate(day_keys):
        arts = buckets[k]
        groups = group_similar_headlines(arts)
        total_unique_headlines += len(groups)
        dt_day = datetime.strptime(k, "%Y-%m-%d") if k != "undated" else None
        is_first = idx == 0
        is_latest = idx == len(day_keys) - 1
        is_peak = (k == peak_key) and len(day_keys) >= 2
        day_outlets = list(dict.fromkeys(a["outlet"] for a in arts))
        preview = ", ".join(day_outlets[:4])
        if len(day_outlets) > 4:
            preview += f" +{len(day_outlets) - 4} more"
        days.append({
            "date_iso": k,
            "label": _fmt_day_label(dt_day) if dt_day else "Undated",
            "short_label": _fmt_day_short(dt_day) if dt_day else "—",
            "count": len(arts),
            "unique_headline_count": len(groups),
            "collapsed_count": len(arts) - len(groups),
            "bar_pct": max(10, int(round((len(arts) / max_day_count) * 100))),
            "is_first_day": is_first,
            "is_latest_day": is_latest,
            "is_peak_day": is_peak,
            "outlet_preview": preview,
            "default_open": bool(total_articles <= 24 or is_first or is_latest or is_peak),
            "articles": arts,
            "groups": groups,
        })

    milestones = {
        "origin": chrono[0] if chrono else None,
        "latest": chrono[-1] if len(chrono) > 1 else None,
        "peak_day": next((d for d in days if d["is_peak_day"]), None),
    }

    return {
        "members_chrono": chrono,
        "members_latest": list(reversed(chrono)),
        "days": days,
        "unique_outlets": len(outlet_counts),
        "unique_headline_count": total_unique_headlines,
        "collapsed_count": total_articles - total_unique_headlines,
        "top_outlets": top_outlets,
        "span_text": _fmt_span(first_dt, latest_dt),
        "first_seen_fmt": _fmt_utc_full(first_dt),
        "latest_seen_fmt": _fmt_utc_full(latest_dt),
        "first_seen_iso": first_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if first_dt else "",
        "latest_seen_iso": latest_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if latest_dt else "",
        "milestones": milestones,
    }


def load_briefing_context(
    user_db: sqlite3.Connection | None,
    cluster_id: str,
    member_urls: set[str] | None = None,
) -> dict | None:
    """Pull verified briefing synthesis for this cluster from briefing_cache (0 LLM calls)."""
    if user_db is None:
        return None
    urls = member_urls or set()
    event_path = f"/event/{cluster_id}"
    try:
        rows = user_db.execute(
            """
            SELECT cache_key, generated_at, sources_json, meta_json
            FROM briefing_cache
            WHERE cache_key LIKE 'now:%'
            ORDER BY generated_at DESC
            """
        ).fetchall()
    except Exception:
        return None

    featured_views: list[dict] = []
    best_synthesis: dict | None = None

    for row in rows:
        cache_key = row["cache_key"] if isinstance(row, sqlite3.Row) else row[0]
        gen_at = row["generated_at"] if isinstance(row, sqlite3.Row) else row[1]
        s_raw = row["sources_json"] if isinstance(row, sqlite3.Row) else row[2]
        m_raw = row["meta_json"] if isinstance(row, sqlite3.Row) else row[3]
        try:
            sources = json.loads(s_raw or "[]")
        except Exception:
            continue
        matched_src = None
        for s in sources:
            if not isinstance(s, dict) or not s.get("chosen"):
                continue
            if (
                s.get("cluster_id") == cluster_id
                or s.get("event_url") == event_path
                or (s.get("link") and s.get("link") in urls)
            ):
                matched_src = s
                break
        if matched_src is None:
            continue

        vid = cache_key.split(":", 1)[1] if ":" in cache_key else ""
        if vid == "_all":
            v_info = {"id": "", "name": "Global News", "href": "/", "generated_at": gen_at}
        else:
            v = find_view(vid)
            v_info = {
                "id": vid,
                "name": v["name"] if v else vid,
                "href": f"/?view={vid}",
                "generated_at": gen_at,
            }
        if not any(x["id"] == v_info["id"] for x in featured_views):
            featured_views.append(v_info)

        if best_synthesis is None:
            try:
                meta = json.loads(m_raw or "{}")
            except Exception:
                meta = {}
            payload = (meta.get("payload") or {}) if isinstance(meta, dict) else {}
            wm = None
            for item in payload.get("what_matters_now") or []:
                if isinstance(item, dict) and item.get("id") == matched_src.get("n"):
                    wm = item
                    break
            unc = (matched_src.get("uncertainty") or "").strip().lower()
            best_synthesis = {
                "view_name": v_info["name"],
                "view_href": v_info["href"],
                "generated_at": gen_at,
                "headline": (wm or {}).get("headline") or matched_src.get("title") or "",
                "what_happened": (wm or {}).get("what_happened") or "",
                "why_it_matters": (wm or {}).get("why_it_matters") or "",
                "salience": matched_src.get("salience"),
                "uncertainty": unc,
                "uncertainty_label": UNCERTAINTY_LABELS.get(unc, ""),
                "temporal_display": matched_src.get("temporal_display") or "",
                "temporal_tooltip": matched_src.get("temporal_tooltip") or "",
                "event_date": matched_src.get("event_date"),
                "event_date_evidence": matched_src.get("event_date_evidence"),
                "material_change": matched_src.get("new_fact"),
            }

    if not best_synthesis and not featured_views:
        return None
    result = best_synthesis or {}
    result["featured_views"] = featured_views
    return result


def load_primary_records(data_dir: Path | None, cluster_id: str) -> list[dict]:
    """Optional graph hook: return linked official records from knowledge_graph.db if present."""
    if data_dir is None:
        return []
    kg_path = Path(data_dir) / "knowledge_graph.db"
    if not kg_path.exists():
        return []
    con = None
    try:
        con = sqlite3.connect(f"file:{kg_path}?mode=ro", uri=True, timeout=5.0)
        con.row_factory = sqlite3.Row
        s_rows = con.execute(
            """
            SELECT DISTINCT sm.storyline_id, sm.relation, sm.confidence, sm.rationale,
                   s.lead_lag_hours
            FROM storyline_members sm
            JOIN storylines s ON s.storyline_id = sm.storyline_id
            WHERE sm.node_id = ?
            """,
            (f"cl:{cluster_id}",),
        ).fetchall()
        if not s_rows:
            return []
        records: list[dict] = []
        seen: set[str] = set()
        for sr in s_rows:
            p_rows = con.execute(
                """
                SELECT n.node_id, n.title, n.summary, n.url, n.source_label,
                       n.valid_at, n.meta_json
                FROM storyline_members pm
                JOIN nodes n ON n.node_id = pm.node_id
                WHERE pm.storyline_id = ? AND pm.track = 'primary'
                ORDER BY COALESCE(pm.occurred_at, n.valid_at) ASC
                """,
                (sr["storyline_id"],),
            ).fetchall()
            for pr in p_rows:
                if pr["node_id"] in seen:
                    continue
                seen.add(pr["node_id"])
                try:
                    meta = json.loads(pr["meta_json"] or "{}")
                except Exception:
                    meta = {}
                ll = sr["lead_lag_hours"]
                if ll is not None:
                    if ll >= 0:
                        timing = f"Official record published {ll:.1f}h ahead of press"
                    else:
                        timing = f"Press broke {-ll:.1f}h before official publication"
                else:
                    timing = ""
                records.append({
                    "title": pr["title"],
                    "summary": pr["summary"] or "",
                    "url": pr["url"],
                    "source_label": pr["source_label"],
                    "published_date": (pr["valid_at"] or "")[:10],
                    "lead_lag_hours": ll,
                    "timing_note": timing,
                    "relation": sr["relation"],
                    "confidence": sr["confidence"],
                    "rationale": sr["rationale"] or "",
                    "severity": meta.get("severity"),
                    "cve_id": meta.get("cve_id"),
                    "agency_or_vendor": meta.get("agency_or_vendor"),
                })
        return records
    except Exception:
        return []
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


def load_related_events(
    data_dir: Path | None,
    cluster_id: str,
    *,
    duckdb_con=None,
    from_view: str | None = None,
    limit: int = 3,
) -> list[dict]:
    """Bounded read of verified related events from data/story_memory.db (0 LLM calls).

    Returns at most ``limit`` verified target events (preferring 2) with explicit
    directional relation labels, clean descriptive titles, and human dates.
    Suppresses self-links, repeats, duplicates, and dead/unarchived targets.
    Preserves valid ``?from=<view>`` navigation across event-to-event hops.
    """
    if data_dir is None or not cluster_id:
        return []
    from pipeline import story_memory as sm

    cid = sm.validate_cluster_id(cluster_id)
    if not cid:
        return []
    sm_path = sm.db_path(data_dir)
    if not sm_path.exists():
        return []

    safe_from = ""
    if from_view:
        v = find_view(from_view.strip())
        if v:
            safe_from = v["id"]

    con = None
    try:
        con = sm.connect(data_dir, read_only=True)
        rows = con.execute(
            """
            SELECT src_cluster_id, dst_cluster_id, relation, direction,
                   forward_label, reverse_label, dst_title, dst_date,
                   src_title, src_date, built_at
            FROM connections
            WHERE decision = 'accepted'
              AND relation != 'repeat'
              AND (src_cluster_id = ? OR dst_cluster_id = ?)
            ORDER BY built_at DESC
            LIMIT 16
            """,
            (cid, cid),
        ).fetchall()
    except Exception:
        return []
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass

    if not rows:
        return []

    def _resolve_target(target_cid: str) -> tuple[bool, str, str]:
        """Verify target resolves to live cluster or archived social evidence."""
        if duckdb_con is not None:
            try:
                r = duckdb_con.execute(
                    "SELECT title, first_seen FROM clusters WHERE cluster_id = ? LIMIT 1",
                    [target_cid],
                ).fetchone()
                if r:
                    dt = _parse_ts(r[1])
                    return True, str(r[0] or ""), (dt.strftime("%Y-%m-%d") if dt else "")
            except Exception:
                pass
        try:
            from social_store import published_context
            sc = published_context(target_cid)
            if sc and sc.get("members_json"):
                dt = _parse_ts(sc.get("first_seen"))
                return True, str(sc.get("title") or ""), (dt.strftime("%Y-%m-%d") if dt else "")
        except Exception:
            pass
        return False, "", ""

    related: list[dict] = []
    seen_targets: set[str] = set()
    for r in rows:
        outgoing = r["src_cluster_id"] == cid
        target_cid = sm.validate_cluster_id(r["dst_cluster_id"] if outgoing else r["src_cluster_id"])
        if not target_cid or target_cid == cid or target_cid in seen_targets:
            continue

        live, live_title, live_date = _resolve_target(target_cid)
        if not live:
            continue

        label = (r["forward_label"] if outgoing else r["reverse_label"]) or "Related event"
        raw_title = (r["dst_title"] if outgoing else r["src_title"]) or live_title
        title = sm._sanitize_anchor_title(raw_title, max_len=110) or live_title[:110]
        if not title:
            continue

        date_iso = (r["dst_date"] if outgoing else r["src_date"]) or live_date or ""
        date_fmt = ""
        if len(date_iso) >= 10:
            try:
                dt = datetime.strptime(date_iso[:10], "%Y-%m-%d")
                date_fmt = f"{dt.strftime('%b')} {dt.day}, {dt.year}"
            except ValueError:
                date_fmt = date_iso[:10]

        href = f"/event/{target_cid}" + (f"?from={safe_from}" if safe_from else "")
        seen_targets.add(target_cid)
        related.append({
            "cluster_id": target_cid,
            "href": href,
            "title": title,
            "relation": r["relation"],
            "relation_label": label,
            "date_iso": date_iso[:10] if date_iso else "",
            "date_fmt": date_fmt,
            "direction": "earlier" if outgoing else "later",
        })
        if len(related) >= limit:
            break

    return related


_KIND_LABELS = {
    "initial": "Started",
    "progression": "New turn",
    "continued_coverage": "Continued",
}


def build_unfolded_sequence(
    days: list[dict],
    user_db: sqlite3.Connection | None,
    cluster_id: str,
) -> tuple[list[dict], bool]:
    """Assemble the two-tier 'How It Unfolded' day-by-day sequence (AI + extractive fallback)."""
    from pipeline import event_timeline as et

    valid_days = [d for d in days if d.get("date_iso") and d["date_iso"] != "undated" and d.get("articles")]
    if len(valid_days) < 2:
        return [], False

    ai_map = et.load_saved_day_summaries(user_db, cluster_id)
    ext_map = et.build_extractive_sequence(valid_days)

    rows: list[dict] = []
    any_ai = False
    for idx, d in enumerate(valid_days):
        di = d["date_iso"]
        ai_row = ai_map.get(di)
        ext_row = ext_map.get(di)
        chosen = ai_row or ext_row
        if not chosen or not chosen.get("summary"):
            continue
        if ai_row:
            any_ai = True
        kind = chosen.get("kind") or ("initial" if idx == 0 else "progression")
        rows.append({
            "date_iso": di,
            "short_label": d["short_label"],
            "label": d["label"],
            "count": d["count"],
            "summary": chosen["summary"],
            "kind": kind,
            "kind_label": _KIND_LABELS.get(kind, "Update"),
            "source": "ai" if ai_row else "extractive",
            "outlet": "" if ai_row else (chosen.get("outlet") or ""),
        })
    return rows, any_ai
