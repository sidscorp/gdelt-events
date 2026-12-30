"""DuckDB read-only connection management for the dashboard.

Each request opens its own bounded read-only connection (DuckDB allows many
parallel readers) and arms a statement-timeout watchdog so a runaway query
can't hang a worker or balloon the process. Kept separate from app.py so the
service modules (briefing, articles) can share it without importing the app.
"""

import logging
import sys
import threading
import time
from datetime import datetime, timedelta

import duckdb

from _paths import DB_PATH
from pipeline import reader_publication
from pipeline.writer_intent import writer_waiting


def _hours_cutoff(hours):
    """Convert an hours-back window into a YYYYMMDDHHMMSS integer cutoff
    (the GDELT date format), or None for an unbounded window. Shared by the
    article feed queries (app.py) and the briefing event fetch (briefing.py)."""
    if not hours:
        return None
    return int((datetime.utcnow() - timedelta(hours=hours)).strftime("%Y%m%d%H%M%S"))

# Per-connection bounds. Each per-request DuckDB connection gets a tight
# memory limit so a runaway query can't balloon the waitress process to many
# GB; without this, per-request connections accumulated page cache across
# requests and the process drifted OOM-ward.
CONN_MEMORY_LIMIT = "1500MB"
CONN_THREADS = 4
log = logging.getLogger("dashboard.requests")
SLOW_HOLD_S = 3
STATEMENT_TIMEOUT_S = 35  # dashboard aborts its own slow queries at 35s


def get_db(max_retries=3):
    """Get a read-only DuckDB connection, retrying briefly on lock conflicts.

    Each connection has a bounded memory_limit + thread count to prevent the
    dashboard process from accumulating DuckDB page cache across requests.
    Read-only mode still allows multiple readers in parallel. While a writer is
    queued, no new reader is opened at all.

    With GDELT_READER_ROOT set only the published copy is read; when it is not
    usable there is no connection, never a fall back to the pipeline database.
    """
    root = reader_publication.configured_root()
    if root:
        try:
            return reader_publication.connect(root)
        except Exception as exc:
            log.warning("reader publication unavailable: %s", type(exc).__name__)
            return None
    for attempt in range(max_retries):
        if writer_waiting(DB_PATH):
            return None
        try:
            con = duckdb.connect(str(DB_PATH), read_only=True)
            try:
                con.execute(f"SET memory_limit='{CONN_MEMORY_LIMIT}'")
                con.execute(f"SET threads={CONN_THREADS}")
                # Read-only connections have no valid default spill dir on
                # Windows; point at a real one so joins that spill (e.g. the
                # event-dedup anti-join) don't fail with an invalid temp path.
                con.execute(f"SET temp_directory='{(DB_PATH.parent / 'duckdb_tmp').as_posix()}'")
            except Exception:
                pass  # older DuckDB versions may differ; not fatal
            return con
        except duckdb.IOException:
            if attempt < max_retries - 1:
                time.sleep(0.5 * (attempt + 1))
    return None


def _arm_statement_timeout(con, seconds=None):
    """Install a threading.Timer that calls con.interrupt() after
    ``seconds`` (default STATEMENT_TIMEOUT_S). Returns a cancel function.

    One interrupt only: it does not stop statements started after it fires.
    Cancel before closing; a connection held over SLOW_HOLD_S is logged."""
    holder = sys._getframe(1).f_code.co_name
    started = time.monotonic()
    def _kill():
        try:
            con.interrupt()
        except Exception:
            pass
    t = threading.Timer(STATEMENT_TIMEOUT_S if seconds is None else seconds, _kill)
    t.daemon = True
    t.start()

    def cancel():
        t.cancel()
        held = time.monotonic() - started
        if held > SLOW_HOLD_S:
            log.warning("DuckDB connection held %.1fs by %s", held, holder)

    return cancel
