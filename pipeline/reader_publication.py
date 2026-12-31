"""Publish an immutable, self-contained copy of what the dashboard reads.

A publisher copies from the pipeline database into new files and then moves one
pointer, ``current.json``. Readers open only the published catalog, so they never
hold a lock on the pipeline database. Nothing published is ever rewritten; old
generations are deleted only when retention is asked for.

    python -m pipeline.reader_publication --source PATH --root PATH [--dirty-day YYYYMMDD ...]
"""
import argparse
import hashlib
import json
import logging
import os
import re
import sys
import time
import uuid
import weakref
from datetime import datetime, timedelta, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import duckdb

from pipeline.writer_intent import writer_waiting

GKG_COLUMNS = ("V1DATE", "V2SOURCECOMMONNAME", "V2ENHANCEDPERSONS", "V2ENHANCEDORGANIZATIONS",
               "V2ENHANCEDTHEMES", "V2ENHANCEDLOCATIONS")
# Copied day by day and reused between publications.
DAILY_SPEC = {
    "gal": {"time_col": "crawled_at", "columns": None, "rowid": True, "allow_null_time": False},
    "gal_recent": {"time_col": "crawled_at", "columns": None, "rowid": True, "allow_null_time": False},
    "gkg": {"time_col": "V1DATE", "columns": GKG_COLUMNS, "rowid": False, "allow_null_time": True},
}
DAILY = tuple(DAILY_SPEC)
# Copied whole into the catalog every time.
WHOLE = ("article_tags", "fda_match_cache", "clusters", "cluster_members",
         "fda_companies", "fda_regulatory_events")
TABLES = DAILY + WHOLE
INDEXES = (
    ("clusters", "cluster_id"),
    ("cluster_members", "article_url"),
    ("cluster_members", "cluster_id"),
    ("article_tags", "article_id"),
)
ROWS_PER_DAY = 1_000_000_000    # row identifiers are day * this + position in the day's file
MANIFEST = "current.json"
LOCK = "publish.lock"
READERS = "readers.lock"
READER_SLOTS = 4096             # Windows only: readers each hold one byte of READERS
FUTURE_MINUTES = 5
_HEX = re.compile(r"[0-9a-f]{32}")
_SHA256 = re.compile(r"[0-9a-f]{64}")

log = logging.getLogger(__name__)


class PublicationError(ValueError):
    """There is no publication fit to read, or one must not be made."""


def configured_root() -> Path | None:
    """The publication the dashboard is told to read, or None when the mode is off."""
    root = os.environ.get("GDELT_READER_ROOT")
    return Path(root) if root else None


def _literal(path) -> str:
    return "'" + Path(path).as_posix().replace("'", "''") + "'"


def _name(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _temp_dir(root: Path, name: str) -> str:
    """Create the parent spill directory so DuckDB on Windows can spill safely."""
    parent = root / "duckdb_tmp"
    parent.mkdir(parents=True, exist_ok=True)
    return (parent / name).as_posix()


def _config(root: Path, catalog: Path, *, memory_limit: str = "1500MB") -> dict:
    # A spill directory per catalog, so two generations open at once cannot collide.
    return {"threads": "4", "memory_limit": memory_limit,
            "temp_directory": _temp_dir(root, catalog.stem)}


def _manifest(root: Path, name: str = MANIFEST) -> dict:
    """A pointer file with its shape checked; the files it names are not looked at."""
    try:
        data = json.loads((root / name).read_text(encoding="utf-8"))
        generation, parts = data["generation"], data["parts"]
        if not (_HEX.fullmatch(generation) and type(data["published_at"]) is int
                and data["catalog"] == f"catalog-{generation}.duckdb"
                and type(data.get("sequence", 0)) is int):
            raise PublicationError("invalid manifest")
        for table in DAILY:
            latest, days = parts[table]["latest"], parts[table]["days"]
            null_ok = DAILY_SPEC[table]["allow_null_time"]
            if ((type(latest) is not int and not (null_ok and latest is None))
                    or not isinstance(parts[table]["schema"], list) or not days):
                raise PublicationError("invalid manifest")
            for day, part in days.items():
                named = re.fullmatch(rf"{table}-{re.escape(day)}-[0-9a-f]{{32}}\.parquet", part["file"])
                if not (re.fullmatch(r"\d{8}", day) and named and type(part["count"]) is int
                        and type(part["size"]) is int and _SHA256.fullmatch(part["sha256"])):
                    raise PublicationError("invalid manifest")
        return data
    except PublicationError:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise PublicationError(f"unreadable manifest: {type(exc).__name__}") from exc


def _referenced(manifest: dict) -> dict[str, int | None]:
    """Every file a publication needs, with its recorded size where there is one."""
    names = {manifest["catalog"]: None}
    for table in DAILY:
        names.update((part["file"], part["size"]) for part in manifest["parts"][table]["days"].values())
    return names


def generation(root: Path) -> str | None:
    """Active generation hex from current.json without stat'ing every part."""
    try:
        data = json.loads((Path(root) / MANIFEST).read_text(encoding="utf-8"))
        gen = data.get("generation")
        return gen if isinstance(gen, str) and _HEX.fullmatch(gen) else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def current(root: Path) -> dict:
    """The active publication: generation, published_at, sequence, catalog and parts.

    Every file it names must be present at its recorded size. Contents are only
    hashed by the publisher, when it decides whether to reuse a part.
    """
    root = Path(root)
    data = _manifest(root)
    try:
        if not (root / data["catalog"]).is_file():
            raise PublicationError("catalog missing")
        for table in DAILY:
            for part in data["parts"][table]["days"].values():
                if (root / part["file"]).stat().st_size != part["size"]:
                    raise PublicationError("a part has changed size")
    except OSError as exc:
        raise PublicationError("a published file is missing") from exc
    return data


# --- readers and pruning exclude each other -------------------------------------

def _advisory_lock(root: Path, *, exclusive: bool) -> int | None:
    """A file descriptor holding the readers lock, or None when it is not free.

    Many readers or one pruner, without waiting. The system drops the lock if
    the process dies.
    """
    fd = os.open(root / READERS, os.O_RDWR | os.O_CREAT)
    try:
        if os.name == "nt":
            import msvcrt

            # Only exclusive byte ranges here: a reader takes one byte, a pruner all of them.
            for slot in ([0] if exclusive else range(READER_SLOTS)):
                os.lseek(fd, slot, os.SEEK_SET)
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, READER_SLOTS if exclusive else 1)
                    return fd
                except OSError:
                    continue
        else:
            import fcntl

            try:
                fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                return fd
            except OSError:
                pass
    except BaseException:
        os.close(fd)
        raise
    os.close(fd)
    return None


def _release(con, fd: int) -> None:
    try:
        con.close()
    finally:
        os.close(fd)


class _Reader:
    """A DuckDB connection that keeps old generations from being pruned while open."""

    def __init__(self, con, fd: int):
        self._con = con
        self.close = weakref.finalize(self, _release, con, fd)     # runs once: on close or collection

    def __getattr__(self, name):
        return getattr(self._con, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def connect(root: Path):
    """A read-only connection pinned to the publication that is current now."""
    root = Path(root).resolve()
    for _ in range(100):
        fd = _advisory_lock(root, exclusive=False)
        if fd is not None:
            break
        time.sleep(0.05)        # a prune is deleting files
    else:
        raise PublicationError("old generations are being pruned")
    try:
        catalog = root / current(root)["catalog"]       # read under the lock
        return _Reader(duckdb.connect(str(catalog), read_only=True, config=_config(root, catalog)), fd)
    except BaseException:
        os.close(fd)
        raise


def _prune(root: Path, manifest: dict, keep: int, *, wait_s: float = 1.0) -> None:
    """Delete the files only generations older than the newest ``keep`` use.

    Only generations recorded in our history files are candidates. Anything
    wrong stops before the first deletion; a reader anywhere postpones it.
    Retries briefly so a transient HTTP request does not starve pruning.
    """
    deadline = time.monotonic() + max(0.0, wait_s)
    fd = _advisory_lock(root, exclusive=True)
    while fd is None and time.monotonic() < deadline:
        time.sleep(0.05)
        fd = _advisory_lock(root, exclusive=True)
    if fd is None:
        log.info("readers are active; old generations kept for now")
        return
    try:
        histories = []
        for path in root.glob("history-*.json"):
            found = re.fullmatch(r"history-([0-9a-f]{32})\.json", path.name)
            if not found:
                continue
            if path.is_symlink():
                raise PublicationError(f"{path.name} is a link")
            history = _manifest(root, path.name)
            if history["generation"] != found[1]:
                raise PublicationError(f"{path.name} describes another generation")
            if history["generation"] != manifest["generation"]:
                histories.append(history)
        histories.sort(key=lambda h: h.get("sequence", 0), reverse=True)
        kept, old = [manifest, *histories[:keep - 1]], histories[keep - 1:]
        protected = {}
        for publication in kept:
            protected.update(_referenced(publication))
        for name, size in protected.items():
            path = root / name
            if path.is_symlink() or not path.is_file() or size is not None and path.stat().st_size != size:
                raise PublicationError(f"a kept generation lacks {name}")
        doomed = [(history, [root / n for n in _referenced(history) if n not in protected]) for history in old]
        if any(path.is_symlink() for _, paths in doomed for path in paths):
            raise PublicationError("an old generation names a link")
        for history, paths in doomed:
            for path in paths:
                path.unlink(missing_ok=True)
            (root / f"history-{history['generation']}.json").unlink(missing_ok=True)
    finally:
        os.close(fd)


# --- aggregates computed once per publication ---------------------------------

def query_stats(con, *, strict: bool = False) -> dict:
    """Raw corpus counts and bounds behind /api/stats.

    A publication must not record a failed count as an empty corpus: ``strict``.
    """
    # GKG side — primary metadata (earliest/latest come from here)
    gkg = con.execute("""
            SELECT count(*), min("V1DATE"), max("V1DATE"),
                   count(DISTINCT "V2SOURCECOMMONNAME")
            FROM gkg
        """).fetchone()
    # Only GAL is browsable in the article feed. Its range can differ from GKG.
    try:
        gal = con.execute(
            "SELECT count(*), max(crawled_at), count(DISTINCT domain), min(crawled_at) FROM gal"
        ).fetchone()
    except Exception:
        if strict:
            raise
        gal = (0, None, 0, None)
    return {"gkg": list(gkg), "gal": list(gal)}


def query_gal_facets(con) -> dict:
    """Raw language and outlet counts, or raise without a partial result."""
    # Top 30 languages by count. Limit to those with meaningful volume.
    lang_rows = con.execute("""
        SELECT COALESCE(NULLIF(language, ''), NULL) AS lang, count(*) AS n
        FROM gal
        WHERE lang IS NOT NULL
        GROUP BY lang
        HAVING n >= 1000
        ORDER BY n DESC, lang ASC
        LIMIT 30
    """).fetchall()
    outlet_rows = con.execute("""
        SELECT outlet_name, count(*) AS n
        FROM gal
        WHERE outlet_name IS NOT NULL AND length(outlet_name) > 0
        GROUP BY outlet_name
        ORDER BY n DESC, outlet_name ASC
        LIMIT 100
    """).fetchall()
    total = con.execute("SELECT count(*) FROM gal").fetchone()[0]
    return {"languages": [list(r) for r in lang_rows], "top_outlets": [list(r) for r in outlet_rows],
            "total": total}


def read_precomputed(con, name: str) -> dict:
    """An aggregate stored in a published catalog."""
    return json.loads(con.execute("SELECT body FROM reader_stats WHERE name = ?", [name]).fetchone()[0])


# --- publishing ----------------------------------------------------------------

def _schema(con, table: str) -> list[list[str]]:
    return [list(r) for r in con.execute(
        "SELECT column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = 'main' AND table_name = ? ORDER BY ordinal_position", [table]).fetchall()]


def _day_counts(con, table: str) -> dict[int, int]:
    spec = DAILY_SPEC[table]
    tc = _name(spec["time_col"])
    counts = dict(con.execute(f"SELECT {tc} // 1000000 AS d, count(*) FROM {table} GROUP BY 1").fetchall())
    if None in counts:
        if not spec["allow_null_time"]:
            raise PublicationError(f"{table} has rows without a time")
        counts[0] = counts.pop(None)
    if not counts:
        raise PublicationError(f"{table} is empty")
    if any((not (19000000 <= day <= 99999999) and not (day == 0 and spec["allow_null_time"]))
           or n >= ROWS_PER_DAY for day, n in counts.items()):
        raise PublicationError(f"{table} has an impossible day or too many rows in one")
    return counts


def _hash(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _intact(root: Path, part: dict) -> bool:
    try:
        path = root / part["file"]
        return path.stat().st_size == part["size"] and _hash(path) == part["sha256"]
    except OSError:
        return False


def _verified(root: Path, previous: dict | None, dirty_days, incremental: bool) -> dict:
    """Earlier parts that may be reused, hashed before the source is opened."""
    if not previous or dirty_days is None and not incremental:
        return {}
    return {table: {
        "schema": previous["parts"][table]["schema"],
        "days": {day: part for day, part in previous["parts"][table]["days"].items()
                 if int(day) not in (dirty_days or ()) and _intact(root, part)},
    } for table in DAILY}


def _reusable(root: Path, part: dict | None, count: int) -> bool:
    """Cheap checks only: the pipeline database is open while this runs."""
    if not part or part["count"] != count:
        return False
    try:
        return (root / part["file"]).stat().st_size == part["size"]
    except OSError:
        return False


def _signatures(con, table: str, columns: str) -> dict[int, str]:
    """A digest of each day's rows, so a correction that keeps the count is seen."""
    tc = _name(DAILY_SPEC[table]["time_col"])
    return {day: f"{mixed}:{total}" for day, mixed, total in con.execute(
        f"SELECT COALESCE({tc} // 1000000, 0), bit_xor(hash({columns})), sum(hash({columns})::HUGEINT) "
        f"FROM {table} GROUP BY 1").fetchall()}


def _yield_to_writer(source: Path) -> None:
    if writer_waiting(source):
        raise PublicationError("writer waiting")


def _copy_source(source: Path, root: Path, generation: str, reusable: dict, incremental: bool,
                 created: list[Path]) -> tuple[dict, dict, dict]:
    """Everything read from the pipeline database, in one transaction.

    Returns (daily parts, whole-table files, whole-table row counts).
    """
    parts, whole, counts = {}, {}, {}
    _yield_to_writer(source)
    con = duckdb.connect(str(source), read_only=True, config={
        "threads": "4", "memory_limit": "8GB",
        "temp_directory": _temp_dir(root, f"source-{generation}")})
    try:
        con.execute("BEGIN TRANSACTION")
        schemas = {table: _schema(con, table) for table in TABLES}
        missing = [table for table, schema in schemas.items() if not schema]
        if missing:
            raise PublicationError(f"source lacks: {', '.join(missing)}")
        for table in DAILY:
            spec = DAILY_SPEC[table]
            tc = _name(spec["time_col"])
            by_name = {name: dtype for name, dtype in schemas[table]}
            if spec["columns"] is not None:
                missing_cols = [c for c in spec["columns"] if c not in by_name]
                if missing_cols:
                    raise PublicationError(f"{table} lacks columns: {', '.join(missing_cols)}")
                table_schema = [[c, by_name[c]] for c in spec["columns"]]
            else:
                table_schema = schemas[table]
            names = [name for name, _ in table_schema]
            if (spec["rowid"] and "rowid" in names) or spec["time_col"] not in names:
                raise PublicationError(f"{table} cannot be partitioned")
            columns = ", ".join(_name(n) for n in names)
            before = reusable.get(table)
            if before and before["schema"] != table_schema:
                before = None
            days = {}
            day_counts = _day_counts(con, table)
            if incremental:
                _yield_to_writer(source)
            signatures = _signatures(con, table, columns) if incremental else {}
            for day, count in sorted(day_counts.items()):
                day_key = f"{day:08d}"
                old = before["days"].get(day_key) if before else None
                # Judged by content when incremental: no recorded signature, no reuse.
                if _reusable(root, old, count) and (not incremental or old.get("signature") == signatures[day]):
                    days[day_key] = old
                    continue
                path = root / f"{table}-{day_key}-{generation}.parquet"
                created.append(path)
                _yield_to_writer(source)
                where = (f"{tc} IS NULL" if day == 0
                         else f"{tc} >= {day * 1000000} AND {tc} < {(day + 1) * 1000000}")
                select_expr = (f"{columns}, {day * ROWS_PER_DAY} + row_number() OVER () AS rowid"
                               if spec["rowid"] else columns)
                con.execute(
                    f"COPY (SELECT {select_expr} FROM {table} WHERE {where}) "
                    f"TO {_literal(path)} (FORMAT PARQUET, COMPRESSION SNAPPY)")
                days[day_key] = {"file": path.name, "count": count, "size": path.stat().st_size,
                                 "sha256": None}     # hashed once the source is closed
                if incremental:
                    days[day_key]["signature"] = signatures[day]
            latest = con.execute(f"SELECT max({tc}) FROM {table}").fetchone()[0]
            parts[table] = {"schema": table_schema, "latest": latest, "days": days}
        for table in WHOLE:
            names = [name for name, _ in schemas[table]]
            path = root / f"{table}-{generation}.parquet"
            created.append(path)
            _yield_to_writer(source)
            con.execute(f"COPY (SELECT {', '.join(_name(n) for n in names)} FROM {table}) "
                        f"TO {_literal(path)} (FORMAT PARQUET, COMPRESSION SNAPPY)")
            whole[table] = path
            counts[table] = con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        con.execute("COMMIT")
    finally:
        con.close()
    return parts, whole, counts


def _build_catalog(root: Path, catalog: Path, parts: dict, whole: dict) -> None:
    con = duckdb.connect(str(catalog), config=_config(root, catalog, memory_limit="8GB"))
    try:
        for table in DAILY:
            names = ", ".join(_name(n) for n, _ in parts[table]["schema"])
            select_expr = f"{names}, rowid" if DAILY_SPEC[table]["rowid"] else names
            files = ", ".join(_literal(root / p["file"]) for p in parts[table]["days"].values())
            con.execute(f"CREATE VIEW {table} AS SELECT {select_expr} FROM "
                        f"read_parquet([{files}], hive_partitioning=false)")
        for table, path in whole.items():
            con.execute(f"CREATE TABLE {table} AS SELECT * FROM read_parquet({_literal(path)}, "
                        "hive_partitioning=false)")
        for table, column in INDEXES:
            con.execute(f"CREATE INDEX idx_{table}_{column} ON {table}({column})")
        con.execute("CREATE TABLE reader_stats(name VARCHAR, body VARCHAR)")
        for name, body in (("stats", query_stats(con, strict=True)), ("gal_facets", query_gal_facets(con))):
            con.execute("INSERT INTO reader_stats VALUES (?, ?)", [name, json.dumps(body)])
        con.execute("CHECKPOINT")
    finally:
        con.close()


def _validate(root: Path, catalog: Path, parts: dict, counts: dict, previous: dict | None) -> None:
    """Refuse anything incomplete, inconsistent or older than what readers have."""
    con = duckdb.connect(str(catalog), read_only=True, config=_config(root, catalog))
    try:
        for table in DAILY:
            spec = DAILY_SPEC[table]
            tc = _name(spec["time_col"])
            if spec["rowid"]:
                # Each day's identifiers were numbered in one pass, so its ends and count pin them down.
                expected = {int(day): (part["count"], int(day) * ROWS_PER_DAY + 1,
                                       int(day) * ROWS_PER_DAY + part["count"])
                            for day, part in parts[table]["days"].items()}
                found = {row[0]: tuple(row[1:]) for row in con.execute(
                    f"SELECT {tc} // 1000000, count(*), min(rowid), max(rowid) FROM {table} GROUP BY 1"
                ).fetchall()}
            else:
                expected = {int(day): part["count"] for day, part in parts[table]["days"].items()}
                found = {row[0]: row[1] for row in con.execute(
                    f"SELECT COALESCE({tc} // 1000000, 0), count(*) FROM {table} GROUP BY 1"
                ).fetchall()}
            if found != expected:
                raise PublicationError(f"{table} does not match its source")
            if con.execute(f"SELECT max({tc}) FROM {table}").fetchone()[0] != parts[table]["latest"]:
                raise PublicationError(f"{table} does not end where its source does")
        pre_stats = read_precomputed(con, "stats")
        if pre_stats["gal"][0] != sum(p["count"] for p in parts["gal"]["days"].values()):
            raise PublicationError("the stored counts do not match gal")
        if pre_stats["gkg"][0] != sum(p["count"] for p in parts["gkg"]["days"].values()):
            raise PublicationError("the stored counts do not match gkg")
        for table, expected in counts.items():
            if con.execute(f"SELECT count(*) FROM {table}").fetchone()[0] != expected:
                raise PublicationError(f"{table} does not match its source")
        if not counts["clusters"]:
            raise PublicationError("clusters is empty")
        if con.execute("SELECT count(*) FROM cluster_members m WHERE NOT EXISTS "
                       "(SELECT 1 FROM clusters c WHERE c.cluster_id = m.cluster_id)").fetchone()[0]:
            raise PublicationError("cluster members without a cluster")
    finally:
        con.close()
    if parts["gal"]["latest"] != parts["gal_recent"]["latest"]:
        raise PublicationError("gal and gal_recent end at different times")
    if previous and any(
        parts[t]["latest"] is not None and previous["parts"][t]["latest"] is not None
        and parts[t]["latest"] < previous["parts"][t]["latest"]
        for t in DAILY
    ):
        raise PublicationError("the source is older than the current publication")


def _swap(root: Path, manifest: dict, name: str = MANIFEST) -> None:
    """Write a pointer file in one step."""
    pending = root / f"{Path(name).stem}-{manifest['generation']}.tmp"
    try:
        with open(pending, "w", encoding="utf-8") as f:
            json.dump(manifest, f)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(20):
            try:
                os.replace(pending, root / name)
                return
            except PermissionError:     # Windows: a reader has the pointer open this instant
                if attempt == 19:
                    raise
                time.sleep(0.05)
    finally:
        pending.unlink(missing_ok=True)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _check_age(latest: int, max_age_minutes: int) -> None:
    try:
        newest = datetime.strptime(str(latest), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise PublicationError("the newest article time is not a time") from exc
    age = (_utcnow() - newest).total_seconds() / 60
    if age > max_age_minutes:
        raise PublicationError(f"the source is stale: newest article {age:.0f} minutes old")
    if age < -FUTURE_MINUTES:
        raise PublicationError("the newest article is in the future")


def publish(source: Path, root: Path, *, dirty_days=None, incremental: bool = False,
            keep_generations: int | None = None, max_age_minutes: int | None = None) -> str:
    """Publish ``source`` under ``root`` and return the new generation.

    ``dirty_days`` None copies every day again. A collection (possibly empty) is
    incremental: a day's file is reused when it is not listed, holds as many rows
    as the source and still hashes as recorded. A correction that keeps the row
    count is only picked up if its day is listed.

    ``incremental`` compares each day's content instead, at the cost of reading
    it all; listed days are still copied again. ``keep_generations`` (2 or more)
    records replaced generations and prunes older recorded ones when no reader
    is open. ``max_age_minutes`` refuses a stale or future-dated source.
    """
    if keep_generations is not None and keep_generations < 2:
        raise PublicationError("keep at least 2 generations")
    if max_age_minutes is not None and max_age_minutes <= 0:
        raise PublicationError("the maximum age must be positive")
    source, root = Path(source).resolve(), Path(root).resolve()
    if not source.is_file():
        raise PublicationError("source database not found")
    if root == source or root in source.parents or source in root.parents or (root.exists() and not root.is_dir()):
        raise PublicationError("the publication root must be apart from the source")
    root.mkdir(parents=True, exist_ok=True)
    try:
        lock = os.open(root / LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        raise PublicationError(f"another publisher holds {LOCK}; remove it only if none is running") from exc
    created: list[Path] = []
    published = False
    try:
        os.write(lock, str(os.getpid()).encode())
        (root / READERS).touch()
        previous = _manifest(root) if (root / MANIFEST).exists() else None
        generation = uuid.uuid4().hex
        dirty = None if dirty_days is None else {int(day) for day in dirty_days}
        reusable = _verified(root, previous, dirty, incremental)
        parts, whole, counts = _copy_source(source, root, generation, reusable, incremental, created)
        if max_age_minutes is not None:
            _check_age(parts["gal"]["latest"], max_age_minutes)
        for table in DAILY:
            for part in parts[table]["days"].values():
                part["sha256"] = part["sha256"] or _hash(root / part["file"])
        catalog = root / f"catalog-{generation}.duckdb"
        created += [catalog, Path(f"{catalog}.wal")]
        _build_catalog(root, catalog, parts, whole)
        _validate(root, catalog, parts, counts, previous)
        for path in whole.values():     # now inside the catalog
            path.unlink()
        manifest = {"generation": generation, "published_at": int(time.time()),
                    "sequence": (previous or {}).get("sequence", 0) + 1,
                    "catalog": catalog.name, "parts": parts}
        if keep_generations and previous:
            history = f"history-{previous['generation']}.json"
            if not (root / history).exists():
                created.append(root / history)
            _swap(root, previous, history)
        _swap(root, manifest)
        published = True
        if keep_generations:
            try:
                _prune(root, manifest, keep_generations)
            except Exception:
                log.warning("old generations not pruned", exc_info=True)
        return generation
    finally:
        try:
            if not published:           # only what this run made
                for path in created:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        log.warning("could not remove %s", path.name, exc_info=True)
        finally:
            os.close(lock)
            (root / LOCK).unlink(missing_ok=True)


def _recent_utc_days(count: int) -> list[int]:
    if count <= 0:
        raise PublicationError("recent dirty days must be positive")
    today = _utcnow().date()
    return [int((today - timedelta(days=offset)).strftime("%Y%m%d")) for offset in range(count)]


def _publish_with_retry(source: Path, root: Path, *, retry_busy_seconds: int = 0, **kwargs) -> str:
    deadline = time.monotonic() + max(0, retry_busy_seconds)
    attempt = 0
    while True:
        attempt += 1
        try:
            return publish(source, root, **kwargs)
        except (PublicationError, duckdb.IOException) as exc:
            busy = isinstance(exc, duckdb.IOException) or str(exc) == "writer waiting"
            if not busy or time.monotonic() >= deadline:
                raise
            log.info("source busy on attempt %d (%s); retrying in 5s", attempt, type(exc).__name__)
            time.sleep(min(5.0, max(0.1, deadline - time.monotonic())))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", type=Path, required=True, help="pipeline database, opened read-only")
    parser.add_argument("--root", type=Path, required=True, help="publication directory")
    parser.add_argument("--dirty-day", type=int, action="append", metavar="YYYYMMDD",
                        help="copy this day again and reuse the others by row count; repeatable")
    parser.add_argument("--recent-dirty-days", type=int, metavar="N",
                        help="mark the latest N UTC days dirty (reuses older days by row count)")
    parser.add_argument("--incremental", action="store_true", help="reuse days whose content is unchanged")
    parser.add_argument("--keep-generations", type=int, metavar="N", help="prune beyond N (at least 2)")
    parser.add_argument("--max-age-minutes", type=int, metavar="M", help="refuse a source older than this")
    parser.add_argument("--retry-busy-seconds", type=int, default=0, metavar="S",
                        help="retry while a writer holds or queues for the source, up to S seconds")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    dirty_days = list(args.dirty_day) if args.dirty_day is not None else None
    if args.recent_dirty_days is not None:
        recent = _recent_utc_days(args.recent_dirty_days)
        dirty_days = sorted(set((dirty_days or []) + recent))
    started = time.monotonic()
    generation = _publish_with_retry(
        args.source, args.root, dirty_days=dirty_days, incremental=args.incremental,
        keep_generations=args.keep_generations, max_age_minutes=args.max_age_minutes,
        retry_busy_seconds=args.retry_busy_seconds,
    )
    log.info("published %s in %.1fs", generation, time.monotonic() - started)
    print(generation)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
