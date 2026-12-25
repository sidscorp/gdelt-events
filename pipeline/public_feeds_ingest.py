"""Ingestion pipeline for free, official public-record feeds.

Ingests five verified, zero-auth primary sources into the isolated SQLite
sidecar ``data/public_feeds.db`` (zero DuckDB contention, zero LLM calls, zero
frontend changes):

  1. ``cisa_kev``          — CISA Known Exploited Vulnerabilities catalog JSON
  2. ``federal_register``  — Federal Register API (9 monitored agencies)
  3. ``who_don``           — WHO Disease Outbreak News OData JSON API
  4. ``ghsa``              — GitHub Advisory Database (reviewed high/critical)
  5. ``cdc_han``           — CDC Health Alert Network official notices

Each source runs independently inside its own error boundary, retries transient
429/5xx errors with bounded backoff, validates HTTPS URLs, and writes a row to
``ingest_log`` and ``source_state`` on every attempt.

Usage:
    python pipeline/public_feeds_ingest.py --source all --days-back 7
    python pipeline/public_feeds_ingest.py --backfill
    python pipeline/public_feeds_ingest.py --source cisa_kev --dry-run
    python pipeline/public_feeds_ingest.py --status
"""
from __future__ import annotations

import argparse
import html as html_lib
import json
import logging
import logging.handlers
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from pipeline import public_feeds_schema as schema  # noqa: E402

log = logging.getLogger("gdelt.public_feeds")

USER_AGENT = "GDELT-Monitor-PublicFeeds/1.0 (+https://gdeltmonitor.com)"
HTTP_TIMEOUT_S = 25
MAX_RETRIES = 3

# ---------------------------------------------------------------------------
# Upstream endpoints (all verified live, free, zero-auth)
# ---------------------------------------------------------------------------
CISA_KEV_URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"
FED_REG_URL = "https://www.federalregister.gov/api/v1/documents.json"
WHO_DON_URL = "https://www.who.int/api/news/diseaseoutbreaknews"
WHO_DON_ITEM_BASE = "https://www.who.int/emergencies/disease-outbreak-news/item/"
GHSA_URL = "https://api.github.com/advisories"
CDC_HAN_INDEX_URL = "https://www.cdc.gov/han/site.html"
CDC_HAN_BASE = "https://www.cdc.gov"

# Verified against https://www.federalregister.gov/api/v1/agencies.json
FED_REG_AGENCY_TOPICS: dict[str, tuple[str, ...]] = {
    "industry-and-security-bureau": ("semiconductors", "supply-chain-alerts", "ai-regulation"),
    "trade-representative-office-of-united-states": ("supply-chain-alerts",),
    "food-and-drug-administration": ("fda-agency", "medical-devices", "public-health"),
    "centers-for-disease-control-and-prevention": ("public-health",),
    "national-institutes-of-health": ("nih-news", "public-health"),
    "centers-for-medicare-medicaid-services": ("cms-news",),
    "veterans-affairs-department": ("va-news",),
    "federal-trade-commission": ("ai-regulation",),
    "energy-department": ("energy-climate",),
}

_TAG_RE = re.compile(r"<[^>]+>")
_MAIN_RE = re.compile(r"<main[^>]*>(.*?)</main>", re.I | re.S)
_MD_HEADING_RE = re.compile(r"^\s*#{1,6}\s*(?:summary|description|overview|details|impact)\b[:\s-]*", re.I)
_FR_BOILERPLATE_NOTICE_RE = re.compile(
    r"(?:paperwork reduction act|information collection activit|combined notice of filings|"
    r"sunshine act meeting|notice of meeting\b|advisory board\b|agency forms undergoing|"
    r"delegation of authority|privacy act of 1974; system of records)",
    re.I,
)
_HAN_LINK_RE = re.compile(
    r'<a[^>]+href="(/han/php/notices/(han(\d+))\.html)"[^>]*>(.*?)</a>',
    re.I | re.S,
)
_META_TAG_RE = re.compile(r"<meta\s+([^>]+)>", re.I)
_ATTR_RE = re.compile(r'([a-zA-Z_:.-]+)\s*=\s*"([^"]*)"')
_H1_RE = re.compile(r"<h1[^>]*>(.*?)</h1>", re.I | re.S)
_P_RE = re.compile(r"<p[^>]*>(.*?)</p>", re.I | re.S)


def _strip_html(value: str | None) -> str:
    if not value:
        return ""
    text = _TAG_RE.sub(" ", value)
    text = html_lib.unescape(text)
    return " ".join(text.split()).strip()


def _trim(value: str, limit: int) -> str:
    text = " ".join((value or "").split()).strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"


def _retry_after_s(exc: urllib.error.HTTPError, default: float) -> float:
    try:
        val = float((exc.headers or {}).get("Retry-After") or "")
        return max(1.0, min(30.0, val))
    except (TypeError, ValueError):
        return default


def http_get(url: str, *, headers: dict[str, str] | None = None,
             timeout: int = HTTP_TIMEOUT_S, retries: int = MAX_RETRIES) -> bytes:
    """Polite HTTPS GET with bounded retries on 429/5xx/network hiccups."""
    hdrs = {"User-Agent": USER_AGENT}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            retryable = exc.code in (429, 500, 502, 503, 504)
            if retryable and attempt + 1 < retries:
                wait = _retry_after_s(exc, default=2.0 * (attempt + 1))
                log.warning("HTTP %s on %s, retrying in %.1fs", exc.code, url, wait)
                time.sleep(wait)
                continue
            raise
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt + 1 < retries:
                wait = 2.0 * (attempt + 1)
                log.warning("Network error on %s (%s), retrying in %.1fs", url, exc, wait)
                time.sleep(wait)
                continue
            raise
    raise RuntimeError(f"Unreachable retry exhaustion for {url}")


def _parse_iso_date(value: str | None) -> str | None:
    """Normalize upstream timestamps to UTC ISO-8601 (YYYY-MM-DDTHH:MM:SSZ or YYYY-MM-DD)."""
    text = (value or "").strip()
    if not text:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return text
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        pass
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
            return dt.strftime("%Y-%m-%d") if "%H" not in fmt else dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue
    return None


# ---------------------------------------------------------------------------
# 1. CISA KEV
# ---------------------------------------------------------------------------
def normalize_cisa_kev(payload: dict, *, cutoff_date: str | None = None) -> tuple[list[dict], dict]:
    vulns = payload.get("vulnerabilities")
    if not isinstance(vulns, list):
        raise ValueError("CISA KEV payload missing 'vulnerabilities' list")
    items = []
    for v in vulns:
        if not isinstance(v, dict):
            continue
        cve = (v.get("cveID") or "").strip().upper()
        if not cve:
            continue
        date_added = _parse_iso_date(v.get("dateAdded"))
        if cutoff_date and date_added and date_added < cutoff_date:
            continue
        vendor = (v.get("vendorProject") or "").strip()
        product = (v.get("product") or "").strip()
        vuln_name = (v.get("vulnerabilityName") or "").strip()
        title = vuln_name or f"{vendor} {product} ({cve})".strip()
        if cve not in title:
            title = f"{cve}: {title}"
        desc = (v.get("shortDescription") or "").strip()
        action = (v.get("requiredAction") or "").strip()
        summary = _trim(f"{desc} {action}".strip(), 600)
        vendor_prod = " / ".join(p for p in (vendor, product) if p) or None
        ransomware = (v.get("knownRansomwareCampaignUse") or "").strip()
        items.append({
            "source": "cisa_kev",
            "external_id": cve,
            "title": title,
            "summary": summary,
            "url": f"https://www.cisa.gov/known-exploited-vulnerabilities-catalog?search_api_fulltext={urllib.parse.quote(cve)}",
            "published_at": date_added,
            "updated_at": _parse_iso_date(payload.get("dateReleased")),
            "source_label": "CISA KEV",
            "item_type": "kev",
            "severity": "critical" if ransomware.lower() == "known" else "high",
            "agency_or_vendor": vendor_prod,
            "cve_id": cve,
            "topics": ["oss-vulnerabilities", "cyber-attacks"],
            "raw": {
                "vendorProject": vendor,
                "product": product,
                "dateAdded": v.get("dateAdded"),
                "dueDate": v.get("dueDate"),
                "knownRansomwareCampaignUse": ransomware,
                "cwes": v.get("cwes") or [],
                "notes": (v.get("notes") or "")[:400],
            },
        })
    cursor = {
        "catalogVersion": payload.get("catalogVersion"),
        "dateReleased": payload.get("dateReleased"),
        "catalogCount": payload.get("count"),
    }
    return items, cursor


def fetch_cisa_kev(*, days_back: int | None = None,
                   fetcher: Callable[..., bytes] = http_get) -> tuple[list[dict], dict]:
    raw = fetcher(CISA_KEV_URL)
    payload = json.loads(raw.decode("utf-8", "replace"))
    cutoff = None
    if days_back is not None:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days_back)).strftime("%Y-%m-%d")
    return normalize_cisa_kev(payload, cutoff_date=cutoff)


# ---------------------------------------------------------------------------
# 2. Federal Register API
# ---------------------------------------------------------------------------
def normalize_federal_register(results: list[dict]) -> list[dict]:
    items = []
    for doc in results:
        if not isinstance(doc, dict):
            continue
        doc_num = (doc.get("document_number") or "").strip()
        title = (doc.get("title") or "").strip()
        url = (doc.get("html_url") or "").strip()
        if not doc_num or not title or not url:
            continue
        agencies = doc.get("agencies") or []
        slugs = [a.get("slug") for a in agencies if isinstance(a, dict) and a.get("slug")]
        names = [a.get("name") or a.get("raw_name") for a in agencies if isinstance(a, dict)]
        names = [n.strip() for n in names if n and n.strip()]
        topics: set[str] = set()
        for slug in slugs:
            topics.update(FED_REG_AGENCY_TOPICS.get(slug, ()))
        if not topics:
            continue
        doc_type = (doc.get("type") or "Document").strip()
        if doc_type == "Notice" and _FR_BOILERPLATE_NOTICE_RE.search(title):
            continue
        abstract = (doc.get("abstract") or doc.get("excerpts") or "").strip()
        items.append({
            "source": "federal_register",
            "external_id": doc_num,
            "title": title,
            "summary": _trim(_strip_html(abstract), 600),
            "url": url,
            "published_at": _parse_iso_date(doc.get("publication_date")),
            "updated_at": None,
            "source_label": "Federal Register",
            "item_type": doc_type,
            "severity": None,
            "agency_or_vendor": "; ".join(dict.fromkeys(names))[:200] or None,
            "cve_id": None,
            "topics": sorted(topics),
            "raw": {
                "document_number": doc_num,
                "type": doc.get("type"),
                "agency_slugs": slugs,
                "agency_names": names,
                "pdf_url": doc.get("pdf_url"),
            },
        })
    return items


def fetch_federal_register(*, days_back: int = 7, max_pages: int = 10,
                           fetcher: Callable[..., bytes] = http_get) -> tuple[list[dict], dict]:
    since = (datetime.now(timezone.utc) - timedelta(days=days_back)).strftime("%Y-%m-%d")
    base_params: list[tuple[str, str]] = [
        ("per_page", "100"),
        ("order", "newest"),
        ("conditions[publication_date][gte]", since),
    ]
    for slug in FED_REG_AGENCY_TOPICS:
        base_params.append(("conditions[agencies][]", slug))

    all_results: list[dict] = []
    pages_fetched = 0
    total_count = 0
    for page in range(1, max_pages + 1):
        qs = urllib.parse.urlencode(base_params + [("page", str(page))])
        raw = fetcher(f"{FED_REG_URL}?{qs}")
        data = json.loads(raw.decode("utf-8", "replace"))
        results = data.get("results") or []
        total_count = int(data.get("count") or len(results))
        pages_fetched += 1
        all_results.extend(results)
        total_pages = int(data.get("total_pages") or 1)
        if not results or page >= total_pages:
            break
    items = normalize_federal_register(all_results)
    cursor = {"since": since, "pages": pages_fetched, "total_reported": total_count}
    return items, cursor


# ---------------------------------------------------------------------------
# 3. WHO Disease Outbreak News (DON)
# ---------------------------------------------------------------------------
def normalize_who_don(payload: dict) -> list[dict]:
    rows = payload.get("value")
    if not isinstance(rows, list):
        raise ValueError("WHO DON payload missing 'value' list")
    items = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        don_id = (r.get("DonId") or r.get("UrlName") or r.get("Id") or "").strip()
        title = (r.get("Title") or r.get("OverrideTitle") or "").strip()
        url_name = (r.get("UrlName") or "").strip()
        if not don_id or not title or not url_name:
            continue
        summary_raw = r.get("Summary") or r.get("Overview") or ""
        summary = _trim(_strip_html(summary_raw), 600)
        items.append({
            "source": "who_don",
            "external_id": don_id,
            "title": title,
            "summary": summary,
            "url": f"{WHO_DON_ITEM_BASE}{urllib.parse.quote(url_name)}",
            "published_at": _parse_iso_date(r.get("PublicationDate")),
            "updated_at": _parse_iso_date(r.get("LastModified")),
            "source_label": "WHO DON",
            "item_type": "outbreak",
            "severity": None,
            "agency_or_vendor": "World Health Organization",
            "cve_id": None,
            "topics": ["public-health"],
            "raw": {
                "DonId": don_id,
                "UrlName": url_name,
                "PublicationDate": r.get("PublicationDate"),
                "LastModified": r.get("LastModified"),
            },
        })
    return items


def fetch_who_don(*, limit: int = 40,
                  fetcher: Callable[..., bytes] = http_get) -> tuple[list[dict], dict]:
    qs = urllib.parse.urlencode({
        "$top": str(limit),
        "$orderby": "PublicationDate desc",
        "$select": "Id,DonId,Title,OverrideTitle,Summary,Overview,PublicationDate,LastModified,UrlName",
    })
    raw = fetcher(f"{WHO_DON_URL}?{qs}")
    payload = json.loads(raw.decode("utf-8", "replace"))
    items = normalize_who_don(payload)
    cursor = {"top": limit, "latest": items[0]["published_at"] if items else None}
    return items, cursor


# ---------------------------------------------------------------------------
# 4. GitHub Security Advisories (GHSA — reviewed high & critical)
# ---------------------------------------------------------------------------
def normalize_ghsa(advisories: list[dict], *, cutoff_iso: str | None = None) -> list[dict]:
    if not isinstance(advisories, list):
        raise ValueError("GHSA payload must be a JSON list")
    items = []
    for adv in advisories:
        if not isinstance(adv, dict):
            continue
        if adv.get("withdrawn_at"):
            continue
        ghsa_id = (adv.get("ghsa_id") or "").strip()
        summary = (adv.get("summary") or "").strip()
        url = (adv.get("html_url") or "").strip()
        if not ghsa_id or not summary or not url:
            continue
        published_at = _parse_iso_date(adv.get("published_at") or adv.get("github_reviewed_at"))
        if cutoff_iso and published_at and published_at < cutoff_iso:
            continue
        cve_id = (adv.get("cve_id") or "").strip().upper() or None
        severity = (adv.get("severity") or "").strip().lower() or None
        cvss = adv.get("cvss") if isinstance(adv.get("cvss"), dict) else {}
        epss = adv.get("epss") if isinstance(adv.get("epss"), dict) else {}

        pkgs = []
        patches = []
        for vuln in (adv.get("vulnerabilities") or []):
            if not isinstance(vuln, dict):
                continue
            pkg = vuln.get("package") if isinstance(vuln.get("package"), dict) else {}
            eco = (pkg.get("ecosystem") or "").strip()
            name = (pkg.get("name") or "").strip()
            if eco and name:
                pkgs.append(f"{eco}/{name}")
            elif name:
                pkgs.append(name)
            if vuln.get("first_patched_version"):
                patches.append(str(vuln["first_patched_version"]))
        pkg_label = ", ".join(dict.fromkeys(pkgs))[:180] or None
        raw_desc = _MD_HEADING_RE.sub("", adv.get("description") or summary)
        raw_desc = re.sub(r"(?m)^\s*#{1,6}\s+", "", raw_desc)
        desc = _trim(_strip_html(raw_desc), 600)
        title_prefix = f"{cve_id}: " if cve_id and cve_id not in summary else ""
        items.append({
            "source": "ghsa",
            "external_id": ghsa_id,
            "title": _trim(f"{title_prefix}{summary}", 200),
            "summary": desc,
            "url": url,
            "published_at": published_at,
            "updated_at": _parse_iso_date(adv.get("updated_at")),
            "source_label": "GitHub Advisories",
            "item_type": "advisory",
            "severity": severity,
            "agency_or_vendor": pkg_label,
            "cve_id": cve_id,
            "topics": ["oss-vulnerabilities", "cyber-attacks"],
            "raw": {
                "ghsa_id": ghsa_id,
                "cve_id": cve_id,
                "severity": severity,
                "cvss_score": cvss.get("score"),
                "epss_percentage": epss.get("percentage"),
                "packages": list(dict.fromkeys(pkgs))[:10],
                "patched_versions": list(dict.fromkeys(patches))[:10],
            },
        })
    return items


def fetch_ghsa(*, days_back: int = 14, per_severity: int = 100,
               fetcher: Callable[..., bytes] = http_get) -> tuple[list[dict], dict]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=days_back)).strftime("%Y-%m-%dT%H:%M:%SZ")
    combined: list[dict] = []
    seen: set[str] = set()
    for sev in ("critical", "high"):
        qs = urllib.parse.urlencode({
            "type": "reviewed",
            "severity": sev,
            "per_page": str(min(100, per_severity)),
        })
        raw = fetcher(f"{GHSA_URL}?{qs}", headers=headers)
        rows = json.loads(raw.decode("utf-8", "replace"))
        for item in normalize_ghsa(rows, cutoff_iso=cutoff_iso):
            if item["external_id"] not in seen:
                seen.add(item["external_id"])
                combined.append(item)
    cursor = {"days_back": days_back, "severities": ["critical", "high"], "kept": len(combined)}
    return combined, cursor


# ---------------------------------------------------------------------------
# 5. CDC Health Alert Network (HAN)
# ---------------------------------------------------------------------------
def parse_cdc_han_index(index_html: str) -> list[dict]:
    """Extract ordered ``(external_id, path, label)`` entries from /han/site.html."""
    entries = []
    seen: set[str] = set()
    for m in _HAN_LINK_RE.finditer(index_html or ""):
        rel_path = m.group(1).strip()
        num = m.group(3).strip()
        ext_id = f"CDCHAN-{num}"
        if ext_id in seen:
            continue
        seen.add(ext_id)
        label = _strip_html(m.group(4))
        entries.append({
            "external_id": ext_id,
            "num": int(num),
            "url": f"{CDC_HAN_BASE}{rel_path}",
            "index_label": label,
        })
    entries.sort(key=lambda e: e["num"], reverse=True)
    return entries


def parse_cdc_han_notice(entry: dict, page_html: str) -> dict:
    """Parse structured metadata from an individual CDC HAN notice page."""
    meta: dict[str, str] = {}
    for m in _META_TAG_RE.finditer(page_html or ""):
        attrs = {k.lower(): html_lib.unescape(v) for k, v in _ATTR_RE.findall(m.group(1))}
        key = (attrs.get("name") or attrs.get("property") or "").lower().strip()
        val = (attrs.get("content") or "").strip()
        if key and val and key not in meta:
            meta[key] = val

    h1_m = _H1_RE.search(page_html or "")
    h1_title = _strip_html(h1_m.group(1)) if h1_m else ""
    title = meta.get("og:title") or h1_title or entry.get("index_label") or entry["external_id"]

    # Prefer a substantive paragraph from <main> (avoiding the .gov site banner)
    meta_desc = meta.get("description") or meta.get("og:description") or ""
    main_m = _MAIN_RE.search(page_html or "")
    body_scope = main_m.group(1) if main_m else (page_html or "")
    body_paras = [
        _strip_html(pm.group(1))
        for pm in _P_RE.finditer(body_scope)
    ]
    substantive = next(
        (p for p in body_paras if len(p) >= 80 and not p.lower().startswith(("official websites use", "a .gov website"))),
        "",
    )
    summary = _trim(substantive or meta_desc, 600)

    published_at = (
        _parse_iso_date(meta.get("dc.date"))
        or _parse_iso_date(meta.get("cdc:first_published"))
        or _parse_iso_date(meta.get("cdc:last_published"))
    )
    updated_at = (
        _parse_iso_date(meta.get("og:updated_time"))
        or _parse_iso_date(meta.get("cdc:last_updated"))
    )

    og_img = (meta.get("og:image") or "").lower()
    if "health-alert" in og_img:
        item_type = "Health Alert"
    elif "health-advisory" in og_img:
        item_type = "Health Advisory"
    elif "health-update" in og_img:
        item_type = "Health Update"
    else:
        item_type = "HAN Notice"

    return {
        "source": "cdc_han",
        "external_id": entry["external_id"],
        "title": f"{entry['external_id']}: {title}" if entry["external_id"] not in title else title,
        "summary": summary,
        "url": entry["url"],
        "published_at": published_at,
        "updated_at": updated_at,
        "source_label": "CDC HAN",
        "item_type": item_type,
        "severity": "high" if item_type == "Health Alert" else None,
        "agency_or_vendor": "CDC",
        "cve_id": None,
        "topics": ["public-health"],
        "raw": {
            "index_label": entry.get("index_label"),
            "first_published": meta.get("cdc:first_published"),
            "last_updated": meta.get("cdc:last_updated"),
            "og_image": meta.get("og:image"),
        },
    }


def fetch_cdc_han(*, limit: int = 25, known_ids: set[str] | None = None,
                  refresh_top: int = 3,
                  fetcher: Callable[..., bytes] = http_get) -> tuple[list[dict], dict]:
    index_html = fetcher(CDC_HAN_INDEX_URL).decode("utf-8", "replace")
    entries = parse_cdc_han_index(index_html)
    known = known_ids or set()
    targets = []
    for idx, entry in enumerate(entries[:limit]):
        if entry["external_id"] not in known or idx < refresh_top:
            targets.append(entry)

    items = []
    for entry in targets:
        page_html = fetcher(entry["url"]).decode("utf-8", "replace")
        items.append(parse_cdc_han_notice(entry, page_html))
    cursor = {
        "index_total": len(entries),
        "considered": min(limit, len(entries)),
        "fetched_pages": len(targets),
        "newest_id": entries[0]["external_id"] if entries else None,
    }
    return items, cursor


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------
def run_source(con, source: str, *, mode: str = "incremental",
               days_back: int = 7, dry_run: bool = False,
               fetcher: Callable[..., bytes] = http_get) -> dict:
    """Run one source inside its own error boundary and record ingest_log."""
    t0 = time.monotonic()
    is_backfill = mode == "backfill"
    try:
        if source == "cisa_kev":
            # CISA KEV is one compact JSON catalog (~2 MB); backfill stores the
            # whole catalog, incremental filters to recent additions (default 30d
            # floor so late-added entries are never missed).
            items, cursor = fetch_cisa_kev(
                days_back=None if is_backfill else max(days_back, 30),
                fetcher=fetcher,
            )
        elif source == "federal_register":
            items, cursor = fetch_federal_register(
                days_back=90 if is_backfill else days_back,
                max_pages=15 if is_backfill else 6,
                fetcher=fetcher,
            )
        elif source == "who_don":
            items, cursor = fetch_who_don(
                limit=100 if is_backfill else 30,
                fetcher=fetcher,
            )
        elif source == "ghsa":
            items, cursor = fetch_ghsa(
                days_back=90 if is_backfill else max(days_back, 14),
                per_severity=100,
                fetcher=fetcher,
            )
        elif source == "cdc_han":
            known = set() if dry_run else schema.existing_ids(con, "cdc_han")
            items, cursor = fetch_cdc_han(
                limit=40 if is_backfill else 15,
                known_ids=known,
                refresh_top=3,
                fetcher=fetcher,
            )
        else:
            raise ValueError(f"Unknown public feed source: {source!r}")

        if dry_run:
            inserted, updated = 0, 0
        else:
            inserted, updated = schema.upsert_items(con, items)
        elapsed = time.monotonic() - t0
        if not dry_run:
            schema.record_run(
                con, source=source, mode=mode, status="ok",
                fetched=len(items), inserted=inserted, updated=updated,
                elapsed_s=elapsed, cursor=cursor,
                note=json.dumps(cursor, ensure_ascii=True)[:240],
            )
        log.info(
            "OK  %-16s fetched=%4d inserted=%4d updated=%4d elapsed=%.1fs",
            source, len(items), inserted, updated, elapsed,
        )
        return {
            "source": source,
            "status": "ok",
            "fetched": len(items),
            "inserted": inserted,
            "updated": updated,
            "elapsed_s": round(elapsed, 2),
            "cursor": cursor,
            "sample": items[:2] if dry_run else None,
        }
    except Exception as exc:  # noqa: BLE001 — isolate per-source failures
        elapsed = time.monotonic() - t0
        log.error("FAIL %-16s elapsed=%.1fs err=%s", source, elapsed, exc)
        if not dry_run:
            schema.record_run(
                con, source=source, mode=mode, status="error",
                elapsed_s=elapsed, error=f"{type(exc).__name__}: {exc}",
            )
        return {
            "source": source,
            "status": "error",
            "fetched": 0,
            "inserted": 0,
            "updated": 0,
            "elapsed_s": round(elapsed, 2),
            "error": f"{type(exc).__name__}: {exc}",
        }


def default_data_dir() -> Path:
    return Path(os.environ.get("GDELT_DATA_DIR") or (REPO / "data"))


def _configure_logging(data_dir: Path) -> None:
    log_dir = data_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        logging.StreamHandler(sys.stdout),
        logging.handlers.RotatingFileHandler(
            log_dir / "public_feeds_ingest.log",
            maxBytes=3 * 1024 * 1024, backupCount=3, encoding="utf-8",
        ),
    ]
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
        force=True,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source", default="all",
        choices=("all",) + schema.SOURCES,
        help="Single source or 'all' (default: all)",
    )
    parser.add_argument(
        "--days-back", type=int, default=7,
        help="Incremental lookback window in days (default: 7)",
    )
    parser.add_argument("--backfill", action="store_true",
                        help="Broader initial backfill (full CISA KEV, 90d FedReg/GHSA, 100 WHO DON, 40 CDC HAN)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Fetch and normalize without writing to SQLite")
    parser.add_argument("--status", action="store_true",
                        help="Print read-only health and row counts from public_feeds.db")
    parser.add_argument("--data-dir", type=Path, default=None,
                        help="Override data directory (default: GDELT_DATA_DIR or repo data/)")
    args = parser.parse_args(argv)

    data_dir = args.data_dir or default_data_dir()
    if args.status:
        p = schema.db_path(data_dir)
        if not p.exists():
            print(json.dumps({"error": f"{p} does not exist yet"}, indent=2))
            return 1
        con = schema.connect(data_dir, read_only=True)
        try:
            print(json.dumps(schema.status_summary(con), indent=2, ensure_ascii=False))
        finally:
            con.close()
        return 0

    _configure_logging(data_dir)
    sources = list(schema.SOURCES) if args.source == "all" else [args.source]
    mode = "backfill" if args.backfill else "incremental"

    con = None
    if not args.dry_run:
        con = schema.connect(data_dir)
        schema.create(con)

    results = []
    try:
        for src in sources:
            results.append(run_source(
                con, src, mode=mode, days_back=args.days_back, dry_run=args.dry_run,
            ))
    finally:
        if con is not None:
            con.close()

    if args.dry_run:
        print(json.dumps(results, indent=2, ensure_ascii=False))
    failures = [r for r in results if r["status"] != "ok"]
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
