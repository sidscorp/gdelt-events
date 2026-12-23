"""Prewarm must not skip a cache that expires before the next run (#75)."""
import sqlite3
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest

from pipeline import prewarm_briefings as prewarm


NOW = datetime(2026, 11, 23, 23, 0, 0)


def generated(age):
    return (NOW - age).strftime("%Y-%m-%d %H:%M:%S")


@pytest.fixture
def utc_scheduler(monkeypatch):
    clock = Mock(wraps=datetime)
    clock.now.return_value = Mock()
    clock.now.return_value.astimezone.return_value.utcoffset.return_value = timedelta(0)
    monkeypatch.setattr(prewarm, "datetime", clock)


def test_exact_slot_looks_forward_even_at_midnight(utc_scheduler):
    noon = datetime(2026, 12, 21, 12)
    assert prewarm.prewarm_due("2026-12-21 09:10:00", 3, noon)
    assert prewarm.next_run_at(3, noon) == noon + timedelta(hours=3)
    assert prewarm.next_run_at(3, noon - timedelta(seconds=1)) == noon
    assert prewarm.next_run_at(3, noon + timedelta(hours=9)) == datetime(2026, 12, 22)


def test_plan_distinguishes_current_freshness_from_next_slot(tmp_path, monkeypatch, utc_scheduler):
    monkeypatch.setattr(prewarm, "DATA_DIR", tmp_path)
    con = sqlite3.connect(tmp_path / "users.db")
    con.execute("CREATE TABLE briefing_cache (cache_key TEXT, generated_at TEXT)")
    con.execute("INSERT INTO briefing_cache VALUES ('now:_all', '2026-12-21 09:10:00')")
    con.commit()
    con.close()
    plan = {row["key"]: row for row in prewarm.cache_plan(datetime(2026, 12, 21, 12))}
    assert plan["now:_all"]["fresh"]
    assert plan["now:_all"]["action"] == "generate"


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
