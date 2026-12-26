"""Daily Recap day boundaries for GLOBAL and TOPIC candidate selection.

The first implementation selected global clusters by their current
``latest_seen`` inside the day, which dropped a cluster covered at 23:50 and
again at 00:10 and then also skipped its in-day article as a "clustered"
singleton. It also annotated topic cards with lifetime cluster metadata, so an
after-midnight description and timestamp could reach the recap prompt.

These tests use a synthetic in-memory DuckDB and no network/model calls.

Run:  .venv\\Scripts\\python.exe -m pytest tests\\test_daily_bounds.py -v
"""
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import duckdb
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT))

import articles  # noqa: E402
import briefing  # noqa: E402
from views import find_view  # noqa: E402

DAY = (datetime.utcnow().date() - timedelta(days=1))
DAY_STR = DAY.strftime("%Y-%m-%d")


def dt(hh, mm=0, offset_days=0):
    d = DAY + timedelta(days=offset_days)
    return datetime(d.year, d.month, d.day, hh, mm)


def ts(value):
    return int(value.strftime("%Y%m%d%H%M%S"))


def bounds():
    start = datetime(DAY.year, DAY.month, DAY.day, 0, 0)
    end = datetime(DAY.year, DAY.month, DAY.day, 23, 59, 59)
    return ts(start), ts(end), start, end


def test_radar_discovery_uses_topic_and_window_before_shortlisting(con, monkeypatch):
    import radar_discovery

    monkeypatch.setattr(radar_discovery, "_gal_table", lambda *args, **kwargs: "gal_recent")
    cited = "late.test/a"
    con.execute("INSERT INTO article_tags VALUES (?, ?, 'gal', ?)",
                [cited, find_view("semiconductors")["tag_category"], ts(dt(23, 50))])
    as_of = dt(23, 59)
    global_candidates = radar_discovery.discover(con, "", as_of)
    assert any(row["url"] == cited for row in global_candidates)
    assert all("after.test" not in row["url"] for row in global_candidates)
    chips = radar_discovery.discover(con, "semiconductors", as_of)
    assert [row["url"] for row in chips] == [cited]
    assert radar_discovery.discover(con, "semiconductors", as_of, [chips[0]["link"]]) == []
    with pytest.raises(ValueError, match="Under the Radar"):
        radar_discovery.discover(con, "nonexistent-topic", as_of)


def test_radar_replay_does_not_use_future_or_unselected_history(con, monkeypatch):
    import sqlite3

    import radar_discovery

    link = "/event/c_example"
    monkeypatch.setattr(radar_discovery, "discover",
                        lambda *args: [{"link": link, "url": "https://example.test/"}])
    with sqlite3.connect(":memory:") as history:
        history.execute("""CREATE TABLE briefing_history (
            id INTEGER PRIMARY KEY, view_id TEXT, product TEXT, generated_at TEXT, sources_json TEXT
        )""")
        history.executemany("INSERT INTO briefing_history VALUES (?, '_all', ?, ?, ?)", [
            (1, "now", "2026-12-24 20:00:00", json.dumps([{"link": link, "chosen": True}])),
            (2, "daily", "2026-12-24 22:00:00", json.dumps([{"link": link, "chosen": False}])),
            (3, "now", "2026-12-25 01:00:00", json.dumps([{"link": link, "chosen": True}])),
        ])
        result = radar_discovery.replay(con, history, "", datetime(2026, 12, 25))
    assert result["main_generated_at"] == "2026-12-24 20:00:00"
    assert result["history_rows"] == 2
    assert [r["generated_at"] for r in result["candidates"][0]["earlier_coverage"]] == [
        "2026-12-24 20:00:00"
    ]


def _insert_art(db, url, when, title, desc, outlet="Wire", published=None):
    pub = ts(published) if published else ts(when)
    db.execute("INSERT INTO gal_recent VALUES (?,?,?,?,?,?,NULL,?, 'en')",
               [url, ts(when), pub, url.split("/")[0], outlet, title, desc])


def test_radar_dedupe_collapses_wire_copies(con, monkeypatch):
    import radar_discovery

    monkeypatch.setattr(radar_discovery, "_gal_table", lambda *a, **k: "gal_recent")
    as_of = dt(23, 59)
    lead = "The US president said he will sign legislation restricting chip exports."
    _insert_art(con, "w1.test/a", dt(20),
                "Trump to sign bill restricting China's access to AI chips", lead, "Wire A")
    _insert_art(con, "w2.test/b", dt(21),
                "Trump to sign bill restricting China's access to AI chips; Beijing threatens retaliation",
                lead, "Wire B")
    _insert_art(con, "w3.test/c", dt(22),
                "Trump to sign bill restricting China's access to AI chips | Cedar News",
                lead, "Wire C")
    _insert_art(con, "distinct.test/d", dt(23),
                "Nvidia cuts Jensen Huang's salary to one dollar",
                "The chipmaker cut its chief executive's salary to a single dollar in a filing.", "Wire D")
    result = radar_discovery.discover(con, "", as_of)
    trump = [r for r in result if "Trump to sign" in r["title"]]
    assert len(trump) == 1
    assert any("Nvidia cuts" in r["title"] for r in result)


def test_radar_drops_stale_recrawl(con, monkeypatch):
    import radar_discovery

    monkeypatch.setattr(radar_discovery, "_gal_table", lambda *a, **k: "gal_recent")
    as_of = dt(23, 59)
    _insert_art(con, "stale.test/a", dt(20), "2022 Awards ceremony set to hold",
                "An award ceremony first reported years ago and recrawled today.",
                "Wire", published=dt(20, offset_days=-400))
    _insert_art(con, "fresh.test/b", dt(21), "Fresh development today",
                "A genuinely new specialist development reported within the window.", "Wire")
    result = radar_discovery.discover(con, "", as_of)
    assert all("stale.test" not in r["url"] for r in result)
    assert any("fresh.test" in r["url"] for r in result)


def test_radar_drops_securityfocus_boilerplate_stubs(con, monkeypatch):
    import radar_discovery

    monkeypatch.setattr(radar_discovery, "_gal_table", lambda *a, **k: "gal_recent")
    as_of = dt(23, 59)
    _insert_art(con, "https://www.securityfocus.com/cve/CVE-2026-144980", dt(20),
                "CVE-2026-144980 - CVSS 8.7 HIGH",
                "Vulnerability intelligence and regulatory resources for Product Security Incident Response Teams.",
                "PSIRT.COM")
    _insert_art(con, "https://infoworld.test/article/1", dt(21),
                "Critical auth bypass patched in open-source proxy",
                "Maintainers shipped an emergency security release addressing an unauthenticated bypass.",
                "InfoWorld")
    diag = radar_discovery.diagnose(con, "", as_of)
    assert all("securityfocus.com" not in r["url"] for r in diag["kept"])
    assert any(d["reason"] == "stub" and "securityfocus.com" in d["url"] for d in diag["dropped"])


def test_radar_keeps_recent_gdelt_date_lag(con, monkeypatch):
    # GDELT's published_at ("date") field often lags a real article by a week
    # or two. A ~10-day gap is NOT a stale recrawl and must stay in the pool.
    import radar_discovery

    monkeypatch.setattr(radar_discovery, "_gal_table", lambda *a, **k: "gal_recent")
    as_of = dt(23, 59)
    _insert_art(con, "lag.test/a", dt(21), "Current development with lagging date field",
                "A fresh story whose parsed publication date lags by ten days.",
                "Wire", published=dt(21, offset_days=-10))
    result = radar_discovery.discover(con, "", as_of)
    assert any("lag.test" in r["url"] for r in result)


def test_radar_drops_aggregator_domains(con, monkeypatch):
    import radar_discovery

    monkeypatch.setattr(radar_discovery, "_gal_table", lambda *a, **k: "gal_recent")
    as_of = dt(23, 59)
    _insert_art(con, "newsnow.co.uk/h/microchips", dt(20),
                "Microchips News | Breaking News & Top Stories",
                "Aggregated headlines from across the web, updated continuously.", "NewsNow")
    _insert_art(con, "real.test/b", dt(21), "Real specialist development",
                "A real specialist development with a concrete consequence.", "Real Outlet")
    result = radar_discovery.discover(con, "", as_of)
    assert all("newsnow.co.uk" not in r["url"] for r in result)
    assert any("real.test" in r["url"] for r in result)


def test_radar_excludes_same_story_as_main_by_title(con, monkeypatch):
    import radar_discovery

    monkeypatch.setattr(radar_discovery, "_gal_table", lambda *a, **k: "gal_recent")
    as_of = dt(23, 59)
    _insert_art(con, "dup.test/a", dt(20),
                "Trump to sign bill restricting China's access to AI chips",
                "The president will sign the chip export bill, according to sources.", "Wire")
    _insert_art(con, "keep.test/b", dt(21), "Unrelated fresh development",
                "A fresh unrelated development with a clear consequence today.", "Wire")
    result = radar_discovery.discover(
        con, "", as_of,
        main_titles=["Trump to sign bill restricting China's access to AI chips; Beijing threatens retaliation"],
    )
    assert all("dup.test" not in r["url"] for r in result)
    assert any("keep.test" in r["url"] for r in result)


@pytest.fixture
def con(monkeypatch):
    db = duckdb.connect(":memory:")
    db.execute("""CREATE TABLE gal_recent (url VARCHAR, crawled_at BIGINT, published_at BIGINT,
      domain VARCHAR, outlet_name VARCHAR, title VARCHAR, image VARCHAR, description VARCHAR,
      language VARCHAR)""")
    db.execute("""CREATE TABLE clusters (cluster_id VARCHAR, rep_url VARCHAR, title VARCHAR,
      image VARCHAR, size INTEGER, first_seen BIGINT, latest_seen BIGINT,
      members_json VARCHAR, status VARCHAR)""")
    db.execute("CREATE TABLE cluster_members (article_url VARCHAR, cluster_id VARCHAR, "
               "similarity REAL, added_at BIGINT)")
    db.execute("CREATE TABLE article_tags (article_id VARCHAR, category VARCHAR, "
               "source_type VARCHAR, crawled_at BIGINT)")

    def art(url, when, title, desc, outlet="Wire", published=None):
        pub = ts(published) if published else ts(when)
        db.execute("INSERT INTO gal_recent VALUES (?,?,?,?,?,?,NULL,?, 'en')",
                   [url, ts(when), pub, url.split("/")[0], outlet, title, desc])

    def member(cid, url, when, title, desc, outlet="Wire"):
        art(url, when, title, desc, outlet)
        db.execute("INSERT INTO cluster_members VALUES (?,?,?,?)",
                   [url, cid, 0.95, ts(when)])
        return {"url": url, "crawled_at": ts(when), "title": title,
                "desc": desc, "outlet": outlet}

    def cluster(cid, rep, members, first, latest, size=5):
        db.execute("INSERT INTO clusters VALUES (?,?,?,NULL,?,?,?,?, 'active')",
                   [cid, rep, members[0]["title"], size, ts(first), ts(latest),
                    json.dumps(members)])

    # 1. coverage only inside the day
    m = [member("c_inside", "inside.test/a", dt(12), "Inside-day development",
                "A development that happened inside the UTC day."),
         member("c_inside", "inside.test/b", dt(15), "Inside-day follow-up",
                "A follow-up also inside the day.")]
    cluster("c_inside", "inside.test/b", m, dt(12), dt(15))

    # 2. coverage inside the day AND after midnight
    m = [member("c_midnight", "late.test/a", dt(23, 50), "Late-night development",
                "A development reported at 23:50 UTC, before midnight."),
         member("c_midnight", "after.test/b", dt(0, 10, offset_days=1),
                "After-midnight follow-up", "This text is after the day and must not leak.")]
    cluster("c_midnight", "after.test/b", m, dt(23, 50), dt(0, 10, offset_days=1))

    # 3. coverage before and after the day, none inside it
    m = [member("c_gap", "before.test/a", dt(10, offset_days=-1), "Before-day story",
                "Coverage from the previous day."),
         member("c_gap", "next.test/b", dt(10, offset_days=1), "Next-day story",
                "Coverage from the following day.")]
    cluster("c_gap", "next.test/b", m, dt(10, offset_days=-1), dt(10, offset_days=1))

    # 4. a singleton inside the day
    art("single.test/a", dt(14), "Unclustered in-day item",
        "A singleton with no cluster at all.", "Independent")

    # 5. a cluster whose 400-member snapshot has no in-day member (fallback path)
    db.execute("INSERT INTO clusters VALUES (?,?,?,NULL,?,?,?,?, 'active')",
               ["c_snapshotless", "snap.test/a", "Snapshotless cluster", 9,
                ts(dt(9)), ts(dt(16)), "[]"])
    member("c_snapshotless", "snap.test/a", dt(16), "Snapshotless in-day report",
           "In-day coverage found through cluster_members, not members_json.")

    monkeypatch.setattr(briefing, "get_db", lambda: db.cursor())
    articles._gal_recent_exists = None
    yield db
    db.close()


def test_global_day_includes_inside_and_cross_midnight_but_not_gaps(con):
    start, end, _s, _e = bounds()
    cards = articles._window_events(con, None, start, end=end)
    titles = {c["title"]: c for c in cards}

    assert "Inside-day development" in titles or "Inside-day follow-up" in titles
    assert "Late-night development" in titles
    assert "After-midnight follow-up" not in titles
    assert "Before-day story" not in titles and "Next-day story" not in titles
    assert "Unclustered in-day item" in titles
    assert "Snapshotless in-day report" in titles

    late = titles["Late-night development"]
    assert late["url"] == "late.test/a"
    assert late["latest_seen"] == ts(dt(23, 50))
    assert "after the day" not in (late["description"] or "").lower()
    assert late["n_sources"] == 1  # only the in-day member counts


@pytest.mark.parametrize("original_in_snapshot", [True, False])
def test_daily_ranks_snapshot_and_all_in_day_rows_together(con, original_in_snapshot):
    start, end, _, _ = bounds()
    original = {"url": "https://reuters.com/report", "title": "Original coverage",
                "crawled_at": ts(dt(9)), "outlet": "Reuters"}
    snapshot = [{"url": "https://local.test/0", "title": "Local coverage",
                 "crawled_at": ts(dt(10))}]
    # One overlapping URL, plus 40 later reports that would crowd out the original.
    rows = [(f"https://local.test/{i}", ts(dt(10, i)), "Local coverage") for i in range(41)]
    if original_in_snapshot:
        snapshot.append(original)  # still available after pruning
    else:
        rows.append((original["url"], original["crawled_at"], original["title"]))
    con.executemany("INSERT INTO cluster_members VALUES (?, 'large', 0.95, ?)",
                    [(url, seen) for url, seen, _ in rows])
    con.executemany("INSERT INTO gal_recent VALUES (?, ?, NULL, NULL, NULL, ?, NULL, NULL, 'en')", rows)
    row = ("large", None, None, None, 402, ts(dt(9)), ts(dt(10, 40)), json.dumps(snapshot))
    card = articles._inday_cluster_card(con, row, start, end)
    assert card["url"] == original["url"]
    assert card["title"] == original["title"]
    assert card["n_sources"] == 42
    assert card["first_seen"] == ts(dt(9))
    assert card["latest_seen"] == ts(dt(10, 40))


def test_cross_midnight_cluster_is_not_also_a_singleton(con):
    start, end, _s, _e = bounds()
    cards = articles._window_events(con, None, start, end=end)
    appearances = [c for c in cards
                   if c["title"] in ("Late-night development", "After-midnight follow-up")]
    assert len(appearances) == 1
    assert appearances[0].get("cluster_id") == "c_midnight"


def test_daily_prompt_carries_no_after_midnight_text_or_time(con):
    events, _name, _desc = briefing._fetch_daily_events("", DAY_STR)
    assert events, "the cross-midnight cluster must be a Daily candidate"
    late = next(e for e in events if e["title"] == "Late-night development")
    assert late["latest_seen"] == ts(dt(23, 50))

    prompt = briefing._build_daily_prompt(events, "Global News", "", DAY_STR)
    assert "Late-night development" in prompt
    assert "After-midnight follow-up" not in prompt
    assert "must not leak" not in prompt


def test_topic_view_metadata_is_day_bounded(con):
    start, end, _s, _e = bounds()
    # In-day tag rows plus an after-midnight tag that the query must exclude.
    for url, when in (("late.test/a", dt(23, 50)),
                      ("inside.test/a", dt(12)),
                      ("inside.test/b", dt(15)),
                      ("after.test/b", dt(0, 10, offset_days=1)),
                      ("before.test/a", dt(10, offset_days=-1)),
                      ("next.test/b", dt(10, offset_days=1)),
                      ("single.test/a", dt(14))):
        con.execute("INSERT INTO article_tags VALUES (?, 'europe', 'gal', ?)",
                    [url, ts(when)])

    cards = articles._window_events(con, find_view("europe"), start, end=end)
    by_title = {c["title"]: c for c in cards}

    assert "Late-night development" in by_title
    assert "After-midnight follow-up" not in by_title
    # Coverage only before/after the day is not part of the topic recap either.
    assert "Before-day story" not in by_title and "Next-day story" not in by_title
    late = by_title["Late-night development"]
    assert late["latest_seen"] == ts(dt(23, 50))
    assert "must not leak" not in (late["description"] or "").lower()
    assert late["n_sources"] == 1

    inside = by_title.get("Inside-day follow-up") or by_title.get("Inside-day development")
    assert inside and inside["latest_seen"] == ts(dt(15))
    assert inside["n_sources"] == 2  # both in-day members count
    assert "Unclustered in-day item" in by_title


def test_feed_path_without_end_keeps_existing_lifetime_metadata(con):
    """end=None must not inherit any day-bounding from the Daily path."""
    start, _end, _s, _e = bounds()
    cards = articles._window_events(con, None, start)   # feed call, no end
    titles = {c["title"]: c for c in cards}

    # The feed's window is a lower bound: a cluster whose latest coverage is
    # after the day is still present, with its lifetime metadata.
    # Both hosts have equal authority. Only the unbounded feed can choose
    # the newer article, even though the cluster row still has the old title.
    latest = titles["After-midnight follow-up"]
    assert latest["url"] == "after.test/b"
    assert latest["latest_seen"] == ts(dt(0, 10, offset_days=1))
    # A cluster with a coverage gap still appears in the feed.
    assert "Next-day story" in titles or "Before-day story" in titles

    for url, when in (("late.test/a", dt(23, 50)),
                      ("after.test/b", dt(0, 10, offset_days=1))):
        con.execute("INSERT INTO article_tags VALUES (?, 'europe', 'gal', ?)",
                    [url, ts(when)])
    feed_topic = articles._window_events(con, find_view("europe"), start)
    late = next(c for c in feed_topic if c.get("cluster_id") == "c_midnight")
    assert late["latest_seen"] == ts(dt(0, 10, offset_days=1))


def test_daily_wire_match_compares_the_same_description_prefix(con):
    start, end, _, _ = bounds()
    title = "City council approves new railway station after long debate"
    description = (
        "The new station will serve commuters from the northern suburbs and connect "
        "the university with the airport for the first time in nearly thirty years. "
        "Work on the project is expected to begin by the end of the year, with the "
        "first trains scheduled to run in early spring two years later. The transportation "
        "committee released the final cost breakdown shortly after the hearing and "
        "promised monthly updates on construction and road closures."
    )
    snapshot = [{"url": "https://local.test/story", "title": title,
                 "desc": description[:300], "crawled_at": ts(dt(9))}]
    url = "https://reuters.com/report"
    con.execute("INSERT INTO cluster_members VALUES (?, 'wire', 0.95, ?)", [url, ts(dt(10))])
    con.execute("INSERT INTO gal_recent VALUES (?, ?, NULL, NULL, NULL, ?, NULL, ?, 'en')",
                [url, ts(dt(10)), title + " today", description])
    row = ("wire", None, None, None, 2, ts(dt(9)), ts(dt(10)), json.dumps(snapshot))
    card = articles._inday_cluster_card(con, row, start, end)
    assert card["n_sources"] == 2
    assert card["original_reports"] == 1
    assert articles.compute_importance([card])[0]["importance"]["source_count"] == 1
