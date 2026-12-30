"""Compare live-file and published Flask reads using only temporary synthetic data.

Run from the repo: python scripts/reader_rehearsal.py --rows 100000
No HTTP, production files, scheduled generation or external services.
"""
import argparse
import json
import math
import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "dashboard"), str(ROOT)]


def seed(db, n):
    from pipeline.cluster_schema import create_cluster_tables
    from pipeline.schema import create_tables

    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) - timedelta(minutes=1)
    with duckdb.connect(str(db)) as c:
        create_tables(c)
        create_cluster_tables(c)
        c.execute("""
            INSERT INTO gal(url,crawled_at,domain,outlet_name,title,description,language)
            SELECT 'https://news.test/'||i,
                   strftime(?::TIMESTAMP - (i + IF(i>=60000,86400,0)) * INTERVAL '1 second','%Y%m%d%H%M%S')::BIGINT,
                   'news.test','Wire','Port update number '||i,
                   'Shipping bulletin '||repeat(md5(i::VARCHAR), 5),'en'
            FROM range(?) t(i)
        """, [now, n])
        c.execute("CREATE TABLE gal_recent AS SELECT * FROM gal")
        c.execute("""INSERT INTO article_tags(article_id,source_type,category,crawled_at)
                     SELECT url,'gal','europe',crawled_at FROM gal WHERE crawled_at%5=0""")
        c.execute("""INSERT INTO gkg("V1DATE","V2SOURCECOMMONNAME")
                     SELECT crawled_at,domain FROM gal LIMIT 100""")
        c.execute("INSERT INTO fda_regulatory_events(event_id,event_date,event_type,firm_name) "
                  "VALUES ('synthetic',?,'recall','Test firm')", [int(now.strftime("%Y%m%d"))])
        for i in range(32):
            cid = f"c{i:015x}"
            rows = c.execute("SELECT url,title,crawled_at FROM gal ORDER BY crawled_at DESC "
                             "LIMIT 4 OFFSET ?", [4*i]).fetchall()
            members = [dict(url=url, title=title, crawled_at=stamp, domain="news.test")
                       for url, title, stamp in rows]
            c.execute("""INSERT INTO clusters(cluster_id,rep_url,title,size,first_seen,latest_seen,members_json)
                         VALUES (?,?,?,4,?,?,?)""",
                      [cid, rows[0][0], f"Port event {i}", rows[-1][2], rows[0][2], json.dumps(members)])
            c.executemany("INSERT INTO cluster_members(article_url,cluster_id,added_at) VALUES (?,?,?)",
                          [(url, cid, stamp) for url, _, stamp in rows])


def requests():
    for i in range(32):
        yield "event", f"/event/c{i:015x}"
        yield "topic", f"/api/articles?view=europe&hours=24&per_page={10+i}&en_only=1"
        yield "search", f"/api/articles?hours=24&order=date&rollup=0&q=number%20{i}&per_page=5"
    yield "global", "/api/articles?hours=24&per_page=25"
    yield "facets", "/api/gal_facets"
    yield "stats", "/api/stats"
    yield "fda", "/api/fda_events"


def exercise():
    from app import app

    app.config["TESTING"] = True

    def get(item):
        kind, path = item
        with app.test_client() as client:
            start = time.perf_counter()
            response = client.get(path)
            ms = (time.perf_counter() - start) * 1000
            if response.status_code != 200 or "X-Snapshot-Age" in response.headers:
                raise RuntimeError((path, response.status_code))
            if kind == "event":
                html = response.get_data(as_text=True)
                i = int(path.split("/c")[-1], 16)
                assert "Shipping bulletin" in html and "Saved coverage" not in html
                value = [f"https://news.test/{4*i+j}" for j in range(4)]
                assert all(f'href="{url}"' in html for url in value)
            else:
                data = response.get_json()
                if kind in ("topic", "search", "global"):
                    assert data["articles"] and data["total"] > 0
                    value = [data["total"], [(a["url"], a["title"], a.get("cluster_id"))
                                             for a in data["articles"]]]
                elif kind == "stats":
                    value = {k: v for k, v in data.items() if not k.endswith("_ago")}
                else:
                    assert data.get("events") if kind == "fda" else data.get("languages")
                    value = data
            return kind, ms, value

    if os.environ.get("GDELT_READER_ROOT"):
        with app.test_client() as client:
            start = time.perf_counter()
            home = client.get("/")
            ms = (time.perf_counter() - start) * 1000
            assert home.status_code == 200 and b'class="article"' in home.data
            assert b"Port event" in home.data or b"Port update number" in home.data
            print(f"cold homepage {ms:.1f} ms", file=sys.stderr)
    with ThreadPoolExecutor(max_workers=4) as pool:
        print(json.dumps(list(pool.map(get, requests()))))


def main(rows):
    from pipeline.reader_publication import current, publish

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        db = root / "gdelt.duckdb"
        dest = root / "reader"
        seed(db, rows)
        env = dict(os.environ, GDELT_DATA_DIR=tmp, GDELT_DISABLE_WORKERS="1")
        env.pop("GDELT_READER_ROOT", None)

        def run(name):
            cache = root / name
            cache.mkdir(exist_ok=True)
            env["GDELT_READER_STORE_DIR"] = str(cache)
            return json.loads(subprocess.check_output([sys.executable, __file__, "--exercise"],
                                                      env=env, timeout=180))

        baseline = run("baseline")
        start = time.monotonic()
        publish(db, dest)
        print("bootstrap seconds", round(time.monotonic()-start, 3), flush=True)
        old = current(dest)
        day = old["parts"]["gal"]["latest"] // 1000000
        start = time.monotonic()
        publish(db, dest, dirty_days=[day])
        new = current(dest)
        for table in ("gal", "gal_recent"):
            for key, part in old["parts"][table]["days"].items():
                reused = new["parts"][table]["days"][key]["file"] == part["file"]
                assert reused == (int(key) != day)
        print("refresh seconds", round(time.monotonic()-start, 3),
              "days per table", len(new["parts"]["gal"]["days"]), flush=True)
        env["GDELT_READER_ROOT"] = str(dest)
        hold = ("import duckdb,sys;c=duckdb.connect(sys.argv[1]);c.execute('BEGIN');"
                "c.execute('UPDATE gal_recent SET title=NULL');print('ready',flush=True);"
                "input();c.execute('ROLLBACK');c.close()")
        with subprocess.Popen([sys.executable, "-c", hold, str(db)], text=True,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as writer:
            try:
                assert writer.stdout.readline().strip() == "ready"
                result = run("isolated")
                assert writer.poll() is None
            finally:
                writer.communicate("\n", timeout=20)
        assert len(result) == len(baseline) == len(list(requests()))
        for (_, path), expected, actual in zip(requests(), baseline, result):
            if expected[2] != actual[2]:
                raise AssertionError(f"content mismatch: {path}")
        for kind in sorted({r[0] for r in result}):
            ms = sorted(r[1] for r in result if r[0] == kind)
            print(kind, len(ms), "p95 ms" if len(ms) > 1 else "ms", round(ms[math.ceil(.95*len(ms))-1], 1))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=100000)
    parser.add_argument("--exercise", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.exercise:
        if os.environ.get("GDELT_DISABLE_WORKERS") != "1" or not os.environ.get("GDELT_DATA_DIR"):
            parser.error("internal subprocess requires an isolated data directory")
        exercise()
    elif args.rows < 1000:
        parser.error("use at least 1000 rows")
    else:
        main(args.rows)
