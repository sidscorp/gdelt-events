"""Request security contracts using a tiny SQLite cache, never the production app."""
import json
from pathlib import Path
import sqlite3
import sys
from datetime import datetime, timedelta

import pytest
from flask import Flask

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT))
from routes import api_briefing as route
import models


@pytest.fixture
def cache_client(tmp_path, monkeypatch):
    path = tmp_path / "users.db"
    def connect():
        con = sqlite3.connect(path)
        con.row_factory = sqlite3.Row
        return con
    con = connect()
    con.execute("CREATE TABLE briefing_cache (cache_key TEXT PRIMARY KEY, briefing TEXT, "
                "article_count INTEGER, generated_at TEXT, sources_json TEXT, meta_json TEXT, "
                "product TEXT NOT NULL DEFAULT 'window', recap_date TEXT)")
    con.execute("CREATE TABLE briefing_now_state (view_id TEXT PRIMARY KEY, "
                "last_attempt_at TEXT, last_attempt_outcome TEXT, last_attempt_trigger TEXT, "
                "last_attempt_detail TEXT, last_success_at TEXT, "
                "consecutive_failures INTEGER NOT NULL DEFAULT 0, "
                "attempt_count INTEGER NOT NULL DEFAULT 0, failure_count INTEGER NOT NULL DEFAULT 0)")
    con.execute("CREATE TABLE briefing_history (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "cache_key TEXT NOT NULL, view_id TEXT NOT NULL, hours INTEGER NOT NULL, "
                "generated_at TEXT NOT NULL, briefing TEXT NOT NULL, article_count INTEGER, "
                "sources_json TEXT, meta_json TEXT, trigger TEXT NOT NULL DEFAULT 'visit', "
                "product TEXT NOT NULL DEFAULT 'window', recap_date TEXT)")
    con.execute("CREATE TABLE briefing_threads (view_id TEXT PRIMARY KEY, threads_json TEXT, updated_at TEXT)")
    stamp = (datetime.utcnow() - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
    con.execute("INSERT INTO briefing_cache (cache_key, briefing, article_count, generated_at, "
                "sources_json, meta_json) VALUES (?, ?, ?, ?, ?, ?)",
                ("_all:24", "A cached sourced update [1].", 2, stamp,
                 json.dumps([{"n": 1, "title": "A source", "link": "https://example.org"}]), "{}"))
    con.commit()
    con.close()
    monkeypatch.setattr(models, "get_user_db", connect)
    def unexpected(*args, **kwargs):
        pytest.fail("Public request crossed the generation boundary")
    for name in ("_fetch_now_events", "_generate_briefing", "_source_freshness"):
        monkeypatch.setattr(route, name, unexpected, raising=False)
    route._regen_in_flight.clear()
    app = Flask(__name__)
    app.config.update(TESTING=True)
    app.register_blueprint(route.bp)
    return app.test_client(), app, connect


def test_public_stale_cache_is_read_only(cache_client):
    client, _, _ = cache_client
    response = client.get("/api/briefing?hours=24")
    assert response.status_code == 200
    assert response.json["cached"] and response.json["stale"]
    assert "cached sourced update" in response.json["briefing"]


def test_public_cache_miss_never_generates(cache_client):
    client, _, _ = cache_client
    response = client.get("/api/briefing?hours=3")
    assert response.status_code == 503
    assert response.json["briefing"] is None


@pytest.mark.parametrize("flag", ["refresh", "prewarm"])
def test_get_cannot_force_generation(cache_client, flag):
    client, _, _ = cache_client
    assert client.get(f"/api/briefing?{flag}=1").status_code == 403


@pytest.mark.parametrize("query", ["hours=-1", "hours=100000", "hours=nope", "view=" + "x"*81,
                                         "view=../x", "hours=3&hours=24"])
def test_invalid_cache_keys_rejected_before_storage(cache_client, monkeypatch, query):
    client, _, _ = cache_client
    def no_db():
        pytest.fail("Invalid key reached database")
    monkeypatch.setattr(models, "get_user_db", no_db)
    assert client.get("/api/briefing?" + query).status_code == 400


def test_public_sse_serves_cached_text_once(cache_client):
    client, _, _ = cache_client
    response = client.get("/api/briefing?hours=24&stream=1")
    assert response.status_code == 200
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert sum("text" in e for e in events) == 1
    assert events[-1]["done"] is True
    assert events[-1]["stale"] is True
    assert not route._regen_in_flight


def test_worker_token_required(cache_client, monkeypatch, tmp_path):
    client, _, _ = cache_client
    import briefing_access
    monkeypatch.setattr(briefing_access, "TOKEN_PATH", tmp_path / "absent")
    monkeypatch.delenv("GDELT_BRIEFING_WORKER_TOKEN", raising=False)
    assert client.post("/api/briefing?prewarm=1").status_code == 403
    monkeypatch.setenv("GDELT_BRIEFING_WORKER_TOKEN", "test-worker-token")
    assert client.post("/api/briefing?prewarm=1", headers={"X-GDELT-Briefing-Token": "wrong"}).status_code == 403
    assert client.post("/api/briefing?prewarm=1", headers={"X-GDELT-Briefing-Token": "é"}).status_code == 403


def test_worker_generates_now_and_releases_slot(cache_client, monkeypatch):
    client, _, _ = cache_client
    monkeypatch.setenv("GDELT_BRIEFING_WORKER_TOKEN", "test-worker-token")
    events = [
        {"n": 1, "title": "A newly reported story", "description": "", "outlet": "Reuters",
         "n_sources": 1, "link": "https://example.org/1",
         "first_seen": int((datetime.utcnow() - timedelta(minutes=10)).strftime("%Y%m%d%H%M%S")),
         "latest_seen": int(datetime.utcnow().strftime("%Y%m%d%H%M%S")),
         "cluster_id": "c1", "new_coverage": []},
    ]
    monkeypatch.setattr(route, "_fetch_now_events", lambda view: (events, "Global News", ""))
    result = {
        "briefing": ("## Global News — Now\n\n**What matters now**\n\n"
                     "- **A newly reported story** — [NEW] It happened. It could matter. [1]\n"),
        "prompts": {"selection": "s", "consolidation": "c", "writer": "w"},
        "payload": {"big_picture": [{"text": "A lead.", "cites": [1]}],
                    "what_matters_now": [{"id": 1, "headline": "A newly reported story",
                                          "what_happened": "It happened.",
                                          "why_it_matters": "It could matter.", "cites": [1]}],
                    "what_changed": []},
        "evidence": {"1": {"facts": [{"text": "It happened.", "basis": "single source"}],
                           "claims": [], "numbers": [], "uncertainty": "single_source",
                           "material_change": None, "salience": 4, "related": [],
                           "summary": "It happened."}},
        "selected": [events[0]],
        "meta": {"n_candidates": 1,
                 "counts": {"broke": 1, "material": 0, "ongoing": 0, "what_changed": 0},
                 "stage": {"selection": {"elapsed_s": 1.0}},
                 "flags": [], "problems": [], "salience_floor_dropped": 0,
                 "freshness_rejected": [],
                 "verdicts": [{"n": 1, "include": True, "priority": 1,
                               "reason": "new", "title": "A newly reported story"}]},
        "window_start": datetime.utcnow() - timedelta(hours=24),
    }
    monkeypatch.setattr(route.briefing_evidence, "generate", lambda *a, **k: result)
    monkeypatch.setattr(route, "should_update_threads", lambda *a: False)
    headers = {"X-GDELT-Briefing-Token": "test-worker-token"}
    response = client.post("/api/now?prewarm=1", headers=headers)
    assert response.status_code == 200 and not response.json["cached"]
    assert response.json["briefing"].startswith("## Global News — Now")
    assert response.json["counts"] == {"new": 1, "material": 0, "continuing": 0}
    assert not route._regen_in_flight
    # Unknown views are outside the allow-list; a browser cannot generate at all.
    assert client.post("/api/now?prewarm=1&view=unknown", headers=headers).status_code == 404
    assert client.post("/api/now?prewarm=1").status_code == 403


def test_now_worker_failure_does_not_leak_slot(cache_client, monkeypatch):
    client, _, _ = cache_client
    monkeypatch.setenv("GDELT_BRIEFING_WORKER_TOKEN", "test-worker-token")

    def fail(*a):
        raise RuntimeError("synthetic fetch failure")

    monkeypatch.setattr(route, "_fetch_now_events", fail)
    with pytest.raises(RuntimeError, match="synthetic fetch"):
        client.post("/api/now?prewarm=1",
                    headers={"X-GDELT-Briefing-Token": "test-worker-token"})
    assert not route._regen_in_flight


def test_generation_concurrency_is_per_key_with_a_cap():
    """#6294add: slots are per cache key with a small global cap.

    The previous rule was one global slot, so one abandoned generation refused
    every other combo with failed:busy. This test still asserted that rule and
    was left red by the change; prewarm's pool is sized from this cap, so it is
    pinned here.
    """
    route._regen_in_flight.clear()
    try:
        assert route._try_start_regen("a:3")
        # A different key is allowed while the cap has room...
        assert route._try_start_regen("b:24")
        # ...but the same key twice is not, and neither is a third key.
        assert not route._try_start_regen("a:3")
        assert not route._try_start_regen("c:3")
        assert route.REGEN_MAX_CONCURRENT == 2
    finally:
        route._regen_in_flight.clear()


def test_prewarm_posts_host_local_token_without_logging_it(monkeypatch, capsys):
    from pipeline import prewarm_briefings as prewarm
    monkeypatch.setenv("GDELT_BRIEFING_WORKER_TOKEN", "synthetic-secret")
    class Result:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            pass
        def read(self):
            return b'{"briefing":"A sourced update", "cached":true}'
    def request(req, timeout):
        assert req.method == "POST"
        assert dict((k.lower(), v) for k, v in req.header_items())["x-gdelt-briefing-token"] == "synthetic-secret"
        assert "synthetic-secret" not in req.full_url
        return Result()
    monkeypatch.setattr(prewarm.urllib.request, "urlopen", request)
    # warm_now() returns the product's Outcome (it used to return True/False/None,
    # which could not tell a busy slot from a timeout).
    outcome = prewarm.warm_now("", "http://localhost:1234")
    assert outcome.status == "skip" and outcome.reason == "fresh"
    assert "synthetic-secret" not in capsys.readouterr().out


def test_failed_prewarm_does_not_advance_version(monkeypatch, tmp_path):
    from pipeline import prewarm_briefings as prewarm
    monkeypatch.setattr(sys, "argv", ["prewarm_briefings.py"])
    monkeypatch.setattr(prewarm, "current_version", lambda: "new-version")
    monkeypatch.setattr(prewarm, "now_combos", lambda: [{"key": "now:_all", "view": ""}])
    monkeypatch.setattr(prewarm, "daily_combos", lambda *a: [])
    monkeypatch.setattr(prewarm, "cache_plan", lambda *a: [])

    def fake_run(tasks, **kwargs):
        report = prewarm.RunReport()
        report.outcomes["now:_all"] = prewarm.Outcome(
            "now:_all", "fail", "provider_unavailable")
        return report

    monkeypatch.setattr(prewarm, "run_products", fake_run)
    monkeypatch.setattr(prewarm, "STAGGER_S", 0)
    marker = tmp_path / "version"
    marker.write_text("old-version")
    monkeypatch.setattr(prewarm, "LAST_PREWARM_FILE", marker)
    assert prewarm.main() == 1
    assert marker.read_text() == "old-version"
