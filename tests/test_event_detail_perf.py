"""Offline tests for /event/<cluster_id> performance optimizations (#104)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import duckdb
import pytest
from flask import Flask

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT))

import db  # noqa: E402
import event_context as ec  # noqa: E402
import reader_store  # noqa: E402
from pipeline import reader_publication as rp  # noqa: E402
from pipeline.build_gal_recent import GAL_RECENT_SCHEMA  # noqa: E402
from pipeline.cluster_schema import create_cluster_tables  # noqa: E402
from pipeline.schema import create_tables  # noqa: E402
from routes import pages  # noqa: E402

CID = "c0000000000000b"
COLS = ("url, crawled_at, published_at, domain, outlet_name, outlet_logo, outlet_twitter, "
        "title, image, description, language, author")


class _RecordingCon:
    def __init__(self, real):
        self._real = real
        self.queries: list[str] = []

    def execute(self, sql, *args, **kwargs):
        self.queries.append(sql)
        return self._real.execute(sql, *args, **kwargs)

    def close(self):
        return self._real.close()

    def __getattr__(self, name):
        return getattr(self._real, name)


def _make_source(path: Path) -> Path:
    with duckdb.connect(str(path)) as con:
        create_tables(con)
        create_cluster_tables(con)
        con.execute(GAL_RECENT_SCHEMA)
        u1, t1 = "https://paper.test/one", 20261228120000
        u2, t2 = "https://paper.test/two", 20261229120000
        for table in ("gal", "gal_recent"):
            con.execute(
                f"INSERT INTO {table} ({COLS}) VALUES (?, ?, ?, 'paper.test', 'Paper', NULL, NULL, "
                "'Story one', NULL, 'DB description one.', 'en', NULL)",
                [u1, t1, t1],
            )
            con.execute(
                f"INSERT INTO {table} ({COLS}) VALUES (?, ?, ?, 'paper.test', 'Paper', NULL, NULL, "
                "'Story two', NULL, 'DB description two.', 'en', NULL)",
                [u2, t2, t2],
            )
        con.execute("INSERT INTO article_tags VALUES (?, 'gal', 'us', 'keyword', 'x', ?)", [u1, t1])
        con.execute("INSERT INTO fda_match_cache (article_id, source_type, crawled_at) VALUES (?, 'gal', ?)", [u1, t1])
        members = [
            {"url": u1, "title": "Story one", "crawled_at": t1, "desc": "Embedded   desc   one."},
            {"url": u2, "title": "Story two", "crawled_at": t2, "desc": "Embedded desc two."},
        ]
        con.execute(
            "INSERT INTO clusters (cluster_id, rep_url, title, size, first_seen, latest_seen, members_json) "
            "VALUES (?, ?, 'Harbour story', 2, ?, ?, ?)",
            [CID, u1, t1, t2, json.dumps(members)],
        )
        con.execute(
            "INSERT INTO cluster_members VALUES (?, ?, 1, ?), (?, ?, 1, ?)",
            [u1, CID, t1, u2, CID, t2],
        )
        con.execute(
            'INSERT INTO gkg ("GKGRECORDID", "V1DATE", "V2SOURCECOMMONNAME", "V2ENHANCEDPERSONS") '
            "VALUES ('g1', 20261229120000, 'paper.test', 'Ada Lovelace,1')"
        )
    return path


def test_enrich_skips_gal_recent_when_members_have_desc(tmp_path):
    src = _make_source(tmp_path / "src.duckdb")
    with duckdb.connect(str(src), read_only=True) as raw:
        rec = _RecordingCon(raw)
        members = [
            {"url": "https://paper.test/one", "title": "Story one", "crawled_at": 20261228120000,
             "desc": "  Already   present.  "},
            {"url": "https://paper.test/two", "title": "Story two", "crawled_at": 20261229120000,
             "desc": ""},
        ]
        enriched, topics = ec.enrich_members_and_topics(rec, CID, members)
    assert enriched[0]["description"] == "Already present."
    assert not enriched[1].get("description")
    assert not any("gal_recent" in q for q in rec.queries)
    assert topics and topics[0]["id"] == "us"


def test_enrich_queries_gal_recent_with_day_bounds_only_for_missing_desc(tmp_path):
    src = _make_source(tmp_path / "src.duckdb")
    with duckdb.connect(str(src), read_only=True) as raw:
        rec = _RecordingCon(raw)
        members = [
            {"url": "https://paper.test/one", "title": "Story one", "crawled_at": 20261228120000,
             "desc": "Kept from snapshot"},
            {"url": "https://paper.test/two", "title": "Story two", "crawled_at": 20261229120000},
        ]
        enriched, _ = ec.enrich_members_and_topics(rec, CID, members)
    assert enriched[0]["description"] == "Kept from snapshot"
    assert enriched[1]["description"] == "DB description two."
    gal_qs = [q for q in rec.queries if "gal_recent" in q]
    assert len(gal_qs) == 1
    assert "crawled_at >=" in gal_qs[0] and "crawled_at <=" in gal_qs[0]


def test_event_pub_cache_hits_same_generation_and_invalidates_on_republish(tmp_path, monkeypatch):
    src = _make_source(tmp_path / "src.duckdb")
    root = tmp_path / "pub"
    rp.publish(src, root)

    monkeypatch.setenv("GDELT_READER_ROOT", str(root))
    monkeypatch.setattr(reader_store, "_path", lambda: tmp_path / "reader_cache.db")
    pages.clear_event_pub_cache()

    app = Flask(
        __name__,
        template_folder=str(ROOT / "dashboard" / "templates"),
        static_folder=str(ROOT / "dashboard" / "static"),
    )
    app.register_blueprint(pages.bp)
    client = app.test_client()

    opens = []
    real_get_db = pages.get_db

    def counting_get_db(*args, **kwargs):
        opens.append(1)
        return real_get_db(*args, **kwargs)

    monkeypatch.setattr(pages, "get_db", counting_get_db)

    r1 = client.get(f"/event/{CID}")
    assert r1.status_code == 200
    assert "Harbour story" in r1.get_data(as_text=True)
    assert len(opens) == 1

    # Second hit in same publication generation skips DuckDB entirely
    r2 = client.get(f"/event/{CID}")
    assert r2.status_code == 200
    assert "Harbour story" in r2.get_data(as_text=True)
    assert len(opens) == 1

    # Republishing with an updated title advances generation and invalidates cache immediately
    with duckdb.connect(str(src)) as con:
        con.execute("UPDATE clusters SET title = 'Updated harbour story' WHERE cluster_id = ?", [CID])
    rp.publish(src, root)

    r3 = client.get(f"/event/{CID}")
    assert r3.status_code == 200
    assert "Updated harbour story" in r3.get_data(as_text=True)
    assert len(opens) == 2

    pages.clear_event_pub_cache()
