"""Offline OpenFDA fixtures, including the scheduled ingest and its child."""
import io
import json
import logging
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

import duckdb
import pytest

from pipeline import (
    fda_events, fda_matcher, gal_downloader, gal_loader, gdelt_ingest as ingest,
    loader, pruner, tagger, topic_activity,
)


def test_upsert_replays_without_replacing_unchanged_indexes(tmp_path, monkeypatch):
    db = tmp_path / "fixture.duckdb"
    loader._open_connection(db).close()
    pages = {
        "/device/recall.json": [
            {"res_event_number": 12, "status": "initial"},
            {"res_event_number": "12", "status": "open", "recalling_firm": "A"},
            {"status": "missing ID"},
        ],
        "/device/510k.json": [
            {"k_number": "K1", "decision_date": "2026-12-20", "applicant": "B"},
        ],
        "/device/enforcement.json": [
            {"recall_number": "E1", "report_date": "20261222", "recalling_firm": "C"},
        ],
    }

    def urlopen(request, timeout):
        # An open DuckDB writer prevents this read-only connection.
        duckdb.connect(str(db), read_only=True).close()
        rows = pages[urlsplit(request.full_url).path]
        return io.BytesIO(json.dumps({"results": rows}).encode())

    monkeypatch.setattr(fda_events, "urlopen", urlopen)
    counts = {"recalls": 2, "clearances_510k": 1, "enforcement": 1, "errors": 0}
    assert fda_events.ingest_fda_events(db) == counts
    with duckdb.connect(str(db)) as con:
        row_id, status = con.execute(
            "SELECT rowid, status FROM fda_regulatory_events WHERE event_id = '12'"
        ).fetchone()
        assert status == "open"
        con.execute("UPDATE fda_regulatory_events SET fetched_at = 0")

    pages["/device/recall.json"][1]["status"] = "closed"
    pages["/device/510k.json"][0].update(applicant="Updated", decision_date="2026-12-21")
    assert fda_events.ingest_fda_events(db) == counts
    assert fda_events.ingest_fda_events(db) == counts
    with duckdb.connect(str(db), read_only=True) as con:
        assert con.execute("""
            SELECT event_id, event_type, event_date, firm_name, status
            FROM fda_regulatory_events ORDER BY event_id
        """).fetchall() == [
            ("12", "recall", None, "A", "closed"),
            ("E1", "enforcement", 20261222, "C", ""),
            ("K1", "510k", 20261221, "Updated", ""),
        ]
        assert con.execute("SELECT min(fetched_at) FROM fda_regulatory_events").fetchone()[0] > 0
        assert con.execute(
            "SELECT rowid FROM fda_regulatory_events WHERE event_id = '12'"
        ).fetchone()[0] == row_id


def test_no_matches_and_full_final_pages_are_successful(tmp_path, monkeypatch):
    requests = []

    def urlopen(request, timeout):
        url = urlsplit(request.full_url)
        skip = int(parse_qs(url.query)["skip"][0])
        requests.append((url.path, skip))
        total = {"/device/recall.json": 0, "/device/510k.json": 100,
                 "/device/enforcement.json": 200}[url.path]
        if skip >= total:
            body = b'{"error":{"code":"NOT_FOUND","message":"No matches found!"}}'
            raise HTTPError(request.full_url, 404, "Not Found", {}, io.BytesIO(body))
        rows = [{"k_number": f"K{i}", "event_id": f"E{i}"} for i in range(skip, skip + 100)]
        return io.BytesIO(json.dumps({"results": rows, "meta": {"results": {"total": total}}}).encode())

    monkeypatch.setattr(fda_events, "urlopen", urlopen)
    assert fda_events.ingest_fda_events(tmp_path / "fixture.duckdb") == {
        "recalls": 0, "clearances_510k": 100, "enforcement": 200, "errors": 0,
    }
    assert requests == [
        ("/device/recall.json", 0), ("/device/510k.json", 0),
        ("/device/enforcement.json", 0), ("/device/enforcement.json", 100),
    ]


def test_unrelated_http_errors_remain_visible(monkeypatch):
    body = b'{"error":{"code":"NOT_FOUND","message":"Unknown endpoint"}}'
    error = HTTPError("https://fixture.invalid", 404, "Not Found", {}, io.BytesIO(body))
    monkeypatch.setattr(fda_events, "urlopen", Mock(side_effect=error))
    with pytest.raises(HTTPError):
        list(fda_events._fetch_recalls())


def test_failed_page_preserves_earlier_rows_and_other_endpoints(tmp_path, monkeypatch):
    def urlopen(request, timeout):
        url = request.full_url
        if "/510k.json" in url:
            return io.BytesIO(b"invalid JSON")
        if "/enforcement.json" in url:
            return io.BytesIO(b'{"results":[{"event_id":"E1"}]}')
        if "skip=2" in url:
            raise URLError("page unavailable")
        return io.BytesIO(b'{"results":[{"recall_number":"R1"},{"recall_number":"R2"}]}')

    db = tmp_path / "fixture.duckdb"
    monkeypatch.setattr(fda_events, "urlopen", urlopen)
    monkeypatch.setattr(fda_events, "RESULTS_PER_PAGE", 2)
    assert fda_events.ingest_fda_events(db) == {
        "recalls": 2, "clearances_510k": 0, "enforcement": 1, "errors": 2,
    }
    with duckdb.connect(str(db), read_only=True) as con:
        assert con.execute("SELECT event_id FROM fda_regulatory_events ORDER BY 1").fetchall() == [
            ("E1",), ("R1",), ("R2",),
        ]


def test_failed_batch_rolls_back_and_later_endpoint_commits(tmp_path, monkeypatch, caplog):
    db = tmp_path / "fixture.duckdb"
    with loader._open_connection(db) as con:
        # Force a constraint error on the second recall in the same statement.
        con.execute("CREATE UNIQUE INDEX fixture_status ON fda_regulatory_events (status)")

    def urlopen(request, timeout):
        if "/recall.json" in request.full_url:
            return io.BytesIO(b'{"results":[{"recall_number":"R1"},{"recall_number":"R2"}]}')
        if "/510k.json" in request.full_url:
            return io.BytesIO(b'{"results":[{"k_number":"K1","decision":"cleared"}]}')
        return io.BytesIO(b'{"results":[]}')

    monkeypatch.setattr(fda_events, "urlopen", urlopen)
    assert fda_events.ingest_fda_events(db) == {
        "recalls": 0, "clearances_510k": 1, "enforcement": 0, "errors": 1,
    }
    assert "upsert failed for recalls" in caplog.text
    with duckdb.connect(str(db), read_only=True) as con:
        assert con.execute("SELECT event_id FROM fda_regulatory_events").fetchall() == [("K1",)]


# Install the HTTP double at interpreter startup, before python -m imports urlopen.
# Interrupt an uncommitted write without giving Python a chance to run finally.
WORKER_FIXTURE = """
import io, os, time, urllib.request
from pathlib import Path

mode = os.environ["TEST_FDA_MODE"]
root = Path(os.environ["GDELT_DATA_DIR"])

def urlopen(request, timeout):
    assert (root / ".ingest.lock").exists()
    assert (root / "topic_activity.json").exists()
    if mode == "error":
        raise OSError("fixture offline")
    if "/recall.json" in request.full_url:
        return io.BytesIO(b'{"results":[{"recall_number":"R1"}]}')
    return io.BytesIO(b'{"results":[]}')

urllib.request.urlopen = urlopen
if mode in ("crash", "timeout"):
    from pipeline import loader
    open_db = loader._open_connection
    def interrupted_open(path):
        con = open_db(path)
        con.execute("BEGIN")
        con.execute("INSERT INTO fda_regulatory_events (event_id) VALUES ('uncommitted')")
        (root / "write-started").touch()
        if mode == "timeout":
            time.sleep(30)
        os._exit(73)
    loader._open_connection = interrupted_open
"""


@pytest.fixture
def cycle(tmp_path, monkeypatch, caplog):
    db = tmp_path / "fixture.duckdb"
    with loader._open_connection(db) as con:
        con.execute("""
            INSERT INTO article_tags (article_id, source_type, category, crawled_at)
            VALUES ('expired', 'gal', 'topic', 20000101000000), ('recent', 'gal', 'topic', ?)
        """, [topic_activity.stamp(datetime.now(UTC))])
    monkeypatch.setenv("GDELT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(ingest, "DATA_DIR", tmp_path)
    monkeypatch.setattr(ingest, "LOCK_FILE", tmp_path / ".ingest.lock")
    monkeypatch.setattr(ingest, "DB_PATH", db)
    monkeypatch.setattr(pruner, "DB_PATH", db)
    monkeypatch.setattr(pruner, "RAW_DIR", tmp_path / "raw")
    monkeypatch.setattr(pruner, "GAL_RAW_DIR", tmp_path / "raw_gal")
    monkeypatch.setattr(topic_activity, "SNAPSHOT", tmp_path / "topic_activity.json")
    monkeypatch.setattr(ingest, "datetime", SimpleNamespace(now=lambda: datetime(2026, 12, 23, 0, 14)))
    monkeypatch.setattr(ingest, "check_disk_space", lambda: 100)
    monkeypatch.setattr(ingest, "fetch_recent_slots", lambda: [])
    monkeypatch.setattr(ingest, "download_batch", lambda entries: [])
    monkeypatch.setattr(gal_downloader, "fetch_recent_gal", lambda minutes_back: ["fixture"])
    monkeypatch.setattr(gal_loader, "load_gal_batch", lambda files, lock_budget_s: {
        "gal": 1, "files": 1, "skipped": 0, "errors": 0,
    })
    monkeypatch.setattr(fda_matcher, "match_new_rows", lambda: {})
    monkeypatch.setattr(tagger, "tag_new_rows", lambda: {})
    monkeypatch.setattr(fda_events, "ingest_fda_events", lambda: pytest.fail("in-process FDA"))
    caplog.set_level(logging.INFO, logger="gdelt_ingest")
    return db


@pytest.mark.parametrize(("mode", "expected"), [
    ("success", "FDA events complete: {'recalls': 1"),
    ("error", "fixture offline"),
    ("crash", "exit 73"),
    ("timeout", "FDA events timed out"),
])
def test_ingest_finishes_with_real_worker(cycle, mode, expected, monkeypatch, caplog):
    root = cycle.parent
    (root / "sitecustomize.py").write_text(WORKER_FIXTURE, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(root), str(Path(__file__).resolve().parents[1])]))
    monkeypatch.setenv("TEST_FDA_MODE", mode)
    monkeypatch.chdir(root)
    if mode == "timeout":
        monkeypatch.setattr(ingest, "FDA_EVENTS_TIMEOUT_S", 5)

    ingest.run_ingest()

    assert caplog.text.index("Prune complete") < caplog.text.index("FDA events starting")
    assert expected in caplog.text
    assert "Ingest complete" in caplog.text
    assert not ingest.LOCK_FILE.exists()
    assert (root / "data_version.txt").read_text().isdigit()
    assert topic_activity.snapshot()["categories"]["topic"][1] == [0, 1]
    with duckdb.connect(str(cycle), read_only=True) as con:
        assert con.execute("SELECT article_id FROM article_tags").fetchall() == [("recent",)]
        assert con.execute("SELECT event_id FROM fda_regulatory_events").fetchall() == (
            [("R1",)] if mode == "success" else []
        )
    if mode != "success":
        assert "non-fatal" in caplog.text
    if mode in ("crash", "timeout"):
        # A timeout during interpreter startup would never exercise writer cleanup.
        assert (root / "write-started").exists()
        assert "FDA events opening DuckDB" in caplog.text
    if mode == "error":
        assert "'errors': 3" in caplog.text


def test_windows_fail_fast_and_venv_timeout_target(cycle, monkeypatch, caplog):
    worker = Mock(return_value=subprocess.CompletedProcess([], 3221226505, b"", b"upserting recalls"))
    monkeypatch.setattr(ingest.subprocess, "run", worker)
    monkeypatch.setattr(ingest, "sys", SimpleNamespace(
        platform="win32", executable="venv-python.exe", _base_executable="base-python.exe",
    ))
    ingest.run_ingest()
    assert worker.call_args.args[0][0] == "base-python.exe"
    assert worker.call_args.kwargs["env"]["__PYVENV_LAUNCHER__"] == "venv-python.exe"
    assert worker.call_args.kwargs["timeout"] == ingest.FDA_EVENTS_TIMEOUT_S
    assert "exit 3221226505 (0xC0000409): upserting recalls" in caplog.text
    assert "Ingest complete" in caplog.text
    assert not ingest.LOCK_FILE.exists()


def test_spawn_failure_still_completes_ingest(cycle, monkeypatch, caplog):
    worker = Mock(side_effect=OSError("cannot start worker"))
    monkeypatch.setattr(ingest.subprocess, "run", worker)
    ingest.run_ingest()
    assert "cannot start worker" in caplog.text
    assert "Ingest complete" in caplog.text
    assert not ingest.LOCK_FILE.exists()


def test_worker_uses_only_remaining_cycle_budget(monkeypatch, caplog):
    worker = Mock(side_effect=subprocess.TimeoutExpired("worker", 7, stderr=b"fetching recalls"))
    monkeypatch.setattr(ingest.subprocess, "run", worker)
    monkeypatch.setattr(ingest, "time", SimpleNamespace(monotonic=lambda: ingest.INGEST_CYCLE_TARGET_S))
    ingest._run_fda_events(cycle_started=7)
    assert worker.call_args.kwargs["timeout"] == 7
    assert "fetching recalls" in caplog.text
    ingest._run_fda_events(cycle_started=0)
    assert worker.call_count == 1
    assert "FDA events skipped" in caplog.text


def test_off_hour_skips_worker(cycle, monkeypatch):
    monkeypatch.setattr(ingest, "datetime", SimpleNamespace(now=lambda: datetime(2026, 12, 23, 1, 14)))
    worker = Mock()
    monkeypatch.setattr(ingest.subprocess, "run", worker)
    ingest.run_ingest()
    worker.assert_not_called()
    assert topic_activity.SNAPSHOT.exists()
