"""Backfill CLIs compare naive UTC timestamps to UTC filename slots (#46)."""
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from pipeline import gdelt_backfill, gdelt_gal_backfill


UTC_NOW = datetime(2026, 1, 20, 2, 0)


class EasternClock(datetime):
    @classmethod
    def now(cls, tz=None):
        if tz is None:
            return UTC_NOW - timedelta(hours=5)
        return UTC_NOW.replace(tzinfo=timezone.utc).astimezone(tz)

    @classmethod
    def utcnow(cls):
        return UTC_NOW


@pytest.fixture(params=[gdelt_backfill, gdelt_gal_backfill])
def cli_range(request, monkeypatch):
    module = request.param
    monkeypatch.setattr(module, "datetime", EasternClock)
    fetch = Mock(return_value=[{"size": 1}])
    if module is gdelt_backfill:
        monkeypatch.setattr(module, "fetch_file_list", fetch)
        monkeypatch.setattr(module, "download_parallel", Mock())
    else:
        monkeypatch.setattr(module, "backfill_gal", fetch)

    def run(*args):
        monkeypatch.setattr(sys, "argv", [module.__name__, "--download-only", *args])
        module.main()
        if module is gdelt_backfill:
            return fetch.call_args.args
        return fetch.call_args.kwargs["since"], fetch.call_args.kwargs["until"]

    return run


def test_default_end_includes_recent_utc_slot(cli_range):
    since, until = cli_range("--days", "1")
    assert since <= UTC_NOW - timedelta(hours=1) <= until
    assert (since, until) == (UTC_NOW - timedelta(days=1), UTC_NOW)


def test_explicit_dates_are_utc_midnights(cli_range):
    assert cli_range("--since", "2026-01-18", "--until", "2026-01-19") == (
        datetime(2026, 1, 18), datetime(2026, 1, 19)
    )
