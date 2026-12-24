"""FDA regulatory events ingestion via OpenFDA device API.

Polls FDA's public device endpoints and stores recalls,
510(k) clearances, and enforcement actions in `fda_regulatory_events`.

Endpoints used (free, no API key required for basic access):
  https://api.fda.gov/device/recall.json      — device recall actions
  https://api.fda.gov/device/510k.json        — 510(k) clearances
  https://api.fda.gov/device/enforcement.json — enforcement reports

Run as a child of gdelt_ingest.py on each cycle in local hours 0, 6, 12 and 18.
"""

import argparse
import json
import logging
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .config import DB_PATH
from .loader import _open_connection

log = logging.getLogger(__name__)

OPENFDA_BASE = "https://api.fda.gov/device"
REQUEST_TIMEOUT = 30
RESULTS_PER_PAGE = 100
MAX_PAGES = 5  # cap at 500 results per endpoint per run


def _fetch_json(url: str) -> dict:
    req = Request(url, headers={"User-Agent": "gdeltmonitor/1.0 (research)"})
    try:
        with urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
            return json.load(resp)
    except HTTPError as exc:
        # OpenFDA uses a specific 404 for an empty search. A missing endpoint
        # or a proxy's error page must still count as a failed request.
        with exc:
            if exc.code == 404:
                try:
                    payload = json.load(exc)
                except ValueError:
                    payload = {}
                no_matches = {"code": "NOT_FOUND", "message": "No matches found!"}
                if isinstance(payload, dict) and payload.get("error") == no_matches:
                    return {"results": []}
        raise


def _fetch_results(endpoint: str, date_field: str, days: int,
                   date_format: str = "%Y-%m-%d") -> Iterator[dict]:
    """Yield completed pages so a later request failure can be counted separately."""
    now = datetime.now(UTC)
    since = (now - timedelta(days=days)).strftime(date_format)
    until = (now + timedelta(days=1)).strftime(date_format)
    for page in range(MAX_PAGES):
        if page:
            time.sleep(0.3)
        url = (
            f"{OPENFDA_BASE}/{endpoint}.json"
            f"?search={date_field}:[{since}+TO+{until}]"
            f"&limit={RESULTS_PER_PAGE}&skip={page * RESULTS_PER_PAGE}"
        )
        response = _fetch_json(url)
        results = response["results"]
        yield from results
        total = response.get("meta", {}).get("results", {}).get("total")
        if len(results) < RESULTS_PER_PAGE or total == (page + 1) * RESULTS_PER_PAGE:
            break


def _date_to_int(date_str: str) -> int | None:
    """Convert YYYYMMDD or YYYY-MM-DD string to integer YYYYMMDD."""
    if not date_str:
        return None
    clean = date_str.replace("-", "")[:8]
    try:
        return int(clean) if len(clean) == 8 else None
    except ValueError:
        return None


def _fetch_recalls(days: int = 30) -> Iterator[dict]:
    """Fetch recent device recall actions from OpenFDA."""
    for r in _fetch_results("recall", "event_date_initiated", days):
        yield {
            "event_id": r.get("res_event_number") or r.get("recall_number", ""),
            "event_type": "recall",
            "event_date": _date_to_int(r.get("event_date_initiated", "")),
            "firm_name": (r.get("recalling_firm") or "")[:300],
            "product_description": (r.get("product_description") or "")[:500],
            "recall_class": r.get("recall_class", ""),
            "reason_for_recall": (r.get("reason_for_recall") or "")[:500],
            "status": r.get("status", ""),
        }


def _fetch_510k(days: int = 30) -> Iterator[dict]:
    """Fetch recent 510(k) device clearances from OpenFDA."""
    for r in _fetch_results("510k", "decision_date", days):
        yield {
            "event_id": r.get("k_number", ""),
            "event_type": "510k",
            "event_date": _date_to_int(r.get("decision_date", "")),
            "firm_name": (r.get("applicant") or "")[:300],
            "product_description": (r.get("device_name") or "")[:500],
            "recall_class": r.get("advisory_committee_description", ""),
            "reason_for_recall": r.get("decision_description", ""),
            "status": r.get("decision", ""),
        }


def _fetch_enforcement(days: int = 30) -> Iterator[dict]:
    """Fetch device enforcement reports from OpenFDA."""
    for r in _fetch_results("enforcement", "report_date", days, "%Y%m%d"):
        yield {
            "event_id": r.get("recall_number") or r.get("event_id", ""),
            "event_type": "enforcement",
            "event_date": _date_to_int(r.get("report_date", "")),
            "firm_name": (r.get("recalling_firm") or "")[:300],
            "product_description": (r.get("product_description") or "")[:500],
            "recall_class": r.get("classification", ""),
            "reason_for_recall": (r.get("reason_for_recall") or "")[:500],
            "status": r.get("status", ""),
        }


# INSERT OR REPLACE rewrites even an identical row in DuckDB 1.5.1. Keep
# indexed columns out of routine updates, including when both dates are NULL.
# Each endpoint is one atomic statement, including corrections to indexed data.
_UPSERT = """
    MERGE INTO fda_regulatory_events AS existing
    USING (SELECT unnest(?, recursive := true), ? AS fetched_at) AS incoming
    ON existing.event_id = incoming.event_id
    WHEN MATCHED AND (
        existing.event_date IS DISTINCT FROM incoming.event_date
        OR existing.firm_name IS DISTINCT FROM incoming.firm_name
    ) THEN UPDATE BY NAME
    WHEN MATCHED THEN UPDATE SET
        event_type = incoming.event_type,
        product_description = incoming.product_description,
        recall_class = incoming.recall_class,
        reason_for_recall = incoming.reason_for_recall,
        status = incoming.status,
        fetched_at = incoming.fetched_at
    WHEN NOT MATCHED THEN INSERT BY NAME
"""


def ingest_fda_events(db_path: Path | None = None, days: int = 30) -> dict:
    """Fetch before taking the writer lock, then upsert by event_id."""
    db_path = db_path or DB_PATH
    now_ts = int(datetime.now(UTC).strftime("%Y%m%d%H%M%S"))
    summary: dict[str, int] = {
        "recalls": 0, "clearances_510k": 0, "enforcement": 0, "errors": 0,
    }
    batches = {}
    for key, fetch in [
        ("recalls", _fetch_recalls),
        ("clearances_510k", _fetch_510k),
        ("enforcement", _fetch_enforcement),
    ]:
        log.info("FDA events fetching %s", key)
        rows = []
        try:
            for event in fetch(days=days):
                if event.get("event_id"):
                    event["event_id"] = str(event["event_id"])
                    rows.append(event)
        except Exception as exc:
            log.warning("FDA events fetch failed for %s: %s", key, exc)
            summary["errors"] += 1
        if rows:
            batches[key] = rows

    if batches:
        log.info("FDA events opening DuckDB")
        con = _open_connection(db_path)
        try:
            for key, rows in batches.items():
                # Preserve the old last-row-wins behavior and input counts.
                unique = {row["event_id"]: row for row in rows}
                log.info("FDA events upserting %s (%d IDs)", key, len(unique))
                try:
                    con.execute(_UPSERT, [list(unique.values()), now_ts])
                    summary[key] = len(rows)
                except Exception as exc:
                    log.warning("FDA events upsert failed for %s: %s", key, exc)
                    summary["errors"] += 1
        finally:
            # Let DuckDB checkpoint on its usual WAL threshold and close.
            log.info("FDA events closing DuckDB")
            con.close()

    log.info("FDA events ingested: %s", summary)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Poll OpenFDA device events")
    parser.add_argument("--db-path", type=Path, default=DB_PATH)
    args = parser.parse_args()
    # Only the parent owns the rotating ingest log. Keep stdout for the result
    # and flush phase diagnostics to stderr before entering native code.
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    result = ingest_fda_events(db_path=args.db_path)
    print(json.dumps(result))
    raise SystemExit(1 if result["errors"] else 0)
