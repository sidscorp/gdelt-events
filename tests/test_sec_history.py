"""Render the Research page against synthetic SEC filings."""
import re
import sys
from html import unescape
from pathlib import Path

import pytest
from flask import Flask

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT))

from pipeline import sec_schema  # noqa: E402
from routes import sec_analysis  # noqa: E402


@pytest.fixture
def client(tmp_path, monkeypatch):
    from routes import api_feed

    monkeypatch.setattr(api_feed, "get_db", lambda: None)
    monkeypatch.setattr(api_feed, "_feed_cache", {})
    con = sec_schema.connect(tmp_path)
    sec_schema.create(con)
    for cik, ticker, sic in [(1, "BANK", "6021"), (2, "BIZ", "7370")]:
        sec_schema.upsert_profile(con, cik, ticker, sic, None, None, None, [ticker], "2026-07-01")
        sec_schema.upsert_snapshots(con, cik, [
            dict(period_end="2026-06-30", fp="Q2", fy=2026, form="10-Q",
                 net_income=0, total_assets=2_000_000_000, stockholders_equity=300_000_000,
                 revenue=5000, operating_income=0, shares_outstanding=12500),
            dict(period_end="2026-03-31", fp="Q1", fy=2026, form="10-Q",
                 net_income=125, eps_basic=0.25, gross_profit=1000),
        ])
    con.execute("INSERT INTO derived (cik, period_end, fp) SELECT cik, period_end, fp FROM snapshots")
    con.execute("UPDATE derived SET return_on_equity=0, return_on_assets=0 WHERE cik=1 AND fp='Q2'")
    con.commit()
    con.close()
    monkeypatch.setattr(sec_analysis, "SEC_DB", sec_schema.db_path(tmp_path))
    app = Flask(__name__, template_folder=str(ROOT / "dashboard/templates"))
    app.testing = True
    app.register_blueprint(sec_analysis.bp)
    return app.test_client()


def history(client, ticker):
    response = client.get("/sec-analysis", query_string={"ticker": ticker, "mode": "research"})
    assert response.status_code == 200
    table = response.get_data(as_text=True).split("<h2>History</h2>")[1].split("</table>")[0]
    headings = re.findall(r"<th\b[^>]*>(.*?)</th>", unescape(table))
    rows = re.findall(r"<tr>(.*?)</tr>", table, re.S)
    cells = [re.findall(r"<td\b[^>]*>(.*?)</td>", row) for row in rows[1:]]
    assert [row[0].split("<")[0] for row in cells] == ["Q2 2026", "Q1 2026"]
    return headings, cells[0][1:], cells[1][1:]


def test_bank_history_uses_returns_and_balance_sheet_metrics(client):
    headings, latest, prior = history(client, "BANK")
    assert headings == ["Period", "Net income", "EPS (basic)", "Return on equity",
                        "Return on assets", "Total assets", "Stockholders' equity"]
    assert latest == ["$0", "—", "0.00%", "0.00%", "$2.00B", "$300.0M"]
    assert prior == ["$125", "$0.25", "—", "—", "—", "—"]


def test_operating_history_keeps_earlier_metrics_missing_from_latest(client):
    headings, latest, prior = history(client, "BIZ")
    assert headings == ["Period", "Revenue", "Gross profit", "Operating income",
                        "Net income", "EPS (basic)", "Shares outstanding"]
    assert latest == ["$5,000", "—", "$0", "$0", "—", "12,500"]
    assert prior == ["—", "$1,000", "—", "$125", "$0.25", "—"]


@pytest.fixture
def coverage(client, monkeypatch):
    import duckdb
    import articles
    from routes import api_feed

    def connect():
        db = duckdb.connect(":memory:")
        db.execute("""CREATE TABLE gal_recent (url VARCHAR, crawled_at BIGINT, domain VARCHAR,
                      outlet_name VARCHAR, title VARCHAR, image VARCHAR, description VARCHAR,
                      language VARCHAR)""")
        for slug, ts, title in [
            ("recent", 20261222120000, "Northstar Labs opens a new office"),
            ("old", 20260901120000, "Northstar Labs signs agreement"),
            ("other", 20261222130000, "Unrelated markets coverage"),
        ]:
            db.execute("INSERT INTO gal_recent VALUES (?, ?, 'news.test', NULL, ?, NULL, NULL, 'en')",
                       ["https://news.test/" + slug, ts, title])
        return db

    with sec_schema.connect(sec_analysis.SEC_DB.parent) as db:
        db.execute("UPDATE companies SET name='Northstar Labs, Inc.' WHERE ticker='BIZ'")
    monkeypatch.setattr(api_feed, "_feed_cache", {})
    monkeypatch.setattr(api_feed, "get_db", connect)
    monkeypatch.setattr(articles, "_gal_recent_exists", True)
    monkeypatch.setattr(articles, "_hours_cutoff", lambda h: 20261216000000 if h == 168 else None)
    return client


@pytest.mark.parametrize("mode", ["overview", "research"])
def test_recent_news_for_ticker(coverage, mode):
    html = coverage.get(f"/sec-analysis?ticker=BIZ&mode={mode}").text
    assert "Recent news" in html and "last 7 days" in html
    assert "Northstar Labs opens a new office" in html
    assert 'href="https://news.test/recent"' in html
    assert "signs agreement" not in html and "Unrelated markets" not in html


def test_empty_recent_news(coverage):
    assert "No recent articles matched" in coverage.get("/sec-analysis?ticker=BANK").text


def test_news_query_in_synthetic_context(coverage):
    with coverage.application.test_request_context("/sec-analysis"):
        assert [a["title"] for a in sec_analysis._news_for("Northstar Labs")] == [
            "Northstar Labs opens a new office"]


def test_synthetic_phase_without_request_hooks(coverage):
    from webutil import _phase

    with coverage.application.test_request_context("/api/articles"):
        assert _phase("query", lambda: 123) == 123


def test_busy_feed_preserves_financials(client):
    html = client.get("/sec-analysis?ticker=BIZ").text
    assert "Latest figures" in html
    assert "Recent coverage is temporarily unavailable" in html


@pytest.mark.parametrize("warm_public_feed", [True, False])
def test_unusable_matches_do_not_hide_linked_headlines(coverage, monkeypatch, warm_public_feed):
    from flask import g
    from routes import api_feed

    connect = api_feed.get_db

    def with_unusable_matches():
        db = connect()
        # More than the engine's two-page fetch buffer, all newer than the valid stories.
        for i in range(12):
            url, title = [
                ("https://news.test/missing", None),
                ("https://news.test/blank", "   "),
                ("file:///news", "Unlinkable"),
                ("https:///path", "Missing host"),
            ][i % 4]
            db.execute("""INSERT INTO gal_recent VALUES (?, ?, 'news.test', NULL, ?, NULL,
                          'Northstar Labs', 'en')""", [url + str(i), 20261222150000 + i, title])
        for i in range(5):
            db.execute("""INSERT INTO gal_recent VALUES (?, ?, 'news.test', NULL, ?, NULL,
                          'Northstar Labs', 'en')""",
                       [f"https://news.test/story{i}", 20261222110000 + i, f"Earlier story {i}"])
        return db

    monkeypatch.setattr(api_feed, "get_db", with_unusable_matches)

    def check_public_feed():
        params = dict(q="Northstar Labs", hours=168, order="date", rollup=0, per_page=5)
        with coverage.application.test_request_context("/api/articles", query_string=params):
            g._req_phases = {}
            data = api_feed.api_articles().get_json()
            assert data["total"] == 18
            assert data["articles"][0]["title"] == "Missing host"

    if warm_public_feed:
        check_public_feed()
    with coverage.application.test_request_context("/sec-analysis"):
        news = sec_analysis._news_for("Northstar Labs")
    assert [a["title"] for a in news] == [
        "Northstar Labs opens a new office", "Earlier story 4", "Earlier story 3",
        "Earlier story 2", "Earlier story 1",
    ]
    check_public_feed()
