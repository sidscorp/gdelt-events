"""/api/topic_previews on an in-memory briefing cache. No real database."""
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask

ROOT = Path(__file__).resolve().parents[1]


def stamp(**age):
    return (datetime.now(timezone.utc) - timedelta(**age)).strftime("%Y-%m-%d %H:%M:%S")


def story(title, cluster=None, section="ONGOING", chosen=True):
    return {"title": title, "cluster_id": cluster, "section": section, "chosen": chosen}


@pytest.fixture
def previews(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "dashboard"))
    from routes import api_feed

    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE briefing_cache (cache_key TEXT PRIMARY KEY, "
                "generated_at TEXT, sources_json TEXT)")

    class Kept:
        execute = con.execute
        close = staticmethod(lambda: None)

    monkeypatch.setattr(api_feed, "get_user_db", lambda: Kept())
    monkeypatch.setattr(api_feed, "VIEWS", [{"id": v} for v in
                                            ("fresh", "old", "future", "bad-json", "bad-time",
                                             "not-list", "unchosen", "zulu")])
    monkeypatch.setattr(api_feed, "current_user", SimpleNamespace(is_authenticated=True, id=1))
    monkeypatch.setattr(api_feed, "get_user_pills",
                        lambda _: pytest.fail("previews must not read a reader's pills"))
    app = Flask(__name__)
    app.register_blueprint(api_feed.bp)

    def add(view, sources, generated_at=None):
        con.execute("INSERT INTO briefing_cache VALUES (?, ?, ?)", (
            "now:" + view, generated_at or stamp(minutes=30),
            sources if isinstance(sources, str) else json.dumps(sources)))

    return app.test_client(), add


def test_chosen_headlines_labels_and_deduplication(previews):
    client, add = previews
    add("fresh", [
        story("  Broke today  ", "c1", "BROKE_IN_WINDOW"),
        story("Same cluster again", "c1"),
        story("Moved", "c2", "MATERIAL_UPDATE"),
        story("Running", None, "ONGOING"),
        story("RUNNING", None),
        story("Old event, new coverage", "c3", "PRIOR_EVENT_COVERAGE"),
        story("Odd fields", 5, ["NEW"]),
        story("Passed over", "c4", chosen=False),
        story("   "), {"chosen": True}, "junk", None,
        story("x" * 300, "c5", None),
    ])
    response = client.get("/api/topic_previews")
    assert response.headers["Cache-Control"] == "private, no-store"
    topic = response.json["topics"]["fresh"]
    assert topic["age_minutes"] == 30
    assert [(s["title"][:20], s["cluster"], s["section"]) for s in topic["stories"]] == [
        ("Broke today", "c1", "NEW"),
        ("Moved", "c2", "ONGOING"),
        ("Running", "", "ONGOING"),
        ("Old event, new cover", "c3", ""),
        ("Odd fields", "", ""),
        ("x" * 20, "c5", ""),
    ]
    assert len(topic["stories"][-1]["title"]) == 240


def test_stale_malformed_and_private_rows_are_isolated(previews):
    client, add = previews
    good = [story("Visible", "c1")]
    add("fresh", good)
    add("zulu", good, stamp(hours=2).replace(" ", "T") + "Z")
    add("old", good, stamp(hours=25))
    add("future", good, stamp(hours=-1))
    add("bad-json", "{not json")
    add("bad-time", good, "yesterday")
    add("not-list", {"title": "x"})
    add("unchosen", [story("Passed over", chosen=False)])
    add("custom-7", good)
    add("unlisted", good)
    topics = client.get("/api/topic_previews").json["topics"]
    assert sorted(topics) == ["fresh", "zulu"]
    assert topics["zulu"]["age_minutes"] == 120


def test_a_quiet_edition_is_not_previewed(previews, monkeypatch):
    client, _ = previews
    from routes import api_feed

    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE briefing_cache (cache_key TEXT PRIMARY KEY, "
                "generated_at TEXT, sources_json TEXT, meta_json TEXT)")
    sources = json.dumps([story("Listed as earlier coverage", "c1")])
    for view, meta in [("fresh", '{"quiet": true}'), ("zulu", '{"quiet": false}'),
                       ("old", "not json"), ("unlisted", None)]:
        con.execute("INSERT INTO briefing_cache VALUES (?,?,?,?)", ("now:" + view, stamp(minutes=5), sources, meta))

    class Kept:
        execute = con.execute
        close = staticmethod(lambda: None)

    monkeypatch.setattr(api_feed, "get_user_db", lambda: Kept())
    assert sorted(client.get("/api/topic_previews").json["topics"]) == ["old", "zulu"]


def test_frozen_snapshot_windows_end_at_the_snapshot(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "dashboard"))
    from routes import api_feed

    monkeypatch.setattr(api_feed.topic_activity, "snapshot", lambda: {
        "generated_at": "2026-01-02T03:00:00Z", "frozen_preview": True,
        "categories": {"demo": [[20260102010000], [0, 12]]},
    })
    monkeypatch.setattr(api_feed, "VIEWS", [{"id": "demo", "tag_category": "demo"}])
    monkeypatch.setattr(api_feed, "current_user", SimpleNamespace(is_authenticated=False))
    app = Flask(__name__)
    app.register_blueprint(api_feed.bp)
    data = app.test_client().get("/api/topic_activity?hours=3").json
    assert data["topics"]["demo"]["count"] == 12
    assert data["topics"]["demo"]["recent"] == 12
    assert data["frozen_preview"] is True
