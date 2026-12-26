"""Per-topic GAL article counts, published once per ingest for dashboard readers."""
import json
import logging
import time
from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

import duckdb

from .config import DATA_DIR, RETENTION_DAYS

SNAPSHOT = DATA_DIR / "topic_activity.json"
log = logging.getLogger(__name__)


def stamp(dt):
    return int(dt.strftime("%Y%m%d%H%M%S"))


def report_counts(con, now):
    """Different headlines per topic in the latest 3h and the 24h before it.

    Raw volume counts every syndicated copy; this counts a normalised headline
    once per period. Returns None without an article table to read titles from.
    """
    tables = {r[0] for r in con.execute(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_name IN ('gal','gal_recent')").fetchall()}
    if not tables:
        return None
    table = "gal_recent" if "gal_recent" in tables else "gal"
    start, recent, end = (stamp(now - timedelta(hours=h)) for h in (27, 3, 0))
    rows = con.execute(f"""
        WITH tagged AS (
            SELECT category, article_id, crawled_at FROM article_tags
            WHERE source_type = 'gal' AND category IS NOT NULL
              AND crawled_at >= ? AND crawled_at <= ?),
        titled AS (
            SELECT url, crawled_at, trim(regexp_replace(lower(
                       regexp_replace(title, '\\s*\\|[^|]*$', '')), '[^\\p{{L}}\\p{{N}}]+', ' ', 'g')) AS headline
            FROM {table}
            WHERE crawled_at >= ? AND crawled_at <= ?)
        SELECT category, CASE WHEN t.crawled_at >= ? THEN 'recent' ELSE 'prior' END AS period,
               count(DISTINCT headline)
        FROM tagged t JOIN titled g ON g.url = t.article_id AND g.crawled_at = t.crawled_at
        WHERE headline <> ''
        GROUP BY category, period
    """, [start, end, start, end, recent]).fetchall()
    reports = {}
    for category, period, count in rows:
        reports.setdefault(category, {"recent": 0, "prior": 0})[period] = count
    return reports


def _open_snapshot_source(db_path):
    """Read-only connection, waiting briefly for another process to let go of the file."""
    for attempt in range(1, 5):
        try:
            return duckdb.connect(str(db_path), read_only=True)
        except duckdb.IOException as exc:
            # Imported here: the dashboard reads this module and needs no loader.
            from .loader import is_lock_conflict
            if attempt == 4 or not is_lock_conflict(exc):
                raise
            time.sleep(attempt)


def refresh(db_path):
    # Keep the native batch timestamps. Rounding to hours changes sliding
    # counts at :15/:30/:45 and prevents accurate historical window selection.
    now = datetime.utcnow()
    cutoff = stamp(now - timedelta(days=RETENTION_DAYS))
    with _open_snapshot_source(db_path) as con:
        rows = con.execute("""
            SELECT category, crawled_at, count(*)
            FROM article_tags
            WHERE source_type = 'gal' AND crawled_at >= ? AND category IS NOT NULL
            GROUP BY category, crawled_at ORDER BY category, crawled_at
        """, [cutoff]).fetchall()
        try:
            # The headline pass shares the host with ingest and the dashboard.
            con.execute("SET temp_directory=?", [str(Path(db_path).parent / "duckdb_tmp")])
            con.execute("SET threads=2")
            con.execute("SET memory_limit='1500MB'")
            reports = report_counts(con, now)
        except Exception:
            # Raw counts are still worth publishing; without headline counts nothing is rising.
            log.exception("Topic headline counts failed")
            reports = None
    categories = {}
    for category, timestamp, count in rows:
        times, totals = categories.setdefault(category, ([], [0]))
        times.append(timestamp)
        totals.append(totals[-1] + count)
    # The ingest lock serializes publishers. Publish only a complete snapshot.
    temporary = SNAPSHOT.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as out:
        data = {"generated_at": now.isoformat() + "Z", "categories": categories}
        if reports is not None:
            data["reports"] = reports
        json.dump(data, out, separators=(",", ":"))
    temporary.replace(SNAPSHOT)


@lru_cache(maxsize=1)
def _read(path, version):
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def snapshot():
    return _read(SNAPSHOT, SNAPSHOT.stat().st_mtime_ns)


def count(series, start, end):
    """Inclusive GAL bounds, like the ungrouped date feed."""
    times, totals = series
    return totals[bisect_right(times, end)] - totals[bisect_left(times, start)]


def signals(data, views, start, end, now):
    # Both trends describe the snapshot, not the moment it is read.
    if data.get("generated_at"):
        taken = datetime.fromisoformat(data["generated_at"].replace("Z", "+00:00"))
        now = taken.astimezone(timezone.utc).replace(tzinfo=None) if taken.tzinfo else taken
    recent = stamp(now - timedelta(hours=3))
    prior = stamp(now - timedelta(hours=27))
    reports = data.get("reports")
    topics = {}
    for view in views:
        series = data["categories"].get(view["tag_category"], ([], [0]))
        current = count(series, recent, stamp(now))
        baseline = count(series, prior, recent - 1) / 8
        topics[view["id"]] = {
            "count": count(series, start, end),
            "trend": round(current / baseline, 2) if baseline else None,
            "recent": current,
        }
        # A snapshot written before headline counts has none: no data, not zero.
        titles = None if reports is None else reports.get(view["tag_category"], {})
        before = (titles or {}).get("prior", 0) / 8
        topics[view["id"]]["recent_titles"] = None if titles is None else titles.get("recent", 0)
        topics[view["id"]]["title_trend"] = (
            round(titles.get("recent", 0) / before, 2) if before else None)
    return topics


def add_hourly(data, views, topics):
    """Slice the published cumulative series at 169 shared hour boundaries.

    The last bucket includes the snapshot second. Start is inclusive and
    each boundary belongs to the following bucket, even across midnight.
    """
    end = datetime.fromisoformat(data["generated_at"].replace("Z", "+00:00"))
    start = end.replace(microsecond=0) + timedelta(seconds=1) - timedelta(days=7)
    edges = [stamp(start + timedelta(hours=i)) for i in range(169)]
    for view in views:
        times, totals = data["categories"].get(view["tag_category"], ([], [0]))
        cumulative = [totals[bisect_left(times, edge)] for edge in edges]
        topics[view["id"]]["hourly"] = [b - a for a, b in zip(cumulative, cumulative[1:])]
    return start.strftime("%Y-%m-%dT%H:%M:%SZ")
