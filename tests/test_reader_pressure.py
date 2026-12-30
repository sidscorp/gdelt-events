"""Shorter library holds: narrow feed joins and atomic, bounded GAL loading. Synthetic DuckDB."""
import gzip
import json
import logging
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import duckdb
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import articles  # noqa: E402
import db  # noqa: E402
from pipeline import gal_loader  # noqa: E402
from test_semantic_recovery import cluster_job, load as load  # noqa: E402, F401


# --- narrow joins --------------------------------------------------------------

def library(tmp_path):
    con = duckdb.connect(str(tmp_path / "g.duckdb"))
    con.execute("CREATE TABLE gal(url VARCHAR, crawled_at BIGINT, domain VARCHAR, outlet_name VARCHAR, "
                "title VARCHAR, image VARCHAR, description VARCHAR, language VARCHAR)")
    con.execute("CREATE TABLE article_tags(article_id VARCHAR, source_type VARCHAR, category VARCHAR, "
                "crawled_at BIGINT)")
    con.execute("CREATE TABLE fda_match_cache(article_id VARCHAR, source_type VARCHAR, crawled_at BIGINT)")
    return con


def publish(con, name, day, language="en", tagged=True):
    url, at = f"https://paper.test/{name}", 20261200000000 + day * 1000000
    con.execute("INSERT INTO gal VALUES (?,?,?,?,?,?,?,?)",
                [url, at, "paper.test", "Paper", f"{name} report on day {day} {language}", None, None, language])
    if tagged:
        con.execute("INSERT INTO article_tags VALUES (?, 'gal', 'us', ?)", [url, at])
        con.execute("INSERT INTO fda_match_cache VALUES (?, 'gal', ?)", [url, at])


VIEWS = [{"kind": "tag_match", "tag_category": "us"}, {"kind": "fda_match"}]


@pytest.fixture
def cards(monkeypatch):
    monkeypatch.setattr(articles, "_gal_recent_exists", False)
    monkeypatch.setattr(articles, "_cards_from_gal_rows", lambda con, rows, bounds=None: rows)
    monkeypatch.setattr(articles, "compute_importance", lambda rows: rows)


@pytest.mark.parametrize("view", VIEWS, ids=["tag", "fda"])
def test_a_url_seen_on_several_days_joins_only_its_own_copy(tmp_path, cards, view):
    con = library(tmp_path)
    publish(con, "a", 1)
    publish(con, "a", 2)
    publish(con, "a", 3, tagged=False)
    publish(con, "b", 2)
    rows = articles._window_events(con, view, 20261201000000)
    assert [(r[0][-1], r[1] // 1000000 % 100) for r in rows] == [("a", 2), ("b", 2), ("a", 1)]
    bounded = articles._window_events(con, view, 20261201000000, end=20261201235959)
    assert [r[1] // 1000000 % 100 for r in bounded] == [1]


@pytest.mark.parametrize("view", VIEWS, ids=["tag", "fda"])
def test_the_language_is_chosen_before_the_limit(tmp_path, cards, monkeypatch, view):
    monkeypatch.setattr(articles, "BRIEFING_EVENT_BUFFER", 2)
    con = library(tmp_path)
    for n in range(3):
        publish(con, f"fr{n}", 5, language="fr")
    for n in range(3):
        publish(con, f"en{n}", 2)
    assert [r[7] for r in articles._window_events(con, view, 20261201000000)] == ["en", "en"]
    assert [r[7] for r in articles._window_events(con, view, 20261201000000, en_only=False)] == ["fr", "fr"]


# --- statement limits ------------------------------------------------------------

def test_a_custom_limit_interrupts_and_slow_holds_are_logged(monkeypatch, caplog):
    interrupted = []

    class Con:
        def interrupt(self):
            interrupted.append(True)

    def slow_route():
        cancel = db._arm_statement_timeout(Con(), 0.01)
        time.sleep(0.1)
        cancel()

    monkeypatch.setattr(db, "SLOW_HOLD_S", 0.05)
    with caplog.at_level(logging.WARNING, logger="dashboard.requests"):
        slow_route()
        db._arm_statement_timeout(Con())()
    assert interrupted == [True]
    assert [r.getMessage().split(" by ")[1] for r in caplog.records] == ["slow_route"]


# --- GAL loading -----------------------------------------------------------------

def gal_file(tmp_path, n, url=None):
    path = tmp_path / f"2026122912{n:02d}00.gal.json.gz"
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write(json.dumps({"url": url or f"https://paper.test/{n}", "title": f"Story {n}", "lang": "en"}) + "\n")
    return path


class FixedClock(datetime):
    """Keeps the dated archives inside the mirror's retention window."""

    @classmethod
    def utcnow(cls):
        return cls(2026, 12, 30, 12)


@pytest.fixture
def target(tmp_path, monkeypatch):
    monkeypatch.setattr(gal_loader, "datetime", FixedClock)
    path = tmp_path / "load.duckdb"
    gal_loader._open_gal(path, 1).close()
    return path


def counts(path):
    with duckdb.connect(str(path)) as con:
        present = {r[0] for r in con.execute("SHOW TABLES").fetchall()}
        return tuple(con.execute(f"SELECT count(*) FROM {t}").fetchone()[0] if t in present else 0
                     for t in ("gal", "gal_recent", "_gal_ingest_log"))


def mirror(path, check=""):
    with duckdb.connect(str(path)) as con:
        con.execute("DROP TABLE IF EXISTS gal_recent")
        con.execute(f"CREATE TABLE gal_recent(url VARCHAR {check}, crawled_at BIGINT, published_at BIGINT, "
                    "domain VARCHAR, outlet_name VARCHAR, outlet_logo VARCHAR, outlet_twitter VARCHAR, "
                    "title VARCHAR, image VARCHAR, description VARCHAR, language VARCHAR, author VARCHAR)")


def test_a_failed_mirror_leaves_nothing_and_the_retry_loads_once(tmp_path, target):
    mirror(target, "CHECK (url NOT LIKE '%bad%')")
    path = gal_file(tmp_path, 1, "https://paper.test/bad")
    with duckdb.connect(str(target)) as con:
        with pytest.raises(duckdb.ConstraintException):
            gal_loader.load_gal_file(con, path)
    assert counts(target) == (0, 0, 0)
    mirror(target)
    with duckdb.connect(str(target)) as con:
        assert gal_loader.load_gal_file(con, path) == 1
        assert gal_loader.load_gal_file(con, path) == 0
    assert counts(target) == (1, 1, 1)


def test_the_gal_connection_alone_is_limited(target):
    con = gal_loader._open_gal(target, 1)
    assert con.execute("SELECT current_setting('threads')").fetchone()[0] == 1
    con.close()


def opened_connections(monkeypatch):
    opened = []
    real = gal_loader._open_gal

    def track(path, budget):
        opened.append(budget)
        return real(path, budget)

    monkeypatch.setattr(gal_loader, "_open_gal", track)
    return opened


@pytest.mark.parametrize(("files", "connections"), [(3, 1), (4, 2), (7, 3)])
def test_a_connection_loads_three_files_then_reopens_within_one_budget(
        tmp_path, target, monkeypatch, files, connections):
    opened = opened_connections(monkeypatch)
    paths = [gal_file(tmp_path, n) for n in range(files)]
    summary = gal_loader.load_gal_batch(paths, target, lock_budget_s=30)
    assert summary == {"gal": files, "files": files, "skipped": 0, "errors": 0}
    assert len(opened) == connections and opened == sorted(opened, reverse=True) and opened[0] == 30


def test_already_loaded_files_neither_count_nor_cause_a_reopen(tmp_path, target, monkeypatch):
    paths = [gal_file(tmp_path, n) for n in range(6)]
    gal_loader.load_gal_batch(paths[3:], target, lock_budget_s=1)
    opened = opened_connections(monkeypatch)
    summary = gal_loader.load_gal_batch(paths, target, lock_budget_s=1)
    assert (summary["files"], summary["skipped"], len(opened)) == (3, 3, 1)


@pytest.mark.parametrize("fatal", [duckdb.FatalException, duckdb.OutOfMemoryException])
def test_a_poisoned_connection_stops_the_batch_and_is_closed(tmp_path, target, monkeypatch, caplog, fatal):
    paths = [gal_file(tmp_path, n) for n in range(5)]
    real, seen = gal_loader.load_gal_file, []

    def load(con, path):
        seen.append(con)
        if len(seen) == 2:
            raise fatal("broken")
        return real(con, path)

    monkeypatch.setattr(gal_loader, "load_gal_file", load)
    summary = gal_loader.load_gal_batch(paths, target, lock_budget_s=1)
    assert summary == {"gal": 1, "files": 1, "skipped": 0, "errors": 4} and len(seen) == 2
    assert paths[1].name in caplog.text
    with pytest.raises(duckdb.ConnectionException):
        seen[0].execute("SELECT 1")
    assert counts(target)[0] == 1


def test_a_failed_reconnect_keeps_what_was_loaded(tmp_path, target, monkeypatch):
    paths = [gal_file(tmp_path, n) for n in range(5)]
    real, opened = gal_loader._open_gal, []

    def once(path, budget):
        opened.append(1)
        if len(opened) > 1:
            raise duckdb.IOException("held")
        return real(path, budget)

    monkeypatch.setattr(gal_loader, "_open_gal", once)
    summary = gal_loader.load_gal_batch(paths, target, lock_budget_s=1)
    assert summary == {"gal": 3, "files": 3, "skipped": 0, "errors": 2} and counts(target)[0] == 3


def test_an_ordinary_bad_file_does_not_stop_the_others(tmp_path, target, monkeypatch):
    paths = [gal_file(tmp_path, n) for n in range(3)]
    real = gal_loader.load_gal_file

    def load(con, path):
        if path == paths[1]:
            raise ValueError("bad file")
        return real(con, path)

    monkeypatch.setattr(gal_loader, "load_gal_file", load)
    summary = gal_loader.load_gal_batch(paths, target, lock_budget_s=1)
    assert summary == {"gal": 2, "files": 2, "skipped": 0, "errors": 1}


@pytest.mark.parametrize("damage", ["truncated", "corrupt"])
def test_a_damaged_archive_is_not_half_accepted(tmp_path, target, damage):
    path = tmp_path / "20261229130000.gal.json.gz"
    with gzip.open(path, "wt", encoding="utf-8") as f:
        for n in range(2000):
            f.write(json.dumps({"url": f"https://paper.test/{n}", "title": f"Story {n}"}) + "\n")
    body = path.read_bytes()
    path.write_bytes(body[:len(body) // 2] if damage == "truncated" else body[:-8] + b"\x00" * 8)
    summary = gal_loader.load_gal_batch([path], target, lock_budget_s=1)
    assert summary == {"gal": 0, "files": 0, "skipped": 0, "errors": 1}
    assert counts(target) == (0, 0, 0)


# --- clustering lets go of production --------------------------------------------

NOW = 20261229120000
WATERMARK = 20261229060000


def seed_gal(path, rows):
    with duckdb.connect(str(path)) as con:
        con.executemany("INSERT INTO gal VALUES (?, ?, ?, ?, 'Text.', 'Paper', 'paper.test', NULL, ?)",
                        [[url, at, at, f"Headline for {url}", language] for url, at, language in rows])


def set_watermark(path, watermark):
    with duckdb.connect(str(path)) as con:
        con.execute("INSERT INTO cluster_state VALUES (1, ?, current_timestamp)", [watermark])


def writer_can_open(path):
    """From another process, as the ingest would."""
    code = "import duckdb, sys; duckdb.connect(sys.argv[1]).close()"
    return subprocess.run([sys.executable, "-c", code, str(path)], capture_output=True, timeout=60).returncode == 0


def test_staging_copies_the_window_and_releases_production(cluster_job):
    job = cluster_job
    db_path = job.config.DB_PATH
    since = 20261226060000        # 72 hours before the watermark
    seed_gal(db_path, [("before", since - 1, "en"), ("edge", since, "fr"), ("new", NOW, "en"),
                       ("future", NOW + 1, "en")])
    read_con = duckdb.connect(str(db_path), read_only=True)
    with duckdb.connect(str(job.SCRATCH_PATH)) as scratch:
        assert not writer_can_open(db_path)
        assert job._stage_recent(read_con, scratch, WATERMARK, NOW)
        rows = scratch.execute("SELECT url, language FROM gal ORDER BY crawled_at").fetchall()
        assert rows == [("edge", "fr"), ("new", "en")]
        assert writer_can_open(db_path)
        with pytest.raises(duckdb.ConnectionException):
            read_con.execute("SELECT 1")
    assert job._staged_path().is_file()
    job._cleanup_scratch()
    assert not job._staged_path().exists() and not job.SCRATCH_PATH.exists()


@pytest.mark.parametrize("watermark", [0, 20261221110000], ids=["first run", "long backlog"])
def test_a_first_run_or_long_backlog_reads_in_place(cluster_job, watermark):
    assert cluster_job._stage_recent(None, None, watermark, NOW) is False


def stub_vectors(job, monkeypatch):
    """A new article whose nearest neighbour is an older French report."""
    import numpy as np

    vector = np.zeros(768, dtype="float32")
    vector[0] = 1
    monkeypatch.setattr(job, "now_ts", lambda: NOW)
    for method in ("load_faiss", "open_vectors", "refresh_manifest"):
        monkeypatch.setattr(job.Clusterer, method, lambda self: None)
    monkeypatch.setattr(job.Clusterer, "load_manifest", lambda self: self.manifest.update(new=0, old=1))
    monkeypatch.setattr(job.Clusterer, "vec", lambda self, url: vector)
    monkeypatch.setattr(job.Clusterer, "faiss_search", lambda self, uvec: [("old", 1.0)])


def test_a_staged_run_searches_scratch_only_and_still_merges(cluster_job, monkeypatch):
    job = cluster_job
    seed_gal(job.config.DB_PATH, [("old", 20261228120000, "fr"), ("new", 20261229110000, "en")])
    set_watermark(job.config.DB_PATH, WATERMARK)
    stub_vectors(job, monkeypatch)
    free = []
    real = job.Clusterer.assign

    def assign(self, *args):
        free.append(writer_can_open(job.config.DB_PATH))
        return real(self, *args)

    monkeypatch.setattr(job.Clusterer, "assign", assign)
    job.run()

    assert free == [True]
    with duckdb.connect(str(job.config.DB_PATH), read_only=True) as con:
        assert con.execute("SELECT count(*) FROM cluster_members").fetchone()[0] == 2
        assert con.execute("SELECT last_clustered_at FROM cluster_state").fetchone()[0] == 20261229110000
        assert "gal" in {r[0] for r in con.execute("SHOW TABLES").fetchall()}
        assert con.execute("SELECT count(*) FROM gal").fetchone()[0] == 2
    assert not list(job.SCRATCH_PATH.parent.glob(".cluster_scratch_*"))


def test_a_failed_copy_merges_nothing_and_keeps_the_watermark(cluster_job, monkeypatch):
    job = cluster_job
    seed_gal(job.config.DB_PATH, [("new", 20261229110000, "en")])
    set_watermark(job.config.DB_PATH, WATERMARK)
    stub_vectors(job, monkeypatch)
    job._staged_path().mkdir()                      # the copy cannot write here
    merged = []
    monkeypatch.setattr(job, "_merge_scratch_to_prod", lambda: merged.append(True))

    with pytest.raises(duckdb.Error):
        job.run()

    assert not merged and not job.LOCK_FILE.exists() and writer_can_open(job.config.DB_PATH)
    with duckdb.connect(str(job.config.DB_PATH), read_only=True) as con:
        assert con.execute("SELECT last_clustered_at FROM cluster_state").fetchone()[0] == WATERMARK


# --- rows left behind by loads that were not atomic ------------------------------

def archive(tmp_path, *titles):
    """One batch; records may repeat."""
    path = tmp_path / "20261229140000.gal.json.gz"
    with gzip.open(path, "wt", encoding="utf-8") as f:
        for title in titles:
            f.write(json.dumps({"url": f"https://paper.test/{title}", "title": title,
                                "date": "2026-12-29T13:55:00Z" if title == "b" else ""}) + "\n")
    return path


def rows(path, table):
    with duckdb.connect(str(path)) as con:
        return con.execute(f"SELECT url, title, published_at FROM {table} ORDER BY ALL").fetchall()


def interrupted(target, path, *, keep):
    """Load properly, then forget the ledger and every table not in ``keep``."""
    mirror(target)
    with duckdb.connect(str(target)) as con:
        gal_loader.load_gal_file(con, path)
        con.execute("DELETE FROM _gal_ingest_log")
        for table in {"gal", "gal_recent"} - set(keep):
            con.execute(f"DELETE FROM {table}")


@pytest.mark.parametrize("keep", [("gal",), ("gal_recent",), ("gal", "gal_recent")],
                         ids=["gal only", "mirror only", "both"])
def test_an_unlogged_batch_is_completed_without_duplicates(tmp_path, target, keep):
    path = archive(tmp_path, "a", "b", "b", "c")
    interrupted(target, path, keep=keep)
    summary = gal_loader.load_gal_batch([path], target, lock_budget_s=1)
    assert summary == {"gal": 4, "files": 1, "skipped": 0, "errors": 0}
    assert counts(target) == (4, 4, 1)
    assert rows(target, "gal") == rows(target, "gal_recent")
    assert [r[1] for r in rows(target, "gal")] == ["a", "b", "b", "c"]


@pytest.mark.parametrize("change", [
    "UPDATE gal SET title='changed' WHERE title='c'", "DELETE FROM gal WHERE title='c'",
    "INSERT INTO gal SELECT * FROM gal WHERE title='c'",
    "UPDATE gal_recent SET title='changed' WHERE title='c'",
], ids=["different field", "a row short", "a row extra", "mirror differs"])
def test_a_conflicting_unlogged_batch_changes_nothing(tmp_path, target, change):
    path = archive(tmp_path, "a", "b", "b", "c")
    interrupted(target, path, keep=("gal", "gal_recent"))
    with duckdb.connect(str(target)) as con:
        con.execute(change)
    before = counts(target), rows(target, "gal"), rows(target, "gal_recent")
    with duckdb.connect(str(target)) as con:
        with pytest.raises(ValueError, match="Conflicting unlogged GAL batch"):
            gal_loader.load_gal_file(con, path)
    assert (counts(target), rows(target, "gal"), rows(target, "gal_recent")) == before and before[0][2] == 0


def test_a_batch_without_a_time_is_refused(tmp_path, target):
    path = archive(tmp_path, "a").rename(tmp_path / "latest.gal.json.gz")
    with duckdb.connect(str(target)) as con:
        with pytest.raises(ValueError, match="No batch time"):
            gal_loader.load_gal_file(con, path)
    assert counts(target) == (0, 0, 0)


def test_a_failed_mirror_question_is_not_taken_as_no_mirror():
    class Broken:
        def execute(self, *args):
            raise duckdb.IOException("held")

    with pytest.raises(duckdb.IOException):
        gal_loader._has_gal_recent(Broken())
