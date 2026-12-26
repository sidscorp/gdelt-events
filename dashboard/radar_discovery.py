"""Bounded alternate discovery for the Under the Radar replay.

Returns evidence candidates, not editorial decisions or published copy.

Two guards keep the candidate pool useful before any editorial/model pass:

* ``_dedupe`` collapses near-duplicate wire copies (the same development
  re-reported by many outlets, often unclustered) into one representative.
* ``_classify_junk`` drops aggregator/hub pages and stale recrawls of old
  content, so the pool is specialist *developments*, not boilerplate.

The existing ``_same_report`` fingerprint is tuned for members already known to
belong to one cluster (0.8 exact-title gate), so it is deliberately not reused
for cross-outlet headline variants here; a lenient title-token Jaccard is.
"""
import argparse
import json
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import duckdb

from articles import (AGGREGATORS, _GAL_G_COLS, _cards_from_gal_rows, _gal_table,
                      _member_domain)
from views import UNDER_THE_RADAR_VIEWS, find_view

MAX_CANDIDATES = 16
ROWS_PER_BAND = 100
HISTORY_LIMIT = 80
STALE_GAP_DAYS = 30
DEDUP_JACCARD = 0.6
# Automated directory/mirror domains that emit boilerplate taglines instead of reporting.
STUB_DOMAINS = frozenset({"securityfocus.com"})

_STOPWORDS = frozenset(
    "the a an to of in on for and or at by from as is s be with its it was are this that".split()
)
_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _stamp(instant):
    return int(instant.strftime("%Y%m%d%H%M%S"))


def _ts_dt(ts):
    try:
        return datetime.strptime(str(int(ts)), "%Y%m%d%H%M%S")
    except (TypeError, ValueError):
        return None


def _title_tokens(title):
    words = _TOKEN_RE.findall((title or "").casefold())
    return {w for w in words if len(w) >= 2 and w not in _STOPWORDS}


def _jaccard(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _same_story(tokens_a, tokens_b):
    """Two headlines describe one development (lenient cross-outlet match)."""
    if len(tokens_a) < 4 or len(tokens_b) < 4:
        return False
    return _jaccard(tokens_a, tokens_b) >= DEDUP_JACCARD


def _rep_key(card):
    """Prefer a clustered, better-corroborated, longer-lived representative."""
    return (
        card.get("cluster_id") is not None,
        card.get("estimated_original_reports") or 0,
        card.get("article_count") or 1,
        -(card.get("first_seen") or 0),
    )


def _dedupe(cards):
    """Collapse near-duplicate headlines into one representative per story."""
    ordered = sorted(cards, key=_rep_key, reverse=True)
    groups = []  # [{tokens, card, variants}]
    for card in ordered:
        tokens = _title_tokens(card["title"])
        for group in groups:
            if _same_story(tokens, group["tokens"]):
                group["variants"].append(card)
                break
        else:
            groups.append({"tokens": tokens, "card": card, "variants": []})
    return [g["card"] for g in groups]


def _classify_junk(card, published_at):
    domain = _member_domain(card)
    if domain in AGGREGATORS:
        return "aggregator"
    if domain in STUB_DOMAINS:
        return "stub"
    if published_at:
        pub = _ts_dt(published_at)
        seen = _ts_dt(card.get("latest_seen") or card.get("sort_key"))
        if pub and seen and (seen - pub) > timedelta(days=STALE_GAP_DAYS):
            return "stale"
    return None


def _candidate(card, published_at):
    return {
        "link": card.get("event_url") or card["url"],
        "url": card["url"],
        "cluster_id": card.get("cluster_id"),
        "title": card["title"],
        "description": card.get("description") or "",
        "outlet": card.get("outlet_name") or card.get("source"),
        "published_at": published_at,
        "first_seen": card.get("first_seen"),
        "latest_seen": card.get("latest_seen") or card.get("sort_key"),
        "article_count": card.get("n_sources", 1),
        "estimated_original_reports": card.get("original_reports"),
    }


def _discover(con, view_id, as_of, main_links, main_titles, drops=None):
    if view_id not in UNDER_THE_RADAR_VIEWS:
        raise ValueError("Not an Under the Radar pilot view")
    view = find_view(view_id) if view_id else None
    if view_id and (not view or view["kind"] != "tag_match"):
        raise ValueError("Pilot view has no supported topic tag")
    cutoff = _stamp(as_of - timedelta(hours=24))
    end = _stamp(as_of)
    table = _gal_table(con, cutoff=cutoff)
    tagged = """
        AND EXISTS (SELECT 1 FROM article_tags t
            WHERE t.article_id=g.url AND t.source_type='gal' AND t.category=?
              AND t.crawled_at BETWEEN ? AND ?)
    """ if view else ""
    params = [view["tag_category"], cutoff, end] if view else []
    rows = []
    published = {}
    for band in range(4):
        hi = as_of - timedelta(hours=6 * band)
        lo = hi - timedelta(hours=6)
        raw = con.execute(f"""
            SELECT {_GAL_G_COLS}, g.published_at FROM {table} g
            WHERE g.crawled_at > ? AND g.crawled_at <= ? AND g.language='en'
              AND length(trim(coalesce(g.description, ''))) >= 40
            {tagged}
            ORDER BY g.crawled_at DESC, g.url LIMIT ?
        """, [_stamp(lo), _stamp(hi), *params, ROWS_PER_BAND]).fetchall()
        for r in raw:
            rows.append(r[:8])
            published[r[0]] = r[8]

    main = set(main_links)
    main_tokens = [t for t in (_title_tokens(x) for x in main_titles) if t]
    cards = []
    for card in _cards_from_gal_rows(con, rows, bounds=(cutoff, end)):
        link = card.get("event_url") or card["url"]
        if link in main or card["url"] in main:
            if drops is not None:
                drops.append({"title": card["title"], "url": card["url"], "reason": "main"})
            continue
        tokens = _title_tokens(card["title"])
        if any(_same_story(tokens, mt) for mt in main_tokens):
            if drops is not None:
                drops.append({"title": card["title"], "url": card["url"], "reason": "main-story"})
            continue
        reports = card.get("original_reports")
        articles = card.get("n_sources", 1)
        if (reports if reports is not None else articles) > 3:
            if drops is not None:
                drops.append({"title": card["title"], "url": card["url"], "reason": "covered"})
            continue
        junk = _classify_junk(card, published.get(card["url"]))
        if junk:
            if drops is not None:
                drops.append({"title": card["title"], "url": card["url"], "reason": junk})
            continue
        cards.append(card)

    deduped = _dedupe(cards)
    bands = [[] for _ in range(4)]
    for card in deduped:
        seen = card.get("latest_seen") or card["sort_key"]
        band = next(i for i in range(4)
                    if seen > _stamp(as_of - timedelta(hours=6 * (i + 1))) or i == 3)
        bands[band].append(_candidate(card, published.get(card["url"])))

    result = []
    outlet_counts = Counter()
    while any(bands) and len(result) < MAX_CANDIDATES:
        for band in bands:
            if not band:
                continue
            i = min(range(len(band)), key=lambda index: outlet_counts[band[index]["outlet"]])
            candidate = band.pop(i)
            if outlet_counts[candidate["outlet"]] < 3:
                outlet_counts[candidate["outlet"]] += 1
                result.append(candidate)
                if len(result) == MAX_CANDIDATES:
                    break
    return result


def discover(con, view_id, as_of, main_links=(), main_titles=()):
    return _discover(con, view_id, as_of, main_links, main_titles)


def diagnose(con, view_id, as_of, main_links=(), main_titles=()):
    drops = []
    kept = _discover(con, view_id, as_of, main_links, main_titles, drops)
    return {"kept": kept, "dropped": drops}


def replay(con, history, view_id, as_of):
    """Compare alternate retrieval with the latest stored Main at the slot."""
    params = (
        view_id or "_all", (as_of - timedelta(days=14)).strftime("%Y-%m-%d %H:%M:%S"),
        as_of.strftime("%Y-%m-%d %H:%M:%S"), HISTORY_LIMIT,
    )
    rows = history.execute("""
        SELECT product, generated_at, sources_json
        FROM briefing_history WHERE view_id=? AND generated_at>=? AND generated_at<=?
          AND product IN ('now', 'daily') ORDER BY generated_at DESC, id DESC LIMIT ?
    """, params).fetchall()
    main = next(((stamp, json.loads(raw or "[]")) for product, stamp, raw in rows
                 if product == "now"), None)
    main_links = [s.get("link") for s in main[1] if s.get("chosen")] if main else []
    main_titles = [s.get("title") for s in main[1] if s.get("chosen")] if main else []
    candidates = discover(con, view_id, as_of, main_links, main_titles)
    matches = defaultdict(list)
    for product, stamp, raw in rows:
        for source in json.loads(raw or "[]"):
            link = source.get("link")
            if source.get("chosen") and link and len(matches[link]) < 3:
                matches[link].append({"product": product, "generated_at": stamp,
                                      "title": source.get("title")})
    for card in candidates:
        card["earlier_coverage"] = matches.get(card["link"]) or matches.get(card["url"]) or []
    return {
        "view": view_id, "as_of_utc": as_of.isoformat(timespec="seconds"),
        "main_generated_at": main[0] if main else None,
        "history_rows": len(rows), "history_saturated": len(rows) == HISTORY_LIMIT,
        "candidates": candidates,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--view", choices=UNDER_THE_RADAR_VIEWS, default="")
    parser.add_argument("--as-of", required=True, type=datetime.fromisoformat)
    parser.add_argument("--gal-db", type=Path, required=True)
    parser.add_argument("--history-db", type=Path, required=True)
    args = parser.parse_args()
    if args.as_of.tzinfo is None:
        parser.error("--as-of must include a timezone, e.g. 2026-12-25T12:00:00Z")
    as_of = args.as_of.astimezone(timezone.utc)
    with closing(duckdb.connect(str(args.gal_db), read_only=True)) as con, closing(
        sqlite3.connect(args.history_db.resolve().as_uri() + "?mode=ro", uri=True)
    ) as history:
        print(json.dumps(replay(con, history, args.view, as_of), indent=2, ensure_ascii=True))


if __name__ == "__main__":
    main()
