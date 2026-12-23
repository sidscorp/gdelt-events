"""Cadence tiering for the Now prewarm.

The evidence-first pipeline costs three model calls per briefing instead of one.
Running all 20 curated views at the old 3h cadence would spend roughly $14/month
against a $30/month fleet ceiling, so secondary views refresh every second slot.
These tests pin the two properties that matter: the frequency is halved, and the
countdown shown to the reader lands on a slot that will actually refresh.
"""
from datetime import datetime, timedelta

from pipeline import prewarm_briefings as prewarm
from pipeline.prewarm_briefings import (
    CADENCE_HOURS, PRIORITY_VIEWS, SECONDARY_CADENCE_HOURS,
    cadence_hours, next_eligible_at, now_ttl_s, slot_runs,
)


def test_priority_views_keep_the_full_cadence():
    for view in PRIORITY_VIEWS:
        assert cadence_hours(view) == CADENCE_HOURS
        for hour in range(0, 24, CADENCE_HOURS):
            assert slot_runs(view, datetime(2026, 11, 29, hour)) is True


def test_secondary_views_run_every_second_slot():
    slots = [datetime(2026, 11, 29, hour) for hour in range(0, 24, CADENCE_HOURS)]
    runs = [slot_runs("nih-news", at) for at in slots]
    assert sum(runs) == len(slots) // 2
    assert cadence_hours("nih-news") == SECONDARY_CADENCE_HOURS


def test_secondary_ttl_matches_its_cadence():
    assert now_ttl_s("nih-news") == SECONDARY_CADENCE_HOURS * 3600
    assert now_ttl_s("") == CADENCE_HOURS * 3600


def _eligible(view, generated):
    nxt = next_eligible_at(view, generated.strftime("%Y-%m-%d %H:%M:%S"), after=generated)
    assert nxt is not None and nxt > generated
    assert slot_runs(view, nxt) is True
    return nxt


def test_countdown_for_a_secondary_view_waits_for_its_slot(monkeypatch):
    monkeypatch.setattr(prewarm, "_local_utc_offset", lambda: timedelta(0))
    generated = datetime(2026, 11, 29, 6, 5)
    nxt = _eligible("nih-news", generated)
    # A normal 06:05 generation must wait through the 09:00 priority slot.
    assert (nxt - generated) >= timedelta(hours=SECONDARY_CADENCE_HOURS - CADENCE_HOURS)
    assert nxt == datetime(2026, 11, 29, 12)
    # An off-slot 09:05 refresh expires at 15:05. Waiting until 18:00 is too late.
    assert _eligible("nih-news", datetime(2026, 11, 29, 9, 5)) == nxt


def test_countdown_for_a_priority_view_is_the_next_slot():
    generated = datetime(2026, 11, 29, 9, 5)
    nxt = _eligible("us", generated)
    assert (nxt - generated) <= timedelta(hours=CADENCE_HOURS)


def test_the_slot_before_the_countdown_would_have_skipped():
    generated = datetime(2026, 11, 29, 9, 5)
    nxt = _eligible("nih-news", generated)
    earlier = nxt - timedelta(hours=CADENCE_HOURS)
    # either the wrong parity, or too soon after generation
    assert (not slot_runs("nih-news", earlier)
            or (earlier - generated) < timedelta(hours=SECONDARY_CADENCE_HOURS - CADENCE_HOURS))


def test_unknown_generation_time_still_returns_an_eligible_slot():
    nxt = next_eligible_at("nih-news", None, after=datetime(2026, 11, 29, 10, 0))
    assert nxt is not None and slot_runs("nih-news", nxt)
    assert nxt > datetime(2026, 11, 29, 10, 0)
