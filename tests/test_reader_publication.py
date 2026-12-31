"""An immutable published copy for the dashboard. Synthetic file databases; no app, no network."""
import gc
import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import duckdb
import pytest
from flask import Flask

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT))

import articles  # noqa: E402
import db  # noqa: E402
import reader_store  # noqa: E402
from pipeline import reader_publication as rp  # noqa: E402
from pipeline.build_gal_recent import GAL_RECENT_SCHEMA  # noqa: E402
from pipeline.cluster_schema import create_cluster_tables  # noqa: E402
from pipeline.schema import create_tables  # noqa: E402
from routes import api_feed, pages  # noqa: E402

CID = "c0000000000000a"
RECENT_COLUMNS = ("url, crawled_at, published_at, domain, outlet_name, outlet_logo, outlet_twitter, "
                  "title, image, description, language, author")


def add(con, name, day, *, hour=12, language="en", title=None, tag=True):
    url, at = f"https://paper.test/{name}", day * 1000000 + hour * 10000
    for table in ("gal", "gal_recent"):
        con.execute(f"INSERT INTO {table} ({RECENT_COLUMNS}) VALUES (?, ?, ?, 'paper.test', 'Paper', NULL, NULL, "
                    "?, NULL, ?, ?, NULL)",
                    [url, at, at, title or f"Headline about {name} from the harbour", f"About {name}.", language])
    if tag:
        con.execute("INSERT INTO article_tags VALUES (?, 'gal', 'us', 'keyword', 'x', ?)", [url, at])
        con.execute("INSERT INTO fda_match_cache (article_id, source_type, crawled_at) VALUES (?, 'gal', ?)",
                    [url, at])
    return url, at


def make_source(path):
    with duckdb.connect(str(path)) as con:
        create_tables(con)
        create_cluster_tables(con)
        con.execute(GAL_RECENT_SCHEMA)
        first = add(con, "bridge", 20261227)
        second = add(con, "ferry", 20261228)
        add(con, "pont", 20261228, language="fr", hour=13)
        add(con, "mill", 20261229)
        add(con, "quay", 20261229, hour=14, tag=False)
        members = [{"url": u, "title": "Report", "crawled_at": at} for u, at in (first, second)]
        con.execute("INSERT INTO clusters (cluster_id, rep_url, title, size, first_seen, latest_seen, "
                    "members_json) VALUES (?, ?, 'Harbour event reported by two outlets', 2, ?, ?, ?)",
                    [CID, first[0], first[1], second[1], json.dumps(members)])
        con.execute("INSERT INTO cluster_members VALUES (?, ?, 1, ?), (?, ?, 1, ?)",
                    [first[0], CID, first[1], second[0], CID, second[1]])
        con.execute('INSERT INTO gkg ("GKGRECORDID", "V1DATE", "V2SOURCECOMMONNAME", "V2ENHANCEDPERSONS") '
                    "VALUES ('g1', 20261229120000, 'paper.test', 'Ada Lovelace,1')")
    return path


def change(path, *statements):
    with duckdb.connect(str(path)) as con:
        for statement in statements:
            con.execute(statement)


def grow(path, name, day, **kwargs):
    with duckdb.connect(str(path)) as con:
        add(con, name, day, **kwargs)


@pytest.fixture
def source(tmp_path):
    return make_source(tmp_path / "pipeline.duckdb")


@pytest.fixture
def root(tmp_path):
    return tmp_path / "published"


def read(root, sql):
    con = rp.connect(root)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def parts(root, table="gal"):
    return {int(d): p["file"] for d, p in rp.current(root)["parts"][table]["days"].items()}


def files(root):
    return sorted(p.name for p in root.iterdir() if p.is_file())


# --- what a publication holds ---------------------------------------------------

def test_a_publication_is_complete_and_read_only(source, root):
    generation = rp.publish(source, root)
    manifest = rp.current(root)
    assert set(manifest) == {"generation", "published_at", "sequence", "catalog", "parts"}
    assert manifest["generation"] == generation and abs(manifest["published_at"] - time.time()) < 60
    assert sorted(parts(root)) == [20261227, 20261228, 20261229] == sorted(parts(root, "gal_recent"))
    with duckdb.connect(str(source), read_only=True) as con:
        expected = {t: con.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in rp.TABLES}
    assert {t: read(root, f"SELECT count(*) FROM {t}")[0][0] for t in rp.TABLES} == expected
    columns = {t: [c[0] for c in read(root, f"DESCRIBE {t}")] for t in ("gal", "gkg")}
    assert columns["gal"][-1] == "rowid" and "loaded_at" in columns["gal"]
    assert columns["gkg"] == list(rp.GKG_COLUMNS)
    ids = [r[0] for r in read(root, "SELECT rowid FROM gal ORDER BY rowid")]
    assert len(set(ids)) == 5 and {i // rp.ROWS_PER_DAY for i in ids} == set(parts(root))
    assert read(root, "SELECT current_setting('threads')") == [(4,)]
    assert {r[0] for r in read(root, "SELECT index_name FROM duckdb_indexes()")} == {
        "idx_clusters_cluster_id", "idx_cluster_members_article_url",
        "idx_cluster_members_cluster_id", "idx_article_tags_article_id"}
    with pytest.raises(duckdb.Error):
        read(root, "DELETE FROM clusters")
    assert not (root / rp.LOCK).exists() and not list(root.glob("*.tmp"))
    assert len([n for n in files(root) if n.endswith(".parquet")]) == 7     # only the daily parts stay


def test_quotes_in_paths_are_handled(tmp_path, source):
    root = tmp_path / "reader's copy"
    rp.publish(source, root)
    assert read(root, "SELECT count(*) FROM gal") == [(5,)]


@pytest.mark.parametrize("view", [{"kind": "tag_match", "tag_category": "us"}, {"kind": "fda_match"}, None],
                         ids=["tag", "fda", "global"])
@pytest.mark.parametrize("recent", [False, True], ids=["gal", "gal_recent"])
def test_feed_candidates_match_the_source(source, root, monkeypatch, view, recent):
    rp.publish(source, root)
    monkeypatch.setattr(articles, "_gal_recent_exists", None)
    cutoff = 20261227000000
    monkeypatch.setattr(articles, "_hours_cutoff", lambda hours: 0 if recent else 99999999999999)

    def cards(con):
        found = articles._window_events(con, view, cutoff)
        con.close()
        return [(c["title"], c["url"], c.get("cluster_id"), c.get("n_sources")) for c in found]

    original = cards(duckdb.connect(str(source), read_only=True))
    assert original and cards(rp.connect(root)) == original


def test_aggregates_are_precomputed_and_match_the_source(source, root):
    change(source, f"INSERT INTO gal ({RECENT_COLUMNS}) SELECT 'https://bulk.test/' || range, 20261227120000, "
                   "NULL, 'bulk.test', 'Bulk', NULL, NULL, 'Bulk headline', NULL, NULL, 'es', NULL "
                   "FROM range(1000)")
    rp.publish(source, root)
    with duckdb.connect(str(source), read_only=True) as con:
        stats, facets = rp.query_stats(con), rp.query_gal_facets(con)
    con = rp.connect(root)
    assert rp.read_precomputed(con, "stats") == stats
    assert rp.read_precomputed(con, "gal_facets") == facets and facets["languages"] == [["es", 1000]]
    con.close()


# --- locks and pinning -----------------------------------------------------------

HOLD = """
import sys, time, pathlib, duckdb
con = duckdb.connect(sys.argv[1])
pathlib.Path(sys.argv[2]).touch()
deadline = time.time() + 60
while not pathlib.Path(sys.argv[3]).exists() and time.time() < deadline:
    time.sleep(0.05)
"""


def test_readers_work_while_the_pipeline_is_written_and_a_blocked_publish_changes_nothing(
        tmp_path, source, root, monkeypatch):
    generation = rp.publish(source, root)
    before = files(root)
    ready, release = tmp_path / "ready", tmp_path / "release"
    writer = subprocess.Popen([sys.executable, "-c", HOLD, str(source), str(ready), str(release)])
    try:
        deadline = time.time() + 60
        while not ready.exists() and time.time() < deadline:
            time.sleep(0.05)
        monkeypatch.setenv("GDELT_READER_ROOT", str(root))
        monkeypatch.setattr(db, "DB_PATH", source)
        con = db.get_db()
        assert con.execute("SELECT count(*) FROM gal").fetchone()[0] == 5
        con.close()
        with pytest.raises(duckdb.IOException):
            rp.publish(source, root)
    finally:
        release.touch()
        writer.wait(timeout=60)
    assert rp.current(root)["generation"] == generation and files(root) == before


def test_an_open_reader_keeps_its_generation(source, root, monkeypatch):
    monkeypatch.setenv("GDELT_READER_ROOT", str(root))
    first = rp.publish(source, root)
    old = db.get_db()
    assert articles._data_version() == first
    grow(source, "late", 20261229, hour=15)
    second = rp.publish(source, root)
    new = db.get_db()
    assert articles._data_version() == second != first
    assert old.execute("SELECT count(*) FROM gal").fetchone()[0] == 5
    assert new.execute("SELECT count(*) FROM gal").fetchone()[0] == 6
    old.close()
    new.close()


# --- incremental publication ------------------------------------------------------

def test_unchanged_days_are_reused_and_only_named_or_grown_days_copied(source, root):
    rp.publish(source, root)
    first = parts(root)
    rp.publish(source, root, dirty_days=[])
    assert parts(root) == first                                   # nothing to copy
    rp.publish(source, root)
    assert not set(parts(root).values()) & set(first.values())    # a full refresh copies all
    second = parts(root)

    change(source, "UPDATE gal SET title = 'Corrected harbour headline' WHERE url LIKE '%bridge'")
    rp.publish(source, root, dirty_days=[])
    assert parts(root) == second                                  # same count: not noticed unnamed
    rp.publish(source, root, dirty_days=[20261227])
    assert parts(root)[20261227] != second[20261227] and parts(root)[20261228] == second[20261228]
    assert read(root, "SELECT count(*) FROM gal WHERE title = 'Corrected harbour headline'") == [(1,)]
    third = parts(root)

    grow(source, "late-arrival", 20261228, hour=18)
    rp.publish(source, root, dirty_days=[])
    assert parts(root)[20261228] != third[20261228] and parts(root)[20261229] == third[20261229]
    assert all((root / name).is_file() for name in first.values())       # old generations stay


def test_a_pruned_day_is_dropped(source, root):
    rp.publish(source, root)
    change(source, "DELETE FROM gal WHERE crawled_at < 20261228000000",
           "DELETE FROM gal_recent WHERE crawled_at < 20261228000000")
    rp.publish(source, root, dirty_days=[])
    assert sorted(parts(root)) == [20261228, 20261229] and read(root, "SELECT count(*) FROM gal") == [(4,)]


@pytest.mark.parametrize("damage", ["same size", "truncated", "missing", "schema"])
def test_a_part_that_cannot_be_trusted_is_copied_again(source, root, damage):
    rp.publish(source, root)
    first = parts(root)
    path = root / first[20261227]
    body = path.read_bytes()
    if damage == "same size":
        path.write_bytes(body[:100] + bytes(len(body) - 100))
    elif damage == "truncated":
        path.write_bytes(body[:100])
    elif damage == "missing":
        path.unlink()
    else:
        change(source, "ALTER TABLE gal ADD COLUMN extra VARCHAR")
    rp.publish(source, root, dirty_days=[])
    assert parts(root)[20261227] != first[20261227] and read(root, "SELECT count(*) FROM gal") == [(5,)]
    assert (parts(root)[20261228] == first[20261228]) is (damage != "schema")


# --- refusing to publish -----------------------------------------------------------

@pytest.mark.parametrize(("statements", "reason"), [
    (["INSERT INTO cluster_members VALUES ('https://x.test/1', 'nowhere', 1, 1)"], "without a cluster"),
    (["DELETE FROM gal"], "gal is empty"),
    (["DELETE FROM gal_recent"], "gal_recent is empty"),
    (["DELETE FROM clusters", "DELETE FROM cluster_members"], "clusters is empty"),
    (["DELETE FROM gal_recent WHERE url LIKE '%quay'"], "different times"),
    (["DELETE FROM gal WHERE url LIKE '%quay'", "DELETE FROM gal_recent WHERE url LIKE '%quay'"], "older than"),
    (["UPDATE gal SET crawled_at = NULL WHERE url LIKE '%quay'"], "without a time"),
    (["DROP TABLE fda_regulatory_events"], "source lacks: fda_regulatory_events"),
], ids=["orphan", "no gal", "no recent", "no clusters", "mismatch", "regression", "null time", "missing table"])
def test_a_bad_source_leaves_the_current_publication(source, root, statements, reason):
    generation = rp.publish(source, root)
    before = files(root)
    change(source, *statements)
    with pytest.raises(rp.PublicationError, match=reason):
        rp.publish(source, root, dirty_days=[20261229])
    assert rp.current(root)["generation"] == generation and files(root) == before
    assert read(root, "SELECT count(*) FROM gal") == [(5,)]


def test_a_failure_at_the_swap_leaves_the_old_publication(source, root, monkeypatch):
    generation = rp.publish(source, root)
    before = files(root)
    monkeypatch.setattr(rp.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(OSError):
        rp.publish(source, root)
    assert rp.current(root)["generation"] == generation and files(root) == before


def test_an_abandoned_lock_fails_closed_and_is_left_alone(source, root):
    root.mkdir()
    (root / rp.LOCK).write_text("123")
    with pytest.raises(rp.PublicationError, match="another publisher"):
        rp.publish(source, root)
    assert (root / rp.LOCK).read_text() == "123" and files(root) == [rp.LOCK]


def test_the_root_must_be_apart_from_the_source(source, tmp_path):
    for root in (source, source / "inside", source.parent):
        with pytest.raises(rp.PublicationError, match="apart"):
            rp.publish(source, root)
    with pytest.raises(rp.PublicationError, match="not found"):
        rp.publish(tmp_path / "absent.duckdb", tmp_path / "out")


def test_the_command_line_takes_explicit_paths(source, root):
    command = [sys.executable, "-m", "pipeline.reader_publication", "--source", str(source), "--root", str(root)]
    done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0 and done.stdout.strip() == rp.current(root)["generation"]
    first = parts(root)
    done = subprocess.run(command + ["--dirty-day", "20261229"], cwd=ROOT, capture_output=True, timeout=120)
    assert done.returncode == 0 and parts(root)[20261227] == first[20261227] != parts(root)[20261229]
    assert subprocess.run(command[:3], cwd=ROOT, capture_output=True, timeout=120).returncode == 2


# --- failing closed -----------------------------------------------------------------

def manifest_edit(root, edit):
    data = json.loads((root / rp.MANIFEST).read_text())
    edit(data)
    (root / rp.MANIFEST).write_text(json.dumps(data))


def first_part(data):
    return next(iter(data["parts"]["gal"]["days"].values()))


DAMAGE = {
    "absent": lambda root: (root / rp.MANIFEST).unlink(),
    "junk": lambda root: (root / rp.MANIFEST).write_text("{"),
    "missing part": lambda root: (root / parts(root)[20261228]).unlink(),
    "truncated part": lambda root: (root / parts(root)[20261228]).write_bytes(b"x"),
    "missing catalog": lambda root: (root / rp.current(root)["catalog"]).unlink(),
    "corrupt catalog": lambda root: (root / rp.current(root)["catalog"]).write_bytes(b"not a database" * 100),
    "escaping catalog": lambda root: manifest_edit(root, lambda d: d.update(catalog="../pipeline.duckdb")),
    "escaping part": lambda root: manifest_edit(root, lambda d: first_part(d).update(file="../pipeline.duckdb")),
    "bad generation": lambda root: manifest_edit(root, lambda d: d.update(generation="../x")),
}


@pytest.mark.parametrize("damage", DAMAGE.values(), ids=DAMAGE)
def test_an_unusable_publication_never_falls_back_to_the_pipeline(source, root, monkeypatch, caplog, damage):
    rp.publish(source, root)
    damage(root)
    monkeypatch.setenv("GDELT_READER_ROOT", str(root))
    monkeypatch.setattr(db, "DB_PATH", source)
    opened = []
    real = duckdb.connect
    monkeypatch.setattr(db.duckdb, "connect", lambda path, *a, **k: opened.append(str(path)) or real(path, *a, **k))
    assert db.get_db() is None
    assert str(source) not in opened
    assert "reader publication unavailable" in caplog.text and str(root) not in caplog.text


def test_disabled_mode_reads_the_pipeline_database(source, monkeypatch):
    monkeypatch.delenv("GDELT_READER_ROOT", raising=False)
    monkeypatch.setattr(db, "DB_PATH", source)
    con = db.get_db()
    assert con.execute("SELECT count(*) FROM gal").fetchone()[0] == 5
    con.close()


# --- the routes ----------------------------------------------------------------------

@pytest.fixture
def client(source, root, monkeypatch):
    rp.publish(source, root)
    monkeypatch.setenv("GDELT_READER_ROOT", str(root))
    monkeypatch.setattr(api_feed, "_stats_cache", {"at": 0.0, "data": None, "version": None})
    monkeypatch.setattr(api_feed, "_facets_cache", {"at": 0.0, "data": None})
    app = Flask(__name__, template_folder=str(ROOT / "dashboard" / "templates"))
    app.register_blueprint(api_feed.bp)
    app.register_blueprint(pages.bp)
    return app.test_client()


def test_stats_and_facets_come_from_the_publication_and_follow_it(client, source, root, monkeypatch):
    statements = []
    real = rp.connect

    class Watched:
        def __init__(self, con):
            self.con = con

        def execute(self, sql, *args):
            statements.append(sql)
            return self.con.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self.con, name)

    monkeypatch.setattr(db.reader_publication, "connect", lambda path: Watched(real(path)))
    stats = client.get("/api/stats").json
    assert (stats["gal_articles"], stats["gkg_articles"], stats["gal_latest_date"]) == (5, 1, "2026-12-29")
    assert client.get("/api/gal_facets").json == {"languages": [], "total": 5,
                                                  "top_outlets": [{"name": "Paper", "count": 5}]}
    assert statements and all("reader_stats" in s for s in statements)
    grow(source, "late", 20261229, hour=15)
    rp.publish(source, root)
    assert client.get("/api/stats").json["gal_articles"] == 6
    assert client.get("/api/gal_facets").json["total"] == 6


def test_a_recent_saved_event_does_not_hide_the_current_publication(client, monkeypatch):
    reader_store.save("event", CID, {"row": [CID, None, "Saved earlier", None, 1, None, None,
                                             json.dumps([{"url": "https://paper.test/x"}])]})
    page = client.get(f"/event/{CID}").get_data(as_text=True)
    assert "Harbour event reported by two outlets" in page and "Saved earlier" not in page


# --- yielding, strictness and cold starts ------------------------------------------

@pytest.mark.parametrize("after", [0, 1, 3], ids=["at open", "after one copy", "mid way"])
def test_a_waiting_writer_stops_the_publisher(source, root, monkeypatch, after):
    generation = rp.publish(source, root)
    before, asked = files(root), []
    monkeypatch.setattr(rp, "writer_waiting", lambda path: asked.append(path) or len(asked) > after)
    with pytest.raises(rp.PublicationError, match="writer waiting"):
        rp.publish(source, root)
    assert rp.current(root)["generation"] == generation and files(root) == before
    assert asked[0] == source.resolve()


def test_reused_parts_are_hashed_before_the_source_opens_and_new_ones_after(source, root, monkeypatch):
    rp.publish(source, root)
    grow(source, "late", 20261229, hour=15)
    events = []
    real_hash, real_connect = rp._hash, duckdb.connect

    def connect(path, *args, **kwargs):
        con = real_connect(path, *args, **kwargs)
        if Path(path) != source.resolve():
            return con

        class Source:
            def __getattr__(self, name):
                return getattr(con, name)

            def close(self):
                events.append("source closed")
                con.close()

        events.append("source opened")
        return Source()

    monkeypatch.setattr(rp, "_hash", lambda path: events.append("hash") or real_hash(path))
    monkeypatch.setattr(rp.duckdb, "connect", connect)
    rp.publish(source, root, dirty_days=[])
    opened, closed = events.index("source opened"), events.index("source closed")
    assert events[:opened] == ["hash"] * 7 and events[opened + 1:closed] == []
    assert events[closed + 1:] == ["hash"] * 2            # the grown day, in both tables


def test_a_later_time_in_an_unnamed_day_is_refused(source, root):
    generation = rp.publish(source, root)
    for table in ("gal", "gal_recent"):
        change(source, f"UPDATE {table} SET crawled_at = 20261229200000 WHERE url LIKE '%quay'")
    with pytest.raises(rp.PublicationError, match="does not end where"):
        rp.publish(source, root, dirty_days=[])
    assert rp.current(root)["generation"] == generation


def test_a_failed_count_is_never_published_as_an_empty_corpus(source, root, monkeypatch):
    generation = rp.publish(source, root)
    before = files(root)

    class NoGal:
        def execute(self, sql, *args):
            if "FROM gal" in sql:
                raise duckdb.IOException("unreadable")
            return self

        def fetchone(self):
            return (0, None, None, 0)

    assert rp.query_stats(NoGal())["gal"] == [0, None, 0, None]
    real = rp.query_stats

    def stats(con, *, strict=False):
        assert strict
        return real(NoGal(), strict=strict)

    monkeypatch.setattr(rp, "query_stats", stats)
    with pytest.raises(duckdb.IOException):
        rp.publish(source, root)
    assert rp.current(root)["generation"] == generation and files(root) == before


def test_a_part_must_be_named_for_its_table_and_day(source, root):
    rp.publish(source, root)
    recent = parts(root, "gal_recent")[20261227]
    manifest_edit(root, lambda d: d["parts"]["gal"]["days"]["20261227"].update(file=recent))
    with pytest.raises(rp.PublicationError):
        rp.current(root)


def test_a_failed_cleanup_still_releases_the_lock(source, root, monkeypatch):
    rp.publish(source, root)
    monkeypatch.setattr(rp.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("disk")))
    real = Path.unlink

    def stubborn(self, *args, **kwargs):
        if self.suffix == ".duckdb":
            raise PermissionError("held")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", stubborn)
    with pytest.raises(OSError, match="disk"):
        rp.publish(source, root)
    assert not (root / rp.LOCK).exists()


def test_a_cold_front_page_reads_the_publication_while_the_source_is_unavailable(
        client, source, monkeypatch):
    source.rename(source.with_suffix(".gone"))
    monkeypatch.setattr(db, "DB_PATH", source)
    monkeypatch.setattr(api_feed, "_feed_cache", {})
    monkeypatch.setattr(articles, "_feed_cache", api_feed._feed_cache)
    monkeypatch.setattr(articles, "_gal_recent_exists", None)
    monkeypatch.setattr(articles, "_hours_cutoff", lambda hours: 20261201000000)
    with client.application.test_request_context("/"):
        data = pages._ssr_feed("", "24")
    assert any("quay" in a["url"] for a in data["articles"]) and "snapshot_age_s" not in data
    assert api_feed._feed_cache                              # the next visitor hits it
    with client.application.test_request_context("/"):
        assert pages._ssr_feed("custom-1", "24") is None and pages._ssr_feed("", "720") is None


# --- content-based incremental -------------------------------------------------------

def test_incremental_sees_a_correction_that_keeps_the_count(source, root):
    rp.publish(source, root, incremental=True)
    first = parts(root)
    rp.publish(source, root, incremental=True)
    assert parts(root) == first                                       # nothing changed
    change(source, "UPDATE gal SET description = 'Corrected.' WHERE url LIKE '%bridge'")
    rp.publish(source, root, incremental=True)
    assert parts(root)[20261227] != first[20261227] and parts(root)[20261228] == first[20261228]
    assert read(root, "SELECT count(*) FROM gal WHERE description = 'Corrected.'") == [(1,)]
    second = parts(root)
    rp.publish(source, root, incremental=True, dirty_days=[20261229])     # a named day is still copied
    assert parts(root)[20261229] != second[20261229] and parts(root)[20261228] == second[20261228]


def test_parts_without_a_recorded_signature_are_never_assumed_unchanged(source, root):
    rp.publish(source, root)
    first = parts(root)
    rp.publish(source, root, incremental=True)
    assert not set(parts(root).values()) & set(first.values())
    assert all("signature" in p for p in rp.current(root)["parts"]["gal"]["days"].values())


# --- freshness ---------------------------------------------------------------------

@pytest.mark.parametrize(("minutes_after", "reason"), [
    (10, None), (59, None), (61, "stale"), (-4, None), (-6, "future"),
])
def test_the_newest_article_must_be_recent_when_asked(source, root, monkeypatch, minutes_after, reason):
    newest = datetime(2026, 12, 29, 14, tzinfo=timezone.utc)
    monkeypatch.setattr(rp, "_utcnow", lambda: newest + timedelta(minutes=minutes_after))
    if reason is None:
        assert rp.publish(source, root, max_age_minutes=60)
        return
    with pytest.raises(rp.PublicationError, match=reason):
        rp.publish(source, root, max_age_minutes=60)
    assert not (root / rp.MANIFEST).exists() and not list(root.glob("*.parquet"))


# --- retention ---------------------------------------------------------------------

def catalogs(root):
    return {p.name for p in root.glob("catalog-*.duckdb")}


def publish_again(source, root, name, **kwargs):
    grow(source, name, 20261229, hour=15)
    return rp.publish(source, root, dirty_days=[], keep_generations=2, **kwargs)


def test_without_retention_nothing_is_recorded_or_deleted(source, root):
    for _ in range(3):
        rp.publish(source, root)
    assert len(catalogs(root)) == 3 and not list(root.glob("history-*"))
    with pytest.raises(rp.PublicationError, match="at least 2"):
        rp.publish(source, root, keep_generations=1)


def test_only_the_newest_generations_and_what_they_share_are_kept(source, root):
    rp.publish(source, root)
    (root / "notes.txt").write_text("mine")
    (root / f"catalog-{'0' * 32}.duckdb").write_text("unknown")
    (root / f"gal-20200101-{'0' * 32}.parquet").write_text("unknown")
    generations = [publish_again(source, root, f"n{i}") for i in range(4)]     # within one second
    assert catalogs(root) == {f"catalog-{g}.duckdb" for g in generations[-2:]} | {f"catalog-{'0' * 32}.duckdb"}
    assert [p.name for p in root.glob("history-*")] == [f"history-{generations[-2]}.json"]
    assert (root / "notes.txt").read_text() == "mine" and (root / f"gal-20200101-{'0' * 32}.parquet").exists()
    assert read(root, "SELECT count(*) FROM gal") == [(9,)]              # reused older days survive
    previous = json.loads((root / f"history-{generations[-2]}.json").read_text())
    assert all((root / name).is_file() for name in rp._referenced(previous))


def test_an_open_reader_postpones_pruning(source, root):
    rp.publish(source, root)
    reader = rp.connect(root)
    for i in range(3):
        publish_again(source, root, f"n{i}")
    assert len(catalogs(root)) == 4 and reader.execute("SELECT count(*) FROM gal").fetchone() == (5,)
    reader.close()
    reader.close()                                                       # harmless twice
    publish_again(source, root, "after")
    assert len(catalogs(root)) == 2


@pytest.mark.parametrize("release", ["context", "collected"])
def test_a_reader_releases_on_exit_or_collection(source, root, release):
    rp.publish(source, root)
    if release == "context":
        with rp.connect(root) as reader:
            assert rp._advisory_lock(root, exclusive=True) is None
            reader.execute("SELECT 1")
    else:
        rp.connect(root)
        gc.collect()
    fd = rp._advisory_lock(root, exclusive=True)
    assert fd is not None
    os.close(fd)


READ = """
import sys, time, pathlib
sys.path.insert(0, sys.argv[1])
from pipeline import reader_publication as rp
con = rp.connect(pathlib.Path(sys.argv[2]))
pathlib.Path(sys.argv[3]).touch()
deadline = time.time() + 60
while not pathlib.Path(sys.argv[4]).exists() and time.time() < deadline:
    time.sleep(0.05)
print(con.execute("SELECT count(*) FROM gal").fetchone()[0])
"""


def test_a_reader_in_another_process_postpones_pruning(tmp_path, source, root):
    rp.publish(source, root)
    ready, release = tmp_path / "ready", tmp_path / "release"
    reader = subprocess.Popen([sys.executable, "-c", READ, str(ROOT), str(root), str(ready), str(release)],
                              stdout=subprocess.PIPE, text=True)
    try:
        deadline = time.time() + 60
        while not ready.exists() and time.time() < deadline:
            time.sleep(0.05)
        for i in range(3):
            publish_again(source, root, f"n{i}")
        assert len(catalogs(root)) == 4
    finally:
        release.touch()
        out, _ = reader.communicate(timeout=60)
    assert out.strip() == "5"
    publish_again(source, root, "after")
    assert len(catalogs(root)) == 2


@pytest.mark.parametrize("damage", ["junk", "wrong generation", "link", "missing kept part"])
def test_anything_wrong_stops_pruning_before_any_deletion(source, root, caplog, damage):
    rp.publish(source, root)
    publish_again(source, root, "one")
    history = next(root.glob("history-*.json"))
    if damage == "junk":
        (root / f"history-{'1' * 32}.json").write_text("{")
    elif damage == "wrong generation":
        (root / f"history-{'1' * 32}.json").write_text(history.read_text())
    elif damage == "link":
        try:
            (root / f"history-{'1' * 32}.json").symlink_to(history)
        except OSError:
            pytest.skip("symlinks need a privilege here")
    else:
        rp.publish(source, root)                                  # untracked, then break what is current
    before = {p.name for p in root.iterdir()}
    if damage == "missing kept part":
        kept = rp.current(root)
        missing = next(iter(kept["parts"]["gal"]["days"].values()))["file"]
        (root / missing).unlink()
        with pytest.raises(rp.PublicationError, match="lacks"):
            rp._prune(root, kept, 2)
        assert {p.name for p in root.iterdir()} == before - {missing}
        return
    with caplog.at_level(logging.WARNING):
        generation = publish_again(source, root, "two")
    assert rp.current(root)["generation"] == generation and "not pruned" in caplog.text
    assert before <= {p.name for p in root.iterdir()}


def test_a_failed_swap_prunes_nothing_and_leaves_no_history(source, root, monkeypatch):
    rp.publish(source, root)
    publish_again(source, root, "one")
    before = files(root)
    real = rp.os.replace
    monkeypatch.setattr(rp.os, "replace", lambda src, dst: (_ for _ in ()).throw(OSError("disk"))
                        if Path(dst).name == rp.MANIFEST else real(src, dst))
    with pytest.raises(OSError, match="disk"):
        publish_again(source, root, "two")
    assert files(root) == before


def test_the_command_line_accepts_the_new_options(source, root):
    command = [sys.executable, "-m", "pipeline.reader_publication", "--source", str(source), "--root", str(root),
               "--incremental", "--keep-generations", "2"]
    for _ in range(3):
        assert subprocess.run(command, cwd=ROOT, capture_output=True, timeout=120).returncode == 0
    assert len(catalogs(root)) == 2
    done = subprocess.run(command + ["--max-age-minutes", "1"], cwd=ROOT, capture_output=True, text=True,
                          timeout=120)
    assert done.returncode != 0 and ("stale" in done.stderr or "future" in done.stderr)


def test_tied_facets_and_global_events_keep_deterministic_order(source, root):
    with duckdb.connect(str(source)) as con:
        for outlet in ("Zeta Wire", "Alpha Wire", "Mid Wire"):
            url = f"https://ex.test/{outlet.split()[0].lower()}"
            for table in ("gal", "gal_recent"):
                con.execute(
                    f"INSERT INTO {table} ({RECENT_COLUMNS}) VALUES "
                    "(?, 20261229150000, 20261229150000, 'ex.test', ?, NULL, NULL, 'Shared headline', NULL, 'desc', 'en', NULL)",
                    [url, outlet],
                )
        for cid in ("c-z", "c-a", "c-m"):
            members = json.dumps([{"url": f"https://ex.test/{cid}", "crawled_at": 20261229150000,
                                   "title": f"Cluster {cid}", "desc": "d", "outlet": "ex.test"}])
            con.execute(
                "INSERT INTO clusters (cluster_id, rep_url, title, size, first_seen, latest_seen, members_json) "
                "VALUES (?, ?, ?, 5, 20261229140000, 20261229150000, ?)",
                [cid, f"https://ex.test/{cid}", f"Cluster {cid}", members],
            )
    rp.publish(source, root)
    with duckdb.connect(str(source), read_only=True) as orig, rp.connect(root) as pub:
        assert rp.query_gal_facets(orig) == rp.read_precomputed(pub, "gal_facets")
        top = [name for name, _ in rp.read_precomputed(pub, "gal_facets")["top_outlets"]]
        tied = [name for name in top if name in ("Alpha Wire", "Mid Wire", "Zeta Wire")]
        assert tied == ["Alpha Wire", "Mid Wire", "Zeta Wire"]

        orig_cards = articles._global_window_events(orig, 20261229000000, cluster_limit=2, singles_limit=2)
        pub_cards = articles._global_window_events(pub, 20261229000000, cluster_limit=2, singles_limit=2)
        assert [c["url"] for c in orig_cards] == [c["url"] for c in pub_cards]


def test_single_pass_search_and_linked_headlines_match_across_source_and_publication(source, root):
    with duckdb.connect(str(source)) as con:
        rows = [
            ("https://news.test/apple-1", 20261229160000, "news.test", "News", "Apple ships update", "details", "en"),
            ("https://news.test/apple-blank", 20261229160001, "news.test", "News", "   ", "Apple mentioned", "en"),
            ("file:///bad-apple", 20261229160002, "news.test", "News", "Apple bad scheme", "desc", "en"),
            ("https://news.test/cafe", 20261229160003, "news.test", "News", "Café opening", "desc", "en"),
            ("https://news.test/pct", 20261229160004, "news.test", "News", "100% Apple growth", "desc", "en"),
        ]
        for url, at, dom, outlet, title, desc, lang in rows:
            for table in ("gal", "gal_recent"):
                con.execute(
                    f"INSERT INTO {table} ({RECENT_COLUMNS}) VALUES "
                    "(?, ?, ?, ?, ?, NULL, NULL, ?, NULL, ?, ?, NULL)",
                    [url, at, at, dom, outlet, title, desc, lang],
                )
    rp.publish(source, root)

    app = Flask(__name__)
    queries = [
        "q=Apple&hours=720&order=date&rollup=0&per_page=10",
        "q=Apple&hours=720&order=date&rollup=0&per_page=10&linked_headlines=1",
        "q=NoSuchTermEver&hours=720&order=date&rollup=0&per_page=10",
        "q=Caf%C3%A9&hours=720&order=date&rollup=0&per_page=10",
        "q=100%25&hours=720&order=date&rollup=0&per_page=10",
    ]
    with duckdb.connect(str(source), read_only=True) as orig, rp.connect(root) as pub:
        for qs in queries:
            with app.test_request_context(f"/api/articles?{qs}"):
                t_orig, r_orig = articles._fetch_gal_plain(orig, articles.request, 10, 1)
                t_pub, r_pub = articles._fetch_gal_plain(pub, articles.request, 10, 1)
                assert (t_orig, r_orig) == (t_pub, r_pub)
        with app.test_request_context("/api/articles?q=Apple&hours=720&order=date&rollup=0&per_page=10&linked_headlines=1"):
            total, got = articles._fetch_gal_plain(pub, articles.request, 10, 1)
            assert total == 2
            assert [r[0] for r in got] == ["https://news.test/pct", "https://news.test/apple-1"]


def test_temp_dir_creates_parent_directory_for_windows_spill(tmp_path):
    fresh = tmp_path / "fresh-root"
    spill = rp._temp_dir(fresh, "catalog-abc")
    assert (fresh / "duckdb_tmp").is_dir()
    assert spill.endswith("/duckdb_tmp/catalog-abc")


def test_gkg_daily_partitioning_reuses_unchanged_days_and_preserves_null_v1date(source, root):
    with duckdb.connect(str(source)) as con:
        con.execute('INSERT INTO gkg ("GKGRECORDID", "V1DATE", "V2SOURCECOMMONNAME") '
                    "VALUES ('g0', 20261228120000, 'old.test'), ('gnull', NULL, 'null.test')")
    first = rp.publish(source, root)
    m1 = rp.current(root)
    assert set(m1["parts"]["gkg"]["days"]) == {"00000000", "20261228", "20261229"}
    assert read(root, "SELECT count(*) FROM gkg") == [(3,)]

    with duckdb.connect(str(source)) as con:
        con.execute('INSERT INTO gkg ("GKGRECORDID", "V1DATE", "V2SOURCECOMMONNAME") '
                    "VALUES ('g2', 20261229180000, 'new.test')")
    second = rp.publish(source, root, dirty_days=[20261229])
    m2 = rp.current(root)
    assert second != first
    assert m2["parts"]["gkg"]["days"]["20261228"] == m1["parts"]["gkg"]["days"]["20261228"]
    assert m2["parts"]["gkg"]["days"]["00000000"] == m1["parts"]["gkg"]["days"]["00000000"]
    assert m2["parts"]["gkg"]["days"]["20261229"]["file"] != m1["parts"]["gkg"]["days"]["20261229"]["file"]
    assert read(root, "SELECT count(*) FROM gkg") == [(4,)]


def test_direct_script_recent_dirty_days_and_retry_busy(source, root, tmp_path, monkeypatch):
    # Direct path execution from an unrelated cwd (mimics Windows Task Scheduler System32 cwd)
    script = ROOT / "pipeline" / "reader_publication.py"
    run = subprocess.run(
        [sys.executable, str(script), "--source", str(source), "--root", str(root),
         "--recent-dirty-days", "2", "--keep-generations", "2"],
        cwd=tmp_path, capture_output=True, text=True, timeout=120,
    )
    assert run.returncode == 0, run.stderr
    assert rp.current(root)["generation"] == run.stdout.strip()

    # _publish_with_retry retries on writer_waiting and succeeds once cleared
    calls = []
    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise rp.PublicationError("writer waiting")
        return "ok-gen"
    monkeypatch.setattr(rp, "publish", flaky)
    monkeypatch.setattr(rp.time, "sleep", lambda _: None)
    assert rp._publish_with_retry(source, root, retry_busy_seconds=10) == "ok-gen"
    assert len(calls) == 2
