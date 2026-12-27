"""Daily Recap contracts: explicit UTC boundaries, one canonical record, reads
that never generate, and no contamination of Now continuity.

Run:  .venv\\Scripts\\python.exe -m pytest tests\\test_daily_recap.py -v
"""
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

import pytest
from flask import Flask

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT))

import briefing  # noqa: E402
import models  # noqa: E402
from routes import api_briefing as route  # noqa: E402
from routes import pages  # noqa: E402

COMPLETED = "2026-11-20"
TOKEN = "test-worker-token"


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
        CREATE TABLE briefing_history (id INTEGER PRIMARY KEY AUTOINCREMENT,
          cache_key TEXT NOT NULL, view_id TEXT NOT NULL, hours INTEGER NOT NULL,
          generated_at TEXT NOT NULL, briefing TEXT NOT NULL, article_count INTEGER,
          sources_json TEXT, meta_json TEXT, trigger TEXT NOT NULL DEFAULT 'visit',
          product TEXT NOT NULL DEFAULT 'window', recap_date TEXT);
        CREATE TABLE briefing_threads (view_id TEXT PRIMARY KEY, threads_json TEXT,
          updated_at TEXT);
        CREATE TABLE briefing_now_state (view_id TEXT PRIMARY KEY,
          last_attempt_at TEXT, last_attempt_outcome TEXT, last_attempt_trigger TEXT,
          last_attempt_detail TEXT, last_success_at TEXT,
          consecutive_failures INTEGER NOT NULL DEFAULT 0,
          attempt_count INTEGER NOT NULL DEFAULT 0,
          failure_count INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE briefing_attempt_state (view_id TEXT NOT NULL, hours INTEGER NOT NULL,
          cache_key TEXT, last_attempt_at TEXT, last_attempt_outcome TEXT,
          last_attempt_trigger TEXT, last_attempt_detail TEXT, last_success_at TEXT,
          consecutive_failures INTEGER NOT NULL DEFAULT 0,
          attempt_count INTEGER NOT NULL DEFAULT 0,
          failure_count INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY (view_id, hours));
        CREATE TABLE daily_recap_state (view_id TEXT NOT NULL, recap_date TEXT NOT NULL,
          state TEXT NOT NULL DEFAULT 'pending', cache_key TEXT NOT NULL,
          claimed_at TEXT, completed_at TEXT, last_attempt_at TEXT,
          last_attempt_outcome TEXT, last_attempt_detail TEXT,
          attempts INTEGER NOT NULL DEFAULT 0,
          consecutive_failures INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY (view_id, recap_date));
        CREATE UNIQUE INDEX ux_bh_daily ON briefing_history(view_id, recap_date)
          WHERE product = 'daily';
    """)
    con.commit()
    con.close()
    monkeypatch.setattr(models, "get_user_db", connect)
    monkeypatch.setenv("GDELT_BRIEFING_WORKER_TOKEN", TOKEN)
    route._regen_in_flight.clear()
    return path


@pytest.fixture
def client(users_db):
    app = Flask(__name__, template_folder=str(ROOT / "dashboard" / "templates"),
                static_folder=str(ROOT / "dashboard" / "static"))
    app.config.update(TESTING=True)
    app.register_blueprint(route.bp)
    app.register_blueprint(pages.bp)
    yield app.test_client()
    route._regen_in_flight.clear()


def seed_daily(path, view="_all", date=COMPLETED, text="## Global News — Daily Recap, 2026-11-20\n\nA day."):
    key = f"daily:{view}:{date}"
    con = sqlite3.connect(path)
    con.execute(
        "INSERT INTO briefing_cache (cache_key, briefing, article_count, generated_at, "
        "sources_json, meta_json, product, recap_date) VALUES (?,?,?,?,?,?, 'daily', ?)",
        (key, text, 3, "2026-11-21 01:40:00", json.dumps([{"n": 1, "link": "https://x.test"}]), "{}", date))
    con.execute(
        "INSERT INTO daily_recap_state (view_id, recap_date, state, cache_key, completed_at) "
        "VALUES (?, ?, 'ready', ?, '2026-11-21 01:40:00')", (view, date, key))
    con.commit()
    con.close()
    return key


# ---------------------------------------------------------------------------
# 9. The requested completed UTC day's boundaries, not "24h before generation"
# ---------------------------------------------------------------------------

class _FakeCon:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


def test_daily_uses_the_closed_utc_day_not_a_rolling_24h(monkeypatch):
    captured = {}

    def fake_window_events(con, view, cutoff, en_only=True, end=None):
        captured.update(cutoff=cutoff, end=end, view=view)
        return []

    import articles
    monkeypatch.setattr(articles, "_window_events", fake_window_events)
    monkeypatch.setattr(briefing, "get_db", lambda: _FakeCon())

    briefing._fetch_daily_events("europe", COMPLETED)

    assert captured["cutoff"] == 20261120000000
    assert captured["end"] == 20261120235959
    assert captured["view"]["id"] == "europe"


def test_a_day_that_has_not_completed_is_refused():
    today = datetime.utcnow().strftime("%Y-%m-%d")
    with pytest.raises(ValueError):
        briefing.daily_bounds(today)
    with pytest.raises(ValueError):
        briefing.daily_bounds("2026-13-01")
    assert briefing.daily_bounds(COMPLETED)[0] == 20261120000000


# ---------------------------------------------------------------------------
# 7. Daily must not touch Now's cache, baseline, attempt state or threads
# ---------------------------------------------------------------------------

def test_daily_generation_does_not_alter_now_continuity(users_db, client, monkeypatch):
    con = sqlite3.connect(users_db)
    con.execute("INSERT INTO briefing_cache (cache_key, briefing, article_count, generated_at, "
                "sources_json, meta_json, product) VALUES "
                "('now:_all', 'NOW TEXT', 2, '2026-11-24 17:00:00', '[]', '{}', 'now')")
    con.execute("INSERT INTO briefing_now_state (view_id, last_attempt_at, last_attempt_outcome, "
                "last_success_at) VALUES ('_all', '2026-11-24 17:00:00', 'ok', '2026-11-24 17:00:00')")
    con.execute("INSERT INTO briefing_threads (view_id, threads_json, updated_at) "
                "VALUES ('_all', '[{\"title\":\"Tracked\"}]', '2026-11-24 16:00:00')")
    con.commit()
    con.close()

    events = [
        {"n": 1, "title": "Day story one", "description": "", "outlet": "Reuters",
         "n_sources": 2, "link": "https://x.test/1"},
        {"n": 2, "title": "Day story two", "description": "", "outlet": "AP",
         "n_sources": 1, "link": "https://x.test/2"},
    ]
    monkeypatch.setattr(route, "_fetch_daily_events",
                        lambda view_id, date: (events, "Global News", ""))
    monkeypatch.setattr(route, "_select_events",
                        lambda *a, **k: (events, [{"n": 1, "verdict": "chosen", "reason": "x"}]))
    monkeypatch.setattr(route, "_generate_briefing",
                        lambda *a, **k: "## Global News — Daily Recap, 2026-11-20\n\nA day. [1]")
    monkeypatch.setattr(route, "update_threads_async",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("threads touched")))

    before_now = briefing.previous_now("")
    response = client.post(f"/api/daily?view=&date={COMPLETED}&prewarm=1",
                           headers={"X-GDELT-Briefing-Token": TOKEN})
    assert response.status_code == 200 and response.json["canonical"] is True

    after_now = briefing.previous_now("")
    assert after_now["briefing"] == before_now["briefing"]
    assert after_now["generated_at"] == before_now["generated_at"]

    con = sqlite3.connect(users_db)
    con.row_factory = sqlite3.Row
    assert dict(con.execute("SELECT * FROM briefing_now_state").fetchone())["last_success_at"] == "2026-11-24 17:00:00"
    threads = con.execute("SELECT threads_json FROM briefing_threads WHERE view_id='_all'").fetchone()
    assert json.loads(threads["threads_json"])[0]["title"] == "Tracked"
    assert con.execute("SELECT count(*) FROM briefing_history WHERE product='now'").fetchone()[0] == 0
    hist = con.execute("SELECT * FROM briefing_history WHERE product='daily'").fetchone()
    assert hist["recap_date"] == COMPLETED and hist["hours"] == 0
    con.close()


# ---------------------------------------------------------------------------
# 10. Archive visits: no generation, same canonical recap
# ---------------------------------------------------------------------------

def test_reader_sees_model_name_without_the_gateway_route(users_db, client):
    key = seed_daily(users_db)
    with sqlite3.connect(users_db) as con:
        con.execute("UPDATE briefing_cache SET meta_json=? WHERE cache_key=?",
                    (json.dumps({"model": "gateway/models/example-writer"}), key))
    html = client.get(f"/daily/{COMPLETED}").get_data(as_text=True)
    assert "example-writer" in html and "gateway/models" not in html
    assert client.get(f"/api/daily?date={COMPLETED}").json["meta"]["model"] == "gateway/models/example-writer"


def test_archive_visits_never_generate_and_return_the_same_recap(users_db, client, monkeypatch):
    seed_daily(users_db)

    def no_generation(*a, **k):
        raise AssertionError("an archive visit must never generate")

    monkeypatch.setattr(route, "_generate_daily", no_generation)

    first = client.get(f"/api/daily?view=&date={COMPLETED}")
    second = client.get(f"/api/daily?view=&date={COMPLETED}")
    assert first.status_code == 200 == second.status_code
    assert first.json == second.json
    assert first.json["briefing"].startswith("## Global News — Daily Recap")
    assert first.json["utc_start"] == 20261120000000
    assert first.json["utc_end"] == 20261120235959
    assert len(first.json["next_prewarm_at"]) == 19  # YYYY-MM-DD HH:MM:SS UTC stamp

    page1 = client.get(f"/daily/{COMPLETED}")
    page2 = client.get(f"/daily/{COMPLETED}")
    assert page1.status_code == 200 == page2.status_code
    assert page1.data == page2.data
    assert f"<title>Daily Recap · {COMPLETED} — GDELT Monitor</title>" in page1.get_data(as_text=True)
    assert b'data-utc="2026-11-21 01:40:00"' in page1.data
    assert b"dashClockTz" in page1.data and b"'America/New_York'" in page1.data
    assert b"day: 'numeric'" in page1.data and b"timeZoneName: 'short'" in page1.data

    archive = client.get("/api/daily_archive")
    assert archive.status_code == 200
    assert archive.json["recaps"][0]["recap_date"] == COMPLETED

    missing = client.get(f"/api/daily?view=&date=2026-11-19")
    assert missing.status_code == 404


# ---------------------------------------------------------------------------
# 11. Duplicate scheduled runs cannot create competing canonical recaps
# ---------------------------------------------------------------------------

def test_daily_claim_is_single_worker(users_db):
    key = briefing.daily_cache_key("", COMPLETED)
    assert briefing.claim_daily_generation("", COMPLETED, key) == "claimed"
    assert briefing.claim_daily_generation("", COMPLETED, key) == "busy"
    briefing.finish_daily_generation("", COMPLETED, "ok")
    assert briefing.claim_daily_generation("", COMPLETED, key) == "ready"


def test_storage_rejects_a_second_daily_history_row(users_db):
    key = briefing.daily_cache_key("", COMPLETED)
    now = "2026-11-21 01:40:00"
    briefing.record_briefing_history(key, "_all", 0, "first", "[]", 1, "{}", now,
                                     product="daily", recap_date=COMPLETED)
    with pytest.raises(sqlite3.IntegrityError):
        con = sqlite3.connect(users_db)
        con.execute("INSERT INTO briefing_history (cache_key, view_id, hours, generated_at, "
                    "briefing, article_count, sources_json, meta_json, trigger, product, recap_date) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (key, "_all", 0, now, "second", 1, "[]", "{}", "prewarm", "daily", COMPLETED))
        con.commit()


def test_a_repeat_scheduled_run_reads_instead_of_writing(users_db, client, monkeypatch):
    seed_daily(users_db)

    def no_generation(*a, **k):
        raise AssertionError("a ready day must not be regenerated")

    monkeypatch.setattr(route, "_generate_daily", no_generation)
    response = client.post(f"/api/daily?view=&date={COMPLETED}&prewarm=1",
                           headers={"X-GDELT-Briefing-Token": TOKEN})
    assert response.status_code == 200
    assert response.json["last_attempt_outcome"] == "skipped_existing"
    assert response.json["briefing"].startswith("## Global News — Daily Recap")


def test_daily_refuses_regeneration_and_requires_a_completed_day(users_db, client):
    seed_daily(users_db)
    r = client.post(f"/api/daily?view=&date={COMPLETED}&refresh=1",
                    headers={"X-GDELT-Briefing-Token": TOKEN})
    assert r.status_code == 400
    r = client.post(f"/api/daily?view=&date={datetime.utcnow():%Y-%m-%d}&prewarm=1",
                    headers={"X-GDELT-Briefing-Token": TOKEN})
    assert r.status_code == 400
    r = client.post(f"/api/daily?date={COMPLETED}&prewarm=1")
    assert r.status_code == 403


# ---------------------------------------------------------------------------
# 4. A ready claim must re-read the cache before deciding anything is missing
# ---------------------------------------------------------------------------

def test_ready_claim_rereads_cache_and_never_fails_a_healthy_state(users_db, client, monkeypatch):
    """Request B read an empty cache, then A wrote the recap and marked ready.

    B's claim returns ready; deciding on B's earlier empty snapshot used to flip
    the canonical state to failed. The fresh read must win.
    """
    key = f"daily:_all:{COMPLETED}"
    con = sqlite3.connect(users_db)
    con.execute("INSERT INTO daily_recap_state (view_id, recap_date, state, cache_key) "
                "VALUES ('_all', ?, 'ready', ?)", (COMPLETED, key))
    con.commit()
    con.close()

    calls = {"n": 0}
    body = ("## Global News — Daily Recap, 2026-11-20\n\n"
            "The canonical body written by the other worker [1].")
    def fake_read(cache_key):
        calls["n"] += 1
        if calls["n"] == 1:
            return None                    # B's stale pre-claim read
        return (body, 4, "2026-11-21 01:40:00", [], {})

    monkeypatch.setattr(route, "read_briefing_cache", fake_read)
    monkeypatch.setattr(route, "_generate_daily",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("a ready day must not regenerate")))

    response = client.post(f"/api/daily?view=&date={COMPLETED}&prewarm=1",
                           headers={"X-GDELT-Briefing-Token": TOKEN})

    assert response.status_code == 200
    assert response.json["last_attempt_outcome"] == "skipped_existing"
    assert response.json["briefing"] == body
    assert calls["n"] >= 2, "the ready branch must re-read the cache"
    assert briefing.get_daily_state("", COMPLETED)["state"] == "ready"


# ---------------------------------------------------------------------------
# 6. The all-view archive paginates by dates and links every recap shown
# ---------------------------------------------------------------------------

def test_topic_only_date_links_to_the_topic_recap(users_db, client):
    seed_daily(users_db, view="europe", date=COMPLETED,
               text="## Europe — Daily Recap, 2026-11-20\n\nA day.")
    page = client.get("/daily").get_data(as_text=True)
    assert 'href="/daily/%s?view=europe"' % COMPLETED in page
    assert 'href="/daily/%s"' % COMPLETED not in page, (
        "a topic-only date must not link to a global recap that does not exist")


def test_global_filter_skips_newer_topic_only_dates(users_db, client):
    seed_daily(users_db, view="europe", date=COMPLETED)
    assert client.get("/api/daily_archive?limit=1&view=").json["recaps"] == []
    # A state record without its saved briefing cannot serve a recap either.
    orphan = seed_daily(users_db, view="_all", date=COMPLETED)
    with sqlite3.connect(users_db) as con:
        con.execute("DELETE FROM briefing_cache WHERE cache_key=?", (orphan,))
    seed_daily(users_db, view="_all", date="2026-11-19")
    seed_daily(users_db, view="asia", date="2026-11-19")
    seed_daily(users_db, view="_all", date="2026-11-18")

    every = client.get("/api/daily_archive?limit=1").json
    assert every["recaps"][0]["view"] == "europe"
    latest = client.get("/api/daily_archive?limit=1&view=").json
    assert latest["view"] == ""
    assert latest["next_before"] == "2026-11-19"
    assert [(r["view"], r["recap_date"]) for r in latest["recaps"]] == [("", "2026-11-19")]
    assert client.get("/api/daily?date=2026-11-19").status_code == 200
    older = client.get("/api/daily_archive?limit=1&view=&before=2026-11-19").json
    assert older["recaps"][0]["recap_date"] == "2026-11-18"
    html = client.get("/daily?view=").get_data(as_text=True)
    assert "<title>Recap archive · Global News" in html
    assert html.count('class="recap-view-link"') == 2
    assert 'href="/daily/2026-11-19"' in html
    assert 'href="/daily/2026-11-20?view=europe"' not in html


def test_twenty_views_on_one_date_is_one_archive_date(users_db, client):
    from pipeline.prewarm_briefings import CURATED_VIEWS
    views = ["_all"] + [v for v in CURATED_VIEWS if v]
    assert len(views) == 20, "global + 19 curated topic views"
    day = "2026-11-20"
    for vid in views:
        seed_daily(users_db, view=vid, date=day,
                   text=f"## {vid} — Daily Recap, 2026-11-20\n\nA day.")
    seed_daily(users_db, view="_all", date="2026-11-19",
               text="## Global News — Daily Recap, 2026-11-19\n\nOlder.")

    api = client.get("/api/daily_archive?limit=1").json
    assert api["dates"] == 1
    assert api["total"] == 20
    assert api["has_more"] is True
    assert api["next_before"] == day
    assert {r["view"] for r in api["recaps"]} == {"" if v == "_all" else v for v in views}
    assert all(
        r["href"] == f'/daily/{day}' if not r["view"] else r["href"].endswith(f"?view={r['view']}")
        for r in api["recaps"])

    page = client.get(f"/daily?before={day}").get_data(as_text=True)
    assert f'href="/daily/2026-11-19"' in page   # older date is reachable
    assert page.count('class="recap-view-link"') == 1

    page = client.get("/daily").get_data(as_text=True)
    # 20 recaps on 2026-11-20 plus the global recap on 2026-11-19.
    assert page.count('class="recap-view-link"') == 21
    # Default page (90 dates) shows both dates; the API covers date pagination.
    assert page.count("2026-11-19") >= 1


def _days(page):
    """The archive's date rows, newest first."""
    return page.split('<ol class="recap-days">')[1].split("</ol>")[0].split("<time ")[1:]


def test_day_without_a_global_recap_offers_only_named_topic_links(users_db, client):
    for view in ("europe", "asia"):
        seed_daily(users_db, view=view, date="2026-11-20")
    seed_daily(users_db, view="_all", date="2026-11-19")
    seed_daily(users_db, view="europe", date="2026-11-19")
    newest, older = _days(client.get("/daily").get_data(as_text=True))

    assert newest.startswith('datetime="2026-11-20">Friday, November 20, 2026</time>')
    assert 'href="/daily/2026-11-20"' not in newest
    assert "Global News" not in newest and "Europe" in newest and "Asia" in newest
    assert "<details open>" in newest and "2 topic recaps" in newest
    assert "<details>" in older and "1 topic recap<" in older
    # The global recap is visible without opening anything.
    assert older.index('href="/daily/2026-11-19"') < older.index("<details>")
    assert older.count('class="recap-view-link"') == 2


def test_archive_selector_separates_all_topics_from_global(users_db, client):
    _seed_three_views(users_db)

    every = client.get("/daily").get_data(as_text=True)
    assert "<option selected disabled>Choose a topic</option>" in every
    assert '<option value="">Global</option>' in every
    assert "<details open>" in every

    only_global = client.get("/daily?view=").get_data(as_text=True)
    assert '<option value="" selected>Global</option>' in only_global
    assert "Choose a topic" not in only_global and "<details" not in only_global
    assert only_global.count('class="recap-view-link"') == 1

    europe = client.get("/daily?view=europe").get_data(as_text=True)
    assert '<option value="europe" selected>Europe</option>' in europe
    assert "<details" not in europe and europe.count('class="recap-view-link"') == 1


def test_recap_page_does_not_repeat_the_masthead_title(users_db, client):
    seed_daily(users_db, text=f"## Global News — Daily Recap, {COMPLETED}\n\n### New\n\nA day.")
    page = client.get(f"/daily/{COMPLETED}").get_data(as_text=True)
    body = page.split('<div class="recap-body">')[1].split('<div class="recap-foot">')[0]
    assert "Daily Recap" not in body
    assert "New</h4>" in body and "A day." in body


# ---------------------------------------------------------------------------
# Per-view archive: the row fetch must honor the same view predicate as dates
# ---------------------------------------------------------------------------

def _seed_three_views(path):
    for view in ("_all", "europe", "asia"):
        seed_daily(path, view=view, date=COMPLETED,
                   text=f"## {view} — Daily Recap, 2026-11-20\n\nA day.")


def test_daily_archive_page_helper_filters_rows_by_view(users_db):
    _seed_three_views(users_db)

    europe = briefing.daily_archive_page("europe", 90)
    assert [r["view_id"] for r in europe["rows"]] == ["europe"]
    assert europe["dates"] == [COMPLETED]

    every = briefing.daily_archive_page(None, 90)
    assert sorted(r["view_id"] for r in every["rows"]) == ["_all", "asia", "europe"]
    assert every["dates"] == [COMPLETED]


def test_per_view_archive_html_returns_only_that_view(users_db, client):
    _seed_three_views(users_db)

    page = client.get("/daily?view=europe").get_data(as_text=True)
    assert "<title>Recap archive · Europe — GDELT Monitor</title>" in page
    detail = client.get(f"/daily/{COMPLETED}?view=europe").get_data(as_text=True)
    assert f"<title>Daily Recap · Europe · {COMPLETED} — GDELT Monitor</title>" in detail
    assert f"/daily/{COMPLETED}?view=europe" in page
    assert f"/daily/{COMPLETED}?view=asia" not in page
    assert f'href="/daily/{COMPLETED}"' not in page

    everyone = client.get("/daily").get_data(as_text=True)
    assert f"/daily/{COMPLETED}?view=europe" in everyone
    assert f"/daily/{COMPLETED}?view=asia" in everyone
    assert f'href="/daily/{COMPLETED}"' in everyone


def test_per_view_archive_api_returns_only_that_view(users_db, client):
    _seed_three_views(users_db)

    europe = client.get("/api/daily_archive?view=europe").json
    assert {r["view"] for r in europe["recaps"]} == {"europe"}
    assert europe["dates"] == 1

    every = client.get("/api/daily_archive").json
    assert {r["view"] for r in every["recaps"]} == {"", "europe", "asia"}
    assert every["dates"] == 1


def test_fulltext_daily_does_not_use_ranked_fallback(monkeypatch):
    monkeypatch.setenv("GDELT_BRIEFING_FULLTEXT", "1")
    events = [{"n": n, "link": f"/event/{n}", "title": "Story"} for n in (1, 2)]
    monkeypatch.setattr(route, "_fetch_daily_events", lambda *a: (events, "Global News", ""))
    monkeypatch.setattr(briefing, "_chat", lambda *a, **k: ("[]", {}))
    monkeypatch.setattr(briefing, "_trace_generation", lambda *a: None)
    monkeypatch.setattr(route, "_generate_briefing", lambda *a, **kw: pytest.fail("writer called"))
    with pytest.raises(briefing.BriefingGenerationError) as error:
        route._generate_daily("", COMPLETED)
    assert "editor selected nothing" in error.value.detail


def test_daily_fulltext_uses_only_selected_in_day_reports(users_db, client, monkeypatch):
    import duckdb
    from test_fulltext_fetch import page

    monkeypatch.setenv("GDELT_BRIEFING_FULLTEXT", "1")
    events = [{"title": f"Story {n}", "link": f"/event/{n}", "url": f"https://paper.test/{n}",
               "cluster_id": str(n)} for n in (1, 2)]
    monkeypatch.setattr(route, "_fetch_daily_events", lambda *a: (events, "Global News", ""))
    monkeypatch.setattr(briefing, "_chat", lambda *a, **kw: ('[{"n":2,"verdict":"chosen"}]', {}))
    monkeypatch.setattr(briefing, "_trace_generation", lambda *a: None)
    db = duckdb.connect(":memory:")
    db.execute("""CREATE TABLE cluster_members AS SELECT * FROM (VALUES
        ('1', 'https://unused.test/', 20261120120000),
        ('2', 'https://late.test/', 20261121000000),
        ('2', 'https://second.test/', 20261120235959)
    ) AS t(cluster_id, article_url, added_at)""")
    monkeypatch.setattr(briefing, "get_db", lambda: db)
    pages = {"https://paper.test/2": page("article"), "https://second.test/": page("second")}
    monkeypatch.setattr(route.fulltext_fetch, "_bounded_download", lambda url, **kw: pages[url])
    prompts = []

    def write(selected, *args, prompt):
        assert [e["n"] for e in selected] == [2]
        prompts.append(prompt)
        return "Rail service resumed. [2]\n## Daily\nThe bridge will reopen Monday. [2] Invented. [1]"

    monkeypatch.setattr(route, "_generate_briefing", write)
    monkeypatch.setattr(route, "_chat", lambda *a, **kw: ('{"2":"2.1.1"}', {}))
    response = client.post(f"/api/daily?date={COMPLETED}&prewarm=1",
                           headers={"X-GDELT-Briefing-Token": TOKEN})
    assert response.status_code == 200, response.json
    with sqlite3.connect(users_db) as con:
        for table in ("briefing_cache", "briefing_history"):
            meta = json.loads(con.execute(f"SELECT meta_json FROM {table}").fetchone()[0])
            assert meta["entailment"]["removed_sentences"] == 2
            assert "Rail service resumed" not in response.json["briefing"]
            assert "Invented" in meta["entailment"]["pre_gate"]
            assert "Invented" not in response.json["briefing"]
            assert "Oak Street" in response.json["sources"][1]["passages"][0]["text"]
            assert meta["prompt"] == prompts[0]
            assert "Oak Street" in meta["prompt"] and "Mill Creek" in meta["prompt"]
            assert [b["url"] for b in meta["fulltext"]["2"]["bodies"]] == list(pages)
    public = client.get(f"/api/briefing_meta?product=daily&date={COMPLETED}")
    assert public.json["meta"]["fulltext"]["2"] == {"status": "ok", "usable": 2}
    assert "prompt" not in public.json["meta"]
    assert b"Oak Street" not in public.data and b"Mill Creek" not in public.data


def test_fulltext_daily_db_busy_has_a_recorded_outcome(monkeypatch):
    monkeypatch.setattr(briefing, "get_db", lambda: None)
    with pytest.raises(briefing.BriefingGenerationError) as error:
        briefing._daily_fulltext([{"n": 1, "cluster_id": "1"}], COMPLETED)
    assert error.value.code == "db_busy"
