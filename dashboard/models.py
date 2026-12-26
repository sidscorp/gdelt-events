"""SQLite models for user auth and custom pills.

Separate from DuckDB (which handles article data) because DuckDB is
single-writer and user operations need concurrent writes.
"""

import json
import os
import secrets
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from werkzeug.security import generate_password_hash, check_password_hash

from _paths import USERS_DB_PATH


def get_user_db() -> sqlite3.Connection:
    con = sqlite3.connect(str(USERS_DB_PATH))
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    return con


def init_user_db():
    con = get_user_db()
    con.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            display_name TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            is_approved INTEGER DEFAULT 0,
            is_admin INTEGER DEFAULT 0,
            auth_version INTEGER NOT NULL DEFAULT 1,
            created_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS custom_pills (
            id TEXT PRIMARY KEY,
            user_id INTEGER REFERENCES users(id),
            name TEXT NOT NULL,
            keywords_json TEXT NOT NULL DEFAULT '[]',
            scan_description INTEGER DEFAULT 1,
            pill_type TEXT DEFAULT 'keyword',
            description_text TEXT,
            description_embedding BLOB,
            similarity_threshold REAL DEFAULT 0.55,
            scan_days INTEGER DEFAULT 7,
            created_at TEXT DEFAULT (datetime('now')),
            article_count INTEGER DEFAULT 0,
            last_built_at TEXT
        );

        CREATE TABLE IF NOT EXISTS pill_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pill_id TEXT REFERENCES custom_pills(id) ON DELETE CASCADE,
            status TEXT DEFAULT 'queued',
            progress_pct INTEGER DEFAULT 0,
            rows_scanned INTEGER DEFAULT 0,
            rows_matched INTEGER DEFAULT 0,
            started_at TEXT,
            completed_at TEXT,
            error_message TEXT,
            elapsed_seconds REAL
        );


        CREATE TABLE IF NOT EXISTS briefing_cache (
            cache_key TEXT PRIMARY KEY,
            briefing TEXT NOT NULL,
            article_count INTEGER,
            generated_at TEXT DEFAULT (datetime('now'))
        );


        CREATE TABLE IF NOT EXISTS briefing_threads (
            cache_key TEXT PRIMARY KEY,
            threads_json TEXT,
            updated_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS briefing_history (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            cache_key     TEXT NOT NULL,
            view_id       TEXT NOT NULL,
            hours         INTEGER NOT NULL,
            generated_at  TEXT NOT NULL,
            briefing      TEXT NOT NULL,
            article_count INTEGER,
            sources_json  TEXT,
            meta_json     TEXT,
            trigger       TEXT NOT NULL DEFAULT 'visit'
        );
        CREATE INDEX IF NOT EXISTS ix_bh_view_time
            ON briefing_history (view_id, hours, generated_at DESC);

        CREATE TABLE IF NOT EXISTS radar_cache (
            view_id TEXT PRIMARY KEY,
            picks_json TEXT NOT NULL,
            meta_json TEXT,
            generated_at TEXT NOT NULL,
            main_generated_at TEXT,
            candidate_count INTEGER NOT NULL DEFAULT 0,
            model TEXT
        );
    """)
    # Migrate: add columns if missing (idempotent)
    if "auth_version" not in {row["name"] for row in con.execute("PRAGMA table_info(users)")}:
        con.execute("ALTER TABLE users ADD COLUMN auth_version INTEGER NOT NULL DEFAULT 1")
    _migrate_semantic_columns(con)
    _migrate_briefing_columns(con)
    _migrate_perf_table(con)
    _migrate_briefing_history(con)
    _migrate_briefing_threads(con)
    _migrate_briefing_products(con)
    _migrate_event_day_summaries(con)
    con.close()


def _migrate_briefing_history(con):
    """Permanent append-only archive of every briefing generation.
    Created here (not in the executescript) so older installs that predate
    the table pick it up on next restart; if it already exists, ensure the
    trigger column is present (added 2026-07-26 alongside the bot-readiness
    work; safe on fresh installs because executescript already creates it)."""
    cols = {r[1] for r in con.execute("PRAGMA table_info(briefing_history)").fetchall()}
    if cols and "trigger" not in cols:
        con.execute(
            "ALTER TABLE briefing_history ADD COLUMN trigger TEXT NOT NULL DEFAULT 'visit'"
        )
    con.execute(
        "CREATE INDEX IF NOT EXISTS ix_bh_view_time "
        "ON briefing_history (view_id, hours, generated_at DESC)"
    )
    con.commit()


def _migrate_briefing_products(con):
    """Add the Now / Daily Recap product dimension without rewriting history.

    Before 2026-11-25 every briefing was a *window* briefing keyed by
    ``view:hours``. The redesign adds two products:

      * Now        one per view, cache key ``now:{view}``, hours = 0
      * Daily      one per view per completed UTC day,
                   cache key ``daily:{view}:{YYYY-MM-DD}``, hours = 0

    Existing rows keep ``product = 'window'`` via the column default, so all
    history — and the Bluesky publisher, which reads briefing_history — is
    untouched. ``recap_date`` is NULL for non-daily rows.

    The partial unique index is the storage-level guarantee that a view can
    never hold two canonical Daily recaps for one date, even if two scheduled
    workers race. The claim/ready state lives in ``daily_recap_state`` so an
    archive visit can tell "not generated" from "generation in progress"
    without a model call.
    """
    for table in ("briefing_cache", "briefing_history"):
        cols = {r[1] for r in con.execute(f"PRAGMA table_info({table})").fetchall()}
        if cols and "product" not in cols:
            con.execute(
                f"ALTER TABLE {table} ADD COLUMN product TEXT NOT NULL DEFAULT 'window'"
            )
        if cols and "recap_date" not in cols:
            con.execute(f"ALTER TABLE {table} ADD COLUMN recap_date TEXT")

    # One Now row per view: the product state table is keyed on view_id.
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS briefing_now_state (
            view_id              TEXT PRIMARY KEY,
            last_attempt_at      TEXT,
            last_attempt_outcome TEXT,
            last_attempt_trigger TEXT,
            last_attempt_detail  TEXT,
            last_success_at      TEXT,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            attempt_count        INTEGER NOT NULL DEFAULT 0,
            failure_count        INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    # Canonical Daily claim. state is pending | ready | failed. A row existing
    # with state='ready' means the archive must serve it and never regenerate.
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS daily_recap_state (
            view_id              TEXT NOT NULL,
            recap_date           TEXT NOT NULL,
            state                TEXT NOT NULL DEFAULT 'pending',
            cache_key            TEXT NOT NULL,
            claimed_at           TEXT,
            completed_at         TEXT,
            last_attempt_at      TEXT,
            last_attempt_outcome TEXT,
            last_attempt_detail  TEXT,
            attempts             INTEGER NOT NULL DEFAULT 0,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (view_id, recap_date)
        )
        """
    )
    con.execute(
        "CREATE INDEX IF NOT EXISTS ix_daily_state_date "
        "ON daily_recap_state (recap_date DESC, state)"
    )
    con.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_bh_daily "
        "ON briefing_history (view_id, recap_date) WHERE product = 'daily'"
    )
    con.execute(
        "CREATE INDEX IF NOT EXISTS ix_bh_product_time "
        "ON briefing_history (product, view_id, generated_at DESC)"
    )
    con.commit()


def _migrate_event_day_summaries(con):
    """Frozen append-only per-(cluster_id, day_iso) timeline summaries."""
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS event_day_summaries (
            cluster_id    TEXT NOT NULL,
            day_iso       TEXT NOT NULL,
            summary       TEXT NOT NULL,
            kind          TEXT NOT NULL DEFAULT 'progression',
            article_count INTEGER NOT NULL DEFAULT 0,
            frozen        INTEGER NOT NULL DEFAULT 0,
            model         TEXT,
            generated_at  TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (cluster_id, day_iso)
        )
        """
    )
    con.execute(
        "CREATE INDEX IF NOT EXISTS ix_eds_cluster_day "
        "ON event_day_summaries (cluster_id, day_iso ASC)"
    )
    con.commit()


def _migrate_perf_table(con):
    """RUM samples (real-user front-end timings) posted by the client beacon."""
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS perf_samples (
            id     INTEGER PRIMARY KEY AUTOINCREMENT,
            ts     TEXT DEFAULT (datetime('now')),
            metric TEXT,
            value  REAL,
            view   TEXT,
            hours  INTEGER
        )
        """
    )
    con.commit()


# ---------------------------------------------------------------------------
# User operations
# ---------------------------------------------------------------------------

def create_user(email: str, display_name: str, password: str) -> int:
    return _insert_user(email, display_name, password)


def register_user(email: str, display_name: str, password: str) -> dict | None:
    bootstrap_email = os.environ.get("GDELT_BOOTSTRAP_ADMIN_EMAIL", "").strip().lower()
    uid = _insert_user(
        email, display_name, password,
        bootstrap=bool(bootstrap_email and email.strip().lower() == bootstrap_email),
        ignore_duplicate=True,
    )
    return get_user_by_id(uid) if uid is not None else None


def _insert_user(email, display_name, password, *, bootstrap=False, ignore_duplicate=False):
    password_hash = generate_password_hash(password)
    con = get_user_db()
    try:
        duplicate_clause = " ON CONFLICT(email) DO NOTHING" if ignore_duplicate else ""
        cur = con.execute(
            "INSERT INTO users (email, display_name, password_hash, is_approved, is_admin) "
            "SELECT ?, ?, ?, grant_admin, grant_admin FROM "
            "(SELECT ? AND NOT EXISTS (SELECT 1 FROM users) AS grant_admin) WHERE 1"
            + duplicate_clause,
            (email.lower().strip(), display_name.strip(), password_hash, bootstrap),
        )
        con.commit()
        return cur.lastrowid if cur.rowcount else None
    finally:
        con.close()


def authenticate(email: str, password: str) -> dict | None:
    con = get_user_db()
    row = con.execute(
        "SELECT * FROM users WHERE email = ?", (email.lower().strip(),)
    ).fetchone()
    con.close()
    if row and check_password_hash(row["password_hash"], password):
        return dict(row)
    return None


def get_user_by_id(user_id: int) -> dict | None:
    con = get_user_db()
    row = con.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    con.close()
    return dict(row) if row else None


def list_users() -> list[dict]:
    con = get_user_db()
    rows = con.execute(
        "SELECT u.*, (SELECT count(*) FROM custom_pills WHERE user_id=u.id) as pill_count "
        "FROM users u ORDER BY u.created_at DESC"
    ).fetchall()
    con.close()
    return [dict(r) for r in rows]


def approve_user(user_id: int):
    con = get_user_db()
    con.execute("UPDATE users SET is_approved = 1 WHERE id = ?", (user_id,))
    con.commit()
    con.close()


def reject_user(user_id: int):
    con = get_user_db()
    con.execute("DELETE FROM users WHERE id = ? AND is_admin = 0", (user_id,))
    con.commit()
    con.close()


# ---------------------------------------------------------------------------
# Pill operations
# ---------------------------------------------------------------------------

def _migrate_briefing_columns(con):
    """Add the briefing citations column if it doesn't exist (for upgrades)."""
    cols = {r[1] for r in con.execute("PRAGMA table_info(briefing_cache)").fetchall()}
    if "sources_json" not in cols:
        con.execute("ALTER TABLE briefing_cache ADD COLUMN sources_json TEXT")
    if "meta_json" not in cols:
        # Transparency: verbatim prompt + model + inputs of the cached briefing
        # (served by GET /api/briefing_meta, shown in the briefing (i) modal).
        con.execute("ALTER TABLE briefing_cache ADD COLUMN meta_json TEXT")
    con.commit()


def _migrate_semantic_columns(con):
    """Add semantic pill columns if they don't exist (for upgrades)."""
    cols = {r[1] for r in con.execute("PRAGMA table_info(custom_pills)").fetchall()}
    migrations = {
        "pill_type": "ALTER TABLE custom_pills ADD COLUMN pill_type TEXT DEFAULT 'keyword'",
        "description_text": "ALTER TABLE custom_pills ADD COLUMN description_text TEXT",
        "description_embedding": "ALTER TABLE custom_pills ADD COLUMN description_embedding BLOB",
        "similarity_threshold": "ALTER TABLE custom_pills ADD COLUMN similarity_threshold REAL DEFAULT 0.55",
        "scan_days": "ALTER TABLE custom_pills ADD COLUMN scan_days INTEGER DEFAULT 7",
    }
    for col, sql in migrations.items():
        if col not in cols:
            con.execute(sql)
    con.commit()


def _slugify(name: str) -> str:
    import re
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower().strip()).strip("-")
    return slug[:50] or f"pill-{secrets.token_hex(4)}"


def create_pill(user_id: int, name: str, keywords: list[str],
                scan_description: bool = True) -> str:
    pill_id = _slugify(name)
    con = get_user_db()
    # Ensure unique id
    base = pill_id
    counter = 1
    while con.execute("SELECT 1 FROM custom_pills WHERE id=?", (pill_id,)).fetchone():
        pill_id = f"{base}-{counter}"
        counter += 1
    con.execute(
        "INSERT INTO custom_pills (id, user_id, name, keywords_json, scan_description) "
        "VALUES (?, ?, ?, ?, ?)",
        (pill_id, user_id, name.strip(), json.dumps(keywords), int(scan_description)),
    )
    con.execute(
        "INSERT INTO pill_jobs (pill_id, status) VALUES (?, 'queued')",
        (pill_id,),
    )
    con.commit()
    con.close()
    return pill_id


def create_semantic_pill(user_id: int, name: str, description: str,
                         embedding: bytes, threshold: float = 0.55,
                         scan_days: int = 7) -> str:
    """Create a semantic pill that matches articles by embedding similarity."""
    pill_id = _slugify(name)
    con = get_user_db()
    base = pill_id
    counter = 1
    while con.execute("SELECT 1 FROM custom_pills WHERE id=?", (pill_id,)).fetchone():
        pill_id = f"{base}-{counter}"
        counter += 1
    con.execute(
        "INSERT INTO custom_pills "
        "(id, user_id, name, pill_type, description_text, description_embedding, "
        " similarity_threshold, scan_days, keywords_json, scan_description) "
        "VALUES (?, ?, ?, 'semantic', ?, ?, ?, ?, '[]', 1)",
        (pill_id, user_id, name.strip(), description.strip(),
         embedding, threshold, scan_days),
    )
    con.execute(
        "INSERT INTO pill_jobs (pill_id, status) VALUES (?, 'queued')",
        (pill_id,),
    )
    con.commit()
    con.close()
    return pill_id


def get_user_pills(user_id: int) -> list[dict]:
    con = get_user_db()
    rows = con.execute(
        "SELECT p.id, p.user_id, p.name, p.keywords_json, p.scan_description, "
        "p.pill_type, p.description_text, p.similarity_threshold, p.scan_days, "
        "p.created_at, p.article_count, p.last_built_at, "
        "j.status as job_status, j.progress_pct, j.elapsed_seconds "
        "FROM custom_pills p "
        "LEFT JOIN pill_jobs j ON j.pill_id = p.id "
        "WHERE p.user_id = ? "
        "ORDER BY p.created_at DESC",
        (user_id,),
    ).fetchall()
    con.close()
    return [dict(r) for r in rows]


def get_pill(pill_id: str) -> dict | None:
    con = get_user_db()
    row = con.execute("SELECT * FROM custom_pills WHERE id = ?", (pill_id,)).fetchone()
    con.close()
    return dict(row) if row else None


def get_pill_job_status(pill_id: str) -> dict | None:
    con = get_user_db()
    row = con.execute(
        "SELECT * FROM pill_jobs WHERE pill_id = ? ORDER BY id DESC LIMIT 1",
        (pill_id,),
    ).fetchone()
    con.close()
    return dict(row) if row else None


def delete_pill(pill_id: str):
    con = get_user_db()
    con.execute("DELETE FROM pill_jobs WHERE pill_id = ?", (pill_id,))
    con.execute("DELETE FROM custom_pills WHERE id = ?", (pill_id,))
    con.commit()
    con.close()


def get_all_custom_pills() -> list[dict]:
    """All custom pills across all users — for the incremental tagger."""
    con = get_user_db()
    rows = con.execute("SELECT id, keywords_json, scan_description FROM custom_pills").fetchall()
    con.close()
    return [dict(r) for r in rows]


def _migrate_briefing_threads(con):
    """Re-key briefing_threads from cache_key (view:hours) to view_id.

    Threads describe a storyline for a TOPIC, not for a time window, but the
    table was keyed on the briefing cache key — so one view carried up to six
    divergent thread lists, each costing its own update call and each telling
    the reader a different story about what was ongoing.

    SQLite cannot ALTER a primary key, so build the new table and copy across,
    collapsing a view's rows onto its most recently updated one. Idempotent:
    no-ops once view_id is the key.
    """
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(briefing_threads)").fetchall()}
    except Exception:
        return
    if not cols or "view_id" in cols:
        return
    con.executescript("""
        CREATE TABLE IF NOT EXISTS briefing_threads_v2 (
            view_id TEXT PRIMARY KEY,
            threads_json TEXT,
            updated_at TEXT DEFAULT (datetime('now'))
        );
        INSERT OR REPLACE INTO briefing_threads_v2 (view_id, threads_json, updated_at)
        SELECT view_id, threads_json, updated_at FROM (
            SELECT
                CASE WHEN instr(cache_key, ':') > 0
                     THEN substr(cache_key, 1, instr(cache_key, ':') - 1)
                     ELSE cache_key END AS view_id,
                threads_json,
                updated_at,
                ROW_NUMBER() OVER (
                    PARTITION BY CASE WHEN instr(cache_key, ':') > 0
                                      THEN substr(cache_key, 1, instr(cache_key, ':') - 1)
                                      ELSE cache_key END
                    ORDER BY updated_at DESC
                ) AS rn
            FROM briefing_threads
        ) WHERE rn = 1;
        DROP TABLE briefing_threads;
        ALTER TABLE briefing_threads_v2 RENAME TO briefing_threads;
    """)
    con.commit()
