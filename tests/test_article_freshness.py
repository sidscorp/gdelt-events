"""Page-level publication dates close the recycled-one-source gap.

GDELT crawl/published timestamps can both say "now" for a 2024 article on a
scraper site. The briefing freshness check is bounded, cached and rejects
private targets. No network is used here: parsing and evaluation are injected.
"""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))

import article_freshness as freshness  # noqa: E402

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)


def test_real_digby_article_metadata_reveals_2024_publication():
    html = """
    <html><head>
    <meta property="article:published_time" content="2024-04-05T23:31:36+00:00" />
    <script type="application/ld+json">
    {"@type":"NewsArticle","datePublished":"2024-04-06T01:31:36+02:00"}
    </script></head><body>Biden examines Baltimore bridge collapse</body></html>
    """
    parsed = freshness.published_date_from_html(html)
    assert parsed == datetime(2024, 4, 5, 23, 31, 36, tzinfo=timezone.utc)


def test_jsonld_and_reordered_meta_are_supported():
    html = """
    <meta content="2026-11-24T08:30:00Z" property="datePublished">
    <script>{"datePublished": "2026-11-24T09:30:00+01:00"}</script>
    """
    assert freshness.published_date_from_html(html) == datetime(
        2026, 11, 24, 8, 30, tzinfo=timezone.utc)


def test_stale_and_unverifiable_results_are_cached(monkeypatch):
    freshness.clear_source_freshness_cache()
    calls = []

    def stale_fetch(url, **kwargs):
        calls.append(url)
        return datetime(2024, 4, 5, 23, 31, 36, tzinfo=timezone.utc), "ok"

    stale = freshness.evaluate_source_freshness(
        "https://www.digbycourier.ca/bridge/", now=NOW, fetch=stale_fetch)
    assert stale["fresh"] is False and stale["reason"] == "stale_publication"
    again = freshness.evaluate_source_freshness(
        "https://www.digbycourier.ca/bridge/", now=NOW, fetch=stale_fetch)
    assert again == stale
    assert calls == ["https://www.digbycourier.ca/bridge/"]

    missing = freshness.evaluate_source_freshness(
        "https://example.test/no-date", now=NOW,
        fetch=lambda *a, **k: (None, "no_publication_date"))
    assert missing["fresh"] is False and missing["reason"] == "no_publication_date"


def test_fresh_page_within_window_is_accepted(monkeypatch):
    freshness.clear_source_freshness_cache()
    result = freshness.evaluate_source_freshness(
        "https://example.test/current", now=NOW,
        fetch=lambda *a, **k: (NOW - timedelta(days=2), "ok"))
    assert result["fresh"] is True and result["reason"] == "current"


def test_private_host_is_rejected_without_network(monkeypatch):
    monkeypatch.setattr(
        freshness.socket, "getaddrinfo",
        lambda *a, **k: [(2, 1, 6, "", ("127.0.0.1", 0))])
    date, reason = freshness.fetch_publication_date("http://localhost.test/x")
    assert date is None and "non_public" in reason




def test_the_public_fetch_still_returns_a_pair_when_a_date_is_found(monkeypatch):
    published = datetime(2026, 1, 2, tzinfo=timezone.utc)
    monkeypatch.setattr(freshness, "_fetch_page", lambda url, timeout: (published, "ok", "An opening."))
    assert freshness.fetch_publication_date("https://p.test/a") == (published, "ok")
