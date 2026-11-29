"""Preflight must validate the stored BODY, not only the stored assignments.

A writer can (and did) put a known three-day-old source under Newly discovered.
The stored sources_json still says "continuing", so a check that only inspects
assignments approves it. preflight_now now runs the same validator as
production on the actual briefing text and exits non-zero in gate mode.

No model calls, no network.
"""
import json
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "dashboard"))

import briefing  # noqa: E402
from eval.briefing_audit import replay, store  # noqa: E402


def _db(tmp_path, rows):
    path = tmp_path / "users.db"
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.execute("""CREATE TABLE briefing_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT, cache_key TEXT, view_id TEXT, hours INTEGER,
        generated_at TEXT, briefing TEXT, article_count INTEGER, sources_json TEXT,
        meta_json TEXT, trigger TEXT, product TEXT, recap_date TEXT)""")
    for row in rows:
        con.execute(
            "INSERT INTO briefing_history (cache_key, view_id, hours, generated_at, briefing, "
            "article_count, sources_json, meta_json, trigger, product) "
            "VALUES (?,?,?,?,?,?,?,?, 'prewarm', 'now')", row)
    con.commit()
    con.close()

    def open_ro():
        c = sqlite3.connect(path)
        c.row_factory = sqlite3.Row
        return c

    return path, open_ro


def _row(generated, briefing, sources, *, baseline=None):
    meta = {"delta_mode": "since",
            "baseline_observed_at": baseline or
            (datetime.strptime(generated, "%Y-%m-%d %H:%M:%S")
             - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S"),
            "candidate_observed_at": generated,
            "delta_comprehensive": True}
    return ("now:_all", "_all", 0, generated, briefing, 2,
            json.dumps(sources), json.dumps(meta))


def _source(n, section, discovery, first_seen, title):
    return {"n": n, "section": section, "discovery": discovery,
            "first_seen": first_seen, "latest_seen": first_seen,
            "title": title, "outlet": "Wire", "n_sources": 1,
            "link": f"https://example.test/{n}", "new_coverage_count": 0}


def test_preflight_rejects_a_stored_writer_promotion(tmp_path, monkeypatch):
    generated = (datetime.utcnow() - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    old_first = (datetime.strptime(generated, "%Y-%m-%d %H:%M:%S")
                 - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
    new_first = (datetime.strptime(generated, "%Y-%m-%d %H:%M:%S")
                 - timedelta(minutes=40)).strftime("%Y-%m-%d %H:%M:%S")
    body = ("## Global News — Now\n\nA lead [2].\n\n"
            "### Newly discovered\n- **Old story:** promoted into new [1]\n\n"
            "### Continuing\n- **Genuinely new:** [2]\n")
    sources = [_source(1, "continuing", "known", old_first, "Three-day-old standoff"),
               _source(2, "new", "new", new_first, "Fresh report")]
    _path, open_ro = _db(tmp_path, [_row(generated, body, sources)])
    monkeypatch.setattr(store, "users_db_ro", open_ro)

    result = replay.preflight_now(5, 7)

    assert result["rows"] == 1
    assert result["problems"], "the promoted body must be rejected"
    why = " ".join(result["problems"][0]["why"])
    assert "Newly discovered" in why and "[1]" in why


def test_preflight_gate_exit_status_is_nonzero_on_problems(tmp_path, monkeypatch):
    generated = (datetime.utcnow() - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    old_first = (datetime.strptime(generated, "%Y-%m-%d %H:%M:%S")
                 - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
    body = "## Global News — Now\n\nLead [1].\n\n### Newly discovered\n- Promoted [1]\n"
    sources = [_source(1, "continuing", "known", old_first, "Old story")]
    _path, open_ro = _db(tmp_path, [_row(generated, body, sources)])
    monkeypatch.setattr(store, "users_db_ro", open_ro)

    assert replay.main(["--preflight-now", "--n", "5", "--days", "7"]) == 1


def test_preflight_accepts_a_valid_body_and_returns_zero(tmp_path, monkeypatch):
    generated = (datetime.utcnow() - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    new_first = (datetime.strptime(generated, "%Y-%m-%d %H:%M:%S")
                 - timedelta(minutes=40)).strftime("%Y-%m-%d %H:%M:%S")
    body = ("## Global News — Now\n\nA fresh report [1].\n\n"
            "### Newly discovered\n- **Report:** newly reported [1]\n")
    sources = [_source(1, "new", "new", new_first, "Fresh report")]
    _path, open_ro = _db(tmp_path, [_row(generated, body, sources)])
    monkeypatch.setattr(store, "users_db_ro", open_ro)

    result = replay.preflight_now(5, 7)
    assert result["problems"] == []
    assert replay.main(["--preflight-now", "--n", "5", "--days", "7"]) == 0


def test_preflight_accepts_a_real_shaped_continuing_only_quiet_row(tmp_path, monkeypatch):
    generated = (datetime.utcnow() - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    old_first = (datetime.strptime(generated, "%Y-%m-%d %H:%M:%S")
                 - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
    body = ("## Global News — Now\n\nNo material changes since the previous update.\n\n"
            "Ongoing coverage below is context, not a new development.\n\n"
            "### Continuing\n"
            "- **Three-day-old standoff** — Talks remain paused. First seen 3d ago [1]\n")
    sources = [_source(1, "continuing", "known", old_first, "Three-day-old standoff")]
    row = list(_row(generated, body, sources))
    meta = json.loads(row[7])
    meta.update({"quiet": True, "quiet_background": True,
                 "counts": {"new": 0, "material": 0, "continuing": 1}})
    row[7] = json.dumps(meta)
    _path, open_ro = _db(tmp_path, [row])
    monkeypatch.setattr(store, "users_db_ro", open_ro)

    result = replay.preflight_now(5, 7)

    assert result["problems"] == []


def test_preflight_accepts_the_rich_quiet_shape(tmp_path, monkeypatch):
    generated = (datetime.utcnow() - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    old_first = (datetime.strptime(generated, "%Y-%m-%d %H:%M:%S")
                 - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
    body = ("## Global News — Now\n\n"
            "**Now** shows significant stories with coverage observed during the last 72 hours.\n\n"
            "### What changed since the previous update\n"
            "No newly discovered or material developments since the previous update. "
            "1 ongoing situation remains active.\n\n"
            "### Situation now · active in the last 72 hours\n"
            "**Three-day-old standoff [1]**\n\n"
            "Talks remain paused while negotiators stay in contact and officials assess the next "
            "round of proposals, leaving the operational outcome unresolved for affected parties [1].\n\n"
            "**Since previous Now:** no verified new fact emerged from the supplied reporting, so "
            "recent recirculation remains background rather than a material development [1].\n\n"
            "**Why it remains relevant:** the unresolved dispute still shapes planning and public "
            "attention while the parties search for an acceptable settlement [1].\n\n"
            "First seen 3d ago · latest coverage 2h ago · 4 sources [1]\n")
    sources = [_source(1, "continuing", "known", old_first, "Three-day-old standoff")]
    row = list(_row(generated, body, sources))
    meta = json.loads(row[7])
    meta.update({"quiet": True, "quiet_background": True,
                 "counts": {"new": 0, "material": 0, "continuing": 1}})
    row[7] = json.dumps(meta)
    _path, open_ro = _db(tmp_path, [row])
    monkeypatch.setattr(store, "users_db_ro", open_ro)

    result = replay.preflight_now(5, 7)

    assert result["problems"] == []


def test_preflight_still_requires_old_event_framing_for_a_new_old_story(tmp_path, monkeypatch):
    generated = (datetime.utcnow() - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    old_first = (datetime.strptime(generated, "%Y-%m-%d %H:%M:%S")
                 - timedelta(hours=48)).strftime("%Y-%m-%d %H:%M:%S")
    body = ("## Global News — Now\n\nA report was newly discovered [1].\n\n"
            "### Newly discovered\n- **2023 flood report:** newly reported [1]\n")
    sources = [_source(1, "new", "new", old_first, "2023 flood report resurfaces")]
    _path, open_ro = _db(tmp_path, [_row(generated, body, sources)])
    monkeypatch.setattr(store, "users_db_ro", open_ro)
    real_builder = briefing._build_now_prompt

    def missing_framing(*args, **kwargs):
        return real_builder(*args, **kwargs).replace("newly reported", "recently covered")

    monkeypatch.setattr(briefing, "_build_now_prompt", missing_framing)

    result = replay.preflight_now(5, 7)

    why = " ".join(result["problems"][0]["why"])
    assert "prompt lost the old-event framing rule" in why


def test_preflight_checks_no_promotion_for_a_continuing_only_row(tmp_path, monkeypatch):
    generated = (datetime.utcnow() - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    old_first = (datetime.strptime(generated, "%Y-%m-%d %H:%M:%S")
                 - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
    body = ("## Global News — Now\n\nNo material changes since the previous update.\n\n"
            "### Continuing\n- **Tracked story:** still running [1]\n")
    sources = [_source(1, "continuing", "known", old_first, "Tracked story")]
    _path, open_ro = _db(tmp_path, [_row(generated, body, sources)])
    monkeypatch.setattr(store, "users_db_ro", open_ro)
    real_builder = briefing._build_now_prompt
    monkeypatch.setattr(
        briefing, "_build_now_prompt",
        lambda *a, **k: real_builder(*a, **k).replace("may NOT move", "should not move"))

    result = replay.preflight_now(5, 7)

    assert "prompt lost the no-promotion rule" in result["problems"][0]["why"]


def test_preflight_flags_a_since_row_without_an_observed_cutoff(tmp_path, monkeypatch):
    generated = (datetime.utcnow() - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    body = "## Global News — Now\n\nNothing much [1].\n"
    sources = [_source(1, "new", "new", generated, "Fresh report")]
    row = list(_row(generated, body, sources))
    meta = json.loads(row[7])
    meta.pop("baseline_observed_at", None)
    meta["baseline_generated_at"] = generated
    row[7] = json.dumps(meta)
    _path, open_ro = _db(tmp_path, [row])
    monkeypatch.setattr(store, "users_db_ro", open_ro)

    result = replay.preflight_now(5, 7)
    assert any("baseline_missing_observed_at" in p["why"]
               for p in result["problems"])


def test_preflight_reports_temporal_language_in_the_stored_body(tmp_path, monkeypatch):
    generated = (datetime.utcnow() - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    old_first = (datetime.strptime(generated, "%Y-%m-%d %H:%M:%S")
                 - timedelta(hours=48)).strftime("%Y-%m-%d %H:%M:%S")
    body = ("## Global News — Now\n\nThe flood happened today, officials said [1].\n\n"
            "### Newly discovered\n- **Report:** newly reported [1]\n")
    sources = [_source(1, "new", "new", old_first, "2023 flood report resurfaces")]
    _path, open_ro = _db(tmp_path, [_row(generated, body, sources)])
    monkeypatch.setattr(store, "users_db_ro", open_ro)

    result = replay.preflight_now(5, 7)
    why = " ".join(result["problems"][0]["why"])
    assert "lead uses 'today'" in why and "older than 24h" in why
