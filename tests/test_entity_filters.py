"""Offline regression tests for #33 (?org=, ?person=, ?location=, ?theme= filtering)."""
from __future__ import annotations

import sys
from pathlib import Path

import duckdb
from flask import Flask

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT))

import articles  # noqa: E402
from pipeline.build_gal_recent import GAL_RECENT_SCHEMA  # noqa: E402


def _make_db():
    con = duckdb.connect(":memory:")
    con.execute(GAL_RECENT_SCHEMA)
    rows = [
        ("https://a.test/1", 20261230120000, "Alphabet reports cloud growth", "Google parent Alphabet posted quarterly revenue."),
        ("https://a.test/2", 20261230120500, "President Biden visits Detroit", "Remarks on manufacturing in Michigan."),
        ("https://a.test/3", 20261230121000, "Paris transit workers plan strike", "Commuters across France brace for delays."),
        ("https://a.test/4", 20261230121500, "Unrelated local weather report", "Sunny skies expected all week."),
    ]
    for url, ts, title, desc in rows:
        con.execute(
            "INSERT INTO gal_recent (url, crawled_at, published_at, domain, outlet_name, "
            "title, description, language) VALUES (?, ?, ?, 'a.test', 'Paper', ?, ?, 'en')",
            [url, ts, ts, title, desc],
        )
    return con


def test_org_and_entity_filters_strictly_narrow_results(monkeypatch):
    app = Flask(__name__)
    con = _make_db()
    monkeypatch.setattr(articles, "_gal_recent_exists", True)
    monkeypatch.setattr(articles, "_hours_cutoff", lambda h: 20261229000000)

    def fetch(qs):
        with app.test_request_context(f"/api/articles?{qs}"):
            return articles._api_articles_inner(con).get_json()

    baseline = fetch("hours=24&order=date&rollup=0")
    assert baseline["total"] == 4

    org_hit = fetch("hours=24&org=Alphabet&rollup=0")
    assert org_hit["total"] == 1
    assert org_hit["articles"][0]["url"] == "https://a.test/1"

    # Legacy source=gkg&org=... must also narrow, never explode to full corpus
    gkg_org = fetch("source=gkg&hours=24&org=Alphabet&rollup=0")
    assert gkg_org["total"] == 1 and gkg_org["total"] < baseline["total"]

    # Non-matching org must return 0
    assert fetch("source=gkg&hours=24&org=xyzzy_nonexistent")["total"] == 0

    # Person and location filters narrow accurately too
    person_hit = fetch("hours=24&person=Biden&rollup=0")
    assert person_hit["total"] == 1 and person_hit["articles"][0]["url"] == "https://a.test/2"

    loc_hit = fetch("hours=24&location=Paris&rollup=0")
    assert loc_hit["total"] == 1 and loc_hit["articles"][0]["url"] == "https://a.test/3"
    con.close()
