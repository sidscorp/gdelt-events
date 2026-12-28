"""Route-level contracts for the Now product (evidence-first pipeline).

The per-stage contract lives in tests/test_briefing_evidence.py and does not
need a database or a model. This file keeps the request-level invariants that
survived the 29 Nov redesign:

  * a briefing for one view never becomes another view's baseline or cache
  * a pipeline failure keeps the previous text and records the failure
  * the continuity baseline is refused when it is older than the window
  * candidates whose coverage went quiet before the window are not briefed

The previous version of this file pinned the retired sectioning editor
(quiet-state writer skipping, temporal gates, _normalize_now). Those behaviours
no longer exist, so their tests went with them rather than being left green
against dead code.
"""
import json
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from flask import Flask

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT))
from routes import api_briefing as route
import models


NOW = datetime.utcnow()
STAMP = lambda hours_ago: int((NOW - timedelta(hours=hours_ago)).strftime("%Y%m%d%H%M%S"))  # noqa: E731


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
    monkeypatch.setattr(route, "should_update_threads", lambda *a: False)
    # No test here reaches a model; the earlier-coverage editor recommends nothing.
    monkeypatch.setattr(route, "_evidence_chat", lambda *a, **k: ("[]", {}))
    route._regen_in_flight.clear()
    return path


@pytest.fixture
def client(users_db, monkeypatch, tmp_path):
    def offline(url):
        raise OSError("offline tests")

    # An FDA generation must not reach fda.gov or cache beside real data.
    monkeypatch.setattr(route.fda_notices, "_download", offline)
    monkeypatch.setattr(route.fda_notices, "DATA_DIR", tmp_path)
    app = Flask(__name__)
    app.config.update(TESTING=True)
    app.register_blueprint(route.bp)
    return app.test_client()


def event(n, hours_ago=1, sources=2, first_hours_ago=None):
    return {
        "n": n,
        "title": f"Story {n}",
        "description": "Something happened.",
        "outlet": "Wire",
        "n_sources": sources,
        "link": f"https://example.org/{n}",
        "first_seen": STAMP(first_hours_ago if first_hours_ago is not None else hours_ago),
        "latest_seen": STAMP(hours_ago),
        "cluster_id": f"c{n}",
        "new_coverage": [],
        "latest_coverage": [],
    }


def pipeline_result(events):
    selected = events[:1]
    return {
        "briefing": "## Global News — Now\n\n- **Story 1** — [NEW] It happened. It could matter. [1]\n",
        "prompts": {"selection": "s", "consolidation": "c", "writer": "w"},
        "payload": {"big_picture": [{"text": "A lead.", "cites": [1]}],
                    "what_matters_now": [{"id": 1, "headline": "Story 1",
                                          "what_happened": "It happened.",
                                          "why_it_matters": "It could matter.",
                                          "cites": [1]}],
                    "what_changed": []},
        "evidence": {str(selected[0]["n"]): {
            "facts": [{"text": "It happened.", "basis": "corroborated"}], "claims": [],
            "numbers": [], "uncertainty": "corroborated", "material_change": None,
            "salience": 4, "related": [], "summary": "It happened."}},
        "selected": selected,
        "meta": {"n_candidates": len(events),
                 "counts": {"broke": 1, "material": 0, "ongoing": 0, "what_changed": 0},
                 "stage": {}, "flags": [], "problems": [], "salience_floor_dropped": 0,
                 "freshness_rejected": [],
                 "verdicts": [{"n": e["n"], "include": True, "priority": i + 1,
                               "reason": "picked", "title": e["title"]}
                              for i, e in enumerate(events)]},
        "window_start": NOW - timedelta(hours=24),
    }


def seed(users_db, key, view, generated_at, hours=0):
    con = sqlite3.connect(users_db)
    con.execute("INSERT OR REPLACE INTO briefing_cache (cache_key, briefing, article_count, "
                "generated_at, sources_json, meta_json, product) VALUES (?,?,?,?,?,?,?)",
                (key, "## Old\n\nold text [1]", 1, generated_at,
                 json.dumps([{"n": 1, "title": "An earlier headline",
                              "link": "https://example.org/old"}]),
                 json.dumps({"product": "now"}), "now"))
    con.commit()
    con.close()


def worker_headers(monkeypatch):
    monkeypatch.setenv("GDELT_BRIEFING_WORKER_TOKEN", "t")
    return {"X-GDELT-Briefing-Token": "t"}


@pytest.mark.parametrize("view,at,generated,next_slot,ttl,due", [
    ("", "12:00", "09:10", "15:00", 3, True),
    ("nih-news", "12:00", "06:10", "18:00", 6, True),
    ("nih-news", "12:01", "09:10", "18:00", 6, True),
    ("nih-news", "09:00", "06:10", "12:00", 6, False),
    ("nih-news", "09:00", "06:00", "12:00", 6, True),
    ("", "12:01", "12:01", "15:00", 3, False),
])
def test_now_prewarm_and_countdown_agree(users_db, client, monkeypatch, view, at,
                                         generated, next_slot, ttl, due):
    from pipeline import prewarm_briefings as prewarm

    def stamp(hhmm):
        return f"2026-12-21 {hhmm}:00"

    clock = Mock(wraps=datetime)
    clock.utcnow.return_value = datetime.fromisoformat(stamp(at))
    monkeypatch.setattr(prewarm, "_local_utc_offset", lambda: timedelta(0))
    monkeypatch.setattr(route, "datetime", clock)
    monkeypatch.setattr(prewarm, "datetime", clock)
    seed(users_db, route.now_cache_key(view), view, stamp(generated))
    generate = Mock(return_value=("New text", [], stamp(at), {}))
    monkeypatch.setattr(route, "_generate_now", generate)
    response = client.post(f"/api/now?prewarm=1&view={view}", headers=worker_headers(monkeypatch))
    assert response.status_code == 200
    assert response.json["cached"] is (not due)
    assert response.json["cache_ttl_s"] == ttl * 3600
    assert response.json["next_eligible_at"] == stamp(next_slot)
    if due:
        generate.assert_called_once_with(view, "prewarm")
    else:
        generate.assert_not_called()
        assert response.json["last_attempt_outcome"] == "skipped_fresh"
        expires = datetime.fromisoformat(stamp(generated)) + timedelta(hours=ttl)
        assert expires > datetime.fromisoformat(stamp(next_slot))


def test_generation_writes_cache_and_history(users_db, client, monkeypatch):
    events = [event(1)]
    monkeypatch.setattr(route, "_fetch_now_events", lambda view: (events, "Global News", ""))
    monkeypatch.setattr(route.briefing_evidence, "generate",
                        lambda *a, **k: pipeline_result(events))
    resp = client.post("/api/now?prewarm=1", headers=worker_headers(monkeypatch))
    assert resp.status_code == 200
    con = sqlite3.connect(users_db)
    con.row_factory = sqlite3.Row
    cached = con.execute("SELECT * FROM briefing_cache WHERE cache_key = 'now:_all'").fetchone()
    history = con.execute("SELECT * FROM briefing_history WHERE product = 'now'").fetchone()
    con.close()
    assert "Story 1" in cached["briefing"]
    assert history["trigger"] == "prewarm"
    meta = json.loads(cached["meta_json"])
    assert meta["pipeline"] == "evidence-first/v1"
    assert meta["prompts"]["writer"] == "w"


def test_one_view_never_becomes_another_views_baseline(users_db, client, monkeypatch):
    seed(users_db, "now:us", "us", (NOW - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"))
    events = [event(1)]
    monkeypatch.setattr(route, "_fetch_now_events", lambda view: (events, "Global News", ""))
    captured = {}

    def fake_generate(ev, view_name, view_desc, hours, previous, previous_at, **kw):
        captured["previous"] = previous
        return pipeline_result(ev)

    monkeypatch.setattr(route.briefing_evidence, "generate", fake_generate)
    resp = client.post("/api/now?prewarm=1", headers=worker_headers(monkeypatch))
    assert resp.status_code == 200
    assert captured["previous"] is None, "the US briefing must not be the Global baseline"


def test_stale_baseline_is_refused_but_reported(users_db, client, monkeypatch):
    old = (NOW - timedelta(days=4)).strftime("%Y-%m-%d %H:%M:%S")
    seed(users_db, "now:_all", "_all", old)
    events = [event(1)]
    monkeypatch.setattr(route, "_fetch_now_events", lambda view: (events, "Global News", ""))
    captured = {}

    def fake_generate(ev, view_name, view_desc, hours, previous, previous_at, **kw):
        captured["previous"] = previous
        captured["previous_at"] = previous_at
        return pipeline_result(ev)

    monkeypatch.setattr(route.briefing_evidence, "generate", fake_generate)
    resp = client.post("/api/now?prewarm=1", headers=worker_headers(monkeypatch))
    assert resp.status_code == 200
    assert captured["previous"] is None
    assert captured["previous_at"] == old, "the declined baseline is still recorded"
    assert resp.json["asof_reason"] == "no_recent_previous"


def test_recent_baseline_supplies_its_headlines(users_db, client, monkeypatch):
    recent = (NOW - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
    seed(users_db, "now:_all", "_all", recent)
    events = [event(1)]
    monkeypatch.setattr(route, "_fetch_now_events", lambda view: (events, "Global News", ""))
    captured = {}

    def fake_generate(ev, view_name, view_desc, hours, previous, previous_at, **kw):
        captured["previous"] = previous
        return pipeline_result(ev)

    monkeypatch.setattr(route.briefing_evidence, "generate", fake_generate)
    client.post("/api/now?prewarm=1", headers=worker_headers(monkeypatch))
    assert captured["previous"] == ["An earlier headline"]


def test_candidates_quiet_before_the_window_are_dropped(users_db, client, monkeypatch):
    events = [event(1, hours_ago=1), event(2, hours_ago=40)]
    monkeypatch.setattr(route, "_fetch_now_events", lambda view: (events, "Global News", ""))
    seen = {}

    def fake_generate(ev, *a, **k):
        seen["count"] = len(ev)
        return pipeline_result(ev)

    monkeypatch.setattr(route.briefing_evidence, "generate", fake_generate)
    client.post("/api/now?prewarm=1", headers=worker_headers(monkeypatch))
    # The older one is not current news; only the earlier-coverage editor sees it.
    assert seen["count"] == 1


def test_pipeline_failure_keeps_the_previous_text(users_db, client, monkeypatch):
    seed(users_db, "now:_all", "_all", (NOW - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S"))
    events = [event(1)]
    monkeypatch.setattr(route, "_fetch_now_events", lambda view: (events, "Global News", ""))

    def boom(*a, **k):
        raise route.briefing_evidence.PipelineError("consolidation produced no facts")

    monkeypatch.setattr(route.briefing_evidence, "generate", boom)
    resp = client.post("/api/now?prewarm=1", headers=worker_headers(monkeypatch))
    assert resp.status_code == 200
    assert "old text" in resp.json["briefing"]
    assert resp.json["last_attempt_outcome"] == "failed:now_pipeline"
    assert resp.json["last_attempt_detail"].startswith("consolidation produced no facts")


def test_sources_payload_carries_server_labels(users_db, client, monkeypatch):
    events = [event(1)]
    events[0]["report_label"] = "12 outlets · ~1 original report"
    monkeypatch.setattr(route, "_fetch_now_events", lambda view: (events, "Global News", ""))
    monkeypatch.setattr(route.briefing_evidence, "generate",
                        lambda *a, **k: pipeline_result(events))
    resp = client.post("/api/now?prewarm=1", headers=worker_headers(monkeypatch))
    row = resp.json["sources"][0]
    assert row["chosen"] is True
    assert row["section"] == "BROKE_IN_WINDOW"
    assert row["discovery"] == "BROKE_IN_WINDOW"
    assert row["report_label"] == "12 outlets · ~1 original report"


def test_quiet_feed_widens_once_instead_of_failing(users_db, client, monkeypatch):
    monkeypatch.setattr(route.fulltext_fetch, "enabled", lambda: True)
    """A narrow feed (NIH, VA) with nothing inside 24h must still produce a
    briefing, and must say which window it used."""
    events = [event(1, hours_ago=30), event(2, hours_ago=50)]
    monkeypatch.setattr(route, "_fetch_now_events", lambda view: (events, "Global News", ""))
    seen = {}

    def fake_generate(ev, view_name, view_desc, hours, previous, previous_at, **kw):
        seen["hours"] = hours
        seen["n"] = len(ev)
        return pipeline_result(ev)

    monkeypatch.setattr(route.briefing_evidence, "generate", fake_generate)
    resp = client.post("/api/now?prewarm=1", headers=worker_headers(monkeypatch))
    assert resp.status_code == 200
    assert seen["hours"] == route.NOW_WIDENED_H
    assert seen["n"] == 2


def test_insufficient_fulltext_preserves_previous_briefing(users_db, client, monkeypatch):
    monkeypatch.setenv("GDELT_BRIEFING_FULLTEXT", "1")
    seed(users_db, "now:_all", "", "2020-01-01 00:00:00")
    events = [event(1), event(2)]
    monkeypatch.setattr(route, "_fetch_now_events", lambda view: (events, "Global News", ""))
    chat = Mock(return_value=(json.dumps([{"id": 1, "include": True},
                                          {"id": 2, "include": True}]), {}))
    monkeypatch.setattr(route, "_evidence_chat", chat)
    resp = client.post("/api/now?prewarm=1", headers=worker_headers(monkeypatch))
    assert resp.status_code == 200
    assert "old text" in resp.json["briefing"]
    assert resp.json["last_attempt_detail"] == "insufficient full text (usable/2): 1=0, 2=0"
    assert chat.call_count == 1


def test_fulltext_now_persists_editor_picks_only(users_db, client, monkeypatch):
    from test_fulltext_fetch import page

    monkeypatch.setenv("GDELT_BRIEFING_FULLTEXT", "1")
    events = [event(1), event(2), event(3)]
    events[0]["new_coverage"] = [{"url": "https://local.test/second"}]
    events[1]["new_coverage"] = [{"url": "https://local.test/paywall"}]
    monkeypatch.setattr(route, "_fetch_now_events", lambda view: (events, "Global News", ""))
    pages = {events[0]["link"]: page("article"), events[1]["link"]: page("article"),
             "https://local.test/second": page("second"), "https://local.test/paywall": page("paywall")}
    fetch = Mock(side_effect=lambda url, **kw: pages[url])
    monkeypatch.setattr(route.fulltext_fetch, "_bounded_download", fetch)
    expected = pipeline_result(events)
    expected["evidence"]["1"]["facts"][0]["text"] = "The Oak Street bridge reopens Monday."
    expected["payload"]["big_picture"][0]["text"] = "The Oak Street bridge reopens Monday."
    replies = [
        [{"id": 1, "include": True}, {"id": 2, "include": True}, {"id": 3, "include": False}],
        [dict(expected["evidence"]["1"], id=1, relevance="direct", impact="The bridge reopens.",
              reach="national")],
        expected["payload"],
        {"1": "1.1.1", "2": None, "3": "1.1.1", "4": None},
    ]
    chat = Mock(side_effect=[(json.dumps(value), {}) for value in replies])
    monkeypatch.setattr(route, "_evidence_chat", chat)
    resp = client.post("/api/now?prewarm=1", headers=worker_headers(monkeypatch))
    assert resp.status_code == 200, resp.json
    assert [s["chosen"] for s in resp.json["sources"]] == [True, False, False]
    assert {call.args[0] for call in fetch.call_args_list} == set(pages)
    assert "Oak Street" not in chat.call_args_list[0].args[0]
    with sqlite3.connect(users_db) as con:
        for table in ("briefing_cache", "briefing_history"):
            meta = json.loads(con.execute(f"SELECT meta_json FROM {table}").fetchone()[0])
            assert meta["entailment"]["removed_sentences"] == 2
            assert "It could matter" in meta["entailment"]["pre_gate"]
            assert "It could matter" not in resp.json["briefing"]
            assert "Oak Street" in resp.json["sources"][0]["passages"][0]["text"]
            assert set(meta["fulltext"]) == {"1", "2"}
            assert meta["fulltext"]["2"]["status"] == "insufficient_bodies"
            assert meta["fulltext"]["2"]["failures"][0]["error"] == "paywall"
            assert meta["editor_selection"]["rejected"][0]["why"] == "insufficient full text"
            bodies = meta["fulltext"]["1"]["bodies"]
            assert "Oak Street" in bodies[0]["text"] and "Mill Creek" in bodies[1]["text"]
            prompt = meta["prompts"]["consolidation"]
            assert prompt == chat.call_args_list[1].args[0]
            assert "Oak Street" in prompt and "Mill Creek" in prompt
            assert "STORY 2 " not in prompt
            assert "Oak Street" in meta["prompt"] == meta["prompts"]["writer"]
    monkeypatch.delenv("GDELT_BRIEFING_FULLTEXT")
    public = client.get("/api/briefing_meta?product=now")
    assert public.json["meta"]["fulltext"]["2"] == {"status": "insufficient_bodies", "usable": 1}
    assert "prompt" not in public.json["meta"]
    assert set(public.json["meta"]["prompts"]) == {"selection"}
    assert b"Oak Street" not in public.data and b"Mill Creek" not in public.data
    assert fetch.call_count == 4


@pytest.mark.parametrize(("view", "enabled", "asked"), [("", True, True), ("", False, False), ("us", True, False)])
def test_the_global_editor_runs_only_for_an_enabled_global_generation(users_db, client, monkeypatch,
                                                                     tmp_path, view, enabled, asked):
    import _paths

    monkeypatch.setattr(_paths, "DATA_DIR", tmp_path)
    if enabled:
        (tmp_path / ".global_editor_enabled").touch()
    calls = []
    monkeypatch.setattr(route.global_editor, "enhance",
                        lambda briefing, *a: calls.append(a) or (briefing + "\nAdded.\n", {"status": "enhanced"}))
    events = [event(1)]
    monkeypatch.setattr(route, "_fetch_now_events", lambda view: (events, "Global News", ""))
    monkeypatch.setattr(route.briefing_evidence, "generate", lambda *a, **k: pipeline_result(events))
    response = client.post(f"/api/now?prewarm=1&view={view}", headers=worker_headers(monkeypatch))
    assert response.status_code == 200 and bool(calls) is asked
    assert ("Added." in response.json["briefing"]) is asked
    calls.clear()
    assert client.get(f"/api/now?view={view}").status_code == 200 and not calls
