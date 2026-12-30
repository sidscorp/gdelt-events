"""Saved public feeds and events served while DuckDB is unavailable. Synthetic data; real SQLite."""
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

import duckdb
import pytest
from werkzeug.datastructures import MultiDict

os.environ.setdefault("GDELT_DATA_DIR", tempfile.mkdtemp(prefix="gdelt-reader-test-"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_module  # noqa: E402
import reader_store  # noqa: E402
import routes.api_feed as api_feed  # noqa: E402
import routes.pages as pages  # noqa: E402

CID = "c0ffee0123456789"
CANON = "hours=24&match_types=legal&en_only=1&page=1&per_page=50"


class Clock:
    def __init__(self, monkeypatch):
        self.now = 1_800_000_000.0
        monkeypatch.setattr(reader_store.time, "time", lambda: self.now)


@pytest.fixture
def store(tmp_path):
    return tmp_path / reader_store.FILE_NAME      # where tests/conftest.py points the store


@pytest.fixture
def clock(monkeypatch):
    return Clock(monkeypatch)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(pages, "_now_html", lambda *a, **k: (None, None))
    monkeypatch.setattr(api_feed, "_feed_cache", {})
    monkeypatch.setattr(api_feed, "_feed_cache_key", lambda: "key")
    app_module.app.config.update(TESTING=True)
    return app_module.app.test_client()


def feed(title="Saved story"):
    return {"articles": [{"title": title, "url": "https://paper.test/a", "source": "Wire"}], "total": 1}


def event(title="Saved event", **member):
    members = [dict({"url": "https://paper.test/a", "title": "Report one", "outlet": "Wire",
                     "description": "What happened.", "crawled_at": 20261229120000}, **member)]
    return {"row": [CID, "https://paper.test/a", title, None, 1, 20261229120000, 20261229130000,
                    json.dumps(members)], "topics": [{"id": "us", "name": "United States"}]}


def test_round_trip_age_and_expiry(clock):
    reader_store.save("feed", ":24", feed())
    reader_store.save("event", CID, event())
    clock.now += 90
    assert reader_store.load("feed", ":24") == (feed(), 90)
    clock.now += 2 * 3600
    assert reader_store.load("feed", ":24") is None and reader_store.load("event", CID)
    clock.now += 4 * 3600
    assert reader_store.load("event", CID) is None


def test_a_copy_from_the_future_is_refused_and_an_older_write_does_not_replace_a_newer(clock):
    reader_store.save("feed", ":24", feed("newer"))
    clock.now -= 10
    reader_store.save("feed", ":24", feed("older"))
    assert reader_store.load("feed", ":24") is None
    clock.now += 10
    assert reader_store.load("feed", ":24")[0] == feed("newer")


@pytest.mark.parametrize(("kind", "name", "data"), [
    ("feed", "", feed()), ("feed", ":24", None), ("feed", ":24", {"articles": []}),
    ("feed", ":24", dict(feed(), error="busy")), ("feed", ":24", {"articles": [{"title": "x"}]}),
    ("feed", ":24", {"articles": [{"title": "", "url": "https://a.test"}]}),
    ("event", "other", event()), ("event", CID, {"row": [CID]}), ("event", CID, event(url="javascript:x")),
    ("event", CID, event(title=5)), ("event", CID, dict(event(), topics=["x"])),
    ("event", CID, event(crawled_at="20261229120000")), ("event", CID, event(published_at=True)),
    ("event", CID, {"row": [CID, "javascript:alert(1)"] + event()["row"][2:]}),
    ("event", CID, {"row": event()["row"][:7] + ["[]"]}),
    ("event", CID, {"row": event()["row"][:7] + ["not json"]}),
    ("feed", ":24", feed("x" * reader_store.MAX_BYTES)),
])
def test_unservable_data_is_never_stored(store, kind, name, data):
    reader_store.save(kind, name, data)
    assert reader_store.load(kind, name) is None


def test_a_missing_store_is_not_created_by_reading(store):
    assert reader_store.load("feed", ":24") is None and not store.exists()


@pytest.mark.parametrize("damage", ["file", "body", "shape", "locked"])
def test_a_damaged_or_locked_store_is_a_miss(store, damage):
    reader_store.save("feed", ":24", feed())
    holder = None
    if damage == "file":
        store.write_bytes(b"not a database")
    elif damage == "locked":
        holder = sqlite3.connect(store)
        holder.execute("BEGIN EXCLUSIVE")
    else:
        with sqlite3.connect(store) as con:
            con.execute("UPDATE snapshots SET body=?", (b"\xff" if damage == "body" else b"[1]",))
    assert reader_store.load("feed", ":24") is None
    reader_store.save("feed", ":3", feed())        # never raises
    if holder:
        holder.close()


def test_only_the_newest_are_kept(clock, monkeypatch):
    monkeypatch.setitem(reader_store.KEEP, "feed", 2)
    for n in range(4):
        clock.now += 1
        reader_store.save("feed", f"v{n}:24", feed())
    reader_store.save("event", CID, event())
    assert [bool(reader_store.load("feed", f"v{n}:24")) for n in range(4)] == [False, False, True, True]
    assert reader_store.load("event", CID)


@pytest.mark.parametrize(("query", "name"), [
    (CANON, ":24"), (CANON + "&warm=1", ":24"), (CANON + "&view=us", "us:24"), (CANON + "&view=", ":24"),
    (CANON.replace("hours=24", "hours=3"), ":3"), (CANON.replace("hours=24", "hours=168"), ""),
    (CANON + "&view=custom-7", ""), (CANON + "&view=nothing", ""), (CANON + "&q=ports", ""),
    (CANON + "&order=date", ""), (CANON + "&hours=3", ""), (CANON + "&view=us&view=asia", ""),
    (CANON.replace("en_only=1", "en_only=0"), ""), (CANON.replace("&page=1", "&page=2"), ""),
    (CANON.replace("legal", "legal,stripped"), ""), ("hours=24", ""),
])
def test_only_the_warmed_public_shapes_have_a_name(query, name):
    from urllib.parse import parse_qsl

    assert reader_store.feed_name(MultiDict(parse_qsl(query, keep_blank_values=True))) == name


# --- the feed API ---------------------------------------------------------------

class Con:
    closed = False

    def close(self):
        self.closed = True

    def interrupt(self):
        pass


def live(monkeypatch, outcome=None):
    """The API with a library that answers, or fails as ``outcome`` says."""
    def get_db(max_retries=3):
        return None if outcome == "locked" else Con()

    def inner(con):
        if isinstance(outcome, Exception):
            raise outcome
        return api_feed.jsonify(feed("Live story"))

    monkeypatch.setattr(api_feed, "get_db", get_db)
    monkeypatch.setattr(api_feed, "_api_articles_inner", inner)
    api_feed._feed_cache.clear()


OUTAGES = ["locked", duckdb.IOException("held"), duckdb.OutOfMemoryException("memory"),
           duckdb.InterruptException("slow"), api_feed.GlobalCandidatesUnavailable("down")]
OUTAGE_IDS = ["locked", "io", "memory", "timeout", "candidates"]


@pytest.mark.parametrize("outcome", OUTAGES, ids=OUTAGE_IDS)
def test_the_saved_feed_answers_while_the_library_cannot(client, monkeypatch, clock, outcome):
    live(monkeypatch)
    assert client.get(f"/api/articles?{CANON}&warm=1").status_code == 200
    clock.now += 300
    live(monkeypatch, outcome)
    response = client.get(f"/api/articles?{CANON}")
    assert response.status_code == 200 and response.json["articles"][0]["title"] == "Live story"
    assert response.json["snapshot_age_s"] == 300 and response.headers["X-Snapshot-Age"] == "300"
    assert response.headers["Cache-Control"] == "no-store" and not api_feed._feed_cache
    # A warm call, a custom view, a search or an unsaved view must see the failure.
    for query in (f"{CANON}&warm=1", f"{CANON}&q=ports", f"{CANON}&view=custom-7", f"{CANON}&view=us"):
        assert client.get(f"/api/articles?{query}").status_code == 503, query


@pytest.mark.parametrize("outcome", OUTAGES, ids=OUTAGE_IDS)
def test_without_a_saved_copy_an_outage_is_a_503(client, monkeypatch, outcome):
    live(monkeypatch, outcome)
    response = client.get(f"/api/articles?{CANON}")
    assert response.status_code == 503 and response.json["articles"] == []


@pytest.mark.parametrize("error", [duckdb.BinderException("no such column"), duckdb.ConversionException("bad"),
                                   ValueError("bug")])
def test_other_errors_are_never_hidden_and_searches_are_never_saved(client, monkeypatch, store, error):
    live(monkeypatch)
    assert client.get(f"/api/articles?{CANON}&q=ports").status_code == 200
    assert not store.exists()
    client.get(f"/api/articles?{CANON}")
    live(monkeypatch, error)
    with pytest.raises(type(error)):
        client.get(f"/api/articles?{CANON}")


@pytest.mark.parametrize(("query", "seconds"), [
    (CANON, []), (f"{CANON}&linked_headlines=1", [4]),
])
def test_only_the_company_news_lookup_has_a_short_limit(client, monkeypatch, query, seconds):
    armed = []
    live(monkeypatch)
    monkeypatch.setattr(api_feed, "_arm_statement_timeout",
                        lambda con, *s: armed.append(list(s)) or (lambda: None))
    client.get(f"/api/articles?{query}")
    assert armed == [seconds]


def test_the_first_paint_uses_the_saved_feed_and_says_so(client, monkeypatch, clock):
    reader_store.save("feed", ":24", feed())
    clock.now += 600
    page = client.get("/").get_data(as_text=True)
    assert "Saved story" in page and "Showing saved articles from 10 minutes ago." in page
    api_feed._feed_cache.clear()
    import articles

    monkeypatch.setattr(articles, "_feed_cache", {"key": (clock.now + 60, json.dumps(feed("Warm")).encode())})
    monkeypatch.setattr(articles, "_feed_cache_key", lambda: "key")
    page = client.get("/").get_data(as_text=True)
    assert "Warm" in page and "Showing saved articles" not in page


# --- the event page --------------------------------------------------------------

class Library:
    """A DuckDB stand-in holding one cluster row, or none."""

    def __init__(self, row):
        self.row = row

    def execute(self, sql, params=None):
        self.sql = sql
        return self

    def fetchone(self):
        return tuple(self.row) if self.row and "FROM clusters" in self.sql else None

    def fetchall(self):
        if "gal_recent" in self.sql:
            return [("https://paper.test/a", "Enriched description.")]
        return []

    def close(self):
        pass

    def interrupt(self):
        pass


def library(monkeypatch, row=None, down=False):
    opened = []

    def get_db(max_retries=3):
        opened.append(max_retries)
        return None if down else Library(row)

    monkeypatch.setattr(pages, "get_db", get_db)
    return opened


def test_an_event_survives_a_lock_and_a_restart(client, monkeypatch, clock):
    row = event(description="")["row"]
    library(monkeypatch, row)
    assert client.get(f"/event/{CID}").status_code == 200
    # A new process has only the file.
    clock.now += 30
    opened = library(monkeypatch, down=True)
    page = client.get(f"/event/{CID}").get_data(as_text=True)
    assert not opened and "Saved coverage" not in page
    for wanted in ("Saved event", "Report one", "Enriched description."):
        assert wanted in page
    clock.now += 600
    response = client.get(f"/event/{CID}")
    page = response.get_data(as_text=True)
    assert opened == [1] and response.status_code == 200 and "Saved coverage from 10 minutes ago." in page
    assert "Enriched description." in page
    clock.now += 6 * 3600
    response = client.get(f"/event/{CID}")
    assert response.status_code == 503 and response.headers["Retry-After"] == "15"
    page = response.get_data(as_text=True)
    assert "Event temporarily unavailable" in page and "Event not found" not in page


def test_an_old_copy_is_refreshed_and_never_hides_a_live_not_found(client, monkeypatch, clock):
    library(monkeypatch, event()["row"])
    client.get(f"/event/{CID}")
    clock.now += 600
    library(monkeypatch, event("Updated event")["row"])
    page = client.get(f"/event/{CID}").get_data(as_text=True)
    assert "Updated event" in page and "Saved coverage" not in page
    assert reader_store.load("event", CID)[1] == 0
    clock.now += 600
    library(monkeypatch, None)
    assert client.get(f"/event/{CID}").status_code == 404


def test_a_corrupt_saved_event_is_harmless(client, monkeypatch, store):
    reader_store.save("event", CID, event())
    with sqlite3.connect(store) as con:
        con.execute("UPDATE snapshots SET body=?", (json.dumps({"row": [CID, 1]}).encode(),))
    library(monkeypatch, down=True)
    assert client.get(f"/event/{CID}").status_code == 503


def test_a_live_not_found_forgets_the_saved_copy(client, monkeypatch, clock):
    library(monkeypatch, event()["row"])
    client.get(f"/event/{CID}")
    reader_store.save("feed", ":24", feed())
    clock.now += 600
    library(monkeypatch, None)
    assert client.get(f"/event/{CID}").status_code == 404
    library(monkeypatch, down=True)
    assert client.get(f"/event/{CID}").status_code == 503
    assert reader_store.load("event", CID) is None and reader_store.load("feed", ":24")

def test_a_failed_lookup_forgets_nothing(client, monkeypatch, clock):
    reader_store.save("event", CID, event())
    clock.now += 600
    library(monkeypatch, down=True)
    assert client.get(f"/event/{CID}").status_code == 200
    assert reader_store.load("event", CID)


@pytest.mark.parametrize("age", [30, 600], ids=["hot", "outage"])
def test_related_events_are_read_once_for_a_saved_page(client, monkeypatch, clock, age):
    import event_context

    reader_store.save("event", CID, event())
    clock.now += age
    library(monkeypatch, down=True)
    asked = []
    monkeypatch.setattr(event_context, "load_related_events", lambda *a, **k: asked.append(k) or [])
    assert client.get(f"/event/{CID}").status_code == 200
    assert len(asked) == 1 and asked[0]["duckdb_con"] is None


def test_the_test_store_is_never_the_real_one(tmp_path):
    assert reader_store._path() == tmp_path / reader_store.FILE_NAME


# --- front-page events kept while the library is readable -----------------------

class Featured(Con):
    def __init__(self, found, fail=False):
        self.found, self.fail, self.asked = found, fail, []

    def execute(self, sql, params=None):
        if self.fail:
            raise duckdb.IOException("held")
        self.asked.append(list(params))
        return self

    def fetchall(self):
        return [tuple(row) for row in self.found]


def warm_front_page(client, monkeypatch, query=f"{CANON}&warm=1", ids=(CID,), found=None, fail=False):
    con = Featured([event(description="")["row"]] if found is None else found, fail)
    payload = feed("Live story")
    payload["articles"] = [dict(payload["articles"][0], cluster_id=cid) for cid in ids]
    monkeypatch.setattr(api_feed, "get_db", lambda max_retries=3: con)
    monkeypatch.setattr(api_feed, "_api_articles_inner", lambda c: api_feed.jsonify(payload))
    api_feed._feed_cache.clear()
    assert client.get(f"/api/articles?{query}").status_code == 200
    return con


def test_a_warmed_front_page_event_opens_while_the_library_is_locked(client, monkeypatch, clock):
    con = warm_front_page(client, monkeypatch, ids=[CID, CID, None] + [f"c{n:015d}" for n in range(20)])
    assert len(con.asked[0]) == 12 and con.asked[0][0] == CID
    assert reader_store.load("event", CID)[0]["prefetched"]
    library(monkeypatch, down=True)
    response = client.get(f"/event/{CID}")
    assert response.status_code == 200 and "Saved coverage" in response.get_data(as_text=True)


def test_a_prefetched_copy_gives_way_to_the_live_page(client, monkeypatch):
    warm_front_page(client, monkeypatch)
    opened = library(monkeypatch, event(description="")["row"])
    page = client.get(f"/event/{CID}").get_data(as_text=True)
    assert opened and "Enriched description." in page and "Saved coverage" not in page
    assert not reader_store.load("event", CID)[0].get("prefetched")


def test_a_richer_saved_page_is_not_replaced(client, monkeypatch, clock):
    library(monkeypatch, event(description="")["row"])
    client.get(f"/event/{CID}")
    kept = reader_store.load("event", CID)[0]
    clock.now += 600
    warm_front_page(client, monkeypatch)
    assert reader_store.load("event", CID)[0] == kept


@pytest.mark.parametrize("query", [
    CANON, f"{CANON}&warm=1&view=us", f"{CANON.replace('hours=24', 'hours=3')}&warm=1",
    f"{CANON}&warm=1&view=custom-7", f"{CANON}&warm=1&q=ports",
], ids=["reader", "topic", "3h", "custom", "search"])
def test_only_the_warmed_global_day_keeps_events(client, monkeypatch, query):
    con = warm_front_page(client, monkeypatch, query=query)
    assert not con.asked and reader_store.load("event", CID) is None


def test_a_failed_prefetch_does_not_fail_the_feed(client, monkeypatch):
    warm_front_page(client, monkeypatch, fail=True)
    assert reader_store.load("event", CID) is None and reader_store.load("feed", ":24")
