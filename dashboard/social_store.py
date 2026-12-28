"""SQLite state for the GDELT Monitor social publishing workflow.

This is deliberately separate from DuckDB.  Candidate review and publishing
write small rows frequently, while the news database follows a strict
single-writer discipline.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from _paths import DATA_DIR


SOCIAL_DB_PATH = Path(os.environ.get("GDELT_SOCIAL_DB") or (DATA_DIR / "social.db"))
VALID_MODES = {"off", "review", "auto"}
FINAL_STATUSES = {"published", "rejected", "expired"}


def get_social_db() -> sqlite3.Connection:
    SOCIAL_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(SOCIAL_DB_PATH), timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=60000")
    return con


def init_social_db() -> None:
    con = get_social_db()
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS social_candidates (
            cluster_id          TEXT PRIMARY KEY,
            topic_id            TEXT NOT NULL,
            topic_name          TEXT NOT NULL,
            title               TEXT NOT NULL,
            title_key           TEXT NOT NULL,
            source_count        INTEGER NOT NULL,
            coverage_span_hours REAL NOT NULL,
            first_seen          INTEGER,
            latest_seen         INTEGER,
            importance_score    REAL NOT NULL DEFAULT 0,
            member_tags         INTEGER NOT NULL DEFAULT 0,
            event_url           TEXT NOT NULL,
            members_json        TEXT NOT NULL DEFAULT '[]',
            explanation         TEXT,
            explanation_kind    TEXT NOT NULL DEFAULT 'facts',
            grounding_json      TEXT NOT NULL DEFAULT '{}',
            post_text           TEXT,
            status              TEXT NOT NULL DEFAULT 'pending',
            rejection_reason    TEXT,
            review_decision     TEXT,
            reviewed_by         INTEGER,
            reviewed_at         TEXT,
            created_at          TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at          TEXT NOT NULL DEFAULT (datetime('now')),
            expires_at          TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ix_social_candidate_status
            ON social_candidates(status, created_at DESC);
        CREATE INDEX IF NOT EXISTS ix_social_candidate_topic
            ON social_candidates(topic_id, created_at DESC);

        CREATE TABLE IF NOT EXISTS social_publications (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            cluster_id     TEXT NOT NULL UNIQUE REFERENCES social_candidates(cluster_id),
            topic_id       TEXT NOT NULL,
            record_uri     TEXT,
            record_cid     TEXT,
            record_key     TEXT NOT NULL UNIQUE,
            post_text      TEXT NOT NULL,
            event_url      TEXT NOT NULL,
            published_at   TEXT,
            like_count     INTEGER,
            repost_count   INTEGER,
            reply_count    INTEGER,
            last_checked_at TEXT,
            error_message  TEXT,
            created_at     TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS social_runs (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at     TEXT NOT NULL,
            completed_at   TEXT,
            outcome        TEXT,
            scanned        INTEGER NOT NULL DEFAULT 0,
            queued         INTEGER NOT NULL DEFAULT 0,
            published      INTEGER NOT NULL DEFAULT 0,
            error_message  TEXT
        );

        CREATE TABLE IF NOT EXISTS social_settings (
            key        TEXT PRIMARY KEY,
            value      TEXT NOT NULL,
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS social_daily_visits (
            day        TEXT NOT NULL,
            cluster_id TEXT NOT NULL,
            source     TEXT NOT NULL,
            visits     INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(day, cluster_id, source)
        );

        CREATE TABLE IF NOT EXISTS social_request_counts (
            day TEXT NOT NULL, kind TEXT NOT NULL, requests INTEGER NOT NULL,
            PRIMARY KEY(day,kind)
        );
        CREATE TABLE IF NOT EXISTS social_engagement (
            uri TEXT PRIMARY KEY, kind TEXT NOT NULL, published_at TEXT NOT NULL,
            likes INTEGER NOT NULL, reposts INTEGER NOT NULL, replies INTEGER NOT NULL,
            quotes INTEGER NOT NULL, checked_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS social_shadow (
            cluster_id  TEXT PRIMARY KEY REFERENCES social_candidates(cluster_id),
            decision    TEXT NOT NULL,
            reason      TEXT NOT NULL DEFAULT '',
            search_hits INTEGER NOT NULL DEFAULT 0,
            model       TEXT NOT NULL DEFAULT '',
            created_at  TEXT NOT NULL DEFAULT (datetime('now'))
        );
        """
    )
    cols = {r[1] for r in con.execute("PRAGMA table_info(social_candidates)").fetchall()}
    if "review_decision" not in cols:
        con.execute("ALTER TABLE social_candidates ADD COLUMN review_decision TEXT")
    con.execute(
        "INSERT OR IGNORE INTO social_settings(key, value) VALUES ('mode', 'review')"
    )
    con.execute(
        "INSERT OR IGNORE INTO social_settings(key, value) VALUES ('auto_ready', '0')"
    )
    con.commit()
    con.close()


def _row_dict(row):
    return dict(row) if row is not None else None


def record_shadow(cluster_id: str, decision: str, reason: str,
                  search_hits: int, model: str) -> None:
    con = get_social_db()
    con.execute(
        "INSERT OR IGNORE INTO social_shadow(cluster_id, decision, reason, search_hits, model) "
        "VALUES (?, ?, ?, ?, ?)",
        (cluster_id, decision, (reason or "")[:500], int(search_hits), model),
    )
    con.commit()
    con.close()


def shadow_done(cluster_id: str) -> bool:
    con = get_social_db()
    row = con.execute(
        "SELECT 1 FROM social_shadow WHERE cluster_id=?", (cluster_id,)
    ).fetchone()
    con.close()
    return row is not None


def count_shadow_today() -> int:
    con = get_social_db()
    n = con.execute(
        "SELECT count(*) FROM social_shadow WHERE created_at >= date('now')"
    ).fetchone()[0]
    con.close()
    return int(n or 0)


def list_shadow() -> dict:
    con = get_social_db()
    rows = con.execute(
        "SELECT cluster_id, decision, reason, search_hits, created_at FROM social_shadow"
    ).fetchall()
    con.close()
    return {r["cluster_id"]: dict(r) for r in rows}


def list_pending_notify() -> list[dict]:
    """Pending candidates with shadow verdicts, for the beardy notify poller."""
    con = get_social_db()
    rows = con.execute(
        "SELECT c.cluster_id, c.topic_name, c.title, c.source_count, "
        "c.coverage_span_hours, c.importance_score, c.explanation, c.event_url, "
        "c.expires_at, s.decision AS shadow_decision, s.reason AS shadow_reason "
        "FROM social_candidates c "
        "LEFT JOIN social_shadow s USING(cluster_id) "
        "WHERE c.status='pending' ORDER BY c.importance_score DESC"
    ).fetchall()
    con.close()
    return [dict(r) for r in rows]


def weekly_digest(days: int = 7, con=None) -> dict:
    """Aggregate the review workload into one readable block.

    The per-item ask was answering the wrong question: candidates expire six
    hours after queueing, so a DM that arrives overnight is worthless by the time
    it is read. Fourteen days of data showed 123 escalations and 8 human
    decisions. What actually changes a decision is the SHAPE of the block rate -
    how much is the explainer falling back, how often the production gate is
    stricter than the shadow approver - so that is what this returns.
    """
    owned = con is None
    con = con or get_social_db()
    since = f"-{int(days)} days"
    try:
        status = {r[0]: int(r[1]) for r in con.execute(
            "SELECT status, count(*) FROM social_candidates "
            "WHERE created_at >= datetime('now', ?) GROUP BY status", (since,))}

        shadow = {r[0]: int(r[1]) for r in con.execute(
            "SELECT COALESCE(s.decision,'(none)'), count(*) "
            "FROM social_candidates c LEFT JOIN social_shadow s USING(cluster_id) "
            "WHERE c.created_at >= datetime('now', ?) AND c.status='expired' "
            "GROUP BY 1", (since,))}

        kinds = {r[0]: int(r[1]) for r in con.execute(
            "SELECT COALESCE(explanation_kind,'(none)'), count(*) "
            "FROM social_candidates WHERE created_at >= datetime('now', ?) "
            "AND status='expired' GROUP BY 1", (since,))}

        topics = [(r[0], int(r[1])) for r in con.execute(
            "SELECT COALESCE(topic_name,'?'), count(*) FROM social_candidates "
            "WHERE created_at >= datetime('now', ?) AND status='expired' "
            "GROUP BY 1 ORDER BY 2 DESC LIMIT 4", (since,))]

        reviewed = {r[0]: int(r[1]) for r in con.execute(
            "SELECT COALESCE(review_decision,'(none)'), count(*) FROM social_candidates "
            "WHERE reviewed_at >= datetime('now', ?) GROUP BY 1", (since,))}

        published = int(con.execute(
            "SELECT count(*) FROM social_publications "
            "WHERE published_at >= datetime('now', ?)", (since,)).fetchone()[0])

        oldest = con.execute(
            "SELECT count(*) FROM social_candidates WHERE status='pending'").fetchone()[0]
        as_of = con.execute("SELECT datetime('now')").fetchone()[0]
    finally:
        if owned:
            con.close()

    blocked = status.get("expired", 0)
    return {
        "days": int(days),
        "as_of": as_of,
        "published": published,
        "blocked": blocked,
        "pending_now": int(oldest),
        "approved_by_human": reviewed.get("approve", 0),
        "rejected_by_human": reviewed.get("reject", 0),
        "expired_unreviewed": status.get("expired", 0),
        "blocked_reasons": {
            "facts_fallback": kinds.get("facts", 0),
            "shadow_said_stop": shadow.get("would_block", 0),
            "other": max(0, blocked - kinds.get("facts", 0) - shadow.get("would_block", 0)),
        },
        "stricter_than_shadow": shadow.get("would_post", 0),
        "top_topics": [{"topic": t, "blocked": n} for t, n in topics],
    }


def format_digest(summary: dict) -> str:
    """One deterministic block. No model, so it cannot paraphrase a number."""
    b = summary.get("blocked_reasons") or {}
    topics = " \u00b7 ".join(f"{t['topic']} {t['blocked']}" for t in
                              summary.get("top_topics") or []) or "none"
    reviewed = (summary.get("approved_by_human", 0) + summary.get("rejected_by_human", 0))
    lines = [
        f"Last {summary.get('days', 7)} days to {str(summary.get('as_of'))[:16]} UTC",
        f"Published {summary.get('published', 0)}   "
        f"Blocked {summary.get('blocked', 0)}   "
        f"Reviewed by you {reviewed}"
        f" ({summary.get('approved_by_human', 0)} approved, "
        f"{summary.get('rejected_by_human', 0)} rejected)",
        f"Blocked because: explainer fell back to facts {b.get('facts_fallback', 0)} \u00b7 "
        f"shadow said stop {b.get('shadow_said_stop', 0)} \u00b7 other {b.get('other', 0)}",
        f"Gate refused {summary.get('stricter_than_shadow', 0)} items the shadow would have "
        f"posted - that is the calibration number",
        f"Most blocked topics: {topics}",
        f"Waiting now: {summary.get('pending_now', 0)} \u00b7 "
        f"https://gdeltmonitor.com/admin/social",
    ]
    return "\n".join(lines)


def setting(key: str, default: str | None = None) -> str | None:
    con = get_social_db()
    row = con.execute("SELECT value FROM social_settings WHERE key=?", (key,)).fetchone()
    con.close()
    return row[0] if row else default


def set_setting(key: str, value: str) -> None:
    con = get_social_db()
    con.execute(
        "INSERT INTO social_settings(key, value, updated_at) VALUES (?, ?, datetime('now')) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=datetime('now')",
        (key, value),
    )
    con.commit()
    con.close()


def set_mode(mode: str) -> tuple[bool, str]:
    if mode not in VALID_MODES:
        return False, "invalid mode"
    if mode == "auto" and setting("auto_ready", "0") != "1":
        return False, "auto mode is locked until the reviewed pilot passes calibration"
    set_setting("mode", mode)
    return True, mode


def upsert_candidate(candidate: dict) -> bool:
    """Insert a candidate once. Returns True only for a new queue row."""
    con = get_social_db()
    before = con.total_changes
    con.execute(
        """
        INSERT OR IGNORE INTO social_candidates (
            cluster_id, topic_id, topic_name, title, title_key, source_count,
            coverage_span_hours, first_seen, latest_seen, importance_score,
            member_tags, event_url, members_json, explanation,
            explanation_kind, grounding_json, post_text, status, expires_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            candidate["cluster_id"], candidate["topic_id"], candidate["topic_name"],
            candidate["title"], candidate["title_key"], candidate["source_count"],
            candidate["coverage_span_hours"], candidate.get("first_seen"),
            candidate.get("latest_seen"), candidate.get("importance_score", 0),
            candidate.get("member_tags", 0), candidate["event_url"],
            json.dumps(candidate.get("members") or [], ensure_ascii=False),
            candidate.get("explanation"), candidate.get("explanation_kind", "facts"),
            json.dumps(candidate.get("grounding") or {}, ensure_ascii=False),
            candidate.get("post_text"), candidate.get("status", "pending"),
            candidate["expires_at"],
        ),
    )
    inserted = con.total_changes > before
    con.commit()
    con.close()
    return inserted


def list_candidates(limit: int = 100, include_expired: bool = False) -> list[dict]:
    con = get_social_db()
    where = "" if include_expired else "WHERE status != 'expired' "
    rows = con.execute(
        f"SELECT * FROM social_candidates {where}ORDER BY "
        "CASE status WHEN 'pending' THEN 0 WHEN 'approved' THEN 1 "
        "WHEN 'publishing' THEN 2 ELSE 3 END, created_at DESC LIMIT ?",
        (int(limit),),
    ).fetchall()
    con.close()
    return [dict(r) for r in rows]


def get_candidate(cluster_id: str) -> dict | None:
    con = get_social_db()
    row = con.execute(
        "SELECT * FROM social_candidates WHERE cluster_id=?", (cluster_id,)
    ).fetchone()
    con.close()
    return _row_dict(row)


def recent_titles(hours: int = 48) -> list[tuple[str, str]]:
    con = get_social_db()
    rows = con.execute(
        "SELECT cluster_id, title_key FROM social_candidates "
        "WHERE created_at >= datetime('now', ?) AND status <> 'rejected'",
        (f"-{int(hours)} hours",),
    ).fetchall()
    con.close()
    return [(r[0], r[1]) for r in rows]


def count_created_today() -> int:
    con = get_social_db()
    row = con.execute(
        "SELECT count(*) FROM social_candidates WHERE date(created_at)=date('now')"
    ).fetchone()
    con.close()
    return int(row[0] or 0)


def review_candidate(cluster_id: str, action: str, user_id: int,
                     explanation: str | None = None,
                     reason: str | None = None) -> tuple[bool, str]:
    if action not in {"approve", "reject"}:
        return False, "invalid action"
    con = get_social_db()
    row = con.execute(
        "SELECT status, expires_at FROM social_candidates WHERE cluster_id=?",
        (cluster_id,),
    ).fetchone()
    if not row:
        con.close()
        return False, "candidate not found"
    if row["status"] in FINAL_STATUSES:
        con.close()
        return False, f"candidate is already {row['status']}"
    status = "approved" if action == "approve" else "rejected"
    if status == "approved" and row["expires_at"] <= datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"):
        con.execute(
            "UPDATE social_candidates SET status='expired', updated_at=datetime('now') "
            "WHERE cluster_id=?", (cluster_id,)
        )
        con.commit()
        con.close()
        return False, "candidate expired before approval"
    fields = [
        "status=?", "review_decision=?", "reviewed_by=?", "reviewed_at=datetime('now')",
        "rejection_reason=?", "updated_at=datetime('now')",
    ]
    values: list = [status, action, user_id, (reason or "").strip()[:500] or None]
    if explanation is not None:
        fields.extend(["explanation=?", "explanation_kind='edited'"])
        values.append(explanation.strip()[:400])
    values.append(cluster_id)
    con.execute(
        f"UPDATE social_candidates SET {', '.join(fields)} WHERE cluster_id=?", values
    )
    con.commit()
    con.close()
    return True, status


def update_post_text(cluster_id: str, post_text: str) -> None:
    con = get_social_db()
    con.execute(
        "UPDATE social_candidates SET post_text=?, updated_at=datetime('now') "
        "WHERE cluster_id=?", (post_text, cluster_id)
    )
    con.commit()
    con.close()


def expire_stale() -> int:
    con = get_social_db()
    # Review expiry (expires_at) governs REVIEW only: once approved, a
    # candidate stays publishable for 24h after the review decision, so a
    # same-topic batch delayed by the daily topic cap is not silently dropped
    # (lost 2 of 7 approvals, 2026-11-05). Approved rows without reviewed_at
    # (auto-mode) age from created_at instead.
    cur = con.execute(
        "UPDATE social_candidates SET status='expired', updated_at=datetime('now') "
        "WHERE (status='pending' AND expires_at <= datetime('now')) "
        "OR (status='approved' AND COALESCE(reviewed_at, created_at) <= datetime('now','-24 hours'))"
    )
    con.commit()
    n = cur.rowcount
    con.close()
    return max(0, n)


def approved_queue(limit: int = 50) -> list[dict]:
    """Approved candidates still inside the 24h publish window, best first.

    2026-11-14: the publisher used to take only the head of this queue and
    give up if that one candidate's topic was at its daily cap, which stalled
    the whole feed for 17h behind one capped `us` item. It now walks the queue
    and skips topics that are full.
    """
    con = get_social_db()
    rows = con.execute(
        "SELECT * FROM social_candidates WHERE status='approved' "
        "AND COALESCE(reviewed_at, created_at) > datetime('now','-24 hours') "
        "ORDER BY importance_score DESC, created_at ASC LIMIT ?",
        (limit,),
    ).fetchall()
    con.close()
    return [dict(r) for r in rows]


def next_approved() -> dict | None:
    queue = approved_queue(1)
    return queue[0] if queue else None


def publication_topic_counts() -> dict[str, int]:
    """Posts per topic in the trailing 24h, for the per-topic cap."""
    con = get_social_db()
    rows = con.execute(
        "SELECT topic_id, count(*) FROM social_publications "
        "WHERE published_at >= datetime('now','-24 hours') AND record_uri IS NOT NULL "
        "GROUP BY topic_id"
    ).fetchall()
    con.close()
    return {r[0]: r[1] for r in rows}


def publication_counts(topic_id: str | None = None) -> tuple[int, int, str | None]:
    con = get_social_db()
    total = con.execute(
        "SELECT count(*) FROM social_publications "
        "WHERE published_at >= datetime('now','-24 hours') AND record_uri IS NOT NULL"
    ).fetchone()[0]
    if topic_id is None:
        topic = 0
    else:
        topic = con.execute(
            "SELECT count(*) FROM social_publications WHERE topic_id=? "
            "AND published_at >= datetime('now','-24 hours') AND record_uri IS NOT NULL",
            (topic_id,),
        ).fetchone()[0]
    latest = con.execute(
        "SELECT max(published_at) FROM social_publications WHERE record_uri IS NOT NULL"
    ).fetchone()[0]
    con.close()
    return int(total or 0), int(topic or 0), latest


def mark_publishing(candidate: dict, record_key: str, post_text: str) -> None:
    con = get_social_db()
    con.execute("BEGIN IMMEDIATE")
    con.execute(
        "UPDATE social_candidates SET status='publishing', post_text=?, updated_at=datetime('now') "
        "WHERE cluster_id=? AND status='approved'", (post_text, candidate["cluster_id"])
    )
    con.execute(
        "INSERT OR IGNORE INTO social_publications "
        "(cluster_id, topic_id, record_key, post_text, event_url) VALUES (?, ?, ?, ?, ?)",
        (candidate["cluster_id"], candidate["topic_id"], record_key,
         post_text, candidate["event_url"]),
    )
    con.commit()
    con.close()


def mark_published(cluster_id: str, uri: str, cid: str | None) -> None:
    con = get_social_db()
    con.execute("BEGIN IMMEDIATE")
    con.execute(
        "UPDATE social_publications SET record_uri=?, record_cid=?, "
        "published_at=datetime('now'), error_message=NULL WHERE cluster_id=?",
        (uri, cid, cluster_id),
    )
    con.execute(
        "UPDATE social_candidates SET status='published', updated_at=datetime('now') "
        "WHERE cluster_id=?", (cluster_id,)
    )
    con.commit()
    con.close()


def mark_publish_error(cluster_id: str, message: str) -> None:
    con = get_social_db()
    con.execute("BEGIN IMMEDIATE")
    con.execute(
        "UPDATE social_publications SET error_message=? WHERE cluster_id=?",
        (message[:1000], cluster_id),
    )
    con.execute(
        "UPDATE social_candidates SET status='approved', updated_at=datetime('now') "
        "WHERE cluster_id=? AND status='publishing'", (cluster_id,)
    )
    con.commit()
    con.close()


def begin_run() -> int:
    con = get_social_db()
    cur = con.execute(
        "INSERT INTO social_runs(started_at, outcome) VALUES (datetime('now'), 'running')"
    )
    con.commit()
    run_id = int(cur.lastrowid)
    con.close()
    return run_id


def finish_run(run_id: int, outcome: str, scanned: int = 0, queued: int = 0,
               published: int = 0, error: str | None = None) -> None:
    con = get_social_db()
    con.execute(
        "UPDATE social_runs SET completed_at=datetime('now'), outcome=?, scanned=?, queued=?, "
        "published=?, error_message=? WHERE id=?",
        (outcome, scanned, queued, published, (error or "")[:1000] or None, run_id),
    )
    con.commit()
    con.close()


def status_summary() -> dict:
    con = get_social_db()
    counts = {
        r[0]: int(r[1]) for r in con.execute(
            "SELECT status, count(*) FROM social_candidates GROUP BY status"
        ).fetchall()
    }
    last_run = con.execute(
        "SELECT * FROM social_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()
    last_pub = con.execute(
        "SELECT * FROM social_publications WHERE record_uri IS NOT NULL "
        "ORDER BY published_at DESC LIMIT 1"
    ).fetchone()
    reviewed = con.execute(
        "SELECT count(*) FROM social_candidates WHERE reviewed_at IS NOT NULL"
    ).fetchone()[0]
    approved = con.execute(
        "SELECT count(*) FROM social_candidates WHERE reviewed_at IS NOT NULL "
        "AND review_decision='approve'"
    ).fetchone()[0]
    visits = con.execute(
        "SELECT coalesce(sum(visits),0) FROM social_daily_visits "
        "WHERE source='bsky' AND day >= date('now','-29 days')"
    ).fetchone()[0]
    traffic = dict(con.execute(
        "SELECT kind,sum(requests) FROM social_request_counts "
        "WHERE day >= date('now','-29 days') GROUP BY kind"))
    engagement = [dict(row) for row in con.execute("""
        SELECT kind, count(*) AS sampled, sum(likes) AS likes, sum(reposts) AS reposts,
               sum(quotes) AS quotes, sum(replies) AS replies, min(checked_at) AS oldest
        FROM social_engagement WHERE published_at >= datetime('now','-7 days')
        GROUP BY kind ORDER BY kind
    """)]
    discovery = con.execute("""
        SELECT max(CASE WHEN outcome='ok' THEN started_at END) AS last_ok,
               count(*) FILTER (WHERE error_message LIKE '%scan:%') AS failures
        FROM social_runs WHERE started_at >= datetime('now','-24 hours')
    """).fetchone()
    con.close()
    return {
        "mode": setting("mode", "review"),
        "auto_ready": setting("auto_ready", "0") == "1",
        "counts": counts,
        "last_run": _row_dict(last_run),
        "last_publication": _row_dict(last_pub),
        "reviewed": int(reviewed or 0),
        "approved": int(approved or 0),
        "approval_rate": round((approved or 0) / reviewed, 3) if reviewed else None,
        "bluesky_visits_30d": int(visits or 0),
        "traffic": traffic,
        "engagement": engagement,
        "discovery": dict(discovery),
    }


def published_context(cluster_id: str) -> dict | None:
    con = get_social_db()
    row = con.execute(
        "SELECT c.topic_name, c.explanation, c.explanation_kind, c.source_count, "
        "p.record_uri, p.published_at, c.title, c.first_seen, c.latest_seen, c.members_json "
        "FROM social_candidates c "
        "JOIN social_publications p USING(cluster_id) "
        "WHERE c.cluster_id=? AND p.record_uri IS NOT NULL",
        (cluster_id,),
    ).fetchone()
    con.close()
    return _row_dict(row)


def request_kind(method, headers):
    if method == "HEAD":
        return "head"
    purpose = (headers.get("Purpose", "") + " " + headers.get("Sec-Purpose", "")).lower()
    ua = headers.get("User-Agent", "")
    if ("prefetch" in purpose or "preview" in purpose
            or re.search(r"bot|crawler|spider|preview|headless|curl/|wget/|python-|go-http-client|"
                         r"facebookexternalhit|linkexpanding|unfurl", ua, re.I)):
        return "automation"
    if (method == "GET" and headers.get("Sec-Fetch-Mode") == "navigate"
            and headers.get("Sec-Fetch-Dest") == "document"
            and headers.get("Sec-Fetch-User") == "?1"):
        return "navigation"
    return "unknown"


def record_visit(cluster_id: str, source: str, *, method="GET", headers=None) -> None:
    source = (source or "")[:30].lower()
    if source != "bsky":
        return
    con = get_social_db()
    try:
        with con:
            con.execute(
                "INSERT INTO social_daily_visits(day, cluster_id, source, visits) "
                "VALUES (date('now'), ?, ?, 1) "
                "ON CONFLICT(day,cluster_id,source) DO UPDATE SET visits=visits+1",
                (cluster_id, source),
            )
            con.execute(
                "INSERT INTO social_request_counts VALUES (date('now'), ?, 1) "
                "ON CONFLICT(day,kind) DO UPDATE SET requests=requests+1",
                (request_kind(method, headers or {}),),
            )
    finally:
        con.close()
