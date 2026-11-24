"""Prewarm must not skip a cache that expires before the next run (#75)."""
from datetime import datetime, timedelta

import pytest

from pipeline import prewarm_briefings as prewarm


NOW = datetime(2026, 11, 23, 23, 0, 0)


def generated(age):
    return (NOW - age).strftime("%Y-%m-%d %H:%M:%S")


def test_live_two_hour_fifty_minute_case_must_generate(monkeypatch):
    monkeypatch.setattr(prewarm, "next_run_at", lambda hours, now: now + timedelta(hours=3))
    assert prewarm.prewarm_due(generated(timedelta(hours=2, minutes=50)), 3, NOW)


def test_thirty_minute_old_24h_cache_remains_fresh_at_next_run(monkeypatch):
    monkeypatch.setattr(prewarm, "next_run_at", lambda hours, now: now + timedelta(hours=3))
    assert not prewarm.prewarm_due(generated(timedelta(minutes=30)), 24, NOW)


@pytest.mark.parametrize("hours,ttl_h,run_interval_h", [
    (3, 3, 3), (24, 9, 3), (6, 12, 12), (72, 12, 12), (168, 24, 24), (720, 24, 24),
])
def test_every_window_uses_a_schedule_aligned_ttl(monkeypatch, hours, ttl_h, run_interval_h):
    assert prewarm.fresh_s(hours) == ttl_h * 3600
    monkeypatch.setattr(
        prewarm, "next_run_at", lambda _hours, now: now + timedelta(hours=run_interval_h)
    )
    # The last run before expiry must refresh; one minute earlier must skip.
    boundary_age = timedelta(seconds=prewarm.fresh_s(hours) - run_interval_h * 3600)
    assert prewarm.prewarm_due(generated(boundary_age), hours, NOW)
    assert not prewarm.prewarm_due(generated(boundary_age - timedelta(minutes=1)), hours, NOW)


def test_skip_means_fresh_through_the_next_run(monkeypatch):
    monkeypatch.setattr(prewarm, "next_run_at", lambda hours, now: now + timedelta(hours=3))
    for minutes in range(0, 360, 5):
        due = prewarm.prewarm_due(generated(timedelta(minutes=minutes)), 3, NOW)
        age_plus_next_run = minutes * 60 + 3 * 3600
        assert due == (age_plus_next_run >= prewarm.fresh_s(3))


def test_unreadable_timestamp_fails_open_to_regeneration(monkeypatch):
    monkeypatch.setattr(prewarm, "next_run_at", lambda hours, now: now + timedelta(hours=3))
    assert prewarm.prewarm_due("not-a-timestamp", 3, NOW)
