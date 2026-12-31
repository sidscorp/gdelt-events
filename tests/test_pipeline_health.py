"""The health check must be provably able to fail.

`GDELT-EmbedWatchdog` sat dead for months while the pipeline it "watched" degraded,
so these tests pin the rule that decides failure rather than trusting the monitor.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "pipeline"))

import pipeline_health as ph  # noqa: E402


def test_a_stable_backlog_passes():
    """A few hundred unembedded between 15-minute drains is normal."""
    level, detail = ph.evaluate_backlog(400, [380, 410])
    assert level == "PASS", detail


def test_sustained_growth_fails():
    level, detail = ph.evaluate_backlog(700, [300, 500])
    assert level == "FAIL"
    assert "growing" in detail
    assert "300 -> 500 -> 700" in detail


def test_one_increase_is_not_growth():
    """Batches mean samples bounce; one rise says nothing."""
    assert ph.evaluate_backlog(500, [300, 200])[0] == "PASS"


def test_the_ceiling_fails_even_when_the_trend_is_flat():
    level, detail = ph.evaluate_backlog(ph.BACKLOG_CEILING + 1, [ph.BACKLOG_CEILING] * 2)
    assert level == "FAIL"
    assert "ceiling" in detail


def _make_valid_pub(tmp_path, *, published_at, gal_latest, extra_catalogs=0):
    import hashlib
    import json

    root = tmp_path / "reader_pub"
    root.mkdir(parents=True)
    gen = "a" * 32
    cat = root / f"catalog-{gen}.duckdb"
    cat.write_bytes(b"cat")
    parts = {}
    for tbl in ("gal", "gal_recent", "gkg"):
        pfile = root / f"{tbl}-20261230-{gen}.parquet"
        pfile.write_bytes(b"pq")
        parts[tbl] = {
            "schema": [["crawled_at", "BIGINT"]],
            "latest": gal_latest,
            "days": {"20261230": {
                "file": pfile.name,
                "count": 1,
                "size": pfile.stat().st_size,
                "sha256": hashlib.sha256(b"pq").hexdigest(),
            }},
        }
    (root / "current.json").write_text(json.dumps({
        "generation": gen, "published_at": int(published_at), "sequence": 1,
        "catalog": cat.name, "parts": parts,
    }))
    for i in range(extra_catalogs):
        (root / f"catalog-{i:032x}.duckdb").write_bytes(b"old")
    return root


def test_reader_pub_passes_when_fresh_and_valid(tmp_path):
    from datetime import datetime, timezone

    now = datetime(2026, 12, 30, 20, 0, tzinfo=timezone.utc)
    root = _make_valid_pub(tmp_path, published_at=now.timestamp() - 600, gal_latest=20261230194500)
    level, detail = ph.evaluate_reader_pub(root, now=now)
    assert level == "PASS", detail


def test_reader_pub_fails_on_stale_publish_or_jammed_pruning(tmp_path):
    from datetime import datetime, timezone

    now = datetime(2026, 12, 30, 20, 0, tzinfo=timezone.utc)
    stale = _make_valid_pub(tmp_path / "s", published_at=now.timestamp() - 3600, gal_latest=20261230194500)
    level, detail = ph.evaluate_reader_pub(stale, now=now)
    assert level == "FAIL" and "publication stale" in detail

    jammed = _make_valid_pub(tmp_path / "j", published_at=now.timestamp() - 300, gal_latest=20261230194500, extra_catalogs=9)
    level, detail = ph.evaluate_reader_pub(jammed, now=now)
    assert level == "FAIL" and "pruning jammed" in detail


def test_pill_scorer_and_diagnostics_capture(tmp_path):
    assert ph.evaluate_pill_scorer(12.0, None)[0] == "PASS"
    assert ph.evaluate_pill_scorer(120.0, None)[0] == "FAIL"
    assert ph.evaluate_pill_scorer(5.0, 95.0)[0] == "FAIL"

    data = tmp_path / "data"
    (data / "reader_pub").mkdir(parents=True)
    (data / "reader_pub" / "publish.lock").write_text("123")
    diag = tmp_path / "diag.jsonl"
    rec = ph.capture_diagnostics([("FAIL", "reader-pub", "stale")], diag_log=diag, data_dir=data)
    assert rec is not None and rec["locks"][0]["path"] == "reader_pub/publish.lock"
    assert "reader-pub" in diag.read_text()
