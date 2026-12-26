"""Offline unit tests for two-tier day-by-day event sequences (pipeline/event_timeline.py)."""
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "dashboard"))

import briefing_evidence as be  # noqa: E402
import event_context as ec  # noqa: E402
from pipeline import event_timeline as et  # noqa: E402


def _sample_days():
    return [
        {
            "date_iso": "2026-12-21",
            "short_label": "Dec 21",
            "label": "Mon, Dec 21",
            "count": 4,
            "articles": [
                {
                    "title": "House passes AI chip export control bill in 331-0 vote",
                    "description": "The House approved a bipartisan package tightening advanced semiconductor export rules to China.",
                    "outlet": "Reuters",
                    "url": "https://reuters.test/1",
                    "is_rep": True,
                },
            ],
        },
        {
            "date_iso": "2026-12-24",
            "short_label": "Dec 24",
            "label": "Thu, Dec 24",
            "count": 3,
            "articles": [
                {
                    "title": "Trump tells NBC he will sign the semiconductor export package",
                    "description": "President Donald Trump said he plans to sign the chip export control legislation and ruled out a veto.",
                    "outlet": "NBC News",
                    "url": "https://nbc.test/2",
                    "is_rep": False,
                },
            ],
        },
        {
            "date_iso": "2026-12-25",
            "short_label": "Dec 25",
            "label": "Fri, Dec 25",
            "count": 2,
            "articles": [
                {
                    "title": "Beijing warns of retaliatory tariffs over chip export restrictions",
                    "description": "China's commerce ministry threatened countermeasures against US tech suppliers if the bill becomes law.",
                    "outlet": "AP",
                    "url": "https://ap.test/3",
                    "is_rep": False,
                },
            ],
        },
    ]


def test_tier1_extractive_sequence_detects_initial_and_novel_progression():
    seq = et.build_extractive_sequence(_sample_days())
    assert set(seq.keys()) == {"2026-12-21", "2026-12-24", "2026-12-25"}
    assert seq["2026-12-21"]["kind"] == "initial"
    assert seq["2026-12-24"]["kind"] == "progression"
    assert seq["2026-12-25"]["kind"] == "progression"
    assert "bipartisan" in seq["2026-12-21"]["summary"]
    assert "Trump" in seq["2026-12-24"]["summary"]


def test_tier2_frozen_append_only_never_regenerates_past_days():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    et.ensure_table(con)

    calls = []

    def fake_chat(prompt, **kwargs):
        calls.append(prompt)
        if len(calls) == 1:
            return json.dumps([
                {"day": "2026-12-21", "kind": "initial", "summary": "The House voted 331-0 to pass AI chip export controls."},
                {"day": "2026-12-24", "kind": "progression", "summary": "President Trump said he will sign the export bill."},
            ]), {"prompt_tokens": 200, "completion_tokens": 50}
        return json.dumps([
            {"day": "2026-12-25", "kind": "progression", "summary": "Beijing threatened retaliatory countermeasures if signed."},
        ]), {"prompt_tokens": 180, "completion_tokens": 30}

    days_day2 = _sample_days()[:2]
    now_dec24 = datetime(2026, 12, 24, 18, 0, tzinfo=timezone.utc)
    res1 = et.summarize_missing_days("cl-chip", "AI chip bill", days_day2, con, chat=fake_chat, now=now_dec24)
    assert len(calls) == 1
    assert res1["2026-12-21"]["frozen"] == 1
    assert res1["2026-12-24"]["frozen"] == 0

    # Re-running with same counts on Dec 24 makes ZERO LLM calls
    et.summarize_missing_days("cl-chip", "AI chip bill", days_day2, con, chat=fake_chat, now=now_dec24)
    assert len(calls) == 1

    # On Dec 25 a new day arrives: Dec 21 & Dec 24 are frozen context, ONLY Dec 25 is summarized!
    now_dec25 = datetime(2026, 12, 25, 18, 0, tzinfo=timezone.utc)
    res2 = et.summarize_missing_days("cl-chip", "AI chip bill", _sample_days(), con, chat=fake_chat, now=now_dec25)
    assert len(calls) == 2
    assert "EARLIER DAYS ALREADY SUMMARIZED" in calls[1]
    assert "DAY 2026-12-25" in calls[1]
    assert "DAY 2026-12-21" not in calls[1]
    assert res2["2026-12-25"]["summary"] == "Beijing threatened retaliatory countermeasures if signed."

    # Latest progression feeds directly into temporal_tooltip
    prog = et.latest_ai_progression(con, "cl-chip")
    assert prog["day_iso"] == "2026-12-25"
    ev_cand = {
        "n": 1, "cluster_id": "cl-chip", "n_sources": 30, "title": "House passes AI chip bill",
        "first_seen": 20261221013100, "latest_seen": 20261225150000,
    }
    tip = be.temporal_tooltip(
        ev_cand, {"event_date": "2026-12-21"},
        datetime(2026, 12, 24, 18, 0), now=datetime(2026, 12, 25, 18, 0),
        latest_progression=prog,
    )
    assert "Latest (Dec 25): Beijing threatened retaliatory countermeasures" in tip
    assert "Open full timeline" in tip

    # build_unfolded_sequence mixes AI and extractive cleanly
    rows, has_ai = ec.build_unfolded_sequence(_sample_days(), con, "cl-chip")
    assert has_ai is True
    assert len(rows) == 3
    assert [r["kind_label"] for r in rows] == ["Started", "New turn", "New turn"]
    con.close()
