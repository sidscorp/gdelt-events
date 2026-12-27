"""The U.S. FDA's own press releases and recall announcements, from its public RSS feeds.

Fetched only while an FDA briefing is being generated, never while a page is read.
Nothing here is written by a model or mixed into the news counts.
"""
import html
import json
import logging
import os
import re
import tempfile
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.etree import ElementTree

from _paths import DATA_DIR

log = logging.getLogger("gdelt")

_BASE = "https://www.fda.gov/about-fda/contact-fda/stay-informed/rss-feeds/"
FEEDS = {"press": _BASE + "press-releases/rss.xml", "recall": _BASE + "recalls/rss.xml"}
HOSTS = ("fda.gov", "www.fda.gov")
TIMEOUT_S = 5
MAX_BYTES = 2 * 1024 * 1024
MAX_AGE = timedelta(days=30)
FRESH = timedelta(hours=6)
USABLE = timedelta(hours=72)
PER_FEED = 3
SUMMARY_CHARS = 240
_STAMP = "%Y-%m-%dT%H:%M:%SZ"


def official_url(url):
    """The canonical https form of an fda.gov address, or None."""
    try:
        parts = urlsplit(str(url or "").strip())
        if (parts.scheme not in ("http", "https") or parts.netloc.lower() not in HOSTS
                or parts.username or parts.password or parts.port):
            return None
    except ValueError:
        return None
    return urlunsplit(("https", parts.netloc.lower(), parts.path, parts.query, ""))


class _SameHost(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme != "https" or official_url(newurl) is None:
            raise ValueError("redirect left fda.gov")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(url):
    request = Request(url, headers={"User-Agent": "gdeltmonitor.com feed reader",
                                    "Accept": "application/rss+xml, application/xml"})
    with build_opener(_SameHost).open(request, timeout=TIMEOUT_S) as response:
        body = response.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise ValueError("feed too large")
    return body


def _plain(value):
    text = re.sub(r"<[^>]*>", " ", html.unescape(str(value or "")))
    return " ".join(html.unescape(text).split())


def parse(body, kind):
    """Items of one RSS 2.0 feed with an aware date and an fda.gov link."""
    # Decoded first, so a document type cannot hide behind another encoding.
    text = body.decode("utf-8-sig")
    if "\x00" in text or "<!doctype" in text.lower() or "<!entity" in text.lower():
        raise ValueError("document types and entities are not accepted")
    root = ElementTree.fromstring(text)
    if root.tag != "rss" or root.find("channel") is None:
        raise ValueError("not an RSS 2.0 feed")
    items = []
    nodes = root.find("channel").findall("item")
    for node in nodes:
        title, url = _plain(node.findtext("title")), official_url(node.findtext("link"))
        try:
            published = parsedate_to_datetime(node.findtext("pubDate") or "")
        except (TypeError, ValueError):
            continue
        if not title or not url or published is None or published.tzinfo is None:
            continue
        summary = _plain(node.findtext("description"))
        if len(summary) > SUMMARY_CHARS:
            summary = summary[:SUMMARY_CHARS - 1].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"
        items.append({"kind": kind, "title": title, "url": url, "summary": summary,
                      "published_at": published.astimezone(timezone.utc).strftime(_STAMP)})
    if nodes and not items:
        # A changed format, not an empty feed: keep the last good copy.
        raise ValueError("no item could be read")
    return items


def _parse_stamp(value):
    return datetime.strptime(value, _STAMP).replace(tzinfo=timezone.utc)


def _recent(items, now):
    """Newest first, one per address and headline, none dated ahead or over 30 days old."""
    kept, seen = [], set()
    for item in sorted(items, key=lambda i: i["published_at"], reverse=True):
        published = _parse_stamp(item["published_at"])
        keys = {item["url"], item["title"].casefold()}
        if published > now or now - published > MAX_AGE or keys & seen:
            continue
        seen |= keys
        kept.append(item)
    return kept[:PER_FEED]


def _cache_path(kind):
    return Path(DATA_DIR) / f"fda_notices_{kind}.json"


def _read(kind, now):
    """(age, items) of the last good copy, or None."""
    try:
        saved = json.loads(_cache_path(kind).read_text(encoding="utf-8"))
        age = now - _parse_stamp(saved["fetched_at"])
        items = [i for i in saved["items"] if official_url(i["url"]) == i["url"]]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return (age, items) if timedelta(0) <= age <= USABLE else None


def _write(kind, now, items):
    path = _cache_path(kind)
    handle, temp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump({"fetched_at": now.strftime(_STAMP), "items": items}, stream)
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def _feed(kind, now):
    """(state, items): 'ok', 'stale' from a failed refresh, or 'unavailable'."""
    saved = _read(kind, now)
    if saved and saved[0] < FRESH:
        return "ok", _recent(saved[1], now)
    try:
        items = _recent(parse(_download(FEEDS[kind]), kind), now)
    except Exception as exc:
        log.warning("FDA %s feed unavailable: %s", kind, type(exc).__name__)
        return ("stale", _recent(saved[1], now)) if saved else ("unavailable", [])
    try:
        _write(kind, now, items)
    except OSError:
        log.warning("FDA %s feed cache not written", kind, exc_info=True)
    return "ok", items


def notices(now):
    """Up to three of each kind and how current they are. ``now`` is UTC."""
    now = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    results = {kind: _feed(kind, now) for kind in FEEDS}
    states = {state for state, _ in results.values()}
    status = ("unavailable" if states == {"unavailable"} else "partial" if "unavailable" in states
              or states == {"ok", "stale"} else "stale" if states == {"stale"} else "ok")
    items = sorted((i for _, found in results.values() for i in found),
                   key=lambda i: i["published_at"], reverse=True)
    return {"items": items, "status": status, "checked_at": now.strftime(_STAMP),
            "feeds": {kind: state for kind, (state, _) in results.items()}}
