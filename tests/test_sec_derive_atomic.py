"""Independent read-only connections during a real on-disk derive."""
import sys
from contextlib import closing

import pytest

from pipeline import sec_derive, sec_schema


@pytest.fixture
def derive(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["derive", "--data-dir", str(tmp_path)])
    monkeypatch.setattr(sec_derive, "_setup_logging", lambda _: None)
    with closing(sec_schema.connect(tmp_path)) as db, db:
        sec_schema.create(db)
        db.execute("INSERT INTO derived(cik,period_end,fp) VALUES (0,'old','Q1')")
        db.execute("INSERT INTO sector_stats(sic,period_end,metric) VALUES ('old','old','old')")
        sec_schema.set_meta(db, "derived_at", "old")
        for cik in range(1, 2002):
            db.execute("INSERT INTO companies(cik,sic,name) VALUES (?,'1234','Sample')", (cik,))
            sec_schema.upsert_snapshots(db, cik, [
                dict(period_end="2026-03-31", fp="Q1", fy=2026, revenue=100, net_income=20)])
    with closing(sec_schema.connect(tmp_path, read_only=True)) as reader:
        yield reader


def snapshot(db):
    return tuple(db.execute("SELECT count(*), min(period_end), min(net_margin), "
                            "min(sector_peers) FROM derived").fetchone())


OLD = (1, "old", None, None)


def test_reader_sees_only_complete_generations(derive, monkeypatch):
    compute = sec_derive.compute_for_company
    attach = sec_derive.attach_sector_position
    reads = []

    def observe(rows):
        if rows[0]["cik"] in (1, 2001):
            reads.append(snapshot(derive))
        return compute(rows)

    def before_percentiles(db):
        reads.append(snapshot(derive))
        return attach(db)

    monkeypatch.setattr(sec_derive, "compute_for_company", observe)
    monkeypatch.setattr(sec_derive, "attach_sector_position", before_percentiles)
    assert sec_derive.main() == 0
    assert reads == [OLD, OLD, OLD]
    assert snapshot(derive) == (2001, "2026-03-31", 0.2, 2001)
    assert derive.execute("SELECT n FROM sector_stats WHERE metric='net_margin'").fetchone()[0] == 2001


def test_failed_publication_preserves_previous_generation(derive, monkeypatch):
    def fail(db):
        db.execute("DELETE FROM companies_fts")
        raise RuntimeError("simulated FTS failure")

    monkeypatch.setattr(sec_derive, "rebuild_fts", fail)
    assert sec_derive.main() == 1
    assert snapshot(derive) == OLD
    assert derive.execute("SELECT sic FROM sector_stats").fetchone()[0] == "old"
    assert sec_schema.get_meta(derive, "derived_at") == "old"
    assert "simulated FTS failure" in derive.execute("SELECT note FROM ingest_log").fetchone()[0]
