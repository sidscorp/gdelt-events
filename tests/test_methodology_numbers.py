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
        "category": "supply_chain", "name": "Supply Chain Alerts", "precision": 0.725,
        "pct": "72%", "n": 40, "date": "2026-08-26",
    }
    assert by_cat["us"]["name"] == "United States"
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


def test_reader_stats_use_the_article_feeds_own_dates_and_domains(monkeypatch):
    import duckdb
    from routes import api_feed

    db = duckdb.connect(":memory:")
    db.execute("""CREATE TABLE gkg AS SELECT 20261223013000::BIGINT AS V1DATE,
                                           'one.test' AS V2SOURCECOMMONNAME""")
    db.execute("""CREATE TABLE gal AS SELECT * FROM (VALUES
        (20261114080000, 'one.test'), (20261115090000, 'one.test')) t(crawled_at, domain)""")
    monkeypatch.setattr(api_feed, "get_db", lambda: db)
    monkeypatch.setattr(api_feed, "_data_version", lambda: 1)
    monkeypatch.setattr(api_feed, "_stats_cache", {"data": None})
    with Flask(__name__).app_context():
        stats = api_feed.api_stats().get_json()
    assert stats["total_articles"] == 3
    assert stats["gal_articles"] == 2 and stats["gal_sources"] == 1
    assert stats["gal_earliest_date"] == "2026-11-14"
    assert stats["gal_latest_date"] == "2026-11-15"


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


def test_about_only_reports_measured_topic_scores():
    app = Flask(__name__, template_folder=str(ROOT / "dashboard/templates"))
    with app.app_context():
        missing = render_template("about.html")
        measured = render_template("about.html", eval_pills=2, eval_min="44%",
                                   eval_max="60%", eval_median="52%")
    assert "unavailable" in missing and "76%" not in missing
    assert all(value in measured for value in ("44%", "60%", "52%"))
    assert "keyword" in measured.lower() and "only approved" not in measured.lower()


def test_methodology_uses_worker_settings_and_handles_missing_storage(monkeypatch):
    import duckdb
    from pipeline import prewarm_briefings as schedule
    from routes import api_briefing

    monkeypatch.setattr(pages, "get_db", lambda: duckdb.connect(":memory:"))
    monkeypatch.setattr(pages, "_pill_precision_facts", lambda: {})
    monkeypatch.setattr(pages, "_briefing_support_facts", lambda: {})
    monkeypatch.setattr(schedule, "SECONDARY_CADENCE_HOURS", 8)
    monkeypatch.setattr(api_briefing, "NOW_WINDOW_H", 18)
    monkeypatch.setattr(api_briefing, "NOW_WIDENED_H", 54)
    app = Flask(__name__, template_folder=str(ROOT / "dashboard/templates"))
    with app.test_request_context("/methodology"):
        html = pages.methodology()
    for expected in ("8 hours", "18 hours", "54 hours", "storage span is temporarily unavailable"):
        assert expected in html
    assert "candidate cut-off" not in html


def test_topic_info_uses_the_judges_actual_instructions_and_model(monkeypatch):
    from pipeline import pill_eval, pill_judge
    from routes import api_feed

    monkeypatch.setattr(pill_eval, "JUDGE_MODEL", "gateway/models/fixture-judge")
    with Flask(__name__).app_context():
        info = api_feed.api_pill_info("supply-chain-alerts").get_json()
    assert info["judge_model"] == "fixture-judge"
    assert info["judge_criteria"] == pill_judge.intent_for("supply_chain")
