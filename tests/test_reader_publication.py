"""An immutable published copy for the dashboard. Synthetic file databases; no app, no network."""
import json
import subprocess
import sys
import time
from datetime import datetime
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
    assert set(manifest) == {"generation", "published_at", "catalog", "parts"}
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
    assert read(root, "SELECT current_setting('threads')") == [(2,)]
    assert {r[0] for r in read(root, "SELECT index_name FROM duckdb_indexes()")} == {
        "idx_clusters_cluster_id", "idx_cluster_members_article_url"}
    with pytest.raises(duckdb.Error):
        read(root, "DELETE FROM clusters")
    assert not (root / rp.LOCK).exists() and not list(root.glob("*.tmp"))
    assert len([n for n in files(root) if n.endswith(".parquet")]) == 6     # only the daily parts stay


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
    assert events[:opened] == ["hash"] * 6 and events[opened + 1:closed] == []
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
