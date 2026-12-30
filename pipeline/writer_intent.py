"""Tell readers that a writer is queued for a DuckDB file, so they stop opening it.

A marker file beside the database for as long as one writer is trying to open
it. Once open, DuckDB's own lock keeps readers out. Stdlib only.
"""
import logging
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

STALE_S = 300           # a marker this old was left by a process that died
HEARTBEAT_S = 60        # a live writer may queue for far longer than that

log = logging.getLogger(__name__)


def _prefix(path):
    return f".{Path(path).name}.writer-"


@contextmanager
def requesting_write(path):
    """Hold a marker while opening ``path`` for writing. Marker trouble never blocks the open."""
    marker = None
    done = threading.Event()
    try:
        fd, name = tempfile.mkstemp(prefix=_prefix(path), dir=Path(path).parent)
        os.close(fd)
        marker = Path(name)
    except OSError:
        log.warning("could not mark a waiting writer", exc_info=True)

    def keep_fresh():
        while not done.wait(HEARTBEAT_S):
            try:
                os.utime(marker)
            except OSError:
                log.warning("could not refresh the writer marker", exc_info=True)

    if marker:
        threading.Thread(target=keep_fresh, daemon=True).start()
    try:
        yield
    finally:
        done.set()
        if marker:
            try:
                marker.unlink(missing_ok=True)
            except OSError:
                log.warning("could not remove the writer marker", exc_info=True)


def writer_waiting(path):
    """Whether a live writer is queued for ``path``."""
    prefix = _prefix(path)
    try:
        with os.scandir(Path(path).parent) as entries:
            for entry in entries:
                if not entry.name.startswith(prefix):
                    continue
                try:
                    if 0 <= time.time() - entry.stat().st_mtime <= STALE_S:
                        return True
                except OSError:
                    continue
    except OSError:
        pass
    return False
