"""The dev slice builder on a tiny synthetic production database."""
import subprocess
from pathlib import Path

import duckdb
import pytest

ROOT = Path(__file__).resolve().parents[1]
STAMP = 20990101000000
SLICED = [("gal", "crawled_at"), ("gal_recent", "crawled_at"), ("gkg", "V1DATE"),
          ("article_tags", "crawled_at")]


@pytest.mark.parametrize(("registry_fails", "expected"), [(False, 0), (True, 4)])
def test_slice_keeps_the_tagger_key_and_refreshes_discovery(tmp_path, monkeypatch, registry_fails, expected):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import build_dev_snapshot as snapshot

    prod, dev = tmp_path / "prod", tmp_path / "dev"
    prod.mkdir()
    dev.mkdir()
    for name, value in [
        ("PROD_DATA", str(prod)), ("PROD_DB", str(prod / "gdelt.duckdb")),
        ("DEV_DATA", str(dev)), ("DEV_DB", str(dev / "gdelt.duckdb")),
        ("SIDECARS", []), ("WHOLE", ["tag_state", "fda_companies"]), ("SLICED", SLICED),
    ]:
        monkeypatch.setattr(snapshot, name, value)
    with duckdb.connect(str(prod / "gdelt.duckdb")) as con:
        for table, column in SLICED:
            con.execute(f"CREATE TABLE {table} AS SELECT {STAMP}::BIGINT AS {column}")
        con.execute("CREATE TABLE tag_state(category VARCHAR,source_type VARCHAR,"
                    "last_crawled_at BIGINT,updated_at TIMESTAMP,PRIMARY KEY(category,source_type))")
        con.execute("INSERT INTO tag_state VALUES ('test','gal',1,current_timestamp)")
        con.execute("CREATE TABLE fda_companies AS SELECT 'Firm' firm_name")
        con.execute(f"CREATE TABLE clusters AS SELECT 'c' cluster_id,{STAMP}::BIGINT latest_seen")
        con.execute("CREATE TABLE cluster_members AS SELECT 'c' cluster_id")
    for name in ("discovery.sqlite3", "discovery-companies.duckdb"):
        (dev / name).write_bytes(b"opted in")

    commands = []

    def run(command, *, check):
        commands.append(command[-1])
        if registry_fails and command[-1] == "--refresh-registry":
            raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(snapshot.subprocess, "run", run)

    assert snapshot.build(4) == expected
    assert commands == ["--refresh-registry", "--if-changed"]
    with duckdb.connect(str(dev / "gdelt.duckdb")) as con:
        con.execute("INSERT OR REPLACE INTO tag_state VALUES ('test','gal',123,current_timestamp)")
        assert con.execute("SELECT category,last_crawled_at FROM tag_state").fetchall() == [("test", 123)]
    with duckdb.connect(str(prod / "gdelt.duckdb"), read_only=True) as con:
        assert con.execute("SELECT last_crawled_at FROM tag_state").fetchall() == [(1,)]
