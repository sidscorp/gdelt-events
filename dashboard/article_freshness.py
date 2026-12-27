"""Bounded publication-date checks for one-source briefing candidates.

GDELT's crawl and ``published_at`` fields cannot distinguish a current report
from an old article a low-quality site republished today. For the small number
of one-source stories that reach the ongoing section, read the page's own
standard publication metadata before treating it as current.

This is deliberately not an article crawler: one bounded HTML request per
candidate URL, a small persistent-in-process cache (which also keeps a short
extract of a current article, in memory only), no scripts, and private/loopback
destinations rejected before fetching.
"""

from __future__ import annotations

import ipaddress
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from fulltext_fetch import extract

MAX_PAGE_BYTES = 512 * 1024
FETCH_TIMEOUT_S = 6
MAX_SOURCE_AGE_DAYS = 30
_CACHE_TTL_S = 7 * 24 * 3600
_CACHE_NO_DATE_TTL_S = 6 * 3600
_CACHE_MAX_ENTRIES = 1000
EXCERPT_CHARS = 750
_SENTENCE_END = re.compile(r"(?<!\b[A-Za-z]\.[A-Za-z]\.)(?<=[.!?])[\"”’')]?(?=\s|$)")

_META_TAG = re.compile(r"<meta\b[^>]*>", re.I)
_META_ATTR = re.compile(r"([\w:-]+)\s*=\s*([\"'])(.*?)\2", re.S)
_JSON_DATE = re.compile(r'["\']datePublished["\']\s*:\s*["\']([^"\']+)["\']', re.I)
_DATE_KEYS = (
    "article:published_time", "article:published", "datepublished",
    "publish-date", "pubdate", "date",
)

_CACHE: dict[str, dict] = {}
_CACHE_LOCK = threading.Lock()


def _parse_publication_date(value: str) -> datetime | None:
    value = (value or "").strip()
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def published_date_from_html(html: str) -> datetime | None:
    """Return the best declared publication date from standard page metadata."""
    candidates = []
    for tag in _META_TAG.findall(html or ""):
        attrs = {m.group(1).lower(): m.group(3).strip()
                 for m in _META_ATTR.finditer(tag)}
        key = (attrs.get("property") or attrs.get("name")
               or attrs.get("itemprop") or "").lower()
        if key in _DATE_KEYS and attrs.get("content"):
            candidates.append((_DATE_KEYS.index(key), attrs["content"]))
    for match in _JSON_DATE.finditer(html or ""):
        candidates.append((_DATE_KEYS.index("datepublished"), match.group(1)))
    for _priority, value in sorted(candidates, key=lambda item: item[0]):
        parsed = _parse_publication_date(value)
        if parsed:
            return parsed
    return None


def _short_extract(html: str) -> str:
    """The opening of the article in whole sentences, or nothing usable."""
    try:
        body = extract(html)
    except (ValueError, AssertionError):
        return ""
    text = " ".join(body.get("text", "").split())
    ends = [m.end() for m in _SENTENCE_END.finditer(text[:EXCERPT_CHARS + 1]) if m.end() <= EXCERPT_CHARS]
    return text[:ends[-1]] if ends else ""


def _public_host(hostname: str) -> bool:
    """Reject hostnames resolving to non-public addresses (basic SSRF guard)."""
    if not hostname or hostname.lower() in {"localhost", "localhost.localdomain"}:
        return False
    try:
        addresses = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    if not addresses:
        return False
    for info in addresses:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
                or ip.is_reserved or ip.is_unspecified):
            return False
    return True


def _validated_public_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(url or "")
    except ValueError:
        return False
    return (parsed.scheme in ("http", "https") and not parsed.username
            and not parsed.password and _public_host(parsed.hostname or ""))


class _SafeRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        if not _validated_public_url(target):
            raise urllib.error.HTTPError(
                target, code, "redirect to a non-public URL refused", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, target)


def fetch_publication_date(url: str, *, timeout: float = FETCH_TIMEOUT_S):
    """(date, reason) for a public URL. Never follows private redirects."""
    return _fetch_page(url, timeout=timeout)[:2]


def _fetch_page(url: str, *, timeout: float = FETCH_TIMEOUT_S):
    """(date, reason[, extract]) from one download of the page."""
    if not _validated_public_url(url):
        return None, "non_public_or_invalid_url"
    request = urllib.request.Request(
        url, headers={
            "User-Agent": "GDELTMonitorFreshness/1.0",
            "Accept": "text/html,application/xhtml+xml",
        })
    opener = urllib.request.build_opener(_SafeRedirects())
    try:
        with opener.open(request, timeout=timeout) as response:
            content_type = (response.headers.get("Content-Type") or "").lower()
            if content_type and "html" not in content_type:
                return None, "not_html"
            body = response.read(MAX_PAGE_BYTES + 1)
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as exc:
        return None, f"fetch_failed:{type(exc).__name__}"
    html = body[:MAX_PAGE_BYTES].decode("utf-8", errors="replace")
    published = published_date_from_html(html)
    return (published, "ok", _short_extract(html)) if published else (None, "no_publication_date")


def evaluate_source_freshness(url: str, *, now: datetime | None = None,
                              max_age_days: int = MAX_SOURCE_AGE_DAYS,
                              fetch=_fetch_page) -> dict:
    """Classify a page as current, stale, or unverifiable, with a bounded cache."""
    now = now or datetime.now(timezone.utc)
    key = url or ""
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and hit["expires"] > time.time():
            return dict(hit["result"])

    published, reason, *page = fetch(key)
    excerpt = ""
    if published is None:
        result = {"fresh": False, "reason": reason, "published_at": None}
        ttl = _CACHE_NO_DATE_TTL_S
    else:
        age = now - published
        if age > timedelta(days=max_age_days):
            result = {"fresh": False, "reason": "stale_publication",
                      "published_at": published.isoformat()}
        elif published > now + timedelta(days=2):
            result = {"fresh": False, "reason": "implausible_future_date",
                      "published_at": published.isoformat()}
        else:
            result = {"fresh": True, "reason": "current",
                      "published_at": published.isoformat()}
            excerpt = page[0] if page else ""
        ttl = _CACHE_TTL_S

    with _CACHE_LOCK:
        if len(_CACHE) >= _CACHE_MAX_ENTRIES:
            _CACHE.pop(next(iter(_CACHE)), None)
        _CACHE[key] = {"expires": time.time() + ttl, "result": result, "excerpt": excerpt}
    return result


def source_excerpt(url: str) -> str:
    """The extract kept from a page already fetched and found current. Never fetches."""
    with _CACHE_LOCK:
        hit = _CACHE.get(url or "")
        return hit.get("excerpt", "") if hit and hit["expires"] > time.time() else ""


def clear_source_freshness_cache():
    with _CACHE_LOCK:
        _CACHE.clear()
