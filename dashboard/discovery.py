"""Read-only search over the offline index from scripts/build_discovery.py.

Matching is a literal phrase. Topic counts are tags on matching articles,
name counts come from separate knowledge-graph documents, and registry names
carry no article claim.
"""
import re
import sqlite3
import time
from collections import Counter
from contextlib import closing
from pathlib import Path

from views import VIEWS

MATCH_CAP = 500
DEADLINE_S = 0.7
_EVENT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _iso(stamp):
    s = str(stamp)
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}T{s[8:10]}:{s[10:12]}:{s[12:14]}Z"


def _excerpt(text, needle):
    at = text.lower().find(needle)
    if at < 0:
        return ""
    start, end = max(0, at - 60), at + len(needle) + 90
    return ("…" if start else "") + text[start:end].strip() + ("…" if end < len(text) else "")


def _stories(rows, needle):
    def rank(row):
        if needle in row["title"].lower():
            return 0
        return 1 if needle in row["description"].lower() else 2

    stories, clusters, titles = [], set(), set()
    # rows arrive newest first and the sort is stable.
    for row in sorted(rows, key=rank):
        cid = row["cluster"] if _EVENT_ID.fullmatch(row["cluster"] or "") else None
        title = " ".join(re.findall(r"\w+", row["title"].casefold())) or row["title"]
        if cid in clusters or title in titles:
            continue
        url = f"/event/{cid}" if cid else row["url"]
        if not url.startswith(("/event/", "https://", "http://")):
            continue
        titles.add(title)
        if cid:
            clusters.add(cid)
        in_title = needle in row["title"].lower()
        stories.append(dict(
            title=row["title"], url=url, stamp=_iso(row["stamp"]), outlet=row["outlet"] or "",
            cluster=cid, matched_in="title" if in_title else "article",
            excerpt="" if in_title else _excerpt(row["description"], needle)))
        if len(stories) == 5:
            break
    return stories


def search(data_dir, query):
    needle = query.lower()
    bounds = (needle, needle + chr(0x10ffff))
    path = Path(data_dir) / "discovery.sqlite3"
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        deadline = time.monotonic() + DEADLINE_S
        con.set_progress_handler(lambda: time.monotonic() > deadline, 1000)
        coverage = con.execute("SELECT first_stamp,last_stamp FROM coverage").fetchone()
        names = con.execute(
            "SELECT key,name,kind,n FROM names WHERE key>=? AND key<? ORDER BY key LIMIT 80",
            bounds).fetchall()
        registry = con.execute(
            "SELECT key,name FROM registry WHERE key>=? AND key<? ORDER BY key LIMIT 6",
            bounds).fetchall()
        rows = con.execute(
            "SELECT title,description,url,outlet,stamp,cluster,tags FROM docs "
            "WHERE docs MATCH ? ORDER BY rowid DESC LIMIT 501",
            ('"' + query.replace('"', '""') + '"',)).fetchall()
    truncated = len(rows) > MATCH_CAP
    rows = rows[:MATCH_CAP]

    public = {v["tag_category"]: v["id"] for v in VIEWS if v.get("tag_category")}
    topics = Counter(public[tag] for row in rows
                     for tag in set((row["tags"] or "").split(",")) if tag in public)
    names = sorted(names, key=lambda r: (r["key"] != needle, -r["n"], r["name"]))[:5]
    return dict(
        start=_iso(coverage["first_stamp"]), end=_iso(coverage["last_stamp"]),
        entities=[dict(name=r["name"], kind=r["kind"], documents=r["n"]) for r in names],
        registry=[r["name"] for r in registry],
        topics=[dict(id=i, count=n)
                for i, n in sorted(topics.items(), key=lambda t: (-t[1], t[0]))[:4]],
        stories=_stories(rows, needle),
        matched=len(rows), truncated=truncated)
