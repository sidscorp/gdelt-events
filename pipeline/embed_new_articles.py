"""Embed any GAL articles not yet in the embedding store.

Designed to run periodically (every 15 min via scheduler) or on-demand.
Finds URLs in the gal table that aren't in the manifest, embeds them
in batches via Ollama, and appends to the store.

Also serves as the gap-filler for articles that were in the original
URL list but never got embedded (zero vectors / trailing orphans).

Usage:
    python embed_new_articles.py              # process up to MAX_PER_RUN
    python embed_new_articles.py --all        # process everything (no cap)
    python embed_new_articles.py --status     # show current state
    python embed_new_articles.py --embed-only # embed, leave scoring to another run
    python embed_new_articles.py --score-only # score what is embedded, fail loudly
"""

import logging
import os
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("embed_new")

sys.path.insert(0, str(Path(__file__).resolve().parent))
import embedding_store
from config import DB_PATH
from db_retry import connect_with_retry
from embedder import embed_texts

BATCH_SIZE = 256
MAX_PER_RUN = 50_000  # cap per run to keep cycle short
DUCKDB_CHUNK = 5_000  # rows per DuckDB query


def find_missing_urls(con, max_count: int, hours_back: int = 0) -> list[tuple[str, str, str]]:
    """Find GAL URLs (English, non-empty) not yet in the manifest.
    Returns up to max_count rows of (url, title, description).

    hours_back: if > 0, only scan articles from the last N hours.
                If 0, scan the entire GAL table (for backfill).
    """
    from datetime import datetime, timedelta

    found = []
    if hours_back > 0:
        cutoff = datetime.utcnow() - timedelta(hours=hours_back)
        cursor_ts = int(cutoff.strftime("%Y%m%d%H%M%S"))
    else:
        cursor_ts = 0

    # A keyset on (time, URL): a batch of thousands shares one time, so time alone would skip rows.
    last_url, queued = None, set()
    while len(found) < max_count:
        after = ("crawled_at > ?", [cursor_ts]) if last_url is None else (
            "crawled_at >= ? AND (crawled_at > ? OR url > ?)", [cursor_ts, cursor_ts, last_url])
        chunk = con.execute(
            "SELECT url, crawled_at, title, description FROM gal "
            f"WHERE language = 'en' AND url IS NOT NULL AND trim(url) <> '' AND {after[0]} "
            "ORDER BY crawled_at, url LIMIT ?",
            [*after[1], DUCKDB_CHUNK],
        ).fetchall()
        if not chunk:
            break

        last_url, cursor_ts = chunk[-1][0], chunk[-1][1]
        urls = [row[0] for row in chunk]
        missing = set(embedding_store.get_missing_urls(urls))

        for url, _, title, desc in chunk:
            if url in missing and url not in queued:
                queued.add(url)
                found.append((url, title or "", desc or ""))
                if len(found) >= max_count:
                    break

    return found


def embed_and_store(items: list[tuple[str, str, str]]):
    """Embed a list of (url, title, description) items and store them."""
    total = 0
    for i in range(0, len(items), BATCH_SIZE):
        batch = items[i:i + BATCH_SIZE]
        urls = [b[0] for b in batch]
        texts = []
        for _, title, desc in batch:
            text = title or ""
            if desc:
                text += " " + desc
            text = text.strip()[:512]
            if not text:
                text = "empty"
            texts.append(text)

        try:
            vecs = embed_texts(texts)
        except Exception as e:
            log.warning("Embed batch failed: %s", e)
            continue

        embedding_store.append_embeddings(list(zip(urls, vecs)))
        total += len(batch)
        if total % 1000 == 0:
            log.info("  embedded %d / %d", total, len(items))

    return total


def status():
    embedding_store.init()
    s = embedding_store.stats()
    log.info("Embedding store status:")
    log.info("  Active vectors:  %d", s["active"])
    log.info("  Pruned vectors:  %d", s["pruned"])
    log.info("  Total file rows: %d", s["total_rows"])
    log.info("  Vectors file:    %.1f MB", s["vectors_file_mb"])

    with closing(connect_with_retry(DB_PATH, read_only=True)) as con:
        n_gal = con.execute(
            "SELECT count(*) FROM gal WHERE language = 'en'"
        ).fetchone()[0]
    log.info("  GAL English:     %d articles", n_gal)
    log.info("  Coverage:        %.1f%%", s["active"] / max(n_gal, 1) * 100)


def main():
    args = sys.argv[1:]
    embed_only = "--embed-only" in args
    if "--score-only" in args:
        if args != ["--score-only"]:
            sys.exit("--score-only takes no other option")
        embedding_store.init()
        _run_pill_scorer(strict=True)
        return

    if "--status" in args:
        status()
        return

    embedding_store.init()
    is_full = "--all" in args
    max_per_run = 10_000_000 if is_full else MAX_PER_RUN
    hours_back = 0 if is_full else 2  # incremental: only last 2 hours
    log.info("Looking for missing URLs (max %d, hours_back=%d)...",
             max_per_run, hours_back)

    with closing(connect_with_retry(DB_PATH, read_only=True)) as con:
        con.execute("SET threads = 2")

        t0 = time.time()
        missing = find_missing_urls(con, max_per_run, hours_back=hours_back)
    log.info("Found %d missing URLs in %.1fs", len(missing), time.time() - t0)

    if not missing:
        log.info("Nothing to embed.")
        if not embed_only:
            _run_pill_scorer()
        return

    t0 = time.time()
    n = embed_and_store(missing)
    elapsed = time.time() - t0
    rate = n / elapsed if elapsed > 0 else 0
    log.info("Embedded %d articles in %.1fs (%.0f/sec)", n, elapsed, rate)
    if n != len(missing):
        raise RuntimeError(f'Incomplete embedding run: stored {n} of {len(missing)} articles')

    s = embedding_store.stats()
    log.info("Store now has %d active vectors", s["active"])

    if not embed_only:
        _run_pill_scorer()


@contextmanager
def scorer_lock(path: Path):
    """One pill scorer at a time. A lock left by a dead process needs removing by hand."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        handle = open(path, "x")
    except FileExistsError as exc:
        raise RuntimeError(f"pill scorer already running; remove {path} only if none is") from exc
    try:
        handle.write(str(os.getpid()))
        handle.flush()
        yield
    finally:
        handle.close()
        path.unlink(missing_ok=True)


def _require_small_backlog(pill_scorer):
    """A run on its own schedule must neither start from "now" nor silently skip rows."""
    try:
        next_row = int(pill_scorer.WATERMARK.read_text().strip())
    except (OSError, ValueError) as exc:
        raise RuntimeError("no valid pill scorer watermark") from exc
    lag = pill_scorer.embedding_store.total_rows() - next_row
    if next_row < 0 or lag > pill_scorer.MAX_LAG_ROWS:
        raise RuntimeError(f"pill scorer watermark {next_row} is unusable: {lag} rows behind")


def _run_pill_scorer(*, strict: bool = False):
    """Score fresh vectors against all pill queries (hybrid pill membership).
    Chained here because vectors are guaranteed current at this point.
    Never lets a scorer failure break embedding, unless ``strict``."""
    try:
        try:
            from . import pill_scorer
        except ImportError:
            repo = str(Path(__file__).resolve().parent.parent)
            if repo not in sys.path:
                sys.path.insert(0, repo)
            from pipeline import pill_scorer
        with scorer_lock(embedding_store.BASE_DIR / ".scoring.lock"):
            if strict:
                _require_small_backlog(pill_scorer)
            result = pill_scorer.score_new()
        log.info("pill_scorer: %s", result)
        if strict and result.get("halted_on_judge_failure"):
            raise RuntimeError("pill scorer stopped: the judge is unavailable")
    except Exception:
        if strict:
            raise
        log.exception("pill_scorer failed (non-fatal)")


if __name__ == "__main__":
    main()
