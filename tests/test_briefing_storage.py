"""The product migration must be additive: existing briefing history survives.

Prod has ~8,800 briefing_history rows and ~120 cache rows. The redesign adds a
product dimension, two state tables and a partial unique index. Nothing may be
rewritten, dropped or re-keyed, because the Bluesky reader and the quality audit
both consume the old rows.

Run:  .venv\\Scripts\\python.exe -m pytest tests\\test_briefing_storage.py -v
"""
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT))

import models  # noqa: E402


@pytest.fixture
def legacy_db(tmp_path, monkeypatch):
    """A users.db exactly as it exists before the redesign."""
    path = tmp_path / "users.db"
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT UNIQUE NOT NULL,
          display_name TEXT NOT NULL, password_hash TEXT NOT NULL,
          is_approved INTEGER DEFAULT 0, is_admin INTEGER DEFAULT 0, created_at TEXT);
        CREATE TABLE briefing_cache (cache_key TEXT PRIMARY KEY, briefing TEXT NOT NULL,
          article_count INTEGER, generated_at TEXT, sources_json TEXT, meta_json TEXT);
        CREATE TABLE briefing_threads (cache_key TEXT PRIMARY KEY, threads_json TEXT,
          updated_at TEXT);
        CREATE TABLE briefing_history (id INTEGER PRIMARY KEY AUTOINCREMENT,
          cache_key TEXT NOT NULL, view_id TEXT NOT NULL, hours INTEGER NOT NULL,
          generated_at TEXT NOT NULL, briefing TEXT NOT NULL, article_count INTEGER,
          sources_json TEXT, meta_json TEXT, trigger TEXT NOT NULL DEFAULT 'visit');
        CREATE INDEX ix_bh_view_time ON briefing_history (view_id, hours, generated_at DESC);
        INSERT INTO briefing_cache (cache_key, briefing, article_count, generated_at, sources_json, meta_json)
          VALUES ('_all:3', 'old cached text', 5, '2026-11-20 10:00:00', '[]', '{}');
        INSERT INTO briefing_history (cache_key, view_id, hours, generated_at, briefing,
          article_count, sources_json, meta_json, trigger)
          VALUES ('_all:3', '_all', 3, '2026-11-20 10:00:00', 'old history text',
                  5, '[]', '{}', 'prewarm');
        INSERT INTO briefing_threads (cache_key, threads_json, updated_at)
          VALUES ('_all:3', '[]', '2026-11-20 10:00:00');
    """)
    con.commit()
    con.close()

    def connect():
        c = sqlite3.connect(path)
        c.row_factory = sqlite3.Row
        return c

    monkeypatch.setattr(models, "get_user_db", connect)
    models.init_user_db()
    return path


def test_legacy_rows_are_untouched_and_default_to_the_window_product(legacy_db):
    con = sqlite3.connect(legacy_db)
    con.row_factory = sqlite3.Row
    cache = con.execute("SELECT * FROM briefing_cache WHERE cache_key='_all:3'").fetchone()
    hist = con.execute("SELECT * FROM briefing_history WHERE id=1").fetchone()
    con.close()

    assert cache["briefing"] == "old cached text"
    assert cache["product"] == "window" and cache["recap_date"] is None
    assert hist["briefing"] == "old history text"
    assert hist["product"] == "window" and hist["recap_date"] is None
    assert hist["hours"] == 3


def test_new_state_tables_and_indexes_exist(legacy_db):
    con = sqlite3.connect(legacy_db)
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    indexes = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    con.close()

    assert {"briefing_now_state", "daily_recap_state"} <= tables
    assert "ux_bh_daily" in indexes
    assert "ix_bh_product_time" in indexes
    assert "ix_daily_state_date" in indexes


def test_one_canonical_daily_row_per_view_and_date(legacy_db):
    con = sqlite3.connect(legacy_db)
    con.execute("INSERT INTO briefing_history (cache_key, view_id, hours, generated_at, briefing, "
                "article_count, sources_json, meta_json, trigger, product, recap_date) "
                "VALUES ('daily:_all:2026-11-20','_all',0,'2026-11-21 01:40:00','one',3,'[]','{}',"
                "'prewarm','daily','2026-11-20')")
    con.commit()
    with pytest.raises(sqlite3.IntegrityError):
        con.execute("INSERT INTO briefing_history (cache_key, view_id, hours, generated_at, briefing, "
                    "article_count, sources_json, meta_json, trigger, product, recap_date) "
                    "VALUES ('daily:_all:2026-11-20','_all',0,'2026-11-21 01:41:00','two',3,'[]','{}',"
                    "'prewarm','daily','2026-11-20')")
        con.commit()
    con.close()


def test_migration_is_idempotent(legacy_db):
    models.init_user_db()
    con = sqlite3.connect(legacy_db)
    assert con.execute("SELECT count(*) FROM briefing_history").fetchone()[0] == 1
    con.close()
