import gzip
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from pipeline import gal_downloader

ARCHIVE = gzip.compress(json.dumps(
    {"url": "https://paper.test/story", "title": "A story " * 20}).encode(), compresslevel=0)


def response(content=ARCHIVE):
    return SimpleNamespace(status_code=200, content=content, raise_for_status=lambda: None)


def at(monkeypatch, moment):
    monkeypatch.setattr(gal_downloader, "datetime", SimpleNamespace(utcnow=lambda: moment))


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
            return response()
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


def test_only_young_recent_slots_read_the_bucket(monkeypatch, tmp_path):
    at(monkeypatch, datetime(2026, 12, 26, 17, 10))
    urls = []

    def get(url, *, timeout):
        urls.append(url)
        return SimpleNamespace(status_code=404)

    monkeypatch.setattr(gal_downloader.requests, "get", get)
    gal_downloader.fetch_recent_gal(tmp_path, minutes_back=15)
    assert urls and all(u.startswith(
        "https://storage.googleapis.com/data.gdeltproject.org/gdeltv3/gal/") for u in urls)

    urls.clear()
    gal_downloader.backfill_gal(tmp_path, since=datetime(2026, 12, 26, 16, 0),
                                until=datetime(2026, 12, 26, 16, 2))
    gal_downloader.download_gal_file("20261226160300", tmp_path)
    assert len(urls) == 3
    assert all(u.startswith("http://data.gdeltproject.org/gdeltv3/gal/") for u in urls)


def test_each_slot_is_asked_once_and_none_newer_than_five_minutes(monkeypatch, tmp_path):
    at(monkeypatch, datetime(2026, 12, 26, 17, 6))
    asked = []

    def get(url, *, timeout):
        asked.append(url.rsplit("/", 1)[-1].split(".", 1)[0])
        return SimpleNamespace(status_code=404)

    monkeypatch.setattr(gal_downloader.requests, "get", get)
    gal_downloader.fetch_recent_gal(tmp_path)
    assert len(asked) == len(set(asked))
    assert max(asked) == "20261226170100" and min(asked) == "20261226151600"


BUCKET = "https://storage.googleapis.com/data.gdeltproject.org/gdeltv3/gal/"
ORIGIN = "http://data.gdeltproject.org/gdeltv3/gal/"


def test_slots_an_hour_old_or_older_use_the_usual_address(monkeypatch, tmp_path):
    at(monkeypatch, datetime(2026, 12, 26, 17, 1))
    routes = {}

    def get(url, *, timeout):
        timestamp = url.rsplit("/", 1)[-1].split(".", 1)[0]
        assert timestamp not in routes
        routes[timestamp] = url.removesuffix(f"{timestamp}.gal.json.gz")
        return SimpleNamespace(status_code=404)

    monkeypatch.setattr(gal_downloader.requests, "get", get)
    gal_downloader.fetch_recent_gal(tmp_path)
    assert routes["20261226160200"] == BUCKET  # 59 minutes old
    assert routes["20261226160100"] == ORIGIN  # exactly 60
    assert routes["20261226154800"] == ORIGIN
    assert all(route == (BUCKET if slot > "20261226160100" else ORIGIN) for slot, route in routes.items())
    assert len(routes) == len(gal_downloader.expected_gal_timestamps(
        datetime(2026, 12, 26, 15, 1), datetime(2026, 12, 26, 16, 56)))


def test_a_file_the_bucket_did_not_give_is_later_fetched_from_the_usual_address(monkeypatch, tmp_path):
    slot = "20261226160100"
    asked = []

    def get(url, *, timeout):
        if slot not in url:
            return SimpleNamespace(status_code=404)
        asked.append(url)
        return response() if url.startswith(ORIGIN) else SimpleNamespace(status_code=403, raise_for_status=refuse)

    def refuse():
        raise gal_downloader.requests.HTTPError("bucket refused")

    monkeypatch.setattr(gal_downloader.requests, "get", get)
    at(monkeypatch, datetime(2026, 12, 26, 16, 16))
    assert gal_downloader.fetch_recent_gal(tmp_path) == []
    at(monkeypatch, datetime(2026, 12, 26, 17, 16))
    assert [p.name for p in gal_downloader.fetch_recent_gal(tmp_path)] == [f"{slot}.gal.json.gz"]
    assert [url.removesuffix(f"{slot}.gal.json.gz") for url in asked] == [BUCKET, ORIGIN]


def test_the_usual_address_is_validated_in_the_recent_scan_too(monkeypatch, tmp_path):
    at(monkeypatch, datetime(2026, 12, 26, 17, 30))
    monkeypatch.setattr(gal_downloader.requests, "get",
                        lambda url, *, timeout: response(b"<html>" + b"not found " * 30))
    assert gal_downloader.fetch_recent_gal(tmp_path, minutes_back=90) == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("body", [
    b"<html>" + b"not found " * 30 + b"</html>",
    gzip.compress(b"<html>" + b"not found " * 30, compresslevel=0),
    ARCHIVE[:-12],
    gzip.compress(json.dumps({"url": "", "title": "x" * 150}).encode(), compresslevel=0),
    gzip.compress(b"\n" + gzip.decompress(ARCHIVE), compresslevel=0),
    gzip.compress(b'["' + b"x" * 150 + b'"]', compresslevel=0),
], ids=["html", "gzipped html", "truncated", "no url", "blank first row", "not an object"])
def test_an_invalid_recent_body_is_not_cached_and_is_retried(monkeypatch, tmp_path, body):
    at(monkeypatch, datetime(2026, 12, 26, 17, 10))
    served = [body]
    monkeypatch.setattr(gal_downloader.requests, "get", lambda url, *, timeout: response(served[0]))
    assert gal_downloader.fetch_recent_gal(tmp_path, minutes_back=10) == []
    assert list(tmp_path.iterdir()) == []

    served[0] = ARCHIVE
    paths = gal_downloader.fetch_recent_gal(tmp_path, minutes_back=10)
    assert paths and all(path.read_bytes() == ARCHIVE for path in paths)
    assert sorted(tmp_path.iterdir()) == sorted(paths)


def test_a_failed_publish_leaves_nothing_behind(monkeypatch, tmp_path):
    monkeypatch.setattr(gal_downloader.requests, "get", lambda url, *, timeout: response())

    def refuse(self, target):
        raise PermissionError("in use")

    monkeypatch.setattr(gal_downloader.Path, "replace", refuse)
    with pytest.raises(PermissionError):
        gal_downloader.download_gal_file("20261226160100", tmp_path)
    assert list(tmp_path.iterdir()) == []
