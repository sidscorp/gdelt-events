#!/usr/bin/env python
"""Build the offline discovery search index for a development data directory.

    python scripts/build_discovery.py --data-dir <dir holding gdelt.duckdb> [--if-changed]

Indexes the 72 hours ending at the newest article. Reads DuckDB read-only and
writes <dir>/discovery.sqlite3, replacing it only once the new file is complete.
Ingest refreshes an index that already exists; the first build is run by hand.
"""
import argparse
import json
import os
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
from views import VIEWS  # noqa: E402

WINDOW_HOURS = 72
# Part of the change signature: bump when the index layout changes.
BUILD_FORMAT = 4
COVERAGE_SQL = "SELECT min(crawled_at), max(crawled_at) FROM discovery_gal"
DOCS_SQL = """
WITH latest AS (
    SELECT url, title, description, coalesce(nullif(outlet_name,''),domain) outlet, crawled_at
    FROM discovery_gal
    WHERE title IS NOT NULL AND trim(title)<>''
      AND (starts_with(url,'https://') OR starts_with(url,'http://'))
    QUALIFY row_number() OVER(PARTITION BY url ORDER BY crawled_at DESC,title)=1),
tags AS (
    SELECT article_id,string_agg(DISTINCT category, ',') cats
    FROM article_tags
    SEMI JOIN discovery_gal g ON g.url=article_tags.article_id
    WHERE source_type='gal' AND category IN ({placeholders})
    GROUP BY article_id),
events AS (
    SELECT m.article_url,min(m.cluster_id) cid
    FROM cluster_members m
    SEMI JOIN discovery_gal g ON g.url=m.article_url
    SEMI JOIN clusters c ON c.cluster_id=m.cluster_id
    GROUP BY m.article_url)
SELECT l.title,coalesce(l.description,''),l.url,l.outlet,l.crawled_at,e.cid,t.cats
FROM latest l
LEFT JOIN tags t ON l.url=t.article_id
LEFT JOIN events e ON l.url=e.article_url
ORDER BY l.crawled_at,l.url
"""
NAMES_SQL = """
WITH mentions AS (
    SELECT V2DOCUMENTIDENTIFIER AS url, unnest(string_split({field}, ';')) AS part
    FROM discovery_gkg),
cleaned AS (
    SELECT DISTINCT url, trim({cleanup}) AS entity
    FROM mentions)
SELECT lower(entity),min(entity),count(DISTINCT url)
FROM cleaned
WHERE length(entity) BETWEEN 3 AND 90
GROUP BY lower(entity)
HAVING count(DISTINCT url)>0
"""
NAME_FIELDS = (
    ("Organization", "V2ENHANCEDORGANIZATIONS", "regexp_replace(part, ',[0-9]+$', '')"),
    ("Person", "V2ENHANCEDPERSONS", "regexp_replace(part, ',[0-9]+$', '')"),
    ("Place", "V2ENHANCEDLOCATIONS", "split_part(part, '#', 2)"),
)
MENTIONS_SQL = """
WITH mentions AS (
    SELECT V2DOCUMENTIDENTIFIER AS url, unnest(string_split({field}, ';')) AS part
    FROM discovery_gkg),
cleaned AS (
    SELECT url, trim({cleanup}) AS entity
    FROM mentions)
SELECT DISTINCT url, entity
FROM cleaned
SEMI JOIN discovery_gal g ON g.url=cleaned.url
WHERE length(entity) BETWEEN 3 AND 80 AND url IS NOT NULL
"""
COMPANIES_SQL = """
SELECT r.entity_id, r.canonical_name, r.norm_name, r.tickers, r.exchange,
       CAST(r.built_at AS DATE), a.alias, a.norm_alias
FROM entity_registry r
LEFT JOIN entity_alias a ON a.entity_id=r.entity_id AND a.auto_join
    AND a.tier IN ('T1_NAME_DISTINCT','T1_NAME_SINGLE','T2_SUCCESSOR')
WHERE r.live AND r.cik IS NOT NULL
ORDER BY r.entity_id, a.alias
"""
REGISTRY_SQL = (
    "SELECT lower(trim(firm_name)),min(trim(firm_name)) FROM fda_companies "
    "WHERE length(trim(firm_name)) BETWEEN 3 AND 120 GROUP BY lower(trim(firm_name))"
)


def _copy(source, target, insert):
    while batch := source.fetchmany(2000):
        target.executemany(insert, batch)


def _window(source):
    """Temporary copies of the newest 72 hours. Everything indexed reads from these."""
    recent = source.execute(
        "SELECT 1 FROM information_schema.tables WHERE table_name='gal_recent'").fetchone()
    table = "gal_recent" if recent else "gal"
    latest = source.execute(f"SELECT max(crawled_at) FROM {table}").fetchone()[0]
    if latest is None:
        raise RuntimeError("no articles to index; existing index left in place")
    start = datetime.strptime(str(latest), "%Y%m%d%H%M%S") - timedelta(hours=WINDOW_HOURS)
    cutoff = int(start.strftime("%Y%m%d%H%M%S"))
    source.execute(
        "CREATE TEMP TABLE discovery_gal AS SELECT url,title,description,outlet_name,domain,"
        f"crawled_at FROM {table} WHERE crawled_at>=?", [cutoff])
    gkg = ("CREATE TEMP TABLE discovery_gkg AS SELECT V2DOCUMENTIDENTIFIER,"
           "V2ENHANCEDORGANIZATIONS,V2ENHANCEDPERSONS,V2ENHANCEDLOCATIONS FROM gkg")
    dated = source.execute("SELECT 1 FROM information_schema.columns "
                           "WHERE table_name='gkg' AND lower(column_name)='v1date'").fetchone()
    if dated:
        source.execute(gkg + " WHERE V1DATE >= ? AND V1DATE <= ?", [cutoff, latest])
    else:
        source.execute(gkg)


def _write(source, target, entities):
    target.execute("PRAGMA journal_mode=OFF")
    target.execute("CREATE VIRTUAL TABLE docs USING fts5(title, description, url UNINDEXED, "
                   "outlet UNINDEXED, stamp UNINDEXED, cluster UNINDEXED, tags UNINDEXED, "
                   "tokenize='unicode61 remove_diacritics 2')")
    target.execute("CREATE TABLE names(key TEXT, name TEXT, kind TEXT, n INTEGER, "
                   "PRIMARY KEY(key,kind)) WITHOUT ROWID")
    target.execute("CREATE TABLE registry(key TEXT PRIMARY KEY, name TEXT) WITHOUT ROWID")
    target.execute("CREATE TABLE coverage(first_stamp INTEGER,last_stamp INTEGER)")
    target.execute("CREATE TABLE build_state(signature TEXT)")
    target.execute("CREATE TABLE companies(key TEXT, entity_id TEXT, name TEXT, symbol TEXT, "
                   "exchange TEXT, lookup TEXT, via TEXT, as_of TEXT, "
                   "PRIMARY KEY(key,entity_id)) WITHOUT ROWID")
    target.execute("CREATE TABLE mentions(url TEXT, name TEXT, kind TEXT, "
                   "PRIMARY KEY(url,name,kind)) WITHOUT ROWID")

    # Full company names only: tickers and aliases are too loose to cast doubt on a person.
    company_keys = _companies(entities, target)
    target.execute("INSERT INTO coverage VALUES (?,?)", source.execute(COVERAGE_SQL).fetchone())
    categories = [view["tag_category"] for view in VIEWS if view.get("tag_category")]
    placeholders = ",".join("?" for _ in categories)
    _copy(source.execute(DOCS_SQL.format(placeholders=placeholders), categories),
          target, "INSERT INTO docs VALUES (?,?,?,?,?,?,?)")
    for kind, field, cleanup in NAME_FIELDS:
        rows = source.execute(NAMES_SQL.format(field=field, cleanup=cleanup))
        while batch := rows.fetchmany(2000):
            target.executemany("INSERT INTO names VALUES (?,?,?,?)",
                               [(key, name, _kind(kind, name, company_keys), n)
                                for key, name, n in batch])
        rows = source.execute(MENTIONS_SQL.format(field=field, cleanup=cleanup))
        while batch := rows.fetchmany(2000):
            target.executemany("INSERT OR IGNORE INTO mentions VALUES (?,?,?)",
                               [(url, entity, _kind(kind, entity, company_keys))
                                for url, entity in batch])
        if kind == "Organization":
            # Runs before people: a short form counts when GDELT uses it for an organization too.
            company_keys |= _short_company_names(company_keys, target)
    _copy(source.execute(REGISTRY_SQL), target, "INSERT INTO registry VALUES (?,?)")
    target.commit()

    if not target.execute("SELECT 1 FROM docs LIMIT 1").fetchone():
        raise RuntimeError("no articles to index; existing index left in place")


def _key(text):
    return " ".join((text or "").split()).lower()


def _short_company_names(company_keys, target):
    """Leading words of registry names that GDELT also names as organizations."""
    leading = {" ".join(words[:end]) for words in map(str.split, company_keys)
               for end in range(1, len(words))}
    organizations = target.execute(
        "SELECT key FROM names WHERE kind='Organization' AND n>=2 AND length(key)>=4")
    return leading & {_key(key) for (key,) in organizations}


def _kind(kind, name, company_keys):
    """Keep a "person" that is, or begins with, a company name, but say it is in doubt."""
    if kind != "Person":
        return kind
    words = _key(name).split()
    if any(" ".join(words[:end]) in company_keys for end in range(1, len(words) + 1)):
        return "Unverified name"
    return kind


def _company_rows(entity_id, name, norm, tickers, exchange, as_of, alias, norm_alias):
    """Exact keys for one registry row, strongest evidence first."""
    tickers = [t for t in tickers or [] if t]
    lookup = norm if 3 <= len(norm or "") <= 80 else name
    matches = [(ticker, ticker, "Ticker") for ticker in tickers]
    first = tickers[0] if tickers else ""
    matches += [(text, first, "Company name") for text in (name, norm)]
    matches += [(text, first, "Registry alias") for text in (alias, norm_alias)]
    for text, symbol, via in matches:
        key = _key(text)
        if 3 <= len(key) <= 80:
            yield (key, entity_id, name, symbol, exchange or "", lookup, via,
                   as_of.isoformat() if as_of else "")


def _companies(path, target):
    """Listed companies from the entity registry. The registry file is optional.

    Returns their full-name keys, including names that are also a ticker.
    """
    keys = set()
    if not path.exists():
        return keys
    with duckdb.connect(str(path), read_only=True) as registry:
        rows = registry.execute(COMPANIES_SQL)
        while batch := rows.fetchmany(2000):
            keys.update(_key(n) for row in batch for n in row[1:3] if 4 <= len(_key(n)) <= 80)
            # The first insert of a key wins, so a ticker outranks a name or alias.
            target.executemany("INSERT OR IGNORE INTO companies VALUES (?,?,?,?,?,?,?,?)",
                               [match for row in batch for match in _company_rows(*row)])
    target.commit()
    return keys


def _signature(data_dir):
    """What the index was built from. An unchanged value means nothing to do."""
    def identity(path):
        if not path.exists():
            return None
        stat = path.stat()
        return [stat.st_mtime_ns, stat.st_size]

    version = data_dir / "data_version.txt"
    return json.dumps({
        "format": BUILD_FORMAT,
        "gdelt": identity(data_dir / "gdelt.duckdb"),
        "entities": identity(data_dir / "entities.duckdb"),
        "version": version.read_text().strip() if version.exists() else None,
    }, sort_keys=True)


def _built_signature(index):
    if not index.is_file():
        return None
    try:
        with closing(sqlite3.connect(index.resolve().as_uri() + "?mode=ro", uri=True)) as con:
            row = con.execute("SELECT signature FROM build_state").fetchone()
    except sqlite3.Error:
        return None
    return row and row[0]


def _publish(temporary, final):
    """Atomic replace. Windows refuses while a request still has the old file open."""
    for attempt in range(6):
        try:
            os.replace(temporary, final)
            return
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(0.25)


def build(data_dir, *, if_changed=False, staging_dir=None):
    data_dir = Path(data_dir)
    final = data_dir / "discovery.sqlite3"
    signature = _signature(data_dir)
    if if_changed and _built_signature(final) == signature:
        return final
    handle, name = tempfile.mkstemp(prefix="discovery-", suffix=".tmp", dir=staging_dir or data_dir)
    os.close(handle)
    temporary = Path(name)
    try:
        with duckdb.connect(str(data_dir / "gdelt.duckdb"), read_only=True) as source:
            source.execute("SET threads=3")
            source.execute("SET memory_limit='1500MB'")
            source.execute("SET temp_directory=?", [str(data_dir / "duckdb_tmp")])
            _window(source)
            with closing(sqlite3.connect(temporary)) as target:
                _write(source, target, data_dir / "entities.duckdb")
                target.execute("INSERT INTO build_state VALUES (?)", (signature,))
                target.commit()
            if _signature(data_dir) != signature:
                raise RuntimeError("source changed during build; existing index left in place")
        _publish(temporary, final)
    finally:
        temporary.unlink(missing_ok=True)
    return final


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--if-changed", action="store_true")
    parser.add_argument("--staging-dir", help="directory on the same volume for the unfinished file")
    args = parser.parse_args()
    print(build(args.data_dir, if_changed=args.if_changed, staging_dir=args.staging_dir))
