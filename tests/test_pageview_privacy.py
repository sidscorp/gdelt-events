"""Exercise the beacon with a local Flask app and disposable SQLite database."""
import sqlite3
import sys
from pathlib import Path

import pytest
from flask import Flask

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT))


@pytest.fixture
def beacon(tmp_path, monkeypatch):
    import models
    from routes.api_briefing import bp

    monkeypatch.setattr(models, "USERS_DB_PATH", tmp_path / "users.db")
    app = Flask(__name__)
    app.secret_key = "fixture"
    app.register_blueprint(bp)
    app.add_url_rule("/", "home")
    app.add_url_rule("/event/<cluster_id>", "event")
    client = app.test_client()

    def post(peer="192.0.2.1", headers=None, **payload):
        response = client.post("/api/pageview", json=payload, headers=headers,
                               environ_overrides={"REMOTE_ADDR": peer})
        assert response.status_code == 200
        with models.get_user_db() as db:
            return db.execute("SELECT * FROM pageview_log ORDER BY id DESC LIMIT 1").fetchone()
    return post


def test_hash_rotates_at_utc_midnight(beacon, monkeypatch):
    from datetime import datetime, timezone
    import routes.api_briefing as api

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)

    monkeypatch.setattr(api, "datetime", Clock)
    instant = datetime(2026, 12, 22, 23, 59, 59, tzinfo=timezone.utc)
    first = beacon()
    assert "192.0.2.1" not in str(dict(first))
    assert len(bytes.fromhex(first["ip_hash"])) >= 16
    assert beacon()["ip_hash"] == first["ip_hash"]
    instant = datetime(2026, 12, 23, tzinfo=timezone.utc)
    second = beacon()
    assert second["ip_hash"] != first["ip_hash"]
    assert first["ts"] == "2026-12-22 23:59:59"
    assert second["ts"] == "2026-12-23 00:00:00"


def test_trust_only_loopback_proxy(beacon):
    forwarded = {"X-Forwarded-For": "198.51.100.9"}
    headers = {**forwarded, "CF-Connecting-IP": "203.0.113.4"}
    direct = beacon()["ip_hash"]
    assert beacon(headers=headers)["ip_hash"] == direct
    assert beacon(headers=forwarded)["ip_hash"] == direct
    for peer in ("127.0.0.1", "::1"):
        assert beacon(peer, headers)["ip_hash"] == beacon("203.0.113.4")["ip_hash"]
        assert beacon(peer, forwarded)["ip_hash"] == beacon(peer)["ip_hash"]
        assert beacon(peer, {"CF-Connecting-IP": "invalid"})["ip_hash"] == beacon(peer)["ip_hash"]


def test_store_only_route_and_hostname(beacon, tmp_path):
    import metrics
    row = beacon(path="/event/private-id?q=secret#private",
                 referrer="https://name:password@Example.ORG:8443/news?q=private#section")
    assert row["path"] == "/event/<cluster_id>"
    assert row["referrer"] == "example.org"
    assert metrics.readers(tmp_path)["sources"] == [("example.org", 1)]
    assert beacon(path="/?q=secret")["path"] == "/"
    unknown = beacon(path="/private/secret", referrer="https://[")
    assert unknown["path"] == "(unknown)"
    assert unknown["referrer"] == ""


def test_fresh_beacons_evict_oldest_at_row_cap(beacon, tmp_path, monkeypatch):
    import pageviews

    monkeypatch.setattr(pageviews, "MAX_PAGEVIEW_ROWS", 3)
    with sqlite3.connect(tmp_path / "users.db") as db:
        for i in range(6):
            beacon(view_id=str(i), event_type="feed_expand" if i % 2 else "pageview")
            rows = db.execute("SELECT view_id FROM pageview_log ORDER BY id").fetchall()
            assert rows == [(str(j),) for j in range(max(0, i - 2), i + 1)]


def test_retention_job_caps_existing_fresh_rows(beacon, tmp_path, monkeypatch):
    import pageviews

    for i in range(5):
        beacon(view_id=str(i))
    monkeypatch.setattr(pageviews, "MAX_PAGEVIEW_ROWS", 2)
    assert pageviews.prune_pageviews() == 3
    assert pageviews.prune_pageviews() == 0
    with sqlite3.connect(tmp_path / "users.db") as db:
        assert db.execute("SELECT view_id FROM pageview_log ORDER BY id").fetchall() == [
            ("3",), ("4",)]


def test_retention_by_age_including_feed_events(beacon, tmp_path):
    from pageviews import prune_pageviews

    beacon()
    with sqlite3.connect(tmp_path / "users.db") as db:
        db.execute("UPDATE pageview_log SET ts='2026-11-23 12:00:00'")
        db.executemany("INSERT INTO pageview_log(ts,event_type) VALUES (?,?)", [
            ("2026-11-23 11:59:59", "pageview"), ("2026-12-22 00:00:00", "pageview"),
            ("2026-10-01 00:00:00", "feed_expand")])
        assert db.execute("SELECT count(*) FROM pageview_log").fetchone()[0] == 4
    assert prune_pageviews("2026-12-23 12:00:00") == 2
    assert prune_pageviews("2026-12-23 12:00:00") == 0
    with sqlite3.connect(tmp_path / "users.db") as db:
        assert db.execute("SELECT ts FROM pageview_log ORDER BY ts").fetchall() == [
            ("2026-11-23 12:00:00",), ("2026-12-22 00:00:00",)]
