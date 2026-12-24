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
        assert items[0].findtext("guid") == items[0].findtext("link")
        assert items[0].findtext("pubDate") == "Tue, 01 Dec 2026 12:34:56 GMT"
        assert items[0].findtext("description") == "One &amp; two &lt;three&gt;"
        assert response.cache_control.max_age == 300
        api_feed._feed_cache.clear()
        assert client.get(path, headers={"If-None-Match": response.headers["ETag"]}).status_code == 304
    assert calls == [None, "ai-regulation"]
    head = client.get("/?view=ai-regulation").text.split("</head>")[0]
    assert head.count('rel="alternate" type="application/rss+xml"') == 2
    assert 'href="/rss.xml"' in head and 'href="/rss/ai-regulation.xml"' in head
    assert 'id="topicRss"' in head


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


def test_cluster_guid_survives_a_change_of_representative():
    from routes.rss import _render

    with app.app.test_request_context("/rss.xml"):
        for url in ("https://local.test/first", "https://wire.test/update"):
            xml = _render(None, [{"cluster_id": "event-1", "url": url, "title": "News"}])
            item = ET.fromstring(xml).find("./channel/item")
            assert item.findtext("link") == url
            assert item.findtext("guid") == "https://gdeltmonitor.com/event/event-1"


def test_topic_discovery_follows_selection_and_history():
    import subprocess

    js = (Path(__file__).resolve().parents[1] / "dashboard/static/js/dashboard.js").read_text()
    script = """
      const assert = require('node:assert/strict');
      const state = {en_only: true, hours: '24'};
      const viewsById = {
        'ai-regulation': {id: 'ai-regulation', name: 'AI Regulation'},
        'ai-general': {id: 'ai-general', name: 'AI'},
        'custom-1': {id: 'custom-1', name: 'Private', custom: true},
      };
      let topic = null;
      const document = {
        head: {appendChild(link) { topic = link; }},
        createElement: () => ({remove() { topic = null; }}),
        getElementById: () => ({dataset: {}}),
        querySelector: selector => selector === 'head link#topicRss' ? topic : null,
        querySelectorAll: () => [],
      };
      const window = {addEventListener(name, callback) { this[name] = callback; }};
      let location = new URL('https://gdeltmonitor.com/');
      const history = {pushState(_, __, url) { location = url; }};
      const FILTER_INPUT_MAP = {}, TIME_LADDER = [24], debounceTimer = null;
      function readMatchTypes() {}
      function syncLanguageControls() {}
      function syncFeedMode() {}
      function hasMoreFilters() { return false; }
      function requiresDateOrder() { return false; }
      function resetDailyRecap() {}
      function renderMatchProfile() {}
      function fetchArticles() {}
    """
    script += js[js.index("function restoreFeedUrl("):js.index("// Render the match-profile")]
    script += """
      state.view = 'ai-regulation';
      updateUrl();
      assert.equal(topic.href, '/rss/ai-regulation.xml');
      assert.equal(topic.type, 'application/rss+xml');
      assert.equal(topic.rel, 'alternate');
      const first = location;
      state.view = 'ai-general';
      updateUrl();
      assert.equal(topic.href, '/rss/ai-general.xml');
      location = first;
      window.popstate();
      assert.equal(topic.href, '/rss/ai-regulation.xml');
      assert.match(topic.title, /AI Regulation/);
      state.view = 'custom-1';
      updateUrl();
      assert.equal(topic, null);
      state.view = 'ai-general';
      updateUrl();
      location = new URL('https://gdeltmonitor.com/');
      window.popstate();
      assert.equal(topic, null);
    """
    subprocess.run(["node", "-e", script], check=True)
