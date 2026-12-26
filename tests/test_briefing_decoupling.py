"""Feed and Now are independent: changing the feed window must not touch the
briefing.

Case 6 of the redesign acceptance list. Two layers are pinned:

  * the server: /api/now ignores the `hours` parameter entirely and a GET never
    generates; the briefing payload is byte-identical for hours=3 and hours=24;
  * the client: the shipped snapshot-key builders keep different identities for
    the feed (view×hours) and Now (view×product), the feed fetch does not fetch
    a briefing, and the briefing request carries no hours.

Run:  .venv\\Scripts\\python.exe -m pytest tests\\test_briefing_decoupling.py -v
"""
import json
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from flask import Flask

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT))

import models  # noqa: E402
from routes import api_briefing as route  # noqa: E402

NODE = shutil.which("node")
DASH_JS = (ROOT / "dashboard" / "static" / "js" / "dashboard.js").read_text(encoding="utf-8")
MD_JS = (ROOT / "dashboard" / "static" / "js" / "markdown.js").read_text(encoding="utf-8")
INDEX_HTML = (ROOT / "dashboard" / "templates" / "index.html").read_text(encoding="utf-8")
DAILY_JS = DASH_JS.split("const _dailyRecapCache", 1)[1].split(
    "// --- Transparency:", 1)[0]


@pytest.fixture
def users_db(tmp_path, monkeypatch):
    path = tmp_path / "users.db"

    def connect():
        con = sqlite3.connect(path)
        con.row_factory = sqlite3.Row
        return con

    con = connect()
    con.executescript("""
        CREATE TABLE briefing_cache (cache_key TEXT PRIMARY KEY, briefing TEXT,
          article_count INTEGER, generated_at TEXT, sources_json TEXT, meta_json TEXT,
          product TEXT NOT NULL DEFAULT 'window', recap_date TEXT);
        CREATE TABLE briefing_now_state (view_id TEXT PRIMARY KEY,
          last_attempt_at TEXT, last_attempt_outcome TEXT, last_attempt_trigger TEXT,
          last_attempt_detail TEXT, last_success_at TEXT,
          consecutive_failures INTEGER NOT NULL DEFAULT 0,
          attempt_count INTEGER NOT NULL DEFAULT 0,
          failure_count INTEGER NOT NULL DEFAULT 0);
    """)
    con.execute(
        "INSERT INTO briefing_cache (cache_key, briefing, article_count, generated_at, "
        "sources_json, meta_json, product) VALUES (?,?,?,?,?,?, 'now')",
        ("now:europe", "## Europe — Now\n\n### Newly discovered\n- A story [1]",
         1, "2026-11-24 17:30:00",
         json.dumps([{"n": 1, "link": "https://x.test/1", "title": "A story"}]),
         json.dumps({"product": "now", "baseline_generated_at": "2026-11-24 14:30:00",
                     "delta_mode": "since", "delta_comprehensive": True,
                     "quiet": False, "counts": {"new": 1, "material": 0, "continuing": 0}})))
    con.commit()
    con.close()
    monkeypatch.setattr(models, "get_user_db", connect)
    route._regen_in_flight.clear()
    return path


@pytest.fixture
def client(users_db):
    app = Flask(__name__)
    app.config.update(TESTING=True)
    app.register_blueprint(route.bp)
    yield app.test_client()
    route._regen_in_flight.clear()


def test_hours_does_not_change_the_now_payload(users_db, client, monkeypatch):
    monkeypatch.setattr(route, "_generate_now",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("a GET must not generate")))
    three = client.get("/api/now?view=europe&hours=3")
    day = client.get("/api/now?view=europe&hours=24")
    week = client.get("/api/now?view=europe&hours=168")

    assert three.status_code == 200
    assert three.json == day.json == week.json
    assert three.json["product"] == "now"
    assert three.json["briefing"].startswith("## Europe — Now")
    assert three.json["baseline_generated_at"] == "2026-11-24 14:30:00"
    assert three.json["delta_mode"] == "since"


def test_a_get_never_generates_even_on_a_cache_miss(users_db, client, monkeypatch):
    monkeypatch.setattr(route, "_generate_now",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("a GET must not generate")))
    response = client.get("/api/now?view=asia&hours=24")
    assert response.status_code == 503
    assert response.json["error"].startswith("No Now briefing yet")


def test_client_snapshot_keys_separate_feed_from_now(users_db):
    if not NODE:
        pytest.skip("node is required to evaluate the shipped snapshot-key builders")
    proc = subprocess.run(
        [NODE, str(ROOT / "tests" / "js" / "snapshot_keys.mjs"), "{}"],
        capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    keys = json.loads(proc.stdout)
    assert keys["feed"] != keys["feed24"], "feed snapshots must be hours-specific"
    assert keys["feed"].startswith("snap2:feed:europe|3|")
    assert keys["feed24"].startswith("snap2:feed:europe|24|")
    assert keys["now"] == "snap2:now:europe"
    assert "|" not in keys["now"], "the Now key must not carry a time window"


def test_feed_fetch_does_not_fetch_a_briefing():
    fetch_articles = DASH_JS.split("async function fetchArticles()", 1)[1].split(
        "\nfunction ", 1)[0]
    assert "fetchBriefing" not in fetch_articles, (
        "fetchArticles must not fetch the briefing; it is view-scoped, not "
        "window-scoped")
    assert "saveFeedSnapshot" in fetch_articles
    assert "saveNowSnapshot" not in fetch_articles


def test_briefing_request_carries_no_time_window():
    fetch_briefing = MD_JS.split("async function fetchBriefing()", 1)[1].split(
        "\nasync function ", 1)[0]
    assert "/api/now?" in fetch_briefing
    assert "params.set('hours'" not in fetch_briefing
    assert "params.set(\"hours\"" not in fetch_briefing
    assert "|now`" in fetch_briefing


def test_feedsnapshot_is_not_stored_under_the_briefing_key():
    assert "_feedSnapKey" in DASH_JS and "_nowSnapKey" in DASH_JS
    now_fn = DASH_JS.split('function _nowSnapKey(view)', 1)[1].split('\n}', 1)[0]
    assert "SNAP_PREFIX" in now_fn and "now:${" in now_fn
    assert "hours" not in now_fn
    # The old combined key wrote briefing HTML into the feed snapshot; that
    # string must be gone or stale views could paint a briefing.
    assert "briefing: (document.getElementById('briefingText')" not in DASH_JS


def test_now_coverage_disclosure_includes_latest_member_links():
    coverage = DASH_JS.split("function setBriefingCoverage", 1)[1].split(
        "(function initSourceDisclosure", 1)[0]
    assert "s.latest_coverage" in coverage
    assert "coverage-latest" in coverage
    assert "Latest coverage" in coverage
    assert "esc(m.url)" in coverage
    assert "m.description" not in coverage, "the disclosure is a bounded headline list"


def test_latest_and_daily_recap_are_accessible_inline_read_only_tabs():
    from jinja2 import Environment, FileSystemLoader
    env = Environment(loader=FileSystemLoader(str(ROOT / "dashboard" / "templates")))
    rendered = env.get_template("index.html").render(
        page_title="World news — GDELT Monitor",
        meta_desc="",
        canonical="https://gdeltmonitor.com/",
        og_image="",
        ssr_view="",
        ssr_view_name=None,
        ssr_tab="latest",
        ssr_briefing="<p>Now</p>",
        ssr_briefing_key="|now",
        ssr_briefing_generated_at="",
        ssr_daily_date="",
        radar_views=[""],
        ssr_hours=24,
        ssr_groups=[],
        ssr_articles=None,
        ssr_total=0,
        ssr_snap_key=None,
        clock_zones={},
        clock_zone="UTC",
        ssr_clock_utc="",
        ssr_clock_iso="",
        request=type("Req", (), {"args": {}})(),
    )
    for button, panel, selected in [
        ("latestTab", "briefingPanel", True),
        ("dailyRecapTab", "dailyRecapPanel", False),
    ]:
        control = re.search(rf'<button[^>]+id="{button}"[^>]*>', rendered).group()
        assert 'role="tab"' in control
        assert f'aria-selected="{str(selected).lower()}"' in control
        assert f'aria-controls="{panel}"' in control
        content = re.search(rf'<section id="{panel}"[^>]*>', rendered).group()
        assert 'role="tabpanel"' in content
        assert f'aria-labelledby="{button}"' in content
        assert ("hidden" in content) is not selected
    assert INDEX_HTML.index('id="briefingPanel"') < INDEX_HTML.index(
        'id="dailyRecapPanel"') < INDEX_HTML.index('id="sourceArticles"') < INDEX_HTML.index(
        'id="searchInput"')
    assert "Open full page" in INDEX_HTML and "Archive" in INDEX_HTML
    assert '<noscript><p class="daily-recap-noscript">' in INDEX_HTML

    assert "/api/daily_archive?limit=1" in DAILY_JS
    assert "/api/daily?" in DAILY_JS
    assert "renderMd(data.briefing)" in DAILY_JS
    assert "linkifyCitations" in DAILY_JS
    assert "_dailyLocalDateTime" in DAILY_JS and "timeZoneName: 'short'" in DAILY_JS
    assert "new Map()" in DAILY_JS, "loaded recaps are cached per view"
    assert "method: 'POST'" not in DAILY_JS and 'method: "POST"' not in DAILY_JS
    assert "initBriefingTabs()" in DASH_JS


def test_daily_recap_closes_on_view_switch_and_has_no_modal_overlay():
    switch = DASH_JS.split("function selectTopic(view)", 1)[1].split("\n}", 1)[0]
    assert "resetDailyRecap()" in switch
    assert "dailyRecapModal" not in DASH_JS + INDEX_HTML
    assert "aria-modal" not in DAILY_JS
    assert "pill-modal" not in DAILY_JS
    assert "document.body.style.overflow" not in DAILY_JS


def test_feed_time_controls_do_not_touch_now_or_daily():
    time_controls = DASH_JS.split(
        "document.getElementById('timePills').addEventListener('click'", 1)[1].split(
        "// Hover-prefetch", 1)[0]
    assert "fetchArticles()" in time_controls
    assert "fetchBriefing" not in time_controls
    assert "DailyRecap" not in time_controls and "dailyRecap" not in time_controls
    fetch_articles = DASH_JS.split("async function fetchArticles()", 1)[1].split(
        "\nfunction ", 1)[0]
    assert "dailyRecap" not in fetch_articles and "/api/daily" not in fetch_articles


def test_daily_tab_behavior_in_the_shipped_javascript():
    if not NODE:
        pytest.skip("node is required to exercise the shipped Daily tab")
    proc = subprocess.run(
        [NODE, str(ROOT / "tests" / "js" / "daily_tabs.mjs")],
        capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    result = json.loads(proc.stdout)
    assert result["requests"] == 2, "revisiting a cached recap must not refetch"
    assert result["local_zone"] == "EST"
    assert result["view_switch_cleared"] is True


def test_now_sse_serves_the_cached_text_once_and_ignores_hours(users_db, client, monkeypatch):
    monkeypatch.setattr(route, "_generate_now",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("a GET must not generate")))
    response = client.get("/api/now?view=europe&hours=3&stream=1")
    assert response.status_code == 200
    events = [json.loads(line[6:]) for line in response.text.splitlines()
              if line.startswith("data: ")]
    assert sum("text" in e for e in events) == 1
    assert events[-1]["done"] is True
    assert events[-1]["product"] == "now"
    assert "hours" not in events[-1], "the Now payload must not expose a time window"
