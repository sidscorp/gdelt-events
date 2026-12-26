"""Download GDELT v3 GAL (Global Article List) files.

GAL provides broader article coverage than GKG but without entity extraction.
Files are published ~3 per 15-min boundary at minutes :01/:02/:03 after each
quarter-hour (verified 2020-01-01 and 2026-04-10). That's ~12 files/hour.

Filename format: YYYYMMDDHHMMSS.gal.json.gz
URL: http://data.gdeltproject.org/gdeltv3/gal/{timestamp}.gal.json.gz
Each file: ~200 KB gzipped JSON-NL, ~800 records.
"""

import gzip
import json
import logging
import re
import tempfile
import time
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from pathlib import Path

import requests

from .config import (
    BACKOFF_BASE,
    DOWNLOAD_TIMEOUT,
    GAL_FEED_URL,
    GAL_FILE_URL_TEMPLATE,
    GAL_RAW_DIR,
    MAX_RETRIES,
)

log = logging.getLogger(__name__)

# Based on probing GDELT's archive: files cluster at HH:MM:00 where MM is one
# of these values (minutes :01/:02/:03 after each 15-min boundary).
EXPECTED_MINUTES = [1, 2, 3, 16, 17, 18, 31, 32, 33, 46, 47, 48]
RECENT_LOOKBACK_MINUTES = 120
RECENT_DOWNLOAD_WORKERS = 4
RECENT_DOWNLOAD_TIMEOUT_S = 8
# The bucket behind data.gdeltproject.org. That hostname serves a cached 404 for up to an
# hour after a file has been published, so slots younger than that are read from the bucket.
# Older slots use the usual address, so neither is the only route to a file.
RECENT_GAL_URL = "https://storage.googleapis.com/data.gdeltproject.org/gdeltv3/gal/{timestamp}.gal.json.gz"
RECENT_ORIGIN_MINUTES = 60

GAL_FILENAME_RE = re.compile(r"(\d{14})\.gal\.json\.gz")
RSS_BUILDDATE_RE = re.compile(r"<lastBuildDate>(.*?)</lastBuildDate>")


def fetch_latest_gal_filename() -> str | None:
    """Fetch the RSS feed and extract the latest GAL file timestamp.

    The RSS <lastBuildDate> matches the latest published filename to the second.
    Returns a YYYYMMDDHHMMSS string or None on failure.
    """
    try:
        resp = requests.get(GAL_FEED_URL, timeout=DOWNLOAD_TIMEOUT)
        resp.raise_for_status()
        m = RSS_BUILDDATE_RE.search(resp.text)
        if not m:
            log.warning("No <lastBuildDate> in GAL feed")
            return None
        # Format: "10 Apr 2026 23:32:00 +0000"
        dt = datetime.strptime(m.group(1).strip(), "%d %b %Y %H:%M:%S %z")
        return dt.strftime("%Y%m%d%H%M%S")
    except (requests.RequestException, ValueError) as e:
        log.warning("fetch_latest_gal_filename failed: %s", e)
        return None


def expected_gal_timestamps(since: datetime, until: datetime) -> list[str]:
    """Yield expected GAL filename timestamps in [since, until].

    Only returns timestamps where files are likely to exist (the 12
    slots per hour empirically confirmed). Drops a naive minute-by-minute
    iteration by ~80%.
    """
    result = []
    cursor = since.replace(minute=0, second=0, microsecond=0)
    while cursor <= until:
        for minute in EXPECTED_MINUTES:
            ts = cursor.replace(minute=minute)
            if since <= ts <= until:
                result.append(ts.strftime("%Y%m%d%H%M%S"))
        cursor += timedelta(hours=1)
    return result


def _looks_like_gal(content: bytes) -> bool:
    """A complete gzip file whose first row is an article record."""
    try:
        row = json.loads(gzip.decompress(content).split(b"\n", 1)[0])
    except (OSError, EOFError, zlib.error, ValueError):
        return False
    return isinstance(row, dict) and bool(row.get("url"))


def _write_atomically(dest: Path, content: bytes) -> None:
    """A partly written file must never be taken for a cached one."""
    handle = tempfile.NamedTemporaryFile(dir=dest.parent, delete=False)
    temporary = Path(handle.name)
    try:
        with handle:
            handle.write(content)
        temporary.replace(dest)
    finally:
        temporary.unlink(missing_ok=True)


def download_gal_file(
    timestamp: str,
    dest_dir: Path | None = None,
    *,
    timeout: float = DOWNLOAD_TIMEOUT,
    max_attempts: int = MAX_RETRIES,
    url_template: str = GAL_FILE_URL_TEMPLATE,
    validate: bool = False,
) -> Path | None:
    """Download a single GAL file. Returns the local path or None on failure/404."""
    dest_dir = dest_dir or GAL_RAW_DIR
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{timestamp}.gal.json.gz"

    # Skip if already present (any size > 0)
    if dest.exists() and dest.stat().st_size > 0:
        return dest

    url = url_template.format(timestamp=timestamp)
    for attempt in range(1, max_attempts + 1):
        try:
            resp = requests.get(url, timeout=timeout)
            if resp.status_code == 404:
                return None  # Missing file — expected for some minutes
            resp.raise_for_status()
            if len(resp.content) < 100:
                log.warning("Suspiciously small GAL file: %s (%d bytes)", dest.name, len(resp.content))
                return None
            if validate and not _looks_like_gal(resp.content):
                log.warning("Not a GAL archive, will retry next cycle: %s", dest.name)
                return None
            _write_atomically(dest, resp.content)
            return dest
        except requests.RequestException as e:
            if attempt < max_attempts:
                time.sleep(BACKOFF_BASE ** attempt)
            else:
                log.warning("Download failed for %s after %d attempts: %s", timestamp, max_attempts, e)
    return None


def fetch_recent_gal(
    raw_dir: Path | None = None, minutes_back: int = RECENT_LOOKBACK_MINUTES,
) -> list[Path]:
    """Revisit recent slots so late archives can be loaded on a later cycle."""
    raw_dir = raw_dir or GAL_RAW_DIR
    now = datetime.utcnow()
    # Leave slots that may not be published yet, so no new "not found" gets cached.
    timestamps = expected_gal_timestamps(
        now - timedelta(minutes=minutes_back), now - timedelta(minutes=5))

    cached_404_possible = (now - timedelta(minutes=RECENT_ORIGIN_MINUTES)).strftime("%Y%m%d%H%M%S")

    def fetch_slot(timestamp: str) -> Path | None:
        # The next scheduled cycle retries missed slots; reserve this cycle for loading.
        return download_gal_file(
            timestamp, raw_dir, timeout=RECENT_DOWNLOAD_TIMEOUT_S, max_attempts=1,
            url_template=RECENT_GAL_URL if timestamp > cached_404_possible else GAL_FILE_URL_TEMPLATE,
            validate=True,
        )

    with ThreadPoolExecutor(max_workers=RECENT_DOWNLOAD_WORKERS) as pool:
        paths = [path for path in pool.map(fetch_slot, timestamps) if path is not None]
    log.info("GAL recent-slot scan: %d slots, %d archives available", len(timestamps), len(paths))
    return paths


def backfill_gal(
    raw_dir: Path | None = None,
    days: int = 60,
    workers: int = 8,
    since: datetime | None = None,
    until: datetime | None = None,
) -> list[Path]:
    """Parallel download of historical GAL files."""
    raw_dir = raw_dir or GAL_RAW_DIR
    raw_dir.mkdir(parents=True, exist_ok=True)

    until = until or datetime.utcnow()
    since = since or (until - timedelta(days=days))

    timestamps = expected_gal_timestamps(since, until)
    log.info(
        "GAL backfill: %d expected timestamps from %s to %s",
        len(timestamps),
        since.strftime("%Y-%m-%d %H:%M"),
        until.strftime("%Y-%m-%d %H:%M"),
    )

    downloaded = []
    missing = 0

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(download_gal_file, ts, raw_dir): ts for ts in timestamps}
        done = 0
        for future in as_completed(futures):
            done += 1
            try:
                p = future.result()
                if p:
                    downloaded.append(p)
                else:
                    missing += 1
            except Exception as e:
                log.debug("Download error: %s", e)
                missing += 1
            if done % 200 == 0 or done == len(timestamps):
                log.info(
                    "GAL progress: %d/%d (%.0f%%), %d downloaded, %d missing",
                    done, len(timestamps), done / len(timestamps) * 100,
                    len(downloaded), missing,
                )

    log.info("GAL backfill complete: %d downloaded, %d missing", len(downloaded), missing)
    return downloaded
