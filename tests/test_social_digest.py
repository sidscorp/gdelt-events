"""Deterministic tests for the Bluesky weekly digest.

The per-item ask was replaced because candidates expire six hours after
queueing: fourteen days produced 123 escalations and 8 decisions. What matters
instead is the shape of the block rate, so these tests pin the aggregation and
the wording of the single weekly block (no model anywhere, so no number can be
paraphrased).
"""
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))

import social_store  # noqa: E402


SCHEMA = """
CREATE TABLE social_candidates (
  cluster_id TEXT PRIMARY KEY, topic_id TEXT, topic_name TEXT, title TEXT,
  source_count INTEGER, coverage_span_hours REAL, importance_score REAL,
  explanation TEXT, explanation_kind TEXT, event_url TEXT, status TEXT,
  review_decision TEXT, reviewed_by INTEGER, reviewed_at TEXT,
  post_text TEXT, created_at TEXT, expires_at TEXT, published_at TEXT,
  error_message TEXT);
CREATE TABLE social_shadow (
  cluster_id TEXT PRIMARY KEY, decision TEXT, reason TEXT, search_hits TEXT,
  created_at TEXT);
CREATE TABLE social_publications (
  record_uri TEXT, cluster_id TEXT, topic_name TEXT, published_at TEXT);
CREATE TABLE social_settings (key TEXT PRIMARY KEY, value TEXT);
"""


@pytest.fixture
def con():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    yield con
    con.close()


def add(con, cid, status, topic="us", kind="generated", shadow=None,
        reviewed=None, created="datetime('now','-2 days')"):
    reviewed_at = "datetime('now','-1 day')" if reviewed else "NULL"
    con.execute(
        f"INSERT INTO social_candidates (cluster_id, topic_name, title, status, "
        f"explanation_kind, review_decision, reviewed_at, created_at) "
        f"VALUES (?,?,?,?,?,?, {reviewed_at}, {created})",
        (cid, topic, "t", status, kind, reviewed))
    if shadow:
        con.execute("INSERT INTO social_shadow (cluster_id, decision, created_at) "
                    "VALUES (?,?, datetime('now'))", (cid, shadow))


def test_counts_the_shape_of_the_block_rate(con):
    for i in range(4):
        add(con, f"exp-facts-{i}", "expired", kind="facts", shadow="would_post")
    add(con, "exp-shadow", "expired", kind="generated", shadow="would_block")
    add(con, "exp-other", "expired", kind="generated", shadow=None)
    add(con, "pub", "published", shadow="would_post")
    add(con, "app", "approved", reviewed="approve", shadow="would_post")

    d = social_store.weekly_digest(7, con=con)

    assert d["blocked"] == 6
    assert d["blocked_reasons"]["facts_fallback"] == 4
    assert d["blocked_reasons"]["shadow_said_stop"] == 1
    assert d["blocked_reasons"]["other"] == 1
    # only expired rows count: a published or human-approved item was not refused
    assert d["stricter_than_shadow"] == 4
    assert d["approved_by_human"] == 1


def test_ignores_rows_outside_the_window(con):
    add(con, "old", "expired", created="datetime('now','-20 days')")
    add(con, "new", "expired")
    d = social_store.weekly_digest(7, con=con)
    assert d["blocked"] == 1


def test_counts_publications_in_the_window(con):
    con.execute("INSERT INTO social_publications (record_uri, published_at) "
                "VALUES ('at://x', datetime('now','-1 day'))")
    con.execute("INSERT INTO social_publications (record_uri, published_at) "
                "VALUES ('at://y', datetime('now','-30 days'))")
    d = social_store.weekly_digest(7, con=con)
    assert d["published"] == 1


def test_topic_ranking_is_by_blocked_volume(con):
    for i in range(3):
        add(con, f"us-{i}", "expired", topic="us")
    for i in range(2):
        add(con, f"ai-{i}", "expired", topic="ai-general")
    d = social_store.weekly_digest(7, con=con)
    assert d["top_topics"][0] == {"topic": "us", "blocked": 3}
    assert d["top_topics"][1] == {"topic": "ai-general", "blocked": 2}


def test_formatted_block_names_the_calibration_number(con):
    add(con, "a", "expired", kind="facts", shadow="would_post")
    con.execute("INSERT INTO social_publications (record_uri, published_at) "
                "VALUES ('at://z', datetime('now','-1 day'))")
    text = social_store.format_digest(social_store.weekly_digest(7, con=con))
    assert "Published 1" in text
    assert "Blocked 1" in text
    assert "fell back to facts 1" in text
    assert "calibration number" in text
    assert "admin/social" in text
    assert len(text) < 900, "must fit one message"
