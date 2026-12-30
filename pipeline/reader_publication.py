"""Publish an immutable, self-contained copy of what the dashboard reads.

A publisher copies from the pipeline database into new files and then moves one
pointer, ``current.json``. Readers open only the published catalog, so they never
hold a lock on the pipeline database. Nothing published is ever rewritten.

    python -m pipeline.reader_publication --source PATH --root PATH [--dirty-day YYYYMMDD ...]
"""
import argparse
import hashlib
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path

import duckdb

from pipeline.writer_intent import writer_waiting

# Copied day by day and reused between publications.
DAILY = ("gal", "gal_recent")
# Copied whole into the catalog every time.
WHOLE = ("article_tags", "fda_match_cache", "clusters", "cluster_members", "gkg",
         "fda_companies", "fda_regulatory_events")
TABLES = DAILY + WHOLE
GKG_COLUMNS = ("V1DATE", "V2SOURCECOMMONNAME", "V2ENHANCEDPERSONS", "V2ENHANCEDORGANIZATIONS",
               "V2ENHANCEDTHEMES", "V2ENHANCEDLOCATIONS")
INDEXES = (("clusters", "cluster_id"), ("cluster_members", "article_url"))
ROWS_PER_DAY = 1_000_000_000    # row identifiers are day * this + position in the day's file
MANIFEST = "current.json"
LOCK = "publish.lock"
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


def _config(root: Path, catalog: Path) -> dict:
    # A spill directory per catalog, so two generations open at once cannot collide.
    return {"threads": "2", "memory_limit": "1500MB",
            "temp_directory": (root / "duckdb_tmp" / catalog.stem).as_posix()}


def _manifest(root: Path) -> dict:
    """current.json with its shape checked; the files it names are not looked at."""
    try:
        data = json.loads((root / MANIFEST).read_text(encoding="utf-8"))
        generation, parts = data["generation"], data["parts"]
        if not (_HEX.fullmatch(generation) and type(data["published_at"]) is int
                and data["catalog"] == f"catalog-{generation}.duckdb"):
            raise PublicationError("invalid manifest")
        for table in DAILY:
            latest, days = parts[table]["latest"], parts[table]["days"]
            if type(latest) is not int or not isinstance(parts[table]["schema"], list) or not days:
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


def current(root: Path) -> dict:
    """The active publication: generation, published_at, catalog and parts.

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


def connect(root: Path):
    """A read-only connection pinned to the publication that is current now."""
    root = Path(root).resolve()
    catalog = root / current(root)["catalog"]
    return duckdb.connect(str(catalog), read_only=True, config=_config(root, catalog))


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
        ORDER BY n DESC
        LIMIT 30
    """).fetchall()
    outlet_rows = con.execute("""
        SELECT outlet_name, count(*) AS n
        FROM gal
        WHERE outlet_name IS NOT NULL AND length(outlet_name) > 0
        GROUP BY outlet_name
        ORDER BY n DESC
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
    counts = dict(con.execute(f"SELECT crawled_at // 1000000 AS d, count(*) FROM {table} GROUP BY 1").fetchall())
    if None in counts:
        raise PublicationError(f"{table} has rows without a time")
    if not counts:
        raise PublicationError(f"{table} is empty")
    if any(not 19000000 <= day <= 99999999 or n >= ROWS_PER_DAY for day, n in counts.items()):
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


def _verified(root: Path, previous: dict | None, dirty_days) -> dict:
    """Earlier parts that may be reused, hashed before the source is opened."""
    if not previous or dirty_days is None:
        return {}
    return {table: {
        "schema": previous["parts"][table]["schema"],
        "days": {day: part for day, part in previous["parts"][table]["days"].items()
                 if int(day) not in dirty_days and _intact(root, part)},
    } for table in DAILY}


def _reusable(root: Path, part: dict | None, count: int) -> bool:
    """Cheap checks only: the pipeline database is open while this runs."""
    if not part or part["count"] != count:
        return False
    try:
        return (root / part["file"]).stat().st_size == part["size"]
    except OSError:
        return False


def _yield_to_writer(source: Path) -> None:
    if writer_waiting(source):
        raise PublicationError("writer waiting")


def _copy_source(source: Path, root: Path, generation: str, reusable: dict,
                 created: list[Path]) -> tuple[dict, dict, dict]:
    """Everything read from the pipeline database, in one transaction.

    Returns (daily parts, whole-table files, whole-table row counts).
    """
    parts, whole, counts = {}, {}, {}
    _yield_to_writer(source)
    con = duckdb.connect(str(source), read_only=True, config={
        "threads": "4", "memory_limit": "8GB",
        "temp_directory": (root / "duckdb_tmp" / f"source-{generation}").as_posix()})
    try:
        con.execute("BEGIN TRANSACTION")
        schemas = {table: _schema(con, table) for table in TABLES}
        missing = [table for table, schema in schemas.items() if not schema]
        if missing:
            raise PublicationError(f"source lacks: {', '.join(missing)}")
        for table in DAILY:
            names = [name for name, _ in schemas[table]]
            if "rowid" in names or "crawled_at" not in names:
                raise PublicationError(f"{table} cannot be partitioned")
            columns = ", ".join(_name(n) for n in names)
            before = reusable.get(table)
            if before and before["schema"] != schemas[table]:
                before = None
            days = {}
            for day, count in sorted(_day_counts(con, table).items()):
                old = before["days"].get(str(day)) if before else None
                if _reusable(root, old, count):
                    days[str(day)] = old
                    continue
                path = root / f"{table}-{day}-{generation}.parquet"
                created.append(path)
                _yield_to_writer(source)
                con.execute(
                    f"COPY (SELECT {columns}, {day * ROWS_PER_DAY} + row_number() OVER () AS rowid "
                    f"FROM {table} WHERE crawled_at >= {day * 1000000} AND crawled_at < {(day + 1) * 1000000}) "
                    f"TO {_literal(path)} (FORMAT PARQUET, COMPRESSION SNAPPY)")
                days[str(day)] = {"file": path.name, "count": count, "size": path.stat().st_size,
                                  "sha256": None}     # hashed once the source is closed
            latest = con.execute(f"SELECT max(crawled_at) FROM {table}").fetchone()[0]
            parts[table] = {"schema": schemas[table], "latest": latest, "days": days}
        for table in WHOLE:
            names = GKG_COLUMNS if table == "gkg" else [name for name, _ in schemas[table]]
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
    con = duckdb.connect(str(catalog), config=_config(root, catalog))
    try:
        for table in DAILY:
            names = ", ".join(_name(n) for n, _ in parts[table]["schema"])
            files = ", ".join(_literal(root / p["file"]) for p in parts[table]["days"].values())
            con.execute(f"CREATE VIEW {table} AS SELECT {names}, rowid FROM "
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
            # Each day's identifiers were numbered in one pass, so its ends and count pin them down.
            expected = {int(day): (part["count"], int(day) * ROWS_PER_DAY + 1,
                                   int(day) * ROWS_PER_DAY + part["count"])
                        for day, part in parts[table]["days"].items()}
            found = {row[0]: tuple(row[1:]) for row in con.execute(
                f"SELECT crawled_at // 1000000, count(*), min(rowid), max(rowid) FROM {table} GROUP BY 1"
            ).fetchall()}
            if found != expected:
                raise PublicationError(f"{table} does not match its source")
            if con.execute(f"SELECT max(crawled_at) FROM {table}").fetchone()[0] != parts[table]["latest"]:
                raise PublicationError(f"{table} does not end where its source does")
        if read_precomputed(con, "stats")["gal"][0] != sum(p["count"] for p in parts["gal"]["days"].values()):
            raise PublicationError("the stored counts do not match gal")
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
    if previous and any(parts[t]["latest"] < previous["parts"][t]["latest"] for t in DAILY):
        raise PublicationError("the source is older than the current publication")


def _swap(root: Path, manifest: dict) -> None:
    pending = root / f"current-{manifest['generation']}.tmp"
    try:
        with open(pending, "w", encoding="utf-8") as f:
            json.dump(manifest, f)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(20):
            try:
                os.replace(pending, root / MANIFEST)
                return
            except PermissionError:     # Windows: a reader has the pointer open this instant
                if attempt == 19:
                    raise
                time.sleep(0.05)
    finally:
        pending.unlink(missing_ok=True)


def publish(source: Path, root: Path, *, dirty_days=None) -> str:
    """Publish ``source`` under ``root`` and return the new generation.

    ``dirty_days`` None copies every day again. A collection (possibly empty) is
    incremental: a day's file is reused when it is not listed, holds as many rows
    as the source and still hashes as recorded. A correction that keeps the row
    count is only picked up if its day is listed.
    """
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
        previous = _manifest(root) if (root / MANIFEST).exists() else None
        generation = uuid.uuid4().hex
        dirty = None if dirty_days is None else {int(day) for day in dirty_days}
        reusable = _verified(root, previous, dirty)
        parts, whole, counts = _copy_source(source, root, generation, reusable, created)
        for table in DAILY:
            for part in parts[table]["days"].values():
                part["sha256"] = part["sha256"] or _hash(root / part["file"])
        catalog = root / f"catalog-{generation}.duckdb"
        created += [catalog, Path(f"{catalog}.wal")]
        _build_catalog(root, catalog, parts, whole)
        _validate(root, catalog, parts, counts, previous)
        for path in whole.values():     # now inside the catalog
            path.unlink()
        _swap(root, {"generation": generation, "published_at": int(time.time()),
                     "catalog": catalog.name, "parts": parts})
        published = True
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


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", type=Path, required=True, help="pipeline database, opened read-only")
    parser.add_argument("--root", type=Path, required=True, help="publication directory")
    parser.add_argument("--dirty-day", type=int, action="append", metavar="YYYYMMDD",
                        help="incremental: copy this day again; repeatable")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    started = time.monotonic()
    generation = publish(args.source, args.root, dirty_days=args.dirty_day)
    log.info("published %s in %.1fs", generation, time.monotonic() - started)
    print(generation)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
