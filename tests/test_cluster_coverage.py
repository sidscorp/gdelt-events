"""Fixture equivalent of the live cluster golden query and card markup checks."""
import json
import subprocess
import sys
from pathlib import Path

import duckdb
import pytest
from flask import Flask, g, render_template

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT))

import articles  # noqa: E402
from pipeline.cluster_schema import create_cluster_tables  # noqa: E402

APP = Flask(__name__, template_folder=str(ROOT / "dashboard/templates"))


@pytest.fixture
def feed(monkeypatch):
    monkeypatch.setattr(articles, "_hours_cutoff", lambda hours: 20261223000000)
    monkeypatch.setattr(articles, "_has_gal_recent", lambda con: False)
    with duckdb.connect(":memory:") as db:
        create_cluster_tables(db)
        db.execute("""CREATE TABLE gal (url VARCHAR, crawled_at BIGINT, domain VARCHAR,
            outlet_name VARCHAR, title VARCHAR, image VARCHAR, description VARCHAR,
            language VARCHAR)""")
        members = []
        for i, host in enumerate(["www.Wire.test", "wire.test", "local.test", "solo.test"]):
            url = f"https://{host}/{i}"
            ts = 20261223120000 + i
            title = f"Test article number {i}"
            db.execute("INSERT INTO gal VALUES (?, ?, ?, 'Same brand', ?, NULL, NULL, 'en')",
                       [url, ts, host, title])
            if host == "solo.test":
                continue
            db.execute("INSERT INTO cluster_members VALUES (?, 'abc', 1, ?)", [url, ts])
            members.append({"url": url, "domain": host, "title": title, "crawled_at": ts})
        # Simulate the snapshot cap. The third URL exists only in cluster_members.
        db.execute("""INSERT INTO clusters
            (cluster_id, rep_url, title, size, first_seen, latest_seen, members_json)
            VALUES ('abc', ?, ?, 3, 20261223120000, 20261223120002, ?)""",
                   [members[0]["url"], members[0]["title"], json.dumps(members[:2])])
        yield db


def page(db, query=""):
    with APP.test_request_context("/api/articles?hours=24" + query):
        g._req_phases = {}
        return articles._api_articles_inner(db).get_json()["articles"]


@pytest.mark.parametrize("query", ["", "&order=date"])
def test_one_card_per_event_with_distinct_domains(feed, query):
    cards = page(feed, query)
    assert len(cards) == 2
    event, = [c for c in cards if c.get("cluster_id") == "abc"]
    assert event["size"] == event["variant_count"] == 3
    assert event["source_count"] == 2
    assert event["source_domains"] == ["local.test", "wire.test"]
    assert event["event_url"] == "/event/abc"
    if not query:
        assert event["n_sources"] == 3  # existing ranking input
    singleton, = [c for c in cards if "solo.test" in c["url"]]
    assert "source_domains" not in singleton and "event_url" not in singleton


def render_both(card):
    with APP.test_request_context("/"):
        server = render_template("index.html", ssr_articles=[card])
    js = (ROOT / "dashboard/static/js/dashboard.js").read_text(encoding="utf-8")
    render = js[js.index("function esc("):js.index("function renderPagination(")]
    script = render + "console.log(renderArticle(JSON.parse(process.argv[1])))"
    client = subprocess.check_output(["node", "-e", script, json.dumps(card)], text=True)
    return server, client


def test_inline_coverage_and_untouched_singleton(feed):
    cards = page(feed)
    for card in cards:
        for html in render_both(card):
            if "solo.test" in card["url"]:
                assert 'class="rollup"' not in html and "/event/abc" not in html
                continue
            coverage = html.split('class="rollup"', 1)[1]
            assert "<details" in coverage and "2 sources" in coverage
            assert 'href="/event/abc"' in coverage
            assert coverage.count("<li>wire.test</li>") == 1
            assert coverage.count("<li>local.test</li>") == 1


def test_multiple_articles_from_one_domain_still_expand(feed):
    feed.execute("DELETE FROM cluster_members WHERE article_url LIKE '%local.test%'")
    feed.execute("UPDATE clusters SET size=2")
    event, = [card for card in page(feed) if card.get("cluster_id")]
    assert event["source_count"] == 1
    for html in render_both(event):
        assert "1 source" in html and "1 sources" not in html
        assert "<li>wire.test</li>" in html


def test_snapshot_supplies_domains_on_older_install(feed):
    feed.execute("DROP TABLE cluster_members")
    event, = [card for card in page(feed) if card.get("cluster_id")]
    assert event["source_domains"] == ["wire.test"]
    for html in render_both(event):
        assert "At least 1 source" in html
