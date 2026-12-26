"""Derived SQLite knowledge graph schema (data/knowledge_graph.db).

Follows the OBP / STIX 2.1 / W3C PROV-O / Snodgrass bitemporal blueprint in
docs/EVOLVING-INTELLIGENCE-GRAPH.md:
  * Immutable raw records live in public_feeds.db, sec.db, gdelt.duckdb, users.db.
  * This derived SQLite WAL store holds linked nodes, confidence-scored edges
    with PROV-O lineage and bitemporal timestamps, and storyline arcs ready for
    Two-Track Storyline Dossier rendering.
  * Zero DuckDB write contention; rebuildable cleanly from raw stores.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

DB_NAME = "knowledge_graph.db"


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
    """Idempotently create derived knowledge graph tables and indexes."""
    con.executescript("""
        CREATE TABLE IF NOT EXISTS nodes (
            node_id            TEXT PRIMARY KEY,
            kind               TEXT NOT NULL,     -- 'primary_record' | 'cluster' | 'press_article' | 'entity'
            subtype            TEXT,              -- 'cisa_kev' | 'who_don' | 'federal_register' | 'ghsa' | 'cdc_han' | 'cve' | 'gdelt_cluster'
            title              TEXT NOT NULL,
            summary            TEXT NOT NULL DEFAULT '',
            url                TEXT,
            source_label       TEXT NOT NULL,
            source_reliability TEXT NOT NULL DEFAULT 'C',  -- NATO Admiralty A-F
            valid_at           TEXT,              -- event / publication timestamp (ISO UTC)
            latest_at          TEXT,              -- latest press coverage timestamp (ISO UTC)
            first_seen_at      TEXT NOT NULL,
            last_seen_at       TEXT NOT NULL,
            article_count      INTEGER NOT NULL DEFAULT 1,
            topics_json        TEXT NOT NULL DEFAULT '[]',
            meta_json          TEXT
        );
        CREATE INDEX IF NOT EXISTS ix_nodes_kind_valid
            ON nodes (kind, valid_at DESC);

        CREATE TABLE IF NOT EXISTS edges (
            edge_id        TEXT PRIMARY KEY,
            src_id         TEXT NOT NULL,
            dst_id         TEXT NOT NULL,
            relation       TEXT NOT NULL,         -- 'exact_cve' | 'primary_source_for' | 'followup_reaction' | 'same_storyline' | 'same_cve_advisory'
            confidence     INTEGER NOT NULL,      -- 0..100 (STIX 2.1)
            method         TEXT NOT NULL,         -- 'exact_id' | 'embedding_llm_verified' | 'embedding'
            similarity     REAL,
            rationale      TEXT,
            valid_from     TEXT,
            first_seen_at  TEXT NOT NULL,
            invalidated_at TEXT,
            prov_activity  TEXT NOT NULL,
            FOREIGN KEY (src_id) REFERENCES nodes(node_id) ON DELETE CASCADE,
            FOREIGN KEY (dst_id) REFERENCES nodes(node_id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS ix_edges_src ON edges (src_id);
        CREATE INDEX IF NOT EXISTS ix_edges_dst ON edges (dst_id);

        CREATE TABLE IF NOT EXISTS storylines (
            storyline_id        TEXT PRIMARY KEY,
            title               TEXT NOT NULL,
            topic_id            TEXT NOT NULL,
            stage               TEXT NOT NULL,    -- 'converged' | 'uncovered_primary'
            first_occurred_at   TEXT,
            first_press_at      TEXT,
            latest_press_at     TEXT,
            lead_lag_hours      REAL,             -- positive = primary beat press; negative = press broke before primary
            primary_count       INTEGER NOT NULL DEFAULT 0,
            press_cluster_count INTEGER NOT NULL DEFAULT 0,
            press_article_count INTEGER NOT NULL DEFAULT 0,
            entity_chips_json   TEXT NOT NULL DEFAULT '[]',
            summary             TEXT NOT NULL DEFAULT '',
            updated_at          TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ix_storylines_stage_date
            ON storylines (stage, first_occurred_at DESC);

        CREATE TABLE IF NOT EXISTS storyline_members (
            storyline_id TEXT NOT NULL,
            node_id      TEXT NOT NULL,
            track        TEXT NOT NULL,           -- 'primary' | 'press'
            occurred_at  TEXT,
            relation     TEXT,
            confidence   INTEGER,
            rationale    TEXT,
            PRIMARY KEY (storyline_id, node_id),
            FOREIGN KEY (storyline_id) REFERENCES storylines(storyline_id) ON DELETE CASCADE,
            FOREIGN KEY (node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS derive_log (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            ts                 TEXT NOT NULL,
            elapsed_s          REAL NOT NULL,
            nodes_written      INTEGER NOT NULL,
            edges_written      INTEGER NOT NULL,
            storylines_written INTEGER NOT NULL,
            llm_verifications  INTEGER NOT NULL DEFAULT 0,
            note               TEXT
        );
    """)
    con.commit()


def replace_graph(con: sqlite3.Connection, *, nodes: list[dict], edges: list[dict],
                  storylines: list[dict], members: list[dict],
                  elapsed_s: float, llm_verifications: int = 0,
                  note: str = "") -> None:
    """Atomically replace the derived graph snapshot inside a single transaction."""
    now_iso = utc_now_iso()
    with con:
        con.execute("DELETE FROM storyline_members")
        con.execute("DELETE FROM storylines")
        con.execute("DELETE FROM edges")
        con.execute("DELETE FROM nodes")

        con.executemany(
            """
            INSERT INTO nodes (
                node_id, kind, subtype, title, summary, url, source_label,
                source_reliability, valid_at, latest_at, first_seen_at,
                last_seen_at, article_count, topics_json, meta_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    n["node_id"], n["kind"], n.get("subtype"), n["title"],
                    n.get("summary") or "", n.get("url"), n["source_label"],
                    n.get("source_reliability") or "C", n.get("valid_at"),
                    n.get("latest_at"), n.get("first_seen_at") or now_iso,
                    n.get("last_seen_at") or now_iso, int(n.get("article_count") or 1),
                    json.dumps(n.get("topics") or [], ensure_ascii=True),
                    json.dumps(n.get("meta") or {}, ensure_ascii=False),
                )
                for n in nodes
            ],
        )

        con.executemany(
            """
            INSERT INTO edges (
                edge_id, src_id, dst_id, relation, confidence, method,
                similarity, rationale, valid_from, first_seen_at,
                invalidated_at, prov_activity
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    e["edge_id"], e["src_id"], e["dst_id"], e["relation"],
                    int(e["confidence"]), e["method"], e.get("similarity"),
                    e.get("rationale"), e.get("valid_from"),
                    e.get("first_seen_at") or now_iso, e.get("invalidated_at"),
                    e.get("prov_activity") or "graph_derive",
                )
                for e in edges
            ],
        )

        con.executemany(
            """
            INSERT INTO storylines (
                storyline_id, title, topic_id, stage, first_occurred_at,
                first_press_at, latest_press_at, lead_lag_hours,
                primary_count, press_cluster_count, press_article_count,
                entity_chips_json, summary, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    s["storyline_id"], s["title"], s["topic_id"], s["stage"],
                    s.get("first_occurred_at"), s.get("first_press_at"),
                    s.get("latest_press_at"), s.get("lead_lag_hours"),
                    int(s.get("primary_count") or 0),
                    int(s.get("press_cluster_count") or 0),
                    int(s.get("press_article_count") or 0),
                    json.dumps(s.get("entity_chips") or [], ensure_ascii=False),
                    s.get("summary") or "", now_iso,
                )
                for s in storylines
            ],
        )

        con.executemany(
            """
            INSERT INTO storyline_members (
                storyline_id, node_id, track, occurred_at, relation, confidence, rationale
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    m["storyline_id"], m["node_id"], m["track"],
                    m.get("occurred_at"), m.get("relation"),
                    m.get("confidence"), m.get("rationale"),
                )
                for m in members
            ],
        )

        con.execute(
            """
            INSERT INTO derive_log (
                ts, elapsed_s, nodes_written, edges_written,
                storylines_written, llm_verifications, note
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now_iso, round(float(elapsed_s), 2), len(nodes), len(edges),
                len(storylines), int(llm_verifications), note,
            ),
        )


def read_dossiers(con: sqlite3.Connection, *, stage: str | None = None,
                  topic: str | None = None, limit: int = 40) -> dict:
    """Read storylines with their primary and press tracks for the /dossier UI."""
    where = []
    params: list = []
    if stage in ("converged", "uncovered_primary"):
        where.append("stage = ?")
        params.append(stage)
    if topic:
        where.append("topic_id = ?")
        params.append(topic)
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    rows = con.execute(
        f"""
        SELECT * FROM storylines
        {where_sql}
        ORDER BY CASE stage WHEN 'converged' THEN 0 ELSE 1 END,
                 COALESCE(latest_press_at, first_occurred_at) DESC
        LIMIT ?
        """,
        [*params, limit],
    ).fetchall()

    dossiers = []
    for r in rows:
        sid = r["storyline_id"]
        m_rows = con.execute(
            """
            SELECT m.track, m.occurred_at, m.relation, m.confidence, m.rationale,
                   n.node_id, n.kind, n.subtype, n.title, n.summary, n.url,
                   n.source_label, n.source_reliability, n.valid_at, n.latest_at,
                   n.article_count, n.meta_json
            FROM storyline_members m
            JOIN nodes n ON n.node_id = m.node_id
            WHERE m.storyline_id = ?
            ORDER BY COALESCE(m.occurred_at, n.valid_at) ASC, n.node_id ASC
            """,
            (sid,),
        ).fetchall()
        primary_track = []
        press_track = []
        for mr in m_rows:
            item = dict(mr)
            try:
                item["meta"] = json.loads(item.pop("meta_json") or "{}")
            except Exception:
                item["meta"] = {}
            if mr["track"] == "primary":
                primary_track.append(item)
            else:
                press_track.append(item)

        entry = dict(r)
        try:
            entry["entity_chips"] = json.loads(entry.pop("entity_chips_json") or "[]")
        except Exception:
            entry["entity_chips"] = []
        entry["primary_track"] = primary_track
        entry["press_track"] = press_track
        dossiers.append(entry)

    counts = {
        r["stage"]: r["n"]
        for r in con.execute("SELECT stage, count(*) AS n FROM storylines GROUP BY stage").fetchall()
    }
    edge_counts = {
        r["method"]: r["n"]
        for r in con.execute("SELECT method, count(*) AS n FROM edges GROUP BY method").fetchall()
    }
    last_run = con.execute(
        "SELECT ts, elapsed_s, nodes_written, edges_written, storylines_written, llm_verifications "
        "FROM derive_log ORDER BY id DESC LIMIT 1"
    ).fetchone()

    return {
        "dossiers": dossiers,
        "summary": {
            "converged": counts.get("converged", 0),
            "uncovered_primary": counts.get("uncovered_primary", 0),
            "edges_by_method": edge_counts,
            "last_run": dict(last_run) if last_run else None,
        },
    }
