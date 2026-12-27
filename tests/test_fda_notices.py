"""Official FDA feed reading, caching and placement. Synthetic feeds; no network."""
import sys
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT / "tests"))

import fda_notices as fn  # noqa: E402
from routes import api_briefing as route  # noqa: E402
from test_briefing_now_routes import client, users_db  # noqa: E402, F401
from test_now_integrity import fact, item, picks, run, story, writer  # noqa: E402, F401

NOW = datetime(2026, 12, 26, 20, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    def refuse(url):
        raise OSError("offline tests")

    monkeypatch.setattr(fn, "_download", refuse)
    monkeypatch.setattr(fn, "DATA_DIR", tmp_path)


def entry(title, days=1, link="http://www.fda.gov/news/a", date=None, summary="&lt;p&gt;Short &amp;amp; useful.&lt;/p&gt;"):
    date = date or format_datetime(NOW - timedelta(days=days))
    return (f"<item><title>{title}</title><link>{link}</link><pubDate>{date}</pubDate>"
            f"<description>{summary}</description></item>")


def feed(*items):
    return (f'<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel>{"".join(items)}'
            "</channel></rss>").encode()


def serve(monkeypatch, **bodies):
    def download(url):
        kind = "press" if "press-releases" in url else "recall"
        if isinstance(bodies.get(kind), bytes):
            return bodies[kind]
        raise OSError("down")

    monkeypatch.setattr(fn, "_download", download)


def test_only_dated_recent_fda_items_are_kept(monkeypatch):
    items = [entry("Good one", date="Fri, 25 Dec 2026 10:00:00 EST", link="http://www.fda.gov/1"),
             entry("Too old", days=31, link="http://www.fda.gov/2"),
             entry("From the future", days=-2, link="http://www.fda.gov/3"),
             entry("No zone", date="Fri, 25 Dec 2026 10:00:00", link="http://www.fda.gov/4"),
             entry("Bad date", date="soon", link="http://www.fda.gov/5"),
             entry("Look-alike host", link="http://www.fda.gov.example.test/6"),
             entry("With port", link="http://www.fda.gov:80/7"),
             entry("With user", link="http://user@www.fda.gov/8"),
             entry("Script", link="javascript:alert(1)"),
             entry("Good one", days=2, link="http://fda.gov/9")]
    serve(monkeypatch, press=feed(*items), recall=feed(*(entry(f"Recall {n}", days=n, link=f"http://www.fda.gov/r{n}")
                                                         for n in range(1, 6))))
    got = fn.notices(NOW)
    assert got["status"] == "ok" and [i["title"] for i in got["items"] if i["kind"] == "press"] == ["Good one"]
    assert [i["title"] for i in got["items"] if i["kind"] == "recall"] == ["Recall 1", "Recall 2", "Recall 3"]
    good = next(i for i in got["items"] if i["title"] == "Good one")
    assert good["url"] == "https://www.fda.gov/1" and good["published_at"] == "2026-12-25T15:00:00Z"
    assert good["summary"] == "Short & useful."


@pytest.mark.parametrize("body", [
    b'<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY a "b">]><rss version="2.0"><channel/></rss>',
    '<?xml version="1.0" encoding="utf-16"?><!DOCTYPE rss><rss><channel/></rss>'.encode("utf-16"),
    b"<html><body>maintenance</body></html>", b"not xml",
], ids=["entity", "utf-16 doctype", "html", "junk"])
def test_unsafe_or_wrong_documents_are_refused(monkeypatch, body):
    serve(monkeypatch, press=body, recall=body)
    assert fn.notices(NOW) == {"items": [], "status": "unavailable", "checked_at": "2026-12-26T20:00:00Z",
                               "feeds": {"press": "unavailable", "recall": "unavailable"}}


def test_cache_serves_six_hours_then_stale_for_three_days(monkeypatch):
    serve(monkeypatch, press=feed(entry("Press item")), recall=feed(entry("Recall item")))
    fn.notices(NOW)
    serve(monkeypatch)
    assert fn.notices(NOW + timedelta(hours=5))["status"] == "ok"
    later = fn.notices(NOW + timedelta(hours=7))
    assert later["status"] == "stale" and len(later["items"]) == 2
    serve(monkeypatch, press=feed(entry("Newer press")))
    mixed = fn.notices(NOW + timedelta(hours=8))
    assert mixed["status"] == "partial" and mixed["feeds"] == {"press": "ok", "recall": "stale"}
    serve(monkeypatch)
    gone = fn.notices(NOW + timedelta(hours=90))
    assert gone["status"] == "unavailable" and not gone["items"]


def test_an_unreadable_feed_keeps_the_last_good_copy(monkeypatch):
    serve(monkeypatch, press=feed(entry("Press item")),
          recall=feed(entry("Recall item", days=2, link="http://www.fda.gov/r")))
    fn.notices(NOW)
    broken = feed(entry("No date", date="soon"), entry("Bad link", link="https://example.test/x"))
    serve(monkeypatch, press=broken, recall=broken)
    later = fn.notices(NOW + timedelta(hours=7))
    assert later["status"] == "stale" and [i["title"] for i in later["items"]] == ["Press item", "Recall item"]
    serve(monkeypatch, press=feed(), recall=feed())
    assert fn.notices(NOW + timedelta(hours=8)) | {"checked_at": ""} == {
        "items": [], "status": "ok", "checked_at": "", "feeds": {"press": "ok", "recall": "ok"}}


def test_anything_dated_ahead_is_refused(monkeypatch):
    serve(monkeypatch, press=feed(entry("Five minutes ahead", date=format_datetime(NOW + timedelta(minutes=5)))),
          recall=feed(entry("Now", date=format_datetime(NOW), link="http://www.fda.gov/n")))
    assert [i["title"] for i in fn.notices(NOW)["items"]] == ["Now"]


def test_redirects_off_the_site_are_refused():
    handler = fn._SameHost()
    for target in ("https://example.test/x", "http://www.fda.gov/x", "https://www.fda.gov:8443/x"):
        with pytest.raises(ValueError):
            handler.redirect_request(None, None, 302, "", {}, target)


def test_only_the_fda_briefing_carries_notices_and_reading_never_fetches(run, client, monkeypatch):
    calls = []
    official = {"items": [{"kind": "press", "title": "Agency statement"}], "status": "ok"}
    monkeypatch.setattr(route.fda_notices, "notices", lambda now: calls.append(now) or official)
    events = [story("us", "U.S. FDA approves a new infusion pump for home use")]
    response, _, (briefing, meta, sources, _) = run(events, picks(1), [fact(1)],
                                                    writer(item(1, "Pump approved")), view="FDA", view_id="fda-agency")
    assert response.json["official_notices"] == official == meta["official_notices"] and len(calls) == 1
    assert "Agency statement" not in briefing and "Agency statement" not in str(sources)
    assert client.get("/api/now?view=fda-agency").json["official_notices"] == official and len(calls) == 1
    assert "Agency statement" in client.get("/api/now?view=fda-agency&stream=1").get_data(as_text=True)
    response, _, (_, meta, _, _) = run(events, picks(1), [fact(1)], writer(item(1, "Pump approved")))
    assert "official_notices" not in meta and "official_notices" not in response.json and len(calls) == 1


def test_a_notice_failure_does_not_fail_the_briefing(run, monkeypatch):
    def broken(now):
        raise RuntimeError("disk full")

    monkeypatch.setattr(route.fda_notices, "notices", broken)
    events = [story("us", "U.S. FDA approves a new infusion pump for home use")]
    response, _, (_, meta, _, _) = run(events, picks(1), [fact(1)], writer(item(1, "Pump approved")),
                                       view="FDA", view_id="fda-agency")
    assert response.status_code == 200 and meta["official_notices"]["status"] == "unavailable"
