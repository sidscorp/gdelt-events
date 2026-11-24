"""Published methodology figures must match their measured sources (#58)."""
import json
from pathlib import Path
import sys

from flask import Flask, render_template

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
from routes import pages  # noqa: E402


def write_report(directory, name, ran_at, rows):
    (directory / name).write_text(json.dumps({
        "ran_at": ran_at,
        "n": 50,
        "results": [{"category": cat, "sampled": n, "precision": precision}
                    for cat, n, precision in rows],
    }), encoding="utf-8")


def test_new_single_pill_report_does_not_hide_other_pills(tmp_path):
    write_report(tmp_path, "20260826_full.json", "2026-08-26T21:31:08", [
        ("supply_chain", 40, 0.725), ("semiconductors", 40, 0.56),
    ])
    write_report(tmp_path, "20261112_us.json", "2026-11-12T02:33:51", [
        ("us", 50, 0.98),
    ])
    facts = pages._pill_precision_facts(tmp_path)
    assert facts["eval_pills"] == 3
    assert facts["eval_min"] == "56%" and facts["eval_max"] == "98%"
    by_cat = {r["category"]: r for r in facts["eval_rows"]}
    assert by_cat["supply_chain"] == {
        "category": "supply_chain", "name": "Supply Chain", "precision": 0.725,
        "pct": "72%", "n": 40, "date": "2026-08-26",
    }
    assert by_cat["us"]["n"] == 50 and by_cat["us"]["date"] == "2026-11-12"


def test_storage_span_uses_stats_timestamps(monkeypatch):
    class FakeConnection:
        closed = False
        def execute(self, _sql):
            return self
        def fetchone(self):
            return (20260916010000, 20261124014500)
        def close(self):
            self.closed = True
    con = FakeConnection()
    monkeypatch.setattr(pages, "get_db", lambda: con)
    facts = pages._storage_facts()
    assert facts == {"storage_days": 70, "storage_earliest": "2026-09-16",
                     "storage_latest": "2026-11-24"}
    assert con.closed


def test_rendered_page_matches_supplied_measurements():
    app = Flask(__name__, template_folder=str(ROOT / "dashboard/templates"))
    facts = {
        "eval_rows": [{"name": "US", "pct": "98%", "n": 50, "date": "2026-11-12"}],
        "eval_pills": 1, "eval_min": "98%", "eval_max": "98%", "eval_median": "98%",
        "briefing_support_pct": "47.3%", "briefing_support_n": 1234,
        "briefing_support_briefings": 56, "briefing_support_days": 30,
        "briefing_support_judge": "test-judge",
        "storage_days": 70, "storage_earliest": "2026-09-16", "storage_latest": "2026-11-24",
    }
    with app.app_context():
        html = render_template("methodology.html", **facts)
    for expected in ("98%", "50", "2026-11-12", "47.3% supported", "1234",
                     "70 days", "2026-09-16", "Recall is not measured"):
        assert expected in html
    assert "rolling 60-day" not in html
