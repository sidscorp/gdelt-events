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
from urllib.parse import urlsplit

from event_context import is_roundup_article
from views import VIEWS

MATCH_CAP = 500
DEADLINE_S = 0.7
_EVENT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_COMPANY_COLUMNS = "SELECT entity_id AS id,name,symbol,exchange,lookup,via,as_of FROM companies "
_POSSIBLE_VIA = "Possible name · starts with"
# Listing and quote pages: still counted, just ranked after reporting.
_LISTING_PATH = re.compile(r"/(?:products?|shop|catalog|quotes?|stocks?|market-data)/", re.I)
_LISTING_TITLE = re.compile(
    r"\b(?:buy now|add to cart|free shipping|used but functional|stock quote|stock price today)\b", re.I)


def _iso(stamp):
    s = str(stamp)
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}T{s[8:10]}:{s[10:12]}:{s[12:14]}Z"


def _excerpt(text, needle):
    at = text.lower().find(needle)
    if at < 0:
        return ""
    start, end = max(0, at - 60), at + len(needle) + 90
    return ("…" if start else "") + text[start:end].strip() + ("…" if end < len(text) else "")


def _collapse(text):
    return " ".join(text.split()).casefold()


def _title_key(title):
    return " ".join(re.findall(r"\w+", title.casefold())) or title


class _NearCopies:
    """Long headlines sharing nearly every word, unless a figure changed."""

    def __init__(self):
        self._by_word = {}

    @staticmethod
    def _probes(words):
        # Sets at or above 0.85 Jaccard share a word among their first few in sorted order.
        return sorted(words)[:len(words) - (17 * len(words) + 19) // 20 + 1]

    def matches(self, words):
        if len(words) < 8:
            return False
        numbers = {w for w in words if any(c.isdigit() for c in w)}
        return any(
            len(words & other) / len(words | other) >= 0.85
            and numbers == {w for w in other if any(c.isdigit() for c in w)}
            for probe in self._probes(words) for other in self._by_word.get(probe, ()))

    def add(self, words):
        if len(words) >= 8:
            for probe in self._probes(words):
                self._by_word.setdefault(probe, []).append(words)


def _is_listing(row):
    try:
        path = urlsplit(row["url"]).path
    except ValueError:
        path = ""
    return bool(is_roundup_article(row["title"], row["url"]) or _LISTING_PATH.search(path)
                or _LISTING_TITLE.search(row["title"]))


def _is_stuffed(title, needle):
    """A long headline that says the query twice or more."""
    words, phrase = re.findall(r"\w+", title.casefold()), re.findall(r"\w+", needle.casefold())
    if len(words) < 12 or not phrase:
        return False
    hits = sum(words[i:i + len(phrase)] == phrase for i in range(len(words)))
    return hits >= 2


def _stories(rows, needle):
    def rank(row):
        if _is_stuffed(row["title"], needle):
            tier = 3
        elif needle in row["title"].lower():
            tier = 0
        else:
            tier = 1 if needle in row["description"].lower() else 2
        return _is_listing(row), tier, -row["stamp"]

    stories, clusters, titles, copies = [], set(), set(), _NearCopies()
    for row in sorted(rows, key=rank):
        cid = row["cluster"] if _EVENT_ID.fullmatch(row["cluster"] or "") else None
        title = _title_key(row["title"])
        words = set(title.split())
        if cid in clusters or title in titles or copies.matches(words):
            continue
        url = f"/event/{cid}" if cid else row["url"]
        if not url.startswith(("/event/", "https://", "http://")):
            continue
        titles.add(title)
        copies.add(words)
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


def _related(mentions, rows, needle):
    """Names in matching reports from different outlets. Co-mention, not a relationship."""
    by_url = {}
    for mention in mentions:
        by_url.setdefault(mention["url"], []).append(mention)
    clusters, titles, copies = set(), set(), _NearCopies()
    seen = {}
    # Copies of a report are set aside before any of their names are counted.
    for row in rows:
        outlet = _collapse(row["outlet"] or "")
        if row["url"] not in by_url or outlet in ("", "unknown"):
            continue
        cid = row["cluster"]
        title = _title_key(row["title"])
        words = set(title.split())
        repeat = title in titles or (cid and cid in clusters) or copies.matches(words)
        titles.add(title)
        if cid:
            clusters.add(cid)
        if repeat:
            continue
        copies.add(words)
        found = {}
        for mention in by_url[row["url"]]:
            name = " ".join(mention["name"].split())
            key = name.casefold()
            if needle in key or sum(c.isalpha() for c in name) <= 2:
                continue
            found.setdefault((mention["kind"], key), set()).add(name)
        for entry, names in found.items():
            total = seen.setdefault(entry, [set(), set(), 0])
            total[0] |= names
            total[1].add(outlet)
            total[2] += 1
    related = [dict(name=min(names), kind=kind, stories=count)
               for (kind, _), (names, outlets, count) in seen.items() if len(outlets) >= 2]
    return sorted(related, key=lambda r: (-r["stories"], r["name"].casefold(), r["kind"]))[:4]


def _exact_companies(con, needle):
    """The query as typed, then without punctuation. Stripping never creates a ticker match."""
    typed = " ".join(needle.split())
    keys = list(dict.fromkeys([typed, " ".join(re.findall(r"[^\W_]+", needle))]))
    found = {}
    for key in keys:
        if key != typed and len(key) < 3:
            continue
        for row in con.execute(
                _COMPANY_COLUMNS + "WHERE key=? ORDER BY name,entity_id LIMIT 5", (key,)):
            company = dict(row)
            if key != typed:
                if company["via"] == "Ticker":
                    continue
                company["via"] = "Normalized name"
            found.setdefault(company["id"], company)
    return list(found.values())[:5]


def _possible_companies(con, needle, names):
    """Registry names beginning with a word GDELT also uses alone for an organization."""
    typed = " ".join(needle.split())
    if (sum(c.isalpha() for c in typed) < 4
            or not any(r["key"] == typed and r["kind"] == "Organization" and r["n"] >= 2
                       for r in names)):
        return []
    found = {}
    for row in con.execute(
            _COMPANY_COLUMNS + "WHERE key>=? AND key<? AND via='Company name' "
            "ORDER BY length(key),key,entity_id LIMIT 20",
            (typed + " ", typed + " " + chr(0x10ffff))):
        found.setdefault(row["id"], dict(row, via=_POSSIBLE_VIA))
    return list(found.values())[:3]


def search(data_dir, query):
    needle = query.lower()
    bounds = (needle, needle + chr(0x10ffff))
    path = Path(data_dir) / "discovery.sqlite3"
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        deadline = time.monotonic() + DEADLINE_S
        con.set_progress_handler(lambda: time.monotonic() > deadline, 1000)
        coverage = con.execute("SELECT first_stamp,last_stamp FROM coverage").fetchone()
        # Indexes built before these tables existed still answer.
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        names = con.execute(
            "SELECT key,name,kind,n FROM names WHERE key>=? AND key<? "
            "ORDER BY (key=?) DESC,n DESC,key,kind LIMIT 12",
            (*bounds, needle)).fetchall()
        companies = []
        if "companies" in tables:
            companies = _exact_companies(con, needle) or _possible_companies(con, needle, names)
        registry = con.execute(
            "SELECT key,name FROM registry WHERE key>=? AND key<? ORDER BY key LIMIT 6",
            bounds).fetchall()
        rows = con.execute(
            "SELECT title,description,url,outlet,stamp,cluster,tags FROM docs "
            "WHERE docs MATCH ? ORDER BY rowid DESC LIMIT 501",
            ('"' + query.replace('"', '""') + '"',)).fetchall()
        truncated = len(rows) > MATCH_CAP
        rows = rows[:MATCH_CAP]
        mentions = []
        if "mentions" in tables and rows:
            mentions = con.execute(
                "SELECT url,name,kind FROM mentions WHERE url IN (" + ",".join("?" for _ in rows) + ")",
                [row["url"] for row in rows]).fetchall()

    public = {v["tag_category"]: v["id"] for v in VIEWS if v.get("tag_category")}
    topics = Counter(public[tag] for row in rows
                     for tag in set((row["tags"] or "").split(",")) if tag in public)
    names = names[:5]
    return dict(
        start=_iso(coverage["first_stamp"]), end=_iso(coverage["last_stamp"]),
        companies=companies, related=_related(mentions, rows, needle),
        entities=[dict(name=r["name"], kind=r["kind"], documents=r["n"]) for r in names],
        registry=[r["name"] for r in registry],
        topics=[dict(id=i, count=n)
                for i, n in sorted(topics.items(), key=lambda t: (-t[1], t[0]))[:4]],
        stories=_stories(rows, needle),
        matched=len(rows), truncated=truncated)
