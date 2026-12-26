"""Offline SSR contract tests — no network, no DuckDB, no warm cache.

`tests/test_ssr.py` is the live layer: it proves production serves a *warmed*
cache over HTTP. This file proves the server-side render itself, which CI can
gate without a running site: the article markup, the per-view title/canonical/
og:url tags, and the deliberate fall-back to the client shell for the shapes the
cache is never warmed for (`_ssr_feed`'s docstring, issue #6).

Both data hooks are injected, so nothing here depends on news volume, ingest
freshness or a populated database — those belong to the live layer.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

# dashboard/app.py opens the SQLite stores and creates log dirs at import time.
# Point it at a throwaway data dir first so the suite never touches real data.
_TMP_DATA = Path(tempfile.mkdtemp(prefix="gdelt-ssr-test-"))
os.environ.setdefault("GDELT_DATA_DIR", str(_TMP_DATA))

_DASH = Path(__file__).resolve().parent.parent / "dashboard"
sys.path.insert(0, str(_DASH))

import app as app_module          # noqa: E402
import routes.pages as pages      # noqa: E402
from views import VIEWS           # noqa: E402

CANON = "https://gdeltmonitor.com"


def _article(i: int) -> dict:
    return {
        "title": f"Server rendered story {i}",
        "url": f"https://example.test/story-{i}",
        "source": f"Outlet {i}",
        "time_ago": f"{i}h",
        "description": None,
        "image": None,
        "variant_count": 1,
        "event_url": None,
    }


def _feed(n: int = 3) -> dict:
    return {"articles": [_article(i) for i in range(1, n + 1)], "total": n}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(pages, "_now_html", lambda *a, **k: (None, None))
    app_module.app.config.update(TESTING=True)
    return app_module.app.test_client()


@pytest.fixture
def warm(monkeypatch):
    """Pretend the feed cache holds page 1 — the SSR hit path."""
    monkeypatch.setattr(pages, "_ssr_feed", lambda *a, **k: _feed(3))
    return pages


def test_home_renders_every_article_server_side(client, warm):
    html = client.get("/").get_data(as_text=True)
    assert html.count('<li class="article">') == 3
    assert "3 stories" in html
    for i in (1, 2, 3):
        assert f"Server rendered story {i}" in html
    # the client hydrates over this markup, so it must be flagged and keyed
    assert 'data-ssr="1"' in html
    assert "data-snap-key=" in html


@pytest.mark.parametrize("sort", ["oldest", "newest"])
def test_sort_link_skips_ranked_first_paint(client, warm, sort):
    html = client.get(f"/?sort={sort}").get_data(as_text=True)
    assert 'data-ssr="1"' not in html
    assert "Server rendered story" not in html


def test_home_meta_tags_for_shareability(client, warm):
    html = client.get("/").get_data(as_text=True)
    assert _title(html) == "World news — GDELT Monitor"
    assert 'property="og:title" content="World news — GDELT Monitor"' in html
    assert f'<link rel="canonical" href="{CANON}/"' in html
    assert f'property="og:url" content="{CANON}/"' in html
    assert "og:image" in html


def test_header_tab_and_installed_app_use_the_same_brand(client, warm):
    html = client.get("/").get_data(as_text=True)
    icon = '/static/favicon.svg?v=2'
    assert f'rel="icon" type="image/svg+xml" href="{icon}"' in html
    assert f'<img src="{icon}"' in html
    assert client.get(icon).mimetype == 'image/svg+xml'
    manifest_url = re.search(r'rel="manifest" href="([^"]+)"', html).group(1)
    manifest = client.get(manifest_url).get_json()
    assert manifest["short_name"] == manifest["name"] == "GDELT Monitor"
    assert f'name="theme-color" content="{manifest["theme_color"]}"' in html
    for item in manifest["icons"]:
        assert client.get(item["src"]).mimetype == 'image/png'


def test_offline_shell_caches_the_exact_dashboard_assets(client, warm):
    html = client.get("/").get_data(as_text=True)
    worker = (_DASH / "static/sw.js").read_text(encoding="utf-8")
    shell = worker.split("const SHELL = [", 1)[1].split("];", 1)[0]
    assets = re.findall(r'(?:src|href)="(/static/[^"]+)"', html)
    assert assets
    for url in assets:
        assert f"'{url}'" in shell


def test_offline_home_does_not_replay_a_topic_or_filter():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required to exercise the service worker")
    subprocess.run([node, str(Path(__file__).parent / "js" / "offline_home.mjs")],
                   check=True, timeout=20)


@pytest.mark.parametrize("view", [
    "", "semiconductors", "cyber-attacks", "oss-vulnerabilities",
    "public-health", "supply-chain-alerts", "europe", "ai-defense", "us",
])
def test_first_paint_enables_radar_pane_for_all_curated_views(client, warm, view):
    text = client.get(f"/?view={view}").get_data(as_text=True)
    marker = text.split('id="radarPilot"', 1)[1].split(">", 1)[0]
    assert "hidden" in marker  # graduated from pilot; no pilot banner shown
    tab = text.split('id="radarTab"', 1)[1].split(">", 1)[0]
    assert "hidden" not in tab
    assert ">Main Stories</button>" in text
    assert "Under the Radar" in text
    assert 'id="radarPanel"' in text
    assert 'id="radarTeaser"' in text
    assert 'id="dailyRecapTabDate"' in text


def test_radar_api_rejects_unknown_views(client, warm):
    assert client.get("/api/radar?view=nonexistent-topic").status_code == 404


def test_view_page_has_its_own_title_and_canonical(client, warm):
    view = VIEWS[0]
    home = client.get("/").get_data(as_text=True)
    html = client.get(f"/?view={view['id']}").get_data(as_text=True)

    assert view["name"] in html
    assert f'<link rel="canonical" href="{CANON}/?view={view["id"]}"' in html
    assert f'property="og:url" content="{CANON}/?view={view["id"]}"' in html
    assert html.count('<li class="article">') == 3
    # titles must differ, or every view shares one search/social identity
    assert _title(home) != _title(html)
    assert _title(html) == f"{view['name']} — GDELT Monitor"


def test_non_ssr_shapes_fall_back_to_the_client_shell(client, monkeypatch):
    """Anything the cache is not warmed for must not trigger a cache lookup."""
    def explode(*a, **k):
        raise AssertionError("_ssr_feed must not run for a non-SSR shape")

    monkeypatch.setattr(pages, "_ssr_feed", explode)
    monkeypatch.setattr(pages, "_now_html", lambda *a, **k: (None, None))

    html = client.get("/?en_only=0").get_data(as_text=True)
    assert '<li class="article">' not in html
    assert 'data-ssr="1"' not in html


def test_server_rendered_briefing_appears_in_first_paint(client, monkeypatch):
    monkeypatch.setattr(pages, "_ssr_feed", lambda *a, **k: _feed(1))
    monkeypatch.setattr(
        pages, "_now_html",
        lambda *a, **k: ("<p>Server rendered briefing body.</p>", "2026-11-14 12:00:00"),
    )
    html = client.get("/").get_data(as_text=True)
    assert "Server rendered briefing body." in html
    assert html.index('id="dailyRecapTab"') < html.index("Server rendered briefing body.") < html.index(
        'id="searchInput"') < html.index('id="topics"')
    # The first paint must belong to the Now product, not a window key.
    assert 'data-key="|now"' in html


def _title(html: str) -> str:
    start = html.find("<title>")
    end = html.find("</title>", start)
    return html[start + 7:end] if start >= 0 and end > start else ""


def test_previous_cycle_payload_covers_the_post_ingest_gap(client, monkeypatch):
    """New data is the real invalidator: the key carries data_version, so every
    ingest blanks the cache until warm_feed refills it. The first paint must not
    fall back to the client shell in that gap."""
    import json as _json
    import time as _time

    import articles

    articles._feed_cache.clear()
    with app_module.app.test_request_context(
        "/api/articles?hours=24&match_types=legal&en_only=1&page=1&per_page=50"
    ):
        previous_key = articles._feed_cache_key()
    articles._feed_cache[previous_key] = (
        _time.time() + articles._FEED_TTL_S,
        _json.dumps(_feed(2)).encode(),
    )

    monkeypatch.setattr(articles, "_data_version", lambda: "9999999999")
    html = client.get("/").get_data(as_text=True)
    assert html.count('<li class="article">') == 2
    assert 'data-ssr="1"' in html


def test_stale_payload_is_not_served_forever(client, monkeypatch):
    """The fallback is bounded to one ingest cycle, so a render cannot outlive
    the data it describes."""
    import json as _json
    import time as _time

    import articles

    articles._feed_cache.clear()
    with app_module.app.test_request_context(
        "/api/articles?hours=24&match_types=legal&en_only=1&page=1&per_page=50"
    ):
        previous_key = articles._feed_cache_key()
    too_old = _time.time() + articles._FEED_TTL_S - (pages._SSR_STALE_MAX_S + 300)
    articles._feed_cache[previous_key] = (too_old, _json.dumps(_feed(2)).encode())

    monkeypatch.setattr(articles, "_data_version", lambda: "9999999999")
    html = client.get("/").get_data(as_text=True)
    assert '<li class="article">' not in html


@pytest.mark.parametrize("hours,zone,labels", [
    (3, "Asia/Kolkata", ["2026-11-01 11:00 UTC+05:30", "2026-11-01 12:00 UTC+05:30"]),
    (24, "America/New_York", ["2026-11-01 01:00 UTC-04:00", "2026-11-01 01:00 UTC-05:00"]),
    (72, "America/Los_Angeles", ["2026-10-31"]),
    (168, "UTC", ["2026-11-01"]),
])
def test_local_feed_groups_agree_in_ssr_and_browser(client, monkeypatch, hours, zone, labels):
    import json
    import re
    import subprocess

    feed = _feed()
    for card, clock in zip(feed["articles"], ["05:40", "06:40", "05:50"]):
        card["timestamp"] = f"2026-11-01T{clock}:00"
    monkeypatch.setattr(pages, "_ssr_feed", lambda *args: feed)
    client.set_cookie("dashClockTz", zone)
    server = client.get(f"/?hours={hours}").get_data(as_text=True)
    js = (_DASH / "static/js/dashboard.js").read_text()
    script = js[js.index("function esc("):js.index("function renderPagination(")]
    script += "console.log(renderFeed(JSON.parse(process.argv[1]), process.argv[2], process.argv[3]))"
    browser = subprocess.check_output(
        ["node", "-e", script, json.dumps(feed["articles"]), str(hours), zone], text=True)
    for html in (server, browser):
        assert re.findall(r'<h3 class="feed-time">(.*?)</h3>', html) == labels
        assert html.count('<li class="article">') == 3
        assert 'class="article-time"' not in html
        assert re.findall(r'Server rendered story (\d)', html) == (
            ["1", "3", "2"] if len(labels) == 2 else ["1", "2", "3"])


def test_zone_change_regroups_visible_articles_offline():
    import subprocess

    js = (_DASH / "static/js/dashboard.js").read_text()
    script = js[js.index("function esc("):js.index("function renderPagination(")]
    script += """
      const assert = require('node:assert/strict');
      const state = {hours: '72', feedZone: 'UTC'};
      const rows = [0, 2, 1].map(i => ({
        dataset: {rank: String(i), timestamp: '2026-11-01T0' + i + ':00:00'},
        parentElement: {outerHTML: '<li>Story ' + i + '</li>'}
      }));
      const list = {dataset: {}, querySelectorAll: () => rows, querySelector: () => null};
      const select = {value: 'UTC', addEventListener: (_, callback) => select.change = callback};
      const document = {getElementById: id => id === 'clockTz' ? select : list};
      const localStorage = {getItem() {}, setItem() {}};
      function setInterval() {}
      function fetchArticles() { throw new Error('offline'); }
    """
    script += js[js.index("(function initClock"):js.index("// Source tabs removed", js.index("(function initClock"))]
    script += """
      select.value = 'America/Los_Angeles';
      select.change();
      assert.match(list.innerHTML, /2026-10-31/);
      assert.match(list.innerHTML, /Story 0.*Story 1.*Story 2/);
    """
    subprocess.run(["node", "-e", script], check=True)


def test_topic_sparkline_shell_and_shared_window(client, warm):
    html = client.get("/?view=ai-general&date_from=2026-12-01T08:15:00Z"
                      "&date_to=2026-12-02T08:14:59Z").get_data(as_text=True)
    assert 'id="topicSparkline"' in html
    assert "Articles/hour" in html
    assert 'id="selectedRegion"' in html
    assert "Server rendered story" not in html
    assert 'class="time-pill active"' not in html


def _tag_open(html: str, elem_id: str) -> str:
    m = re.search(rf'<[^>]+\bid="{re.escape(elem_id)}"[^>]*>', html)
    assert m, f"missing element #{elem_id}"
    return m.group(0)


def test_ssr_radar_tab_deep_link_and_home_isolation(client, warm, monkeypatch):
    monkeypatch.setattr(
        pages, "_now_html",
        lambda *a, **k: ("<p>Server rendered briefing body.</p>", "2026-12-26 11:00:00"),
    )
    # 1. Global Radar deep link renders Radar selected and Main Stories hidden
    radar_html = client.get("/?tab=radar").get_data(as_text=True)
    latest_tab = _tag_open(radar_html, "latestTab")
    radar_tab = _tag_open(radar_html, "radarTab")
    briefing_panel = _tag_open(radar_html, "briefingPanel")
    radar_panel = _tag_open(radar_html, "radarPanel")
    assert 'aria-selected="false"' in latest_tab
    assert 'tabindex="-1"' in latest_tab
    assert 'aria-selected="true"' in radar_tab
    assert 'tabindex="-1"' not in radar_tab
    assert " hidden" not in radar_tab
    assert " hidden" in briefing_panel
    assert " hidden" not in radar_panel
    assert _title(radar_html) == "Under the Radar — GDELT Monitor"
    assert f'<link rel="canonical" href="{CANON}/"' in radar_html

    # 2. Topic Radar deep link renders topic title + Radar selected
    ph_html = client.get("/?view=public-health&tab=radar").get_data(as_text=True)
    assert 'aria-selected="true"' in _tag_open(ph_html, "radarTab")
    assert " hidden" in _tag_open(ph_html, "briefingPanel")
    assert " hidden" not in _tag_open(ph_html, "radarPanel")
    assert _title(ph_html) == "Under the Radar · Public Health — GDELT Monitor"
    assert f'<link rel="canonical" href="{CANON}/?view=public-health"' in ph_html

    # 3. Ordinary `/` right afterward must still show Main Stories (no SSR cache bleed)
    home_html = client.get("/").get_data(as_text=True)
    assert 'aria-selected="true"' in _tag_open(home_html, "latestTab")
    assert 'tabindex="-1"' not in _tag_open(home_html, "latestTab")
    assert 'aria-selected="false"' in _tag_open(home_html, "radarTab")
    assert 'tabindex="-1"' in _tag_open(home_html, "radarTab")
    assert " hidden" not in _tag_open(home_html, "briefingPanel")
    assert " hidden" in _tag_open(home_html, "radarPanel")
    assert _title(home_html) == "World news — GDELT Monitor"


@pytest.mark.parametrize("url", [
    "/?tab=bogus",
    "/?view=custom-1&tab=radar",
    "/?view=nonexistent-topic&tab=radar",
])
def test_ssr_unsupported_or_invalid_radar_tab_falls_back_to_main_stories(client, warm, url):
    html = client.get(url).get_data(as_text=True)
    assert 'aria-selected="true"' in _tag_open(html, "latestTab")
    assert 'aria-selected="false"' in _tag_open(html, "radarTab")
    assert " hidden" not in _tag_open(html, "briefingPanel")
    assert " hidden" in _tag_open(html, "radarPanel")
