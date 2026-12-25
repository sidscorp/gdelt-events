"""Isolated SQLite store for free, official public-record feeds.

Follows the ``sec.db`` sidecar pattern: SQLite (WAL mode) beside ``users.db``
and ``gdelt.duckdb`` so third-party feed refreshes never contend with DuckDB's
single-writer lock and never risk breaking ``GDELT-Ingest``.

Tables:
  * ``feed_items``        — normalized, provenance-tagged records keyed by
                            ``(source, external_id)``. Upsert-only; preserves
                            ``first_seen_at`` across re-ingests.
  * ``feed_item_topics``  — normalized mapping to curated view IDs for fast
                            topic-scoped queries without JSON scans.
  * ``source_state``      — per-source health, last OK timestamp, consecutive
                            failures, and cursor metadata.
  * ``ingest_log``        — append-only per-source run log so silent stalls are
                            immediately queryable.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

DB_NAME = "public_feeds.db"

SOURCES = (
    "cisa_kev",
    "federal_register",
    "who_don",
    "ghsa",
    "cdc_han",
)


def utc_now_iso(instant: datetime | None = None) -> str:
    dt = (instant or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def db_path(data_dir: Path) -> Path:
    return Path(data_dir) / DB_NAME


def connect(data_dir: Path, *, read_only: bool = False) -> sqlite3.Connection:
    p = db_path(data_dir)
    if read_only:
        con = sqlite3.connect(f"file:{p.resolve()}?mode=ro", uri=True, timeout=5.0)
    else:
        p.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(p), timeout=10.0)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=5000")
    con.row_factory = sqlite3.Row
    return con


def create(con: sqlite3.Connection) -> None:
    """Idempotently initialize all public_feeds tables and indexes."""
    con.executescript("""
        CREATE TABLE IF NOT EXISTS feed_items (
            source            TEXT NOT NULL,
            external_id       TEXT NOT NULL,
            title             TEXT NOT NULL,
            summary           TEXT NOT NULL DEFAULT '',
            url               TEXT NOT NULL,
            published_at      TEXT,
            updated_at        TEXT,
            first_seen_at     TEXT NOT NULL,
            last_seen_at      TEXT NOT NULL,
            source_label      TEXT NOT NULL,
            item_type         TEXT,
            severity          TEXT,
            agency_or_vendor  TEXT,
            cve_id            TEXT,
            topics_json       TEXT NOT NULL DEFAULT '[]',
            raw_json          TEXT,
            PRIMARY KEY (source, external_id)
        );
        CREATE INDEX IF NOT EXISTS ix_feed_items_published
            ON feed_items (published_at DESC, source);
        CREATE INDEX IF NOT EXISTS ix_feed_items_source_pub
            ON feed_items (source, published_at DESC);
        CREATE INDEX IF NOT EXISTS ix_feed_items_cve
            ON feed_items (cve_id) WHERE cve_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS ix_feed_items_first_seen
            ON feed_items (first_seen_at DESC);

        CREATE TABLE IF NOT EXISTS feed_item_topics (
            source       TEXT NOT NULL,
            external_id  TEXT NOT NULL,
            topic_id     TEXT NOT NULL,
            published_at TEXT,
            PRIMARY KEY (source, external_id, topic_id),
            FOREIGN KEY (source, external_id)
                REFERENCES feed_items(source, external_id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS ix_feed_topics_lookup
            ON feed_item_topics (topic_id, published_at DESC);

        CREATE TABLE IF NOT EXISTS source_state (
            source               TEXT PRIMARY KEY,
            last_ok_at           TEXT,
            last_attempt_at      TEXT,
            last_status          TEXT,
            last_error           TEXT,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            cursor_json          TEXT
        );

        CREATE TABLE IF NOT EXISTS ingest_log (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            ts          TEXT NOT NULL,
            source      TEXT NOT NULL,
            mode        TEXT NOT NULL,
            status      TEXT NOT NULL,
            fetched     INTEGER NOT NULL DEFAULT 0,
            inserted    INTEGER NOT NULL DEFAULT 0,
            updated     INTEGER NOT NULL DEFAULT 0,
            elapsed_s   REAL NOT NULL DEFAULT 0.0,
            error       TEXT,
            note        TEXT
        );
        CREATE INDEX IF NOT EXISTS ix_ingest_log_source_ts
            ON ingest_log (source, ts DESC);

        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            val TEXT
        );
    """)
    con.commit()


def safe_https_url(url: str) -> str:
    """Validate that a stored public-source URL is a clean HTTPS link."""
    text = (url or "").strip()
    parsed = urlsplit(text)
    if parsed.scheme != "https" or not parsed.hostname or any(c.isspace() for c in text):
        raise ValueError(f"Expected clean HTTPS URL, got {url!r}")
    return parsed.geturl()


def upsert_items(con: sqlite3.Connection, items: list[dict], *,
                 seen_at: str | None = None) -> tuple[int, int]:
    """Idempotently upsert normalized feed items. Returns ``(inserted, updated)``.

    Preserves ``first_seen_at`` for existing records so downstream consumers can
    reliably distinguish newly discovered notices from routine re-syncs.
    """
    if not items:
        return 0, 0
    now_iso = seen_at or utc_now_iso()
    inserted = 0
    updated = 0

    with con:
        for item in items:
            source = str(item["source"]).strip()
            ext_id = str(item["external_id"]).strip()
            title = " ".join(str(item["title"] or "").split()).strip()
            if not source or not ext_id or not title:
                continue
            url = safe_https_url(item["url"])
            summary = " ".join(str(item.get("summary") or "").split()).strip()
            published_at = item.get("published_at") or None
            updated_at = item.get("updated_at") or None
            source_label = str(item.get("source_label") or source).strip()
            item_type = (item.get("item_type") or None)
            severity = (str(item["severity"]).lower().strip() if item.get("severity") else None)
            agency_or_vendor = (str(item["agency_or_vendor"]).strip() if item.get("agency_or_vendor") else None)
            cve_id = (str(item["cve_id"]).upper().strip() if item.get("cve_id") else None)
            topics = sorted({str(t).strip() for t in (item.get("topics") or []) if str(t).strip()})
            topics_json = json.dumps(topics, ensure_ascii=True)
            raw = item.get("raw")
            raw_json = json.dumps(raw, ensure_ascii=False) if raw is not None else None

            exists = con.execute(
                "SELECT 1 FROM feed_items WHERE source = ? AND external_id = ?",
                (source, ext_id),
            ).fetchone()

            if exists is None:
                con.execute(
                    """
                    INSERT INTO feed_items (
                        source, external_id, title, summary, url,
                        published_at, updated_at, first_seen_at, last_seen_at,
                        source_label, item_type, severity, agency_or_vendor,
                        cve_id, topics_json, raw_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        source, ext_id, title, summary, url,
                        published_at, updated_at, now_iso, now_iso,
                        source_label, item_type, severity, agency_or_vendor,
                        cve_id, topics_json, raw_json,
                    ),
                )
                inserted += 1
            else:
                con.execute(
                    """
                    UPDATE feed_items SET
                        title = ?,
                        summary = ?,
                        url = ?,
                        published_at = COALESCE(?, published_at),
                        updated_at = COALESCE(?, updated_at),
                        last_seen_at = ?,
                        source_label = ?,
                        item_type = COALESCE(?, item_type),
                        severity = COALESCE(?, severity),
                        agency_or_vendor = COALESCE(?, agency_or_vendor),
                        cve_id = COALESCE(?, cve_id),
                        topics_json = ?,
                        raw_json = COALESCE(?, raw_json)
                    WHERE source = ? AND external_id = ?
                    """,
                    (
                        title, summary, url, published_at, updated_at, now_iso,
                        source_label, item_type, severity, agency_or_vendor,
                        cve_id, topics_json, raw_json, source, ext_id,
                    ),
                )
                updated += 1

            con.execute(
                "DELETE FROM feed_item_topics WHERE source = ? AND external_id = ?",
                (source, ext_id),
            )
            if topics:
                con.executemany(
                    """
                    INSERT OR REPLACE INTO feed_item_topics (source, external_id, topic_id, published_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    [(source, ext_id, t, published_at) for t in topics],
                )
    return inserted, updated


def existing_ids(con: sqlite3.Connection, source: str) -> set[str]:
    """All ``external_id`` values currently stored for ``source``."""
    rows = con.execute(
        "SELECT external_id FROM feed_items WHERE source = ?", (source,)
    ).fetchall()
    return {r[0] for r in rows}


def record_run(con: sqlite3.Connection, *, source: str, mode: str, status: str,
               fetched: int = 0, inserted: int = 0, updated: int = 0,
               elapsed_s: float = 0.0, error: str | None = None,
               note: str | None = None, cursor: dict | None = None,
               ts: str | None = None) -> None:
    """Append an ingest_log row and update ``source_state`` atomically."""
    now_iso = ts or utc_now_iso()
    is_ok = status == "ok"
    cursor_json = json.dumps(cursor, ensure_ascii=True) if cursor is not None else None
    err_trim = (str(error)[:400] if error else None)

    with con:
        con.execute(
            """
            INSERT INTO ingest_log (
                ts, source, mode, status, fetched, inserted, updated,
                elapsed_s, error, note
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (now_iso, source, mode, status, int(fetched), int(inserted),
             int(updated), round(float(elapsed_s), 3), err_trim, note),
        )
        prev = con.execute(
            "SELECT last_ok_at, consecutive_failures, cursor_json "
            "FROM source_state WHERE source = ?",
            (source,),
        ).fetchone()
        prev_ok = prev["last_ok_at"] if prev else None
        prev_fail = int(prev["consecutive_failures"]) if prev else 0
        prev_cursor = prev["cursor_json"] if prev else None
        con.execute(
            """
            INSERT INTO source_state (
                source, last_ok_at, last_attempt_at, last_status,
                last_error, consecutive_failures, cursor_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source) DO UPDATE SET
                last_ok_at = excluded.last_ok_at,
                last_attempt_at = excluded.last_attempt_at,
                last_status = excluded.last_status,
                last_error = excluded.last_error,
                consecutive_failures = excluded.consecutive_failures,
                cursor_json = excluded.cursor_json
            """,
            (
                source,
                now_iso if is_ok else prev_ok,
                now_iso,
                status,
                None if is_ok else err_trim,
                0 if is_ok else (prev_fail + 1),
                cursor_json if cursor_json is not None else prev_cursor,
            ),
        )


def status_summary(con: sqlite3.Connection) -> dict:
    """Per-source item counts, date spans, and health state."""
    counts = {
        r["source"]: {
            "count": r["n"],
            "earliest": r["earliest"],
            "latest": r["latest"],
        }
        for r in con.execute("""
            SELECT source, count(*) AS n, min(published_at) AS earliest,
                   max(published_at) AS latest
            FROM feed_items
            GROUP BY source
        """).fetchall()
    }
    states = {
        r["source"]: dict(r)
        for r in con.execute("SELECT * FROM source_state").fetchall()
    }
    topics = {
        r["topic_id"]: r["n"]
        for r in con.execute(
            "SELECT topic_id, count(*) AS n FROM feed_item_topics GROUP BY topic_id ORDER BY n DESC"
        ).fetchall()
    }
    per_source = {}
    for src in SOURCES:
        c = counts.get(src, {"count": 0, "earliest": None, "latest": None})
        st = states.get(src, {})
        per_source[src] = {
            **c,
            "last_ok_at": st.get("last_ok_at"),
            "last_attempt_at": st.get("last_attempt_at"),
            "last_status": st.get("last_status"),
            "consecutive_failures": st.get("consecutive_failures", 0),
            "last_error": st.get("last_error"),
        }
    return {
        "total_items": sum(v["count"] for v in per_source.values()),
        "sources": per_source,
        "topics": topics,
    }
