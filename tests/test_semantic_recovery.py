"""Lock waiting, partial-embedding failure and connection order of the semantic jobs."""
import importlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import duckdb
import pytest

REPO = Path(__file__).resolve().parent.parent
MODULES = ("config", "embedding_store", "cluster_schema", "db_retry", "embedder",
           "build_clusters", "embed_new_articles", "prune_embeddings")

HOLDER_SCRIPT = """
import sys, time
import duckdb
con = duckdb.connect(sys.argv[1])
con.execute("CREATE TABLE probe AS SELECT 42 AS i")
con.execute("CHECKPOINT")
open(sys.argv[2], "w").close()
time.sleep(float(sys.argv[3]))
con.close()
"""


@pytest.fixture
def load(tmp_path, monkeypatch):
    """Import pipeline scripts against an isolated data dir."""
    monkeypatch.setenv("GDELT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(sys, "path", [str(REPO / "pipeline"), *sys.path])
    saved = {name: sys.modules.pop(name) for name in MODULES if name in sys.modules}
    yield importlib.import_module
    for name in MODULES:
        sys.modules.pop(name, None)
    sys.modules.update(saved)


class Spy:
    """Record DuckDB opens and closes around the real connection."""

    def __init__(self, real, events):
        self.real = real
        self.events = events

    def __call__(self, path, **kwargs):
        con = self.real(path, **kwargs)
        name = Path(path).name
        self.events.append(("open", name, kwargs.get("read_only", False)))
        events = self.events

        class Connection:
            def __getattr__(self, attr):
                return getattr(con, attr)

            def close(self):
                events.append(("close", name))
                con.close()

        return Connection()


def make_gal(db_path, urls):
    con = duckdb.connect(str(db_path))
    con.execute("CREATE TABLE gal (url VARCHAR, crawled_at BIGINT, title VARCHAR, "
                "description VARCHAR, language VARCHAR)")
    for i, url in enumerate(urls):
        con.execute("INSERT INTO gal VALUES (?, ?, 'title', '', 'en')",
                    [url, 99990101000000 + i])
    con.close()


def test_waits_for_a_writer_in_another_interpreter(tmp_path, load):
    db_retry = load("db_retry")
    db, ready = tmp_path / "held.duckdb", tmp_path / "ready"
    proc = subprocess.Popen([sys.executable, "-c", HOLDER_SCRIPT, str(db), str(ready), "2"])
    try:
        deadline = time.monotonic() + 30
        while not ready.exists():
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        with pytest.raises(duckdb.IOException):
            duckdb.connect(str(db), read_only=True)
        con = db_retry.connect_with_retry(db, read_only=True, budget_s=30)
        assert con.execute("SELECT i FROM probe").fetchone() == (42,)
        con.close()
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_lock_wait_times_out(load, monkeypatch):
    db_retry = load("db_retry")
    clock, calls = [0.0], []

    def locked(path, read_only):
        calls.append(path)
        raise duckdb.IOException("Could not set lock on file")

    monkeypatch.setattr(db_retry.duckdb, "connect", locked)
    monkeypatch.setattr(db_retry.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(db_retry.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))

    with pytest.raises(duckdb.IOException):
        db_retry.connect_with_retry("x.duckdb", budget_s=2.0)
    assert clock[0] == 2.0
    assert len(calls) == 4


def test_unrelated_io_error_is_raised_at_once(load, monkeypatch):
    db_retry = load("db_retry")
    calls = []

    def broken(path, read_only):
        calls.append(path)
        raise duckdb.IOException("No space left on device")

    monkeypatch.setattr(db_retry.duckdb, "connect", broken)
    with pytest.raises(duckdb.IOException, match="No space"):
        db_retry.connect_with_retry("x.duckdb")
    assert len(calls) == 1


@pytest.fixture
def embed_job(tmp_path, load, monkeypatch):
    job = load("embed_new_articles")
    assert job.DB_PATH == tmp_path / 'gdelt.duckdb'
    assert job.embedding_store.BASE_DIR == tmp_path / "embeddings"
    make_gal(tmp_path / "gdelt.duckdb", ["u1", "u2"])
    events = []
    monkeypatch.setattr(job, "BATCH_SIZE", 1)
    monkeypatch.setattr(duckdb, "connect", Spy(duckdb.connect, events))
    monkeypatch.setattr(job, "_run_pill_scorer", lambda: events.append(("score",)))
    monkeypatch.setattr(sys, "argv", ["embed_new_articles.py", "--all"])
    return job, events


OPEN_AND_CLOSE = [("open", "gdelt.duckdb", True), ("close", "gdelt.duckdb")]


def test_partial_embedding_keeps_good_batches_and_does_not_score(embed_job, monkeypatch):
    job, events = embed_job
    calls = []

    def embed(texts):
        calls.append(texts)
        if len(calls) == 2:
            raise OSError("500")
        return [[1.0] * 768]

    monkeypatch.setattr(job, "embed_texts", embed)
    with pytest.raises(RuntimeError, match="stored 1 of 2"):
        job.main()
    assert events == OPEN_AND_CLOSE
    assert job.embedding_store.active_count() == 1


def test_complete_embedding_scores_after_duckdb_is_closed(embed_job, monkeypatch):
    job, events = embed_job

    def embed(texts):
        events.append(("embed",))
        return [[1.0] * 768]

    monkeypatch.setattr(job, "embed_texts", embed)
    job.main()
    assert events == [*OPEN_AND_CLOSE, ("embed",), ("embed",), ("score",)]


def test_prune_marks_only_absent_urls_after_closing_duckdb(tmp_path, load, monkeypatch):
    job = load("prune_embeddings")
    store = job.embedding_store
    assert job.DB_PATH == tmp_path / 'gdelt.duckdb'
    assert store.BASE_DIR == tmp_path / "embeddings"
    store.init()
    store.append_embeddings([("kept", [1.0] * 768), ("gone", [1.0] * 768)])
    make_gal(tmp_path / "gdelt.duckdb", ["kept"])
    events = []
    mark = store.mark_pruned

    def mark_pruned(urls):
        events.append(("mark", urls))
        return mark(urls)

    monkeypatch.setattr(duckdb, "connect", Spy(duckdb.connect, events))
    monkeypatch.setattr(store, "mark_pruned", mark_pruned)
    job.main()

    assert events == [*OPEN_AND_CLOSE, ("mark", ["gone"])]
    assert store.get_missing_urls(["kept", "gone"]) == []
    assert (store.active_count(), store.stats()["pruned"]) == (1, 1)


@pytest.fixture
def cluster_job(tmp_path, load, monkeypatch):
    job = load("build_clusters")
    assert job.config.DB_PATH == tmp_path / 'gdelt.duckdb'
    assert job.SCRATCH_PATH.parent == tmp_path
    assert job.LOCK_FILE.parent == tmp_path
    assert job.embedding_store.BASE_DIR == tmp_path / "embeddings"
    con = duckdb.connect(str(tmp_path / "gdelt.duckdb"))
    job.cluster_schema.create_cluster_tables(con)
    con.execute("CREATE TABLE gal (url VARCHAR, crawled_at BIGINT, published_at BIGINT, "
                "title VARCHAR, description VARCHAR, outlet_name VARCHAR, domain VARCHAR, "
                "image VARCHAR, language VARCHAR)")
    con.close()
    return job


@pytest.fixture
def stubbed_cluster_job(cluster_job, monkeypatch):
    job, events = cluster_job, []
    for method, event in (("load_manifest", "manifest"), ("load_faiss", "faiss"),
                          ("open_vectors", "vectors"), ("refresh_manifest", "refresh"),
                          ("close", "close vectors")):
        monkeypatch.setattr(job.Clusterer, method,
                            lambda self, event=event: events.append((event,)))
    return job, events


def test_cluster_sees_embeddings_committed_during_index_load(cluster_job, monkeypatch):
    job = cluster_job
    store = job.embedding_store
    store.init()
    store.append_embeddings([("existing", [1.0] * 768)])
    seen = []

    def load_faiss(self):
        store.append_embeddings([("new", [1.0] * 768), ("pruned", [1.0] * 768)])
        store.mark_pruned(["pruned"])

    def load_recent_clusters(self, now):
        seen.append({url: self.vec(url) is not None for url in ("existing", "new", "pruned")})

    monkeypatch.setattr(job.Clusterer, "load_faiss", load_faiss)
    monkeypatch.setattr(job.Clusterer, "load_recent_clusters", load_recent_clusters)
    job.run()

    assert seen == [{"existing": True, "new": True, "pruned": False}]


def test_cluster_loads_index_before_opening_prod(stubbed_cluster_job, monkeypatch):
    job, events = stubbed_cluster_job
    monkeypatch.setattr(duckdb, "connect", Spy(duckdb.connect, events))
    job.run()

    scratch = job.SCRATCH_PATH.name
    assert events == [
        ("open", scratch, False), ("manifest",), ("faiss",), ("vectors",),
        ("open", "gdelt.duckdb", True), ("refresh",), ("close vectors",), ("close", scratch),
        ("close", "gdelt.duckdb"), ("open", "gdelt.duckdb", False), ("close", "gdelt.duckdb"),
    ]
    assert not job.LOCK_FILE.exists()


def test_cluster_prod_open_failure_releases_everything(stubbed_cluster_job, monkeypatch):
    job, events = stubbed_cluster_job
    spy = Spy(duckdb.connect, events)

    def connect(path, **kwargs):
        if Path(path).name == "gdelt.duckdb":
            raise duckdb.IOException("disk fault")
        return spy(path, **kwargs)

    monkeypatch.setattr(duckdb, "connect", connect)
    with pytest.raises(duckdb.IOException, match="disk fault"):
        job.run()

    assert events[-2:] == [("close", job.SCRATCH_PATH.name), ("close vectors",)]
    assert not job.LOCK_FILE.exists()
    assert not job.SCRATCH_PATH.exists()


def test_scratch_config_failure_is_not_retried(cluster_job, monkeypatch):
    job = cluster_job
    calls = []

    class Broken:
        def execute(self, sql):
            raise duckdb.InvalidInputException("bad setting")

        def close(self):
            calls.append("close")

    def connect(path, **kwargs):
        calls.append("open")
        return Broken()

    monkeypatch.setattr(duckdb, "connect", connect)
    with pytest.raises(duckdb.InvalidInputException):
        job._connect_write(job.SCRATCH_PATH)
    assert calls == ["open", "close"]


def test_topic_activity_waits_out_a_lock_and_keeps_snapshot_on_failure(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(REPO))
    topic_activity = importlib.import_module("pipeline.topic_activity")
    snapshot = tmp_path / "topic_activity.json"
    monkeypatch.setattr(topic_activity, "SNAPSHOT", snapshot)
    assert topic_activity.SNAPSHOT.parent == tmp_path
    db = tmp_path / "gdelt.duckdb"
    stamp = topic_activity.stamp(datetime.utcnow())
    con = duckdb.connect(str(db))
    con.execute("CREATE TABLE article_tags (category VARCHAR, source_type VARCHAR, crawled_at BIGINT)")
    con.execute("INSERT INTO article_tags VALUES ('ai_general', 'gal', ?)", [stamp])
    con.close()

    real, calls = duckdb.connect, []
    failures = [duckdb.IOException("being used by another process")]

    def connect(path, **kwargs):
        calls.append(path)
        if failures:
            raise failures.pop()
        return real(path, **kwargs)

    monkeypatch.setattr(duckdb, "connect", connect)
    topic_activity.refresh(db)
    assert len(calls) == 2
    published = snapshot.read_bytes()
    assert json.loads(published)["categories"] == {"ai_general": [[stamp], [0, 1]]}

    failures.append(duckdb.IOException("No space left on device"))
    with pytest.raises(duckdb.IOException, match="No space"):
        topic_activity.refresh(db)
    assert len(calls) == 3
    assert snapshot.read_bytes() == published


def test_rows_sharing_a_time_are_neither_skipped_nor_queued_twice(tmp_path, load, monkeypatch):
    job = load("embed_new_articles")
    monkeypatch.setattr(job, "DUCKDB_CHUNK", 2)
    job.embedding_store.init()
    at = 20261229120000
    with duckdb.connect(str(tmp_path / "gdelt.duckdb")) as con:
        con.execute("CREATE TABLE gal (url VARCHAR, crawled_at BIGINT, title VARCHAR, "
                    "description VARCHAR, language VARCHAR)")
        rows = [("a", at), ("b", at), ("c", at), ("c", at), ("d", at), ("e", at),
                ("a", at + 1), ("f", at + 1), (None, at), ("  ", at), ("old", at - 5)]
        con.executemany("INSERT INTO gal VALUES (?, ?, 'Title', 'Text', 'en')", rows)
        found = job.find_missing_urls(con, 100)
        assert [r[0] for r in found] == ["old", "a", "b", "c", "d", "e", "f"]
        assert [r[0] for r in job.find_missing_urls(con, 4)] == ["old", "a", "b", "c"]


# --- scoring apart from embedding --------------------------------------------

@pytest.fixture
def scoring(load, monkeypatch):
    """The job with a stand-in scorer: no judge, no database."""
    import types

    import pipeline

    job = load("embed_new_articles")
    calls, outcome = [], {"result": {"judged": 1}}
    scorer = types.ModuleType("pipeline.pill_scorer")
    scorer.MAX_LAG_ROWS = 100
    scorer.WATERMARK = job.embedding_store.BASE_DIR / ".pill_scorer_row"
    scorer.embedding_store = types.SimpleNamespace(total_rows=lambda: 500)
    lock = job.embedding_store.BASE_DIR / ".scoring.lock"

    def score_new(*args, **kwargs):
        calls.append((args, kwargs, lock.read_text()))
        if isinstance(outcome["result"], Exception):
            raise outcome["result"]
        return outcome["result"]

    scorer.score_new = score_new
    monkeypatch.setitem(sys.modules, "pipeline.pill_scorer", scorer)
    monkeypatch.setattr(pipeline, "pill_scorer", scorer, raising=False)
    job.embedding_store.init()
    scorer.WATERMARK.write_text("450")

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["embed_new_articles.py", *args])
        job.main()

    return types.SimpleNamespace(job=job, run=run, calls=calls, outcome=outcome, scorer=scorer, lock=lock)


def test_score_only_scores_under_the_lock_and_embeds_nothing(scoring, monkeypatch):
    monkeypatch.setattr(scoring.job, "find_missing_urls", lambda *a, **k: pytest.fail("embedding"))
    scoring.run("--score-only")
    assert scoring.calls == [((), {}, str(os.getpid()))] and not scoring.lock.exists()


@pytest.mark.parametrize("watermark", [None, "junk", "-1", "399"], ids=["none", "junk", "negative", "too far"])
def test_score_only_refuses_a_backlog_it_would_have_to_guess_or_skip(scoring, watermark):
    if watermark is None:
        scoring.scorer.WATERMARK.unlink()
    else:
        scoring.scorer.WATERMARK.write_text(watermark)
    with pytest.raises(RuntimeError, match="watermark"):
        scoring.run("--score-only")
    assert not scoring.calls and not scoring.lock.exists()


@pytest.mark.parametrize("result", [ValueError("judge"), {"halted_on_judge_failure": True}],
                         ids=["error", "halted"])
def test_scoring_failures_are_fatal_only_on_their_own(scoring, result):
    scoring.outcome["result"] = result
    with pytest.raises((ValueError, RuntimeError)):
        scoring.run("--score-only")
    scoring.job._run_pill_scorer()                       # chained after embedding: logged only
    assert len(scoring.calls) == 2 and not scoring.lock.exists()


def test_a_held_lock_prevents_a_second_scorer(scoring):
    scoring.lock.write_text("4242")
    with pytest.raises(RuntimeError, match="already running"):
        scoring.run("--score-only")
    scoring.job._run_pill_scorer()
    assert not scoring.calls and scoring.lock.read_text() == "4242"


@pytest.mark.parametrize("args", [("--score-only", "--all"), ("--score-only", "--embed-only"),
                                  ("--all", "--score-only")])
def test_score_only_takes_no_other_option(scoring, args):
    with pytest.raises(SystemExit):
        scoring.run(*args)
    assert not scoring.calls


@pytest.mark.parametrize("missing", [[], [("u", "t", "d")]], ids=["nothing to embed", "embedded"])
@pytest.mark.parametrize("embed_only", [True, False])
def test_embed_only_never_scores(scoring, monkeypatch, tmp_path, missing, embed_only):
    job, scored = scoring.job, []
    duckdb.connect(str(tmp_path / "gdelt.duckdb")).close()
    monkeypatch.setattr(job, "find_missing_urls", lambda *a, **k: missing)
    monkeypatch.setattr(job, "embed_and_store", len)
    monkeypatch.setattr(job, "_run_pill_scorer", lambda **k: scored.append(k))
    scoring.run(*(["--embed-only"] if embed_only else []))
    assert scored == ([] if embed_only else [{}])
