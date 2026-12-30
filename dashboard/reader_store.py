"""Last successfully served public feeds and event rows, for when DuckDB is locked.

A small SQLite file beside the database. Every failure is a miss: it never
blocks or breaks a page. Only public source data goes in.
"""
import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from _paths import DATA_DIR
from views import find_view

FILE_NAME = "reader_store.sqlite3"
TIMEOUT_S = 0.05
MAX_BYTES = 2 * 1024 * 1024
KEEP = {"event": 512, "feed": 128}
MAX_AGE_S = {"event": 6 * 3600, "feed": 2 * 3600}
_CANONICAL = {"match_types": "legal", "en_only": "1", "page": "1", "per_page": "50"}


def _path():
    return Path(os.environ.get("GDELT_READER_STORE_DIR") or DATA_DIR) / FILE_NAME


def _web(url):
    return isinstance(url, str) and url.startswith(("https://", "http://"))


def _text(value):
    return value is None or isinstance(value, str)


def _stamp(value):
    return value is None or type(value) in (int, str)


def _member(member):
    # Member stamps are sorted and compared together, so only integers will do.
    return (isinstance(member, dict) and _web(member.get("url"))
            and all(member.get(k) is None or type(member.get(k)) is int for k in ("crawled_at", "published_at"))
            and all(_text(member.get(k)) for k in ("title", "description", "outlet", "domain")))


def _valid(kind, name, data):
    if not isinstance(data, dict):
        return False
    if kind == "feed":
        articles = data.get("articles")
        return (not data.get("error") and isinstance(articles, list) and bool(articles) and all(
            isinstance(a, dict) and isinstance(a.get("title"), str) and a["title"] and _web(a.get("url"))
            for a in articles))
    row, topics = data.get("row"), data.get("topics", [])
    if not (isinstance(row, (list, tuple)) and len(row) == 8 and row[0] == name):
        return False
    _, rep_url, title, image, size, first_seen, latest_seen, members_json = row
    if not ((rep_url is None or _web(rep_url)) and _text(title) and _text(image) and (size is None or type(size) is int)
            and _stamp(first_seen) and _stamp(latest_seen) and isinstance(members_json, str)):
        return False
    if not (isinstance(topics, list) and all(
            isinstance(t, dict) and isinstance(t.get("id"), str) and isinstance(t.get("name"), str)
            for t in topics)):
        return False
    members = json.loads(members_json)
    return isinstance(members, list) and bool(members) and all(_member(m) for m in members)


def save(kind, name, data):
    """Keep ``data`` if it is servable. Never raises."""
    try:
        if not name or not _valid(kind, name, data):
            return
        body = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(body) > MAX_BYTES:
            return
        with closing(sqlite3.connect(_path(), timeout=TIMEOUT_S)) as con, con:
            con.execute("CREATE TABLE IF NOT EXISTS snapshots"
                        "(kind TEXT, name TEXT, saved INTEGER, body BLOB, PRIMARY KEY(kind, name))")
            con.execute("INSERT INTO snapshots VALUES (?, ?, ?, ?) ON CONFLICT(kind, name) DO UPDATE "
                        "SET saved=excluded.saved, body=excluded.body WHERE excluded.saved >= snapshots.saved",
                        (kind, name, int(time.time()), body))
            con.execute("DELETE FROM snapshots WHERE kind=? AND name NOT IN "
                        "(SELECT name FROM snapshots WHERE kind=? ORDER BY saved DESC, rowid DESC LIMIT ?)",
                        (kind, kind, KEEP[kind]))
    except Exception:
        return


def load(kind, name):
    """(data, age in seconds), or None when there is nothing fit to serve."""
    try:
        path = _path()
        if not name or not path.is_file():
            return None
        uri = f"{path.resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=TIMEOUT_S)) as con:
            found = con.execute("SELECT saved, body FROM snapshots WHERE kind=? AND name=?",
                                (kind, name)).fetchone()
        if not found:
            return None
        saved, body = found
        age = time.time() - saved
        if not 0 <= age <= MAX_AGE_S[kind] or len(body) > MAX_BYTES:
            return None
        data = json.loads(body)
        return (data, int(age)) if _valid(kind, name, data) else None
    except Exception:
        return None


def forget(kind, name):
    """Drop one saved entry that the library says no longer exists. Never raises."""
    try:
        path = _path()
        if not name or not path.is_file():
            return
        uri = f"{path.resolve().as_uri()}?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=TIMEOUT_S)) as con, con:
            con.execute("DELETE FROM snapshots WHERE kind=? AND name=?", (kind, name))
    except Exception:
        return


def feed_name(args):
    """'view:hours' for the warmed public feed shapes, else ''. ``args`` is a request's."""
    values = {key: args.getlist(key) for key in args if key != "warm"}
    if any(len(found) != 1 for found in values.values()):
        return ""
    values = {key: found[0] for key, found in values.items()}
    hours, view = values.pop("hours", ""), values.pop("view", "")
    if values != _CANONICAL or hours not in ("3", "24") or view and not find_view(view):
        return ""
    return f"{view}:{hours}"
