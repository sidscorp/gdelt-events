from datetime import datetime, timedelta
from types import SimpleNamespace

from pipeline import gal_downloader


def test_recent_scan_retries_a_late_archive_outside_previous_window(monkeypatch, tmp_path):
    fetched = datetime(2026, 12, 26, 17, 10)
    late_batch = "20261226154600"
    already_cached = "20261226160100"
    (tmp_path / f"{already_cached}.gal.json.gz").write_bytes(b"cached")
    monkeypatch.setattr(gal_downloader, "datetime", SimpleNamespace(utcnow=lambda: fetched))

    published = False
    requests = []

    def get(url, *, timeout):
        timestamp = url.rsplit("/", 1)[-1].split(".", 1)[0]
        requests.append((timestamp, timeout))
        if timestamp == late_batch and published:
            return SimpleNamespace(status_code=200, content=b"a" * 120, raise_for_status=lambda: None)
        return SimpleNamespace(status_code=404)

    monkeypatch.setattr(gal_downloader.requests, "get", get)
    assert [path.name for path in gal_downloader.fetch_recent_gal(tmp_path)] == [
        f"{already_cached}.gal.json.gz",
    ]
    assert (late_batch, gal_downloader.RECENT_DOWNLOAD_TIMEOUT_S) in requests
    assert not any(timestamp == already_cached for timestamp, _ in requests)

    published = True
    fetched += timedelta(minutes=15)
    assert [path.name for path in gal_downloader.fetch_recent_gal(tmp_path)] == [
        f"{late_batch}.gal.json.gz",
        f"{already_cached}.gal.json.gz",
    ]
