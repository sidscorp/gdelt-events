#!/usr/bin/env python
"""Build the offline discovery search index for a development data directory.

    python scripts/build_discovery.py --data-dir <dir holding gdelt.duckdb>

Reads DuckDB read-only and writes <dir>/discovery.sqlite3, replacing it only
once the new file is complete. Nothing schedules this.
"""
import argparse
import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
from views import VIEWS  # noqa: E402

COVERAGE_SQL = "SELECT min(crawled_at), max(crawled_at) FROM gal"
DOCS_SQL = """
WITH latest AS (
    SELECT url, title, description, coalesce(nullif(outlet_name,''),domain) outlet, crawled_at
    FROM gal
    WHERE title IS NOT NULL AND trim(title)<>''
      AND (starts_with(url,'https://') OR starts_with(url,'http://'))
    QUALIFY row_number() OVER(PARTITION BY url ORDER BY crawled_at DESC,title)=1),
tags AS (
    SELECT article_id,string_agg(DISTINCT category, ',') cats
    FROM article_tags
    WHERE source_type='gal' AND category IN ({placeholders})
    GROUP BY article_id),
events AS (
    SELECT m.article_url,min(m.cluster_id) cid
    FROM cluster_members m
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
    FROM gkg),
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
REGISTRY_SQL = (
    "SELECT lower(trim(firm_name)),min(trim(firm_name)) FROM fda_companies "
    "WHERE length(trim(firm_name)) BETWEEN 3 AND 120 GROUP BY lower(trim(firm_name))"
)


def _copy(source, target, insert):
    while batch := source.fetchmany(2000):
        target.executemany(insert, batch)


def _write(source, target):
    target.execute("PRAGMA journal_mode=OFF")
    target.execute("CREATE VIRTUAL TABLE docs USING fts5(title, description, url UNINDEXED, "
                   "outlet UNINDEXED, stamp UNINDEXED, cluster UNINDEXED, tags UNINDEXED, "
                   "tokenize='unicode61 remove_diacritics 2')")
    target.execute("CREATE TABLE names(key TEXT, name TEXT, kind TEXT, n INTEGER, "
                   "PRIMARY KEY(key,kind)) WITHOUT ROWID")
    target.execute("CREATE TABLE registry(key TEXT PRIMARY KEY, name TEXT) WITHOUT ROWID")
    target.execute("CREATE TABLE coverage(first_stamp INTEGER,last_stamp INTEGER)")

    target.execute("INSERT INTO coverage VALUES (?,?)", source.execute(COVERAGE_SQL).fetchone())
    categories = [view["tag_category"] for view in VIEWS if view.get("tag_category")]
    placeholders = ",".join("?" for _ in categories)
    _copy(source.execute(DOCS_SQL.format(placeholders=placeholders), categories),
          target, "INSERT INTO docs VALUES (?,?,?,?,?,?,?)")
    for kind, field, cleanup in NAME_FIELDS:
        rows = source.execute(NAMES_SQL.format(field=field, cleanup=cleanup))
        while batch := rows.fetchmany(2000):
            target.executemany("INSERT INTO names VALUES (?,?,?,?)",
                               [(key, name, kind, n) for key, name, n in batch])
    _copy(source.execute(REGISTRY_SQL), target, "INSERT INTO registry VALUES (?,?)")
    target.commit()

    if not target.execute("SELECT 1 FROM docs LIMIT 1").fetchone():
        raise RuntimeError("no articles to index; existing index left in place")


def build(data_dir):
    data_dir = Path(data_dir)
    final = data_dir / "discovery.sqlite3"
    with duckdb.connect(str(data_dir / "gdelt.duckdb"), read_only=True) as source:
        source.execute("SET threads=3")
        source.execute("SET memory_limit='1500MB'")
        handle, name = tempfile.mkstemp(prefix="discovery-", suffix=".tmp", dir=data_dir)
        os.close(handle)
        temporary = Path(name)
        try:
            with closing(sqlite3.connect(temporary)) as target:
                _write(source, target)
            os.replace(temporary, final)
        finally:
            temporary.unlink(missing_ok=True)
    return final


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data-dir", required=True)
    print(build(parser.parse_args().data_dir))
