"""Bounded alternate discovery for the Under the Radar replay.

Returns evidence candidates, not editorial decisions or published copy.
"""
import argparse
import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import duckdb

from articles import _GAL_G_COLS, _cards_from_gal_rows, _gal_table
from views import UNDER_THE_RADAR_VIEWS, find_view

MAX_CANDIDATES = 16
ROWS_PER_BAND = 100
HISTORY_LIMIT = 80


def _stamp(instant):
    return int(instant.strftime("%Y%m%d%H%M%S"))


def discover(con, view_id, as_of, main_links=()):
    """Read a 24h UTC window independent of the importance-ranked Now pool.

    Spread input across four six-hour bands, then round-robin those bands.
    Coverage uses the same in-window report estimates as Daily Recap. The
    underlying topic tags and cluster membership are current snapshots, so
    historic results are a retrospective replay, not point-in-time proof.
    """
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
    for band in range(4):
        hi = as_of - timedelta(hours=6 * band)
        lo = hi - timedelta(hours=6)
        rows.extend(con.execute(f"""
            SELECT {_GAL_G_COLS} FROM {table} g
            WHERE g.crawled_at > ? AND g.crawled_at <= ? AND g.language='en'
              AND length(trim(coalesce(g.description, ''))) >= 40
            {tagged}
            ORDER BY g.crawled_at DESC, g.url LIMIT ?
        """, [_stamp(lo), _stamp(hi), *params, ROWS_PER_BAND]).fetchall())

    main = set(main_links)
    bands = [[] for _ in range(4)]
    for card in _cards_from_gal_rows(con, rows, bounds=(cutoff, end)):
        link = card.get("event_url") or card["url"]
        if link in main or card["url"] in main:
            continue
        reports = card.get("original_reports")
        articles = card.get("n_sources", 1)
        # Unknown independence stays unknown. A sampled singleton can still
        # enter the editorial queue but does not establish corroboration.
        if (reports if reports is not None else articles) > 3:
            continue
        seen = card.get("latest_seen") or card["sort_key"]
        band = next(i for i in range(4)
                    if seen > _stamp(as_of - timedelta(hours=6 * (i + 1))) or i == 3)
        bands[band].append({
            "link": link, "url": card["url"], "cluster_id": card.get("cluster_id"),
            "title": card["title"], "description": card.get("description") or "",
            "outlet": card.get("outlet_name") or card.get("source"),
            "first_seen": card.get("first_seen"), "latest_seen": seen,
            "article_count": articles, "estimated_original_reports": reports,
        })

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
    candidates = discover(con, view_id, as_of, main_links)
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
