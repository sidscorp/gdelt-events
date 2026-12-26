"""Real feed and ingest queries on isolated fixtures. No publisher access."""
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace

import duckdb
import pytest
from flask import Flask

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def feed(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "dashboard"))
    from routes import api_feed
    import articles

    app = Flask(__name__)
    app.config["TESTING"] = True
    app.register_blueprint(api_feed.bp)
    monkeypatch.setattr(api_feed, "current_user", SimpleNamespace(is_authenticated=False))
    monkeypatch.setattr(api_feed, "_feed_cache", {})
    monkeypatch.setattr(articles, "_gal_recent_exists", False)
    path = tmp_path / "gdelt.duckdb"
    now = datetime.utcnow().replace(microsecond=0)
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE article_tags(article_id VARCHAR, category VARCHAR, "
                    "source_type VARCHAR, crawled_at BIGINT, matched_via VARCHAR, matched_detail VARCHAR)")
        for i, hours in enumerate([1, 2, 4, 8, 11, 15, 18, 20, 23, 26, 28, 170]):
            con.execute("INSERT INTO article_tags VALUES (?, 'ai_general', 'gal', ?, 'keyword', 'ai')",
                        [f"https://test/{i}", int((now - timedelta(hours=hours)).strftime("%Y%m%d%H%M%S"))])
        con.execute("INSERT INTO article_tags SELECT 'x', category, source_type, ?, '', '' "
                    "FROM (VALUES ('ai_general','gkg'), ('custom_42','gal')) t(category, source_type)",
                    [int((now - timedelta(minutes=20)).strftime("%Y%m%d%H%M%S"))])
        con.execute("""CREATE TABLE gal AS SELECT article_id AS url, crawled_at, 'test' AS domain,
                        'Wire' AS outlet_name, article_id AS title, NULL AS image, 'Summary' AS description,
                        'en' AS language FROM article_tags WHERE source_type='gal'""")
    monkeypatch.setattr(api_feed, "get_db", lambda: duckdb.connect(str(path), read_only=True))
    return app.test_client(), path


@pytest.fixture
def activity(feed, monkeypatch):
    from pipeline import topic_activity
    client, path = feed
    monkeypatch.setattr(topic_activity, "SNAPSHOT", path.with_suffix(".json"))
    topic_activity.refresh(path)
    return client


@pytest.mark.parametrize("hours,expected", [(3, 2), (24, 9), (168, 11), (720, 12)])
def test_matches_direct_article_feed(activity, hours, expected):
    direct = activity.get(f"/api/articles?view=ai-general&order=date&rollup=0&hours={hours}")
    assert direct.json["total"] == expected
    result = activity.get(f"/api/topic_activity?hours={hours}").json["topics"]
    assert result["ai-general"]["count"] == direct.json["total"]
    assert result["ai-general"]["trend"] == 2
    assert result["energy-climate"]["count"] == 0
    assert "custom-42" not in result


def test_count_budget_and_private_views(activity, monkeypatch):
    from routes import api_feed
    monkeypatch.setattr(api_feed, "get_db", lambda: pytest.fail("live scan"))
    monkeypatch.setattr(api_feed, "current_user", SimpleNamespace(is_authenticated=True, id=10))
    monkeypatch.setattr(api_feed, "get_user_pills", lambda uid: [{"id": 42, "name": "Personal"}])
    started = perf_counter()
    response = activity.get("/api/topic_activity?hours=3")
    elapsed = perf_counter() - started
    assert response.json["topics"]["custom-42"]["count"] == 1
    assert response.cache_control.private and response.cache_control.no_store
    print(f"All topic counts in {elapsed * 1000:.2f}ms")
    assert elapsed < 0.100


def test_unbuilt_rollup_is_explicit(feed, tmp_path, monkeypatch):
    from pipeline import topic_activity
    monkeypatch.setattr(topic_activity, "SNAPSHOT", tmp_path / "missing")
    assert feed[0].get("/api/topic_activity").status_code == 503


def test_starred_selection():
    subprocess.run(["node", str(ROOT / "tests/js/topic_activity.mjs")], check=True)


def test_snapshot_refresh_and_failure_keep_consistent_counts(activity, feed):
    from pipeline import topic_activity

    url = "/api/topic_activity?hours=24"
    assert activity.get(url).json["topics"]["ai-general"]["count"] == 9
    with duckdb.connect(str(feed[1])) as con:
        con.execute("DELETE FROM article_tags WHERE category = 'ai_general'")
    topic_activity.refresh(feed[1])
    assert activity.get(url).json["topics"]["ai-general"]["count"] == 0
    with pytest.raises(duckdb.Error):
        topic_activity.refresh(feed[1].with_name("missing.duckdb"))
    assert activity.get(url).json["topics"]["ai-general"]["count"] == 0


def test_hourly_rollup_budget_and_buckets(activity, monkeypatch):
    from routes import api_feed

    monkeypatch.setattr(api_feed, "get_db", lambda: pytest.fail("live scan"))
    started = perf_counter()
    result = activity.get("/api/topic_activity?hours=3&hourly=1")
    elapsed = perf_counter() - started
    print(f"All sparklines in {elapsed * 1000:.2f}ms")
    assert elapsed < 0.100
    payload = result.json
    for item in payload["topics"].values():
        assert len(item["hourly"]) == 168
    assert sum(payload["topics"]["energy-climate"]["hourly"]) == 0
    hourly = payload["topics"]["ai-general"]["hourly"]
    assert sum(hourly) == 11
    assert sum(hourly[-24:]) == 9
    assert sum(hourly[-48:-24]) == 2
    assert payload["topics"]["ai-general"]["count"] == 2
    assert "custom-42" not in payload["topics"]


@pytest.mark.parametrize("order", ["date", "importance"])
def test_region_matches_feed(activity, order, monkeypatch):
    import articles

    # Newer coverage must not displace the two historical articles.
    monkeypatch.setattr(articles, "BRIEFING_EVENT_BUFFER", 2)
    payload = activity.get("/api/topic_activity?hourly=1").json
    start = datetime.fromisoformat(payload["hourly_start"]) + timedelta(days=5)
    end = start + timedelta(days=1) - timedelta(seconds=1)
    bounds = f"date_from={start:%Y-%m-%dT%H:%M:%SZ}&date_to={end:%Y-%m-%dT%H:%M:%SZ}"
    response = activity.get(f"/api/articles?view=ai-general&order={order}&rollup=0&{bounds}")
    assert {a["url"] for a in response.json["articles"]} == {"https://test/9", "https://test/10"}
    assert activity.get("/api/topic_activity?" + bounds).json["topics"]["ai-general"]["count"] == 2


def test_sparkline_click():
    subprocess.run(["node", str(ROOT / "tests/js/topic_sparkline.mjs")], check=True)


def test_hourly_boundary_is_counted_once():
    from pipeline import topic_activity

    data = {"generated_at": "2026-12-08T08:14:59.123Z",
            "categories": {"region": ([20261201081459, 20261201081500, 20261201091500,
                                       20261208081459, 20261208081500], [0, 1, 3, 6, 10, 15])}}
    topics = {"region": {}}
    start = topic_activity.add_hourly(data, [{"id": "region", "tag_category": "region"}], topics)
    assert start == "2026-12-01T08:15:00Z"
    assert topics["region"]["hourly"] == [2, 3] + [0] * 165 + [4]


HELD = 'IO Error: Cannot open file "x": The process cannot access the file because it is being used by another process.'


@pytest.mark.parametrize(("failures", "message", "raises", "waits"), [
    (2, HELD, False, [1, 2]),
    (9, HELD, True, [1, 2, 3]),
    (1, "IO Error: There is not enough space on the disk.", True, []),
])
def test_snapshot_waits_only_for_a_held_database(activity, feed, monkeypatch, failures, message, raises, waits):
    from pipeline import topic_activity

    before = topic_activity.SNAPSHOT.read_bytes()
    connect, slept, attempts = duckdb.connect, [], []

    def held(*args, **kwargs):
        attempts.append(1)
        if len(attempts) <= failures:
            raise duckdb.IOException(message)
        return connect(*args, **kwargs)

    monkeypatch.setattr(topic_activity.duckdb, "connect", held)
    monkeypatch.setattr(topic_activity.time, "sleep", slept.append)
    if raises:
        with pytest.raises(duckdb.IOException):
            topic_activity.refresh(feed[1])
        assert topic_activity.SNAPSHOT.read_bytes() == before
    else:
        topic_activity.refresh(feed[1])
        assert topic_activity.SNAPSHOT.read_bytes() != before
    assert slept == waits and len(attempts) == len(waits) + 1
