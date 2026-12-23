"""Public RSS uses the dashboard feed engine with isolated article fixtures."""
import os
import sys
import tempfile
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

os.environ.setdefault("GDELT_DATA_DIR", tempfile.mkdtemp())
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))

import app  # noqa: E402
import articles  # noqa: E402
from routes import api_feed, pages  # noqa: E402


@pytest.fixture
def feeds(monkeypatch):
    calls = []

    def events(db, view, cutoff, en_only):
        calls.append((view or {}).get("id"))
        cards = [
            {"title": "A & B <today>\x01", "url": "https://example.test/a?b=1&c=2",
             "timestamp": "2026-12-01T12:34:56", "description": "One & two <three>"},
            {"title": "Another story", "url": "https://example.test/b"},
        ]
        if view:
            cards = cards[:1] if view["id"] == "ai-regulation" else []
        return articles.compute_importance(cards)

    monkeypatch.setattr(articles, "_window_events", events)
    monkeypatch.setattr(api_feed, "_feed_cache", {})
    monkeypatch.setattr(api_feed, "get_db", lambda: articles.duckdb.connect(":memory:"))
    monkeypatch.setattr(pages, "_ssr_feed", lambda *args: None)
    monkeypatch.setattr(pages, "_now_html", lambda *args: (None, None))
    monkeypatch.setattr(app.app, "extensions", dict(app.app.extensions))
    app.app.extensions.pop("rss_cache", None)
    return app.app.test_client(), calls


def test_rss_global_topic_discovery_and_cache(feeds):
    client, calls = feeds
    for path, count in [("/rss.xml", 2), ("/rss/ai-regulation.xml", 1)]:
        response = client.get(path)
        assert response.status_code == 200
        assert response.mimetype == "application/rss+xml"
        root = ET.fromstring(response.data)
        assert root.attrib["version"] == "2.0"
        items = root.findall("./channel/item")
        assert len(items) == count
        assert items[0].findtext("title") == "A & B <today>"
        assert items[0].findtext("link") == "https://example.test/a?b=1&c=2"
        assert items[0].findtext("pubDate") == "Tue, 01 Dec 2026 12:34:56 GMT"
        assert items[0].findtext("description") == "One &amp; two &lt;three&gt;"
        assert response.cache_control.max_age == 300
        api_feed._feed_cache.clear()
        assert client.get(path, headers={"If-None-Match": response.headers["ETag"]}).status_code == 304
    assert calls == [None, "ai-regulation"]
    head = client.get("/?view=ai-regulation").text.split("</head>")[0]
    assert head.count('rel="alternate" type="application/rss+xml"') == 2
    assert 'href="/rss.xml"' in head and 'href="/rss/ai-regulation.xml"' in head


def test_empty_feed_and_unknown_topic(feeds):
    client, calls = feeds
    for path in ("/rss/custom-123.xml", "/rss/unknown.xml"):
        assert client.get(path).status_code == 404
    empty = client.get("/rss/ai-general.xml")
    assert empty.status_code == 200
    assert not ET.fromstring(empty.data).findall("./channel/item")
    assert calls == ["ai-general"]


def test_busy_feed_is_not_cached_as_empty(feeds, monkeypatch):
    client, _ = feeds
    monkeypatch.setattr(api_feed, "get_db", lambda: None)
    assert client.get("/rss.xml").status_code == 503
    assert not app.app.extensions.get("rss_cache")
