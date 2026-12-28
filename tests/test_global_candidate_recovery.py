"""A failed Global candidate query is an error, not an empty window.

Synthetic connections and tasks only; no live app, database or model.
"""
import sys
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest
from flask import Flask

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "dashboard"))

import articles  # noqa: E402
import briefing  # noqa: E402
from pipeline import prewarm_briefings as pw  # noqa: E402
from routes import api_feed  # noqa: E402


class FakeCon:
    """Answers the cluster and GAL queries with rows or an exception."""

    def __init__(self, clusters=(), gal=()):
        self.results = {"clusters": clusters, "gal": gal}
        self.closed = False

    def execute(self, sql, params=None):
        result = self.results["clusters" if "FROM clusters" in sql else "gal"]
        if isinstance(result, Exception):
            raise result
        self.rows = list(result)
        return self

    def fetchall(self):
        return self.rows

    def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def synthetic_sources(monkeypatch):
    monkeypatch.setattr(articles, "_gal_table", lambda con, cutoff=None: "gal")
    monkeypatch.setattr(articles, "_cluster_ids", lambda con, urls: {})
    monkeypatch.setattr(articles, "_gal_row_to_article",
                        lambda row: {"url": row[0], "title": row[1], "sort_key": 1})


def locked():
    return duckdb.IOException("being used by another process")


ROW = ("https://example.test/a", "Synthetic story about a harbour")


def fetch_now(monkeypatch, con):
    monkeypatch.setattr(briefing, "get_db", lambda: con)
    return briefing._fetch_now_events("")


def test_failed_queries_are_event_query_failed(monkeypatch):
    con = FakeCon(clusters=locked(), gal=locked())
    with pytest.raises(briefing.BriefingGenerationError) as raised:
        fetch_now(monkeypatch, con)
    assert raised.value.args[0] == "event_query_failed"
    assert con.closed


@pytest.mark.parametrize("sources", [
    {"clusters": locked()},
    {"gal": locked()},
    {"clusters": duckdb.CatalogException("no clusters"), "gal": locked()},
])
def test_no_cards_and_one_failed_query_raises(sources):
    with pytest.raises(articles.GlobalCandidatesUnavailable) as raised:
        articles._global_window_events(FakeCon(**sources), 0)
    assert raised.value.__cause__ is sources["gal" if "gal" in sources else "clusters"]
    assert isinstance(raised.value.__cause__, duckdb.IOException)


@pytest.mark.parametrize("clusters", [(), duckdb.CatalogException("no clusters")])
def test_genuine_empty_window_stays_empty(monkeypatch, clusters):
    con = FakeCon(clusters=clusters)
    events, *_ = fetch_now(monkeypatch, con)
    assert events == []
    assert con.closed


def test_partial_pool_survives_a_failed_query():
    cards = articles._global_window_events(FakeCon(clusters=locked(), gal=[ROW]), 0)
    assert [card["url"] for card in cards] == [ROW[0]]


def test_importance_api_answers_503_without_caching(monkeypatch):
    app = Flask(__name__)
    app.register_blueprint(api_feed.bp)
    con = FakeCon(clusters=locked(), gal=locked())
    cache = {}
    monkeypatch.setattr(api_feed, "get_db", lambda: con)
    monkeypatch.setattr(api_feed, "_feed_cache", cache)
    monkeypatch.setattr(api_feed, "_feed_cache_key", lambda: "global")
    monkeypatch.setattr(api_feed, "_arm_statement_timeout", lambda con: lambda: None)
    monkeypatch.setattr(api_feed, "current_user", SimpleNamespace(is_authenticated=False))

    response = app.test_client().get("/api/articles?hours=24&order=importance")

    assert response.status_code == 503
    assert response.get_json() == {
        "error": "Global articles temporarily unavailable. Try again shortly.",
        "articles": [], "total": 0, "page": 1, "per_page": 50, "pages": 0}
    assert b"another process" not in response.data
    assert cache == {}
    assert con.closed


def run(monkeypatch, *results, **kwargs):
    """Run one product that returns ``results`` in turn, repeating the last."""
    monkeypatch.setattr(pw, "regen_cap", lambda: 1)
    calls = []

    def task():
        status, reason = results[min(len(calls), len(results) - 1)]
        calls.append(reason)
        return pw.Outcome("global", status, reason)

    report = pw.run_products([("global", task)], workers=1, stagger=0, busy_retry_wait=0,
                             log=lambda line: None, **kwargs)
    return report, len(calls)


DB_BUSY = ("fail", "db_busy")


def test_db_busy_gets_a_second_retry(monkeypatch):
    report, calls = run(monkeypatch, DB_BUSY, DB_BUSY, ("ok", ""))
    assert (calls, report.retried, report.outcomes["global"].status) == (3, 2, "ok")


@pytest.mark.parametrize("results,expected", [
    ([DB_BUSY], 3),
    ([("busy", "busy")], 2),
    ([("fail", "event_query_failed")], 2),
    ([DB_BUSY, ("busy", "busy")], 2),
    ([("fail", "provider")], 1),
    ([("fail", "insufficient_articles")], 1),
])
def test_attempts_are_capped(monkeypatch, results, expected):
    report, calls = run(monkeypatch, *results)
    assert (calls, report.retried) == (expected, expected - 1)


def test_zero_retries_is_honoured(monkeypatch):
    report, calls = run(monkeypatch, DB_BUSY, busy_retries=0)
    assert (calls, report.retried) == (1, 0)


def ordered(monkeypatch, *results, **kwargs):
    """Global Now ahead of another product on one worker; the order they were asked in."""
    monkeypatch.setattr(pw, "regen_cap", lambda: 1)
    order = []

    def task(key, replies):
        def fn():
            status, reason = replies[min(order.count(key), len(replies) - 1)]
            order.append(key)
            return pw.Outcome(key, status, reason)
        return key, fn

    report = pw.run_products([task("now:global", results), task("now:us", [("ok", "")])], workers=1,
                             stagger=0, busy_retry_wait=0, log=lambda line: None, **kwargs)
    return report, order


def test_global_now_is_asked_again_before_the_next_product(monkeypatch):
    report, order = ordered(monkeypatch, DB_BUSY, ("ok", ""))
    assert order == ["now:global", "now:global", "now:us"]
    assert (report.attempts, report.retried, report.outcomes["now:global"].status) == (3, 1, "ok")


@pytest.mark.parametrize("results,asked", [
    ([DB_BUSY], 3),
    ([DB_BUSY, DB_BUSY, ("ok", "")], 3),
    ([DB_BUSY, ("busy", "busy")], 2),
    ([DB_BUSY, ("fail", "event_query_failed")], 2),
    ([("busy", "busy"), DB_BUSY], 3),
    ([("fail", "event_query_failed"), DB_BUSY], 3),
    ([("busy", "busy")], 2),
    ([("fail", "event_query_failed")], 2),
    ([("fail", "provider")], 1),
])
def test_the_fast_retry_adds_no_attempts(monkeypatch, results, asked):
    report, order = ordered(monkeypatch, *results)
    assert order.count("now:global") == asked and order.count("now:us") == 1
    assert (report.attempts, report.retried) == (asked + 1, asked - 1)


def test_disabled_retries_disable_the_fast_one(monkeypatch):
    report, order = ordered(monkeypatch, DB_BUSY, busy_retries=0)
    assert order == ["now:global", "now:us"] and (report.attempts, report.retried) == (2, 0)
