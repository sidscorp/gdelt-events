"""Per-topic GAL article counts, published once per ingest for dashboard readers."""
import json
import time
from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta
from functools import lru_cache

import duckdb

from .config import DATA_DIR, RETENTION_DAYS

SNAPSHOT = DATA_DIR / "topic_activity.json"


def stamp(dt):
    return int(dt.strftime("%Y%m%d%H%M%S"))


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
    categories = {}
    for category, timestamp, count in rows:
        times, totals = categories.setdefault(category, ([], [0]))
        times.append(timestamp)
        totals.append(totals[-1] + count)
    # The ingest lock serializes publishers. Publish only a complete snapshot.
    temporary = SNAPSHOT.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as out:
        json.dump({"generated_at": now.isoformat() + "Z", "categories": categories}, out,
                  separators=(",", ":"))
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
    recent = stamp(now - timedelta(hours=3))
    prior = stamp(now - timedelta(hours=27))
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
