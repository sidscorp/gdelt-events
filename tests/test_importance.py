"""Importance scoring, feed payloads and reader controls.

Uses synthetic windows, Flask request contexts and the shipped JavaScript.

Run with:
    pytest tests/test_importance.py -v
"""
import json
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

from flask import Flask, render_template

# Make the dashboard package importable without installing it.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "dashboard"))

import articles  # noqa: E402
from importance import compute_importance  # noqa: E402

DASH = Path(__file__).resolve().parents[1] / "dashboard"


def _ts(dt):
    return int(dt.strftime("%Y%m%d%H%M%S"))


def test_recent_burst_beats_old_singleton():
    now = datetime(2026, 7, 1, 12, 0, 0)
    events = [
        {"id": "burst", "n_sources": 18,
         "first_seen": _ts(now - timedelta(hours=3)),
         "latest_seen": _ts(now - timedelta(hours=1))},
        {"id": "old_single", "n_sources": 1,
         "crawled_at": _ts(now - timedelta(hours=50))},
    ]
    ranked = compute_importance(events, now=now)
    assert ranked[0]["id"] == "burst"
    assert ranked[0]["_imp"] > ranked[1]["_imp"]


def test_coverage_dominates_when_recency_equal():
    now = datetime(2026, 7, 1, 12, 0, 0)
    same = _ts(now - timedelta(hours=1))
    events = [
        {"id": "low", "n_sources": 2, "first_seen": same, "latest_seen": same},
        {"id": "high", "n_sources": 25, "first_seen": same, "latest_seen": same},
    ]
    ranked = compute_importance(events, now=now)
    assert ranked[0]["id"] == "high"


def test_all_singletons_fall_back_to_recency():
    """When coverage is constant, ranking reduces to newest-first (≈ date sort)."""
    now = datetime(2026, 7, 1, 12, 0, 0)
    events = [
        {"id": "older", "n_sources": 1, "crawled_at": _ts(now - timedelta(hours=5))},
        {"id": "newer", "n_sources": 1, "crawled_at": _ts(now - timedelta(hours=1))},
    ]
    ranked = compute_importance(events, now=now)
    assert [e["id"] for e in ranked] == ["newer", "older"]


def test_scores_are_bounded_and_present():
    now = datetime(2026, 7, 1, 12, 0, 0)
    events = [
        {"id": "a", "n_sources": 10,
         "first_seen": _ts(now - timedelta(hours=6)),
         "latest_seen": _ts(now - timedelta(hours=2))},
        {"id": "b", "n_sources": 1, "crawled_at": _ts(now - timedelta(hours=1))},
    ]
    ranked = compute_importance(events, now=now)
    for e in ranked:
        assert "_imp" in e
        assert 0.0 <= e["_imp"] <= 1.0


def test_empty_and_junk_timestamps_do_not_crash():
    now = datetime(2026, 7, 1, 12, 0, 0)
    assert compute_importance([]) == []
    events = [
        {"id": "junk", "n_sources": "not-a-number",
         "first_seen": "garbage", "latest_seen": None},
        {"id": "ok", "n_sources": 3, "crawled_at": _ts(now - timedelta(hours=1))},
    ]
    ranked = compute_importance(events, now=now)
    assert len(ranked) == 2
    assert all("_imp" in e for e in ranked)


def test_explanation_matches_normalized_contributions_and_score():
    now = datetime(2026, 7, 1, 12)
    events = [
        {"id": "burst", "n_sources": 8, "first_seen": _ts(now - timedelta(hours=3)),
         "latest_seen": _ts(now - timedelta(hours=1))},
        {"id": "recent", "crawled_at": _ts(now)},
        {"id": "old", "crawled_at": _ts(now - timedelta(hours=6))},
    ]
    ranked = compute_importance(events, now=now)
    assert [e["id"] for e in ranked] == ["burst", "recent", "old"]
    burst = ranked[0]["importance"]
    assert burst["source_count"] == 8
    assert burst["per_hour"] == 4
    assert burst["age_hours"] == 1
    assert burst["coverage"] == 0.5
    assert burst["velocity"] == 0.2
    assert 0 < burst["recency"] < 0.3
    for event in ranked:
        why = event["importance"]
        total = why["coverage"] + why["velocity"] + why["recency"]
        assert round(total, 6) == event["_imp"] == why["score"]
    assert ranked[-1]["importance"]["score"] == 0


def test_feed_explains_the_whole_window_before_pagination(monkeypatch):
    cards = [{"n_sources": n, "url": f"https://example.test/{n}", "source": "Example",
              "title": f"Fixture article {n}", "time_ago": "now"} for n in (1, 4)]
    monkeypatch.setattr(articles, "_global_window_events", lambda *args, **kwargs: cards)
    app = Flask(__name__, template_folder=str(DASH / "templates"))
    with app.test_request_context("/?per_page=1"):
        card, = articles._api_articles_inner(None).get_json()["articles"]
        assert "_imp" not in card
        assert card["importance"]["score"] == 0.7
        assert card["importance"]["age_hours"] is None
        html = render_template("index.html", ssr_articles=[card])
    assert "Top stories" in html and "Everything" in html
    assert "Why this rank?" in html
    assert card["importance"]["explanation"] in html
    assert "4 articles" in html and "70.0" in html

    js = (DASH / "static/js/dashboard.js").read_text(encoding="utf-8")
    render = js[js.index("function esc("):js.index("function renderPagination(")]
    params = js[js.index("function buildArticleParams("):js.index("function _viewLabel(")]
    script = render + params + """
        const card = JSON.parse(process.argv[1]);
        console.log(JSON.stringify([
          renderArticle(card), renderArticle({...card, importance: undefined}),
          Object.fromEntries(buildArticleParams({order:'date', sort:'oldest'})),
          Object.fromEntries(buildArticleParams({order:'importance'}))
        ]));
    """
    ranked, raw, date_params, top_params = json.loads(subprocess.check_output(
        ["node", "-e", script, json.dumps(card)], text=True))
    assert "Why this rank?" in ranked and card["importance"]["explanation"] in ranked
    assert "Why this rank?" not in raw
    assert date_params["order"] == "date" and date_params["rollup"] == "0"
    assert date_params["sort"] == "oldest"
    assert "order" not in top_params and "rollup" not in top_params


def test_original_reports_drive_both_volume_signals_with_legacy_fallback():
    wire = {"id": "wire", "n_sources": 12, "original_reports": 1}
    distinct = {"id": "local", "n_sources": 3, "original_reports": 3}
    assert compute_importance([wire, distinct])[0] is distinct
    assert wire["importance"]["per_hour"] == 2
    assert wire["importance"]["coverage"] == wire["importance"]["velocity"] == 0
    assert distinct["_imp"] == 0.7
    old = compute_importance([{"n_sources": 12}, {"n_sources": 3}])
    fallback = compute_importance([{"n_sources": 12, "original_reports": None}, {"n_sources": 3}])
    assert [e["importance"] for e in fallback] == [e["importance"] for e in old]
