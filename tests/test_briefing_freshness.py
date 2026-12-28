"""The briefing freshness line must report observations, not promises.

Issue #71. Three things disagreed about "fresh":

  * the bar computed ``generated_at + ttl`` and printed "Next update in any
    moment" for the whole band where a 3h briefing was 3h-6h old;
  * the prewarm schedule ran 5x/day with an 8h overnight gap, so the promise was
    unachievable by construction;
  * nothing recorded whether an attempt had succeeded, so six weeks of ~90%
    prewarm failures were invisible to the page.

These tests pin all three halves: the server records every attempt per
(view, window), the public payload serves the state, and the shipped
``updateFreshnessBar`` renders it. The render assertion runs the real
``dashboard/static/js/markdown.js`` in Node (``tests/js/freshness_bar.mjs``)
rather than re-implementing its strings in Python — a second implementation
would drift and keep passing while the page lied.

Run with the repo venv:  .venv\\Scripts\\python.exe -m pytest tests\\test_briefing_freshness.py -v
"""
import json
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from flask import Flask

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT))

import models  # noqa: E402
from briefing import (  # noqa: E402
    ATTEMPT_TABLE_DDL,
    BriefingGenerationError,
    classify_generation_error,
    get_briefing_attempt,
    record_briefing_attempt,
)
from pipeline.prewarm_briefings import (  # noqa: E402
    CADENCE_HOURS,
    NOW_FRESH_S,
    daily_target_date,
    next_run_at,
)
from routes import api_briefing as route  # noqa: E402

NODE = shutil.which("node")
BAR_SCRIPT = ROOT / "tests" / "js" / "freshness_bar.mjs"


def _utc(offset=None):
    """UTC stamp in the same format briefing_cache uses."""
    return (datetime.utcnow() + (offset or timedelta())).strftime("%Y-%m-%d %H:%M:%S")


def _local_clock(utc_stamp):
    """The local 24h clock + zone abbreviation the bar shows for a UTC stamp.

    Windows strftime('%Z') returns the LONG name ('Eastern Standard Time') while
    the browser's Intl renders the abbreviation ('EST'). Deriving the initials
    keeps the assertion faithful on both platforms instead of failing on the one
    the product actually runs on.
    """
    dt = datetime.strptime(utc_stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    local = dt.astimezone()
    zone = local.strftime("%Z") or ""
    if " " in zone:
        zone = "".join(word[0] for word in zone.split() if word)
    return local.strftime("%H:%M ") + zone


def render(states):
    """innerHTML of the real freshness bar for each state dict."""
    if not NODE:
        pytest.fail("node is required to render the shipped freshness bar "
                    f"({BAR_SCRIPT}); install Node.js or run this test where it exists")
    proc = subprocess.run([NODE, str(BAR_SCRIPT), json.dumps(states)],
                          capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, f"node failed: {proc.stderr}"
    return json.loads(proc.stdout)


# --- fixtures -------------------------------------------------------------------

@pytest.fixture
def users_db(tmp_path, monkeypatch):
    """A tiny users.db with the real schema pieces the route touches."""
    path = tmp_path / "users.db"

    def connect():
        con = sqlite3.connect(path)
        con.row_factory = sqlite3.Row
        return con

    con = connect()
    con.execute("CREATE TABLE briefing_cache (cache_key TEXT PRIMARY KEY, briefing TEXT, "
                "article_count INTEGER, generated_at TEXT, sources_json TEXT, meta_json TEXT, "
                "product TEXT NOT NULL DEFAULT 'window', recap_date TEXT)")
    # The live tables are created on first write; seed them here so a test can
    # start from "an attempt already happened".
    con.execute(ATTEMPT_TABLE_DDL)
    con.execute("CREATE TABLE briefing_now_state (view_id TEXT PRIMARY KEY, "
                "last_attempt_at TEXT, last_attempt_outcome TEXT, last_attempt_trigger TEXT, "
                "last_attempt_detail TEXT, last_success_at TEXT, "
                "consecutive_failures INTEGER NOT NULL DEFAULT 0, "
                "attempt_count INTEGER NOT NULL DEFAULT 0, failure_count INTEGER NOT NULL DEFAULT 0)")
    con.commit()
    con.close()
    monkeypatch.setattr(models, "get_user_db", connect)
    return path


@pytest.fixture
def client(users_db):
    route._regen_in_flight.clear()
    app = Flask(__name__)
    app.config.update(TESTING=True)
    app.register_blueprint(route.bp)
    yield app.test_client()
    route._regen_in_flight.clear()


def _seed_cache(path, key, generated_at, text="A cached update [1]."):
    con = sqlite3.connect(path)
    con.execute("INSERT OR REPLACE INTO briefing_cache "
                "(cache_key, briefing, article_count, generated_at, sources_json, meta_json) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (key, text, 5, generated_at,
                 json.dumps([{"n": 1, "title": "A source", "link": "https://example.org"}]), "{}"))
    con.commit()
    con.close()


def _seed_attempt(path, view_id, hours, at, outcome, consecutive):
    con = sqlite3.connect(path)
    con.execute(
        "INSERT OR REPLACE INTO briefing_attempt_state "
        "(view_id, hours, cache_key, last_attempt_at, last_attempt_outcome, "
        " last_attempt_trigger, last_success_at, consecutive_failures, "
        " attempt_count, failure_count) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (view_id, hours, f"{view_id}:{hours}", at, outcome, "prewarm", None,
         consecutive, consecutive + 1, consecutive))
    con.commit()
    con.close()


# --- the payload the bar reads --------------------------------------------------

def test_fresh_now_reports_its_generation_baseline_and_next_run(users_db, client):
    """A fresh Now must carry its real generation time, the baseline it changed
    from, and the next cadence slot — observations, not promises."""
    generated_at = _utc(timedelta(minutes=-10))
    baseline = _utc(timedelta(hours=-3, minutes=-10))
    _seed_cache(users_db, "now:_all", generated_at, "## Global News — Now\n\n### Newly discovered\n- x [1]")
    con = sqlite3.connect(users_db)
    con.execute("INSERT INTO briefing_cache (cache_key, briefing, article_count, generated_at, "
                "sources_json, meta_json, product) VALUES "
                "('now:_all', '## Global News — Now\n\n### Newly discovered\n- x [1]', 1, ?, ?, ?, 'now') "
                "ON CONFLICT(cache_key) DO UPDATE SET meta_json=excluded.meta_json",
                (generated_at, json.dumps([{"n": 1, "title": "A source", "link": "https://example.org"}]),
                 json.dumps({"baseline_generated_at": baseline,
                             "delta_mode": "since", "delta_comprehensive": True,
                             "quiet": False, "counts": {"new": 1, "material": 0, "continuing": 0}})))
    con.commit()
    con.close()

    body = client.get("/api/now?view=&hours=24").json

    assert body["generated_at"] == generated_at
    assert body["baseline_generated_at"] == baseline
    assert body["delta_mode"] == "since"
    assert body["delta_comprehensive"] is True
    assert body["next_eligible_at"], "Now must report the next cadence slot"
    assert datetime.strptime(body["next_eligible_at"], "%Y-%m-%d %H:%M:%S") > datetime.utcnow()

    html = render([{
        "product": "now", "generatedAt": body["generated_at"], "ttlS": body["cache_ttl_s"],
        "articleCount": body["article_count"],
        "baselineGeneratedAt": body["baseline_generated_at"],
        "deltaMode": body["delta_mode"], "deltaComprehensive": body["delta_comprehensive"],
        "attempt": {
            "nextEligibleAt": body["next_eligible_at"],
            "lastAttemptAt": body["last_attempt_at"],
            "lastAttemptOutcome": body["last_attempt_outcome"],
            "consecutiveFailures": body["consecutive_failures"],
        },
    }])[0]

    assert f"Generated {_local_clock(body['generated_at'])}" in html
    assert "Changes since " in html
    assert "next ~" in html
    assert "any moment" not in html


def test_an_asof_now_never_claims_a_change(users_db, client):
    generated_at = _utc(timedelta(minutes=-20))
    con = sqlite3.connect(users_db)
    con.execute("INSERT INTO briefing_cache (cache_key, briefing, article_count, generated_at, "
                "sources_json, meta_json, product) VALUES "
                "('now:_all', 'text', 1, ?, '[]', ?, 'now')",
                (generated_at, json.dumps({"delta_mode": "asof", "delta_comprehensive": False,
                                           "quiet": True, "counts": {}})))
    con.commit()
    con.close()
    body = client.get("/api/now?view=").json
    html = render([{
        "product": "now", "generatedAt": body["generated_at"], "ttlS": body["cache_ttl_s"],
        "articleCount": 1, "baselineGeneratedAt": None, "deltaMode": "asof",
        "deltaComprehensive": False, "quiet": True,
        "attempt": {"nextEligibleAt": body["next_eligible_at"]},
    }])[0]
    assert "As of this update" in html
    assert "Changes since" not in html
    assert "no material changes" not in html, "the quiet message belongs in the body only"


def test_next_run_is_the_cadence_not_a_window_rule():
    after = datetime.utcnow()
    for hours in (3, 6, 24, 72, 168, 720):
        nxt = next_run_at(hours, after)
        assert nxt is not None and nxt > after
        assert (nxt - after) <= timedelta(hours=CADENCE_HOURS)
    assert next_run_at(3, after) == next_run_at(24, after)


def test_expired_combo_with_a_failed_attempt_names_the_failure(users_db, client):
    """Overdue + a failure since it came due = say so, with the code."""
    generated_at = _utc(timedelta(hours=-5))
    _seed_cache(users_db, "_all:3", generated_at)
    _seed_attempt(users_db, "_all", 3, _utc(timedelta(minutes=-4)),
                  "failed:provider_unavailable", 2)

    body = client.get("/api/briefing?hours=3").json

    assert body["stale"] is True
    assert body["last_attempt_outcome"] == "failed:provider_unavailable"
    assert body["consecutive_failures"] == 2

    html = render([{
        "generatedAt": body["generated_at"], "ttlS": body["cache_ttl_s"],
        "articleCount": body["article_count"],
        "attempt": {
            "nextEligibleAt": body["next_eligible_at"],
            "lastAttemptAt": body["last_attempt_at"],
            "lastAttemptOutcome": body["last_attempt_outcome"],
            "consecutiveFailures": body["consecutive_failures"],
        },
    }])[0]

    assert "Updated 5h ago" in html
    assert "last attempt 4m ago failed (provider_unavailable)" in html
    assert "any moment" not in html


def test_expired_combo_without_a_recent_attempt_says_overdue(users_db, client):
    """Silence is reported as silence, never as a success or a promise."""
    _seed_cache(users_db, "_all:24", _utc(timedelta(hours=-30)))
    # Last attempt happened before the cache went stale, so it explains nothing.
    _seed_attempt(users_db, "_all", 24, _utc(timedelta(hours=-31)), "ok", 0)

    body = client.get("/api/briefing?hours=24").json
    html = render([{
        "generatedAt": body["generated_at"], "ttlS": body["cache_ttl_s"],
        "articleCount": body["article_count"],
        "attempt": {
            "nextEligibleAt": body["next_eligible_at"],
            "lastAttemptAt": body["last_attempt_at"],
            "lastAttemptOutcome": body["last_attempt_outcome"],
            "consecutiveFailures": body["consecutive_failures"],
        },
    }])[0]

    assert "Updated 1d ago" in html
    assert "update overdue" in html
    assert "any moment" not in html


@pytest.mark.parametrize("product", ["now", None], ids=["now", "window"])
def test_a_cached_page_behind_a_locked_database_reads_as_delayed(product):
    generated = _utc(timedelta(hours=-5))
    state = {"generatedAt": generated, "ttlS": 3600, "articleCount": 4,
             "attempt": {"lastAttemptAt": _utc(timedelta(minutes=-4)),
                         "lastAttemptOutcome": "failed:db_busy"}}
    if product:
        state["product"] = product
    html, = render([state])
    assert "Scheduled update delayed \u00b7 Showing the last saved briefing" in html
    assert (f"Generated {_local_clock(generated)}" if product else "Updated 5h ago") in html
    assert "db_busy" not in html and "failed" not in html and "Generating" not in html


def test_the_string_any_moment_is_unreachable_at_any_age():
    """Sweep every window across the band the old code lied in (issue #71)."""
    now = datetime.utcnow()
    states = []
    for ttl_s in (3 * 3600, 4 * 3600, 8 * 3600, 12 * 3600, 24 * 3600):
        for age_s in (0, 59, ttl_s - 1, ttl_s, ttl_s + 1, ttl_s + 1800,
                      ttl_s + 3599, ttl_s + 3600, ttl_s + 3601, 2 * ttl_s,
                      6 * ttl_s, 30 * 24 * 3600):
            gen = (now - timedelta(seconds=age_s)).strftime("%Y-%m-%d %H:%M:%S")
            for attempt in ({}, {"lastAttemptOutcome": "failed:timeout",
                                 "lastAttemptAt": _utc(timedelta(minutes=-1))}):
                states.append({"generatedAt": gen, "ttlS": ttl_s,
                               "articleCount": 3, "attempt": attempt})
    rendered = render(states)

    assert len(rendered) == len(states)
    for html in rendered:
        assert "any moment" not in html
        assert "moment" not in html
        # Every state still says something about age.
        assert "Updated " in html


def test_a_3h_briefing_at_5h_old_is_overdue_not_promised(users_db):
    """The exact state observed on 2026-11-22: 3h window, 5h old."""
    html = render([{
        "generatedAt": _utc(timedelta(hours=-5)), "ttlS": 3 * 3600,
        "articleCount": 12, "attempt": {},
    }])[0]
    assert "Updated 5h ago" in html
    assert "update overdue" in html


# --- recording attempts ---------------------------------------------------------

def test_consecutive_failures_climb_and_a_success_resets_them(users_db):
    record_briefing_attempt("", 3, "failed:timeout")
    state = get_briefing_attempt("", 3)
    assert state["consecutive_failures"] == 1
    assert state["last_attempt_outcome"] == "failed:timeout"
    assert state["attempt_count"] == 1 and state["failure_count"] == 1
    assert state["last_success_at"] is None

    record_briefing_attempt("", 3, "failed:provider_unavailable", detail="503 from gateway")
    state = get_briefing_attempt("", 3)
    assert state["consecutive_failures"] == 2
    assert state["attempt_count"] == 2 and state["failure_count"] == 2

    # A skip says nothing about the provider: it must not be read as a recovery.
    record_briefing_attempt("", 3, "skipped_fresh")
    state = get_briefing_attempt("", 3)
    assert state["consecutive_failures"] == 2
    assert state["last_attempt_outcome"] == "skipped_fresh"
    assert state["attempt_count"] == 3 and state["failure_count"] == 2

    record_briefing_attempt("", 3, "ok")
    state = get_briefing_attempt("", 3)
    assert state["consecutive_failures"] == 0
    assert state["last_attempt_outcome"] == "ok"
    assert state["last_success_at"]
    assert state["attempt_count"] == 4 and state["failure_count"] == 2


def test_attempt_state_is_per_combo(users_db):
    record_briefing_attempt("", 3, "failed:timeout")
    record_briefing_attempt("europe", 3, "ok")
    record_briefing_attempt("", 24, "failed:busy")
    assert get_briefing_attempt("", 3)["consecutive_failures"] == 1
    assert get_briefing_attempt("europe", 3)["consecutive_failures"] == 0
    assert get_briefing_attempt("", 24)["last_attempt_outcome"] == "failed:busy"


def test_a_first_ever_skip_is_not_a_failure(users_db):
    """A skip on a combo that has never failed must not be born a failure.

    Found live on 2026-11-23: the first recorded attempt for global:24 was a
    skip, and the insert path marked it consecutive_failures=1.
    """
    record_briefing_attempt("", 24, "skipped_fresh")
    state = get_briefing_attempt("", 24)
    assert state["consecutive_failures"] == 0
    assert state["failure_count"] == 0
    assert state["attempt_count"] == 1
    assert state["last_attempt_outcome"] == "skipped_fresh"


def test_no_attempt_row_reads_as_no_observation(users_db):
    assert get_briefing_attempt("", 720) is None


def test_fetch_briefing_events_names_a_missing_connection(monkeypatch):
    from briefing import _fetch_briefing_events
    import briefing as briefing_mod
    monkeypatch.setattr(briefing_mod, "get_db", lambda: None)
    with pytest.raises(BriefingGenerationError) as exc:
        _fetch_briefing_events("", 3)
    assert exc.value.code == "db_busy"


def test_generation_errors_map_to_the_codes_the_label_shows():
    from urllib.error import HTTPError, URLError
    import socket

    assert classify_generation_error(HTTPError("u", 503, "busy", {}, None)) == "provider_unavailable"
    assert classify_generation_error(HTTPError("u", 429, "slow down", {}, None)) == "provider_unavailable"
    assert classify_generation_error(HTTPError("u", 401, "no", {}, None)) == "http_401"
    assert classify_generation_error(socket.timeout("read timed out")) == "timeout"
    assert classify_generation_error(URLError(socket.timeout("read timed out"))) == "timeout"
    assert classify_generation_error(URLError("name resolution")) == "provider_unreachable"
    assert classify_generation_error(RuntimeError("no gateway key")) == "no_gateway_key"
    assert classify_generation_error(ValueError("something else")) == "generation_error"


def test_the_cadence_is_three_hours_and_daily_targets_a_completed_day():
    assert CADENCE_HOURS == 3
    assert NOW_FRESH_S == 3 * 3600
    # 00:30 UTC on the 25th: the 24th is complete but still inside the 90m lag,
    # so the target stays on the 23rd (already generated, skipped).
    assert daily_target_date(datetime(2026, 11, 25, 0, 30)) == "2026-11-23"
    assert daily_target_date(datetime(2026, 11, 25, 1, 45)) == "2026-11-24"
    assert daily_target_date(datetime(2026, 11, 25, 12, 0)) == "2026-11-24"


def test_now_bar_labels_the_observed_cutoff_not_the_completion_time(users_db, client):
    """The reader must see the same baseline the classifier used."""
    generated = _utc(timedelta(minutes=-10))
    observed = _utc(timedelta(hours=-3, minutes=-10))
    completed = _utc(timedelta(hours=-3))
    con = sqlite3.connect(users_db)
    con.execute("INSERT INTO briefing_cache (cache_key, briefing, article_count, generated_at, "
                "sources_json, meta_json, product) VALUES "
                "('now:_all', 'text', 1, ?, '[]', ?, 'now')",
                (generated, json.dumps({"baseline_observed_at": observed,
                                        "baseline_generated_at": completed,
                                        "candidate_observed_at": generated,
                                        "delta_mode": "since", "delta_comprehensive": True})))
    con.commit()
    con.close()

    body = client.get("/api/now?view=").json
    html = render([{
        "product": "now", "generatedAt": body["generated_at"], "ttlS": body["cache_ttl_s"],
        "articleCount": 1,
        "baselineObservedAt": body["baseline_observed_at"],
        "baselineGeneratedAt": body["baseline_generated_at"],
        "deltaMode": body["delta_mode"], "deltaComprehensive": True,
        "attempt": {"nextEligibleAt": body["next_eligible_at"]},
    }])[0]
    observed_clock = _local_clock(observed)
    completed_clock = _local_clock(completed)
    assert f"Changes since {observed_clock}" in html
    assert f"Changes since {completed_clock}" not in html
