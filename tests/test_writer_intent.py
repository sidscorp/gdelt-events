"""A queued writer keeps new dashboard readers away. Synthetic files; real DuckDB locks."""
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import duckdb
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT))

import db  # noqa: E402
from pipeline import loader, writer_intent  # noqa: E402
from pipeline.writer_intent import requesting_write, writer_waiting  # noqa: E402

HOLDER = """
import sys, time, pathlib, duckdb
con = duckdb.connect(sys.argv[1], read_only=True)
pathlib.Path(sys.argv[2]).touch()
deadline = time.time() + 60
while not pathlib.Path(sys.argv[3]).exists() and time.time() < deadline:
    time.sleep(0.05)
con.close()
"""


def markers(path):
    return sorted(path.parent.glob(f".{path.name}.writer-*"))


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "gdelt.duckdb"
    duckdb.connect(str(path)).close()
    return path


def test_a_marker_lasts_only_as_long_as_the_request(database, tmp_path):
    assert not writer_waiting(database)
    with requesting_write(database):
        assert writer_waiting(database) and len(markers(database)) == 1
        assert not writer_waiting(tmp_path / "other.duckdb")
        assert not writer_waiting(tmp_path / "elsewhere" / "gdelt.duckdb")
    assert not writer_waiting(database) and not markers(database)


def test_two_writers_each_remove_only_their_own(database):
    with requesting_write(database):
        with requesting_write(database):
            assert len(markers(database)) == 2
        assert writer_waiting(database) and len(markers(database)) == 1
    assert not markers(database)


def test_a_failed_open_leaves_no_marker(database):
    with pytest.raises(RuntimeError):
        with requesting_write(database):
            raise RuntimeError("no")
    assert not markers(database)


@pytest.mark.parametrize(("age", "waiting"), [(10, True), (299, True), (301, False), (-60, False)])
def test_old_or_future_markers_are_ignored(database, age, waiting):
    with requesting_write(database):
        at = time.time() - age
        os.utime(markers(database)[0], (at, at))
        assert writer_waiting(database) is waiting


def test_a_long_wait_stays_marked(database, monkeypatch):
    monkeypatch.setattr(writer_intent, "HEARTBEAT_S", 0.02)
    with requesting_write(database):
        old = time.time() - 1000
        os.utime(markers(database)[0], (old, old))
        time.sleep(0.2)
        assert writer_waiting(database)


def test_marker_trouble_never_blocks_a_writer(database, monkeypatch):
    def refuse(**kwargs):
        raise OSError("read-only directory")

    monkeypatch.setattr(writer_intent.tempfile, "mkstemp", refuse)
    with requesting_write(database):
        assert not writer_waiting(database)


def test_a_queued_writer_stops_new_readers_until_it_gets_in(database, tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", database)
    ready, release = tmp_path / "ready", tmp_path / "release"
    holder = subprocess.Popen([sys.executable, "-c", HOLDER, str(database), str(ready), str(release)])
    opened = []
    writer = threading.Thread(target=lambda: opened.append(loader._open_connection(database, budget_s=60)))
    try:
        deadline = time.time() + 60
        while not ready.exists() and time.time() < deadline:
            time.sleep(0.05)
        writer.start()
        while not writer_waiting(database) and time.time() < deadline:
            time.sleep(0.02)
        connects = []
        real = duckdb.connect

        def watch(*args, **kwargs):
            if kwargs.get("read_only"):             # the queued writer keeps trying meanwhile
                connects.append(args)
            return real(*args, **kwargs)

        monkeypatch.setattr(db.duckdb, "connect", watch)
        started = time.monotonic()
        assert db.get_db() is None and not connects and time.monotonic() - started < 0.4
        monkeypatch.setattr(db.duckdb, "connect", real)
    finally:
        release.touch()
        writer.join(timeout=90)
        holder.wait(timeout=60)
    assert opened and not markers(database)
    opened[0].close()
    con = db.get_db()
    assert con is not None
    con.close()
