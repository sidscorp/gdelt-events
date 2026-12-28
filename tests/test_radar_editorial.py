"""Offline tests for Under the Radar editorial stage and /api/radar route."""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import duckdb
import pytest
from flask import Flask

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "dashboard"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(DASHBOARD) not in sys.path:
    sys.path.insert(0, str(DASHBOARD))

import models
import radar_editorial
from routes import api_radar


@pytest.fixture
def isolated_user_db(tmp_path, monkeypatch):
    db_path = tmp_path / "users.db"
    monkeypatch.setattr(models, "USERS_DB_PATH", db_path)
    models.init_user_db()
    radar_editorial.ensure_radar_cache_table()
    api_radar._clear_discovery_cache()
    return db_path


def _sample_candidates():
    return [
        {
            "link": "/event/c_subsea",
            "url": "https://trade.test/subsea",
            "cluster_id": "c_subsea",
            "title": "Baltic grid operator flags subsea converter transformer shortage",
            "description": "Nordic transmission engineers warned of 28-month lead times for HVDC converter units.",
            "outlet": "Grid Weekly",
            "estimated_original_reports": 2,
            "article_count": 2,
            "first_seen": 20261225080000,
            "latest_seen": 20261225120000,
        },
        {
            "link": "https://silicon.test/mask",
            "url": "https://silicon.test/mask",
            "cluster_id": None,
            "title": "Japanese resist maker expands EUV photomask blank plant in Kumamoto",
            "description": "The supplier will add a cleanroom line for 2nm-class blanks starting in late 2027.",
            "outlet": "Silicon Daily",
            "estimated_original_reports": 1,
            "article_count": 1,
            "first_seen": 20261225100000,
            "latest_seen": 20261225100000,
        },
        {
            "link": "https://wire.test/main-dup",
            "url": "https://wire.test/main-dup",
            "cluster_id": None,
            "title": "President signs major chip export restriction legislation",
            "description": "New export controls limit advanced AI accelerators.",
            "outlet": "Wire Copy",
            "estimated_original_reports": 1,
            "article_count": 1,
            "first_seen": 20261225110000,
            "latest_seen": 20261225110000,
        },
    ]


def test_validate_editorial_grounds_picks_and_rejects_bad_entries():
    cands = _sample_candidates()
    raw = json.dumps({
        "picks": [
            {
                "n": 1,
                "headline": "Baltic grid flags 28-month HVDC converter backlog",
                "why": "28-month converter transformer delays could stall planned Baltic offshore links.",
            },
            # Duplicate index should be dropped
            {"n": 1, "headline": "Duplicate", "why": "Duplicate pick should be ignored."},
            # Matches Main Stories headline -> dropped
            {
                "n": 3,
                "headline": "Chip export restriction bill signed",
                "why": "Covers the same chip export restriction legislation.",
            },
            # Self-describing absence meta -> dropped
            {
                "n": 2,
                "headline": "Kumamoto plant",
                "why": "This story provided no verifiable factual details on output.",
            },
            # Unknown index -> dropped
            {"n": 99, "headline": "Ghost", "why": "Should be rejected cleanly."},
        ],
        "rejected": [{"n": 3, "reason": "same event as Main Stories"}],
    })
    res = radar_editorial.validate_editorial(
        raw, cands, main_titles=["President signs major chip export restriction legislation today"]
    )
    assert len(res["picks"]) == 1
    pick = res["picks"][0]
    assert pick["url"] == "/event/c_subsea"
    assert pick["outlet"] == "Grid Weekly"
    assert pick["estimated_original_reports"] == 2
    assert "28-month" in pick["why"]
    reasons = {d["reason"] for d in res["dropped_invalid"]}
    assert {"duplicate_index", "matches_main_story", "invalid_why", "unknown_candidate"} <= reasons


def test_select_editorial_empty_candidates_makes_no_model_call():
    called = []
    res = radar_editorial.select_editorial(
        [], "Semiconductors", "", [], chat=lambda *a, **k: called.append(a)
    )
    assert res["picks"] == []
    assert called == []


def test_generate_editorial_closes_duckdb_before_model_call(isolated_user_db, monkeypatch):
    events = []

    class FakeCon:
        def close(self):
            events.append("db_closed")

    monkeypatch.setattr(radar_editorial, "discover", lambda *a, **k: _sample_candidates()[:2])
    monkeypatch.setattr(radar_editorial, "_trace_generation", lambda *a, **k: None)

    def fake_chat(prompt, **kwargs):
        events.append("chat_called")
        assert "db_closed" in events, "DuckDB MUST be closed before calling the LLM"
        return json.dumps({
            "picks": [{
                "n": 2,
                "headline": "Japanese resist maker adds 2nm EUV blank line",
                "why": "Adds cleanroom capacity for 2nm-class EUV photomask blanks in Kumamoto by late 2027.",
            }],
            "rejected": [],
        }), {"prompt_tokens": 500, "completion_tokens": 120}

    now = datetime(2026, 12, 25, 17, 0, tzinfo=timezone.utc)
    out = radar_editorial.generate_editorial(
        "semiconductors", db_opener=lambda: FakeCon(), chat=fake_chat, as_of=now
    )
    assert events == ["db_closed", "chat_called"]
    assert out["count"] == 1
    assert out["picks"][0]["url"] == "https://silicon.test/mask"

    cached = radar_editorial.read_radar_cache("semiconductors", now=now + timedelta(hours=1))
    assert cached is not None
    assert cached["mode"] == "editorial"
    assert cached["picks"][0]["why"].startswith("Adds cleanroom capacity")
    # The source excerpt is stored for social posts and never served.
    excerpt = _sample_candidates()[1]["description"]
    assert all("_social_excerpt" not in p for p in out["picks"] + cached["picks"])
    from pipeline import radar_social
    social = radar_social.load_cached_radar_picks(isolated_user_db.parent, now=now)
    assert [p["excerpt"] for p in social] == [excerpt]

    expired = radar_editorial.read_radar_cache(
        "semiconductors", max_age_s=60, now=now + timedelta(minutes=5)
    )
    assert expired is None


def test_api_radar_serves_editorial_cache_without_duckdb_and_caches_discovery(
    isolated_user_db, monkeypatch
):
    app = Flask(__name__)
    app.register_blueprint(api_radar.bp)
    client = app.test_client()

    # Unknown view -> 404; invalid mode -> 400
    assert client.get("/api/radar?view=nonexistent-topic").status_code == 404
    assert client.get("/api/radar?view=semiconductors&mode=bogus").status_code == 400

    # Seed Now briefing cache so Main Stories exclusion is wired into discovery
    con = models.get_user_db()
    con.execute(
        "INSERT INTO briefing_cache (cache_key, briefing, article_count, generated_at, sources_json) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            "now:semiconductors",
            "Briefing text",
            1,
            "2026-12-25 16:00:00",
            json.dumps([{"link": "/event/main1", "title": "Main Chip Story", "chosen": True}]),
        ),
    )
    con.commit()
    con.close()

    discover_calls = []

    class FakeCon:
        def close(self):
            pass

    def fake_discover(db, view_id, as_of, main_links=(), main_titles=()):
        discover_calls.append((view_id, list(main_links), list(main_titles)))
        return _sample_candidates()[:2]

    monkeypatch.setattr(api_radar, "get_db", lambda: FakeCon())
    monkeypatch.setattr(api_radar, "discover", fake_discover)
    monkeypatch.setattr(api_radar, "_data_version", lambda: "v1")

    # Discovery runs once and is cached on repeat call
    r1 = client.get("/api/radar?view=semiconductors")
    assert r1.status_code == 200
    d1 = r1.get_json()
    assert d1["mode"] == "discovery"
    assert d1["count"] == 2
    assert discover_calls == [("semiconductors", ["/event/main1"], ["Main Chip Story"])]

    r2 = client.get("/api/radar?view=semiconductors")
    assert r2.status_code == 200
    assert len(discover_calls) == 1, "second GET should hit in-process discovery cache"

    # Now write an editorial cache entry -> GET serves editorial with ZERO DuckDB opens
    radar_editorial.write_radar_cache(
        "semiconductors",
        [{
            "title": "Kumamoto EUV blank expansion",
            "why": "Adds 2nm photomask blank cleanroom line starting late 2027.",
            "url": "https://silicon.test/mask",
            "outlet": "Silicon Daily",
            "estimated_original_reports": 1,
        }],
        generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        candidate_count=2,
    )
    monkeypatch.setattr(api_radar, "get_db", lambda: (_ for _ in ()).throw(AssertionError("DB touched")))
    r3 = client.get("/api/radar?view=semiconductors")
    assert r3.status_code == 200
    d3 = r3.get_json()
    assert d3["mode"] == "editorial"
    assert d3["picks"][0]["why"].startswith("Adds 2nm")

    # DuckDB errors in discovery return 503 instead of 500
    api_radar._clear_discovery_cache()
    monkeypatch.setattr(api_radar, "get_db", lambda: FakeCon())
    monkeypatch.setattr(
        api_radar, "discover",
        lambda *a, **k: (_ for _ in ()).throw(duckdb.IOException("busy")),
    )
    r4 = client.get("/api/radar?view=semiconductors&mode=discovery")
    assert r4.status_code == 503


def test_api_radar_post_requires_worker_token(isolated_user_db, monkeypatch):
    app = Flask(__name__)
    app.register_blueprint(api_radar.bp)
    client = app.test_client()

    monkeypatch.setenv("GDELT_BRIEFING_WORKER_TOKEN", "secret-token")
    assert client.post("/api/radar?view=semiconductors").status_code == 403

    monkeypatch.setattr(
        api_radar, "generate_editorial",
        lambda view_id: {
            "view": view_id,
            "mode": "editorial",
            "picks": [],
            "count": 0,
            "generated_at": "2026-12-25 17:00:00",
            "candidate_count": 0,
        },
    )
    ok = client.post(
        "/api/radar?view=semiconductors",
        headers={"X-GDELT-Briefing-Token": "secret-token"},
    )
    assert ok.status_code == 200
    assert ok.get_json()["mode"] == "editorial"
    assert ok.get_json()["last_attempt_outcome"] == "ok"


def test_api_radar_prewarm_skips_fresh_cache_and_matches_prewarm_classifier(
    isolated_user_db, monkeypatch
):
    from pipeline import prewarm_briefings as pw
    from views import UNDER_THE_RADAR_VIEWS

    assert pw.RADAR_VIEWS == UNDER_THE_RADAR_VIEWS

    app = Flask(__name__)
    app.register_blueprint(api_radar.bp)
    client = app.test_client()
    monkeypatch.setenv("GDELT_BRIEFING_WORKER_TOKEN", "secret-token")

    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    radar_editorial.write_radar_cache(
        "semiconductors",
        [],
        generated_at=now_str,
        candidate_count=3,
    )
    # prewarm=1 with fresh cache must NOT call generate_editorial
    monkeypatch.setattr(
        api_radar, "generate_editorial",
        lambda view_id: (_ for _ in ()).throw(AssertionError("should have skipped fresh")),
    )
    monkeypatch.setattr(api_radar, "radar_prewarm_due", lambda generated_at: False)
    r_skip = client.post(
        "/api/radar?view=semiconductors&prewarm=1",
        headers={"X-GDELT-Briefing-Token": "secret-token"},
    )
    assert r_skip.status_code == 200
    body = r_skip.get_json()
    assert body["last_attempt_outcome"] == "skipped_fresh"
    out_skip = pw.classify("radar:semiconductors", body, 0.1)
    assert out_skip.status == "skip" and out_skip.reason == "fresh"

    # classify() accepts editorial 0-pick ok responses too
    out_ok = pw.classify(
        "radar:oss-vulnerabilities",
        {"mode": "editorial", "picks": [], "last_attempt_outcome": "ok"},
        1.2,
    )
    assert out_ok.status == "ok" and out_ok.reason == "generated"

    # refresh=1 bypasses freshness check
    called = []
    monkeypatch.setattr(
        api_radar, "generate_editorial",
        lambda view_id: called.append(view_id) or {
            "view": view_id,
            "mode": "editorial",
            "picks": [],
            "count": 0,
            "generated_at": now_str,
            "candidate_count": 0,
        },
    )
    r_force = client.post(
        "/api/radar?view=semiconductors&refresh=1",
        headers={"X-GDELT-Briefing-Token": "secret-token"},
    )
    assert r_force.status_code == 200
    assert called == ["semiconductors"]

    # cache_plan includes radar rows
    monkeypatch.setattr(pw, "DATA_DIR", isolated_user_db.parent)
    plan = {row["key"]: row for row in pw.cache_plan()}
    assert "radar:semiconductors" in plan
    assert plan["radar:semiconductors"]["product"] == pw.PRODUCT_RADAR
    assert plan["radar:semiconductors"]["fresh"] is True
