"""Open DuckDB, waiting out another process's file lock."""

import logging
import time

import duckdb

# A failed open can mean "another process holds it" or a real IO fault. Only the
# former deserves the bulk budget; a full disk must not stall a load for 30 minutes.
_LOCK_HINTS = (
    "being used by another process",
    "File is already open in",
    "Could not set lock",
    "Conflicting lock",
)


def is_lock_conflict(exc: BaseException) -> bool:
    """True when the error says another process holds the database file."""
    text = str(exc)
    return any(hint in text for hint in _LOCK_HINTS)


def connect_with_retry(path, *, read_only=False, budget_s=90.0):
    deadline = time.monotonic() + budget_s
    attempt = 0
    while True:
        attempt += 1
        try:
            return duckdb.connect(str(path), read_only=read_only)
        except duckdb.IOException as exc:
            remaining = deadline - time.monotonic()
            if not is_lock_conflict(exc) or remaining <= 0:
                raise
            if attempt == 1:
                logging.getLogger(__name__).warning('DuckDB busy; waiting up to %.0fs for %s', budget_s, path)
            time.sleep(min(remaining, 5.0, 0.5 * attempt))
