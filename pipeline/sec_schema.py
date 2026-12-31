"""SQLite store for SEC company financials.

SQLite rather than DuckDB deliberately: this is a small key-lookup table read on
every page render, sitting beside users.db, and DuckDB is single-writer - the
dashboard already contends for it. ~10.4k filers x ~24 periods is ~250k rows.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from pipeline.sec_normalize import CONCEPT_CHAINS

DB_NAME = "sec.db"

# Metric columns are generated from the concept map so the schema cannot drift
# away from what the normalizer actually produces.
METRIC_COLUMNS = sorted(CONCEPT_CHAINS)


def db_path(data_dir: Path) -> Path:
    return Path(data_dir) / DB_NAME


def connect(data_dir: Path, read_only: bool = False) -> sqlite3.Connection:
    p = db_path(data_dir)
    if read_only:
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    else:
        con = sqlite3.connect(p)
    con.row_factory = sqlite3.Row
    return con


def create(con: sqlite3.Connection) -> None:
    cols = ",\n            ".join(f"{m} REAL" for m in METRIC_COLUMNS)
    con.executescript(f"""
        CREATE TABLE IF NOT EXISTS companies (
            cik        INTEGER PRIMARY KEY,
            ticker     TEXT,
            name       TEXT,
            updated_at TEXT
        );
        CREATE INDEX IF NOT EXISTS ix_companies_ticker ON companies(ticker);

        CREATE TABLE IF NOT EXISTS snapshots (
            cik           INTEGER NOT NULL,
            period_end    TEXT    NOT NULL,
            fp            TEXT    NOT NULL,
            fy            INTEGER,
            form          TEXT,
            duration_days INTEGER,
            {cols},
            PRIMARY KEY (cik, period_end, fp)
        );
        CREATE INDEX IF NOT EXISTS ix_snapshots_cik_end
            ON snapshots(cik, period_end DESC);

        CREATE TABLE IF NOT EXISTS filings (
            cik INTEGER NOT NULL, accession TEXT NOT NULL, form TEXT NOT NULL,
            filing_date TEXT, report_period TEXT, primary_document TEXT,
            filing_url TEXT NOT NULL, fetched_at TEXT NOT NULL,
            PRIMARY KEY (cik, accession)
        );
        CREATE INDEX IF NOT EXISTS ix_filings_date ON filings(filing_date DESC);

        CREATE TABLE IF NOT EXISTS company_context (
            cik INTEGER PRIMARY KEY, business_extract TEXT,
            business_accession TEXT, business_url TEXT, updated_at TEXT NOT NULL
        );

        -- Every run writes a row. A pipeline that silently stops is the failure
        -- mode this system keeps hitting (Ollama, 11 days); make it queryable.
        CREATE TABLE IF NOT EXISTS ingest_log (
            ts            TEXT,
            mode          TEXT,
            ciks_touched  INTEGER,
            rows_written  INTEGER,
            elapsed_s     REAL,
            note          TEXT
        );

        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            val TEXT
        );

        -- One CIK files under several tickers (GOOGL/GOOG, BRK-A/BRK-B). Keeping
        -- only one meant half of a company's share classes resolved to nothing.
        CREATE TABLE IF NOT EXISTS tickers (
            ticker     TEXT NOT NULL,
            cik        INTEGER NOT NULL,
            is_primary INTEGER DEFAULT 0,
            exchange   TEXT,
            PRIMARY KEY (ticker, cik)
        );
        CREATE INDEX IF NOT EXISTS ix_tickers_cik ON tickers(cik);

        -- Everything a sentence on the page can be built from. Computed, never
        -- generated: if a number is not in here, no observation may state it.
        CREATE TABLE IF NOT EXISTS derived (
            cik INTEGER NOT NULL, period_end TEXT NOT NULL, fp TEXT NOT NULL,
            revenue_yoy REAL, revenue_qoq REAL,
            net_income_yoy REAL, operating_income_yoy REAL,
            gross_margin REAL, operating_margin REAL, net_margin REAL,
            operating_margin_yoy_pp REAL, net_margin_yoy_pp REAL,
            nonop_income REAL, nonop_share_pretax REAL,
            rev_growth_rank_n INTEGER, rev_growth_is_best INTEGER,
            rev_growth_is_worst INTEGER, decline_streak INTEGER,
            return_on_equity REAL, return_on_assets REAL,
            fcf_margin REAL, fcf_yoy REAL, ebitda REAL,
            net_debt REAL, current_ratio REAL, debt_to_equity REAL,
            sector_gross_margin_pct REAL, sector_net_margin_pct REAL,
            sector_operating_margin_pct REAL, sector_roe_pct REAL, sector_roa_pct REAL,
            sector_peers INTEGER,
            PRIMARY KEY (cik, period_end, fp)
        );

        CREATE TABLE IF NOT EXISTS sector_stats (
            sic TEXT NOT NULL, period_end TEXT NOT NULL, metric TEXT NOT NULL,
            p25 REAL, p50 REAL, p75 REAL, n INTEGER,
            PRIMARY KEY (sic, period_end, metric)
        );

        -- Per-metric XBRL provenance and point-in-time filing history (#108).
        -- Allows API consumers to audit any figure back to its accession/tag
        -- and reconstruct point-in-time (as_of) or restatement diffs.
        CREATE TABLE IF NOT EXISTS fact_ledger (
            cik           INTEGER NOT NULL,
            period_end    TEXT    NOT NULL,
            fp            TEXT    NOT NULL,
            fy            INTEGER NOT NULL,
            metric        TEXT    NOT NULL,
            filed_date    TEXT    NOT NULL,
            accession     TEXT    NOT NULL,
            form          TEXT    NOT NULL,
            taxonomy      TEXT    NOT NULL,
            concept       TEXT    NOT NULL,
            unit          TEXT    NOT NULL,
            duration_days INTEGER,
            method        TEXT    NOT NULL,
            value         REAL    NOT NULL,
            is_latest     INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (cik, period_end, fp, metric, filed_date, accession)
        );
        CREATE INDEX IF NOT EXISTS ix_fact_ledger_latest
            ON fact_ledger (cik, period_end DESC, fp) WHERE is_latest = 1;
        CREATE INDEX IF NOT EXISTS ix_fact_ledger_pit
            ON fact_ledger (cik, filed_date, period_end);

        -- Precomputed one-row-per-company summary rebuilt atomically by sec_derive.
        -- Powers fast /v1/sec/screener queries and eliminates window scans on /sec-analysis.
        CREATE TABLE IF NOT EXISTS latest_company_metrics (
            cik                  INTEGER PRIMARY KEY,
            ticker               TEXT,
            name                 TEXT,
            sic                  TEXT,
            sic_description      TEXT,
            exchange             TEXT,
            filer_class          TEXT,
            latest_filing_date   TEXT,
            latest_form          TEXT,
            latest_report_period TEXT,
            period_end           TEXT,
            fp                   TEXT,
            fy                   INTEGER,
            revenue              REAL,
            revenue_yoy          REAL,
            operating_income     REAL,
            net_income           REAL,
            net_income_yoy       REAL,
            free_cash_flow       REAL,
            gross_margin         REAL,
            operating_margin     REAL,
            net_margin           REAL,
            fcf_margin           REAL,
            total_assets         REAL,
            total_liabilities    REAL,
            stockholders_equity  REAL,
            return_on_equity     REAL,
            return_on_assets     REAL,
            ttm_revenue          REAL,
            ttm_net_income       REAL,
            ttm_fcf              REAL
        );
        CREATE INDEX IF NOT EXISTS ix_lcm_filer_rev
            ON latest_company_metrics (filer_class, revenue DESC);
        CREATE INDEX IF NOT EXISTS ix_lcm_sic
            ON latest_company_metrics (sic);
        CREATE INDEX IF NOT EXISTS ix_lcm_filing_date
            ON latest_company_metrics (latest_filing_date DESC);
    """)

    # Columns added after the first release; ALTER is the migration path since
    # the table already exists in production with ~16k filers / ~288k rows.
    have_s = {r[1] for r in con.execute("PRAGMA table_info(snapshots)")}
    for col in METRIC_COLUMNS:
        if col not in have_s:
            con.execute(f"ALTER TABLE snapshots ADD COLUMN {col} REAL")

    have_d = {r[1] for r in con.execute("PRAGMA table_info(derived)")}
    for col in (
        "return_on_equity", "return_on_assets",
        "fcf_margin", "fcf_yoy", "ebitda", "net_debt",
        "current_ratio", "debt_to_equity",
        "sector_operating_margin_pct", "sector_roe_pct", "sector_roa_pct",
    ):
        if col not in have_d:
            con.execute(f"ALTER TABLE derived ADD COLUMN {col} REAL")

    have = {r[1] for r in con.execute("PRAGMA table_info(companies)")}
    for col, decl in (("sic", "TEXT"), ("sic_description", "TEXT"),
                      ("exchange", "TEXT"), ("fiscal_year_end", "TEXT")):
        if col not in have:
            con.execute(f"ALTER TABLE companies ADD COLUMN {col} {decl}")
    con.execute("CREATE INDEX IF NOT EXISTS ix_companies_sic ON companies(sic)")

    # FTS5 over company names so "alphabet" and a typo both find something. Kept
    # as a plain table rebuilt by sec_derive rather than trigger-synced: the
    # ingest writes in bulk and triggers would fire 289k times.
    con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS companies_fts "
                "USING fts5(name, ticker, cik UNINDEXED, tokenize='porter unicode61')")
    con.commit()


def upsert_company(con: sqlite3.Connection, cik: int, ticker: str | None,
                   name: str | None, ts: str) -> None:
    # COALESCE so a companyfacts-only refresh never wipes SIC/exchange that the
    # submissions pass supplied.
    con.execute(
        "INSERT INTO companies (cik, ticker, name, updated_at) VALUES (?,?,?,?) "
        "ON CONFLICT(cik) DO UPDATE SET "
        "  ticker=COALESCE(excluded.ticker, companies.ticker), "
        "  name=COALESCE(excluded.name, companies.name), "
        "  updated_at=excluded.updated_at",
        (cik, ticker, name, ts),
    )


def upsert_profile(con: sqlite3.Connection, cik: int, name: str | None,
                   sic: str | None, sic_desc: str | None, exchange: str | None,
                   fye: str | None, tickers: list[str], ts: str) -> None:
    """Company profile from SEC submissions: industry, exchange, all tickers."""
    con.execute(
        "INSERT INTO companies (cik, ticker, name, sic, sic_description, exchange, "
        "  fiscal_year_end, updated_at) VALUES (?,?,?,?,?,?,?,?) "
        "ON CONFLICT(cik) DO UPDATE SET "
        "  ticker=COALESCE(excluded.ticker, companies.ticker), "
        "  name=COALESCE(excluded.name, companies.name), sic=excluded.sic, "
        "  sic_description=excluded.sic_description, exchange=excluded.exchange, "
        "  fiscal_year_end=excluded.fiscal_year_end, updated_at=excluded.updated_at",
        (cik, (tickers[0] if tickers else None), name, sic, sic_desc, exchange, fye, ts),
    )
    for i, t in enumerate(tickers):
        con.execute("INSERT OR REPLACE INTO tickers (ticker, cik, is_primary, exchange) "
                    "VALUES (?,?,?,?)", (t.upper(), cik, 1 if i == 0 else 0, exchange))


def upsert_snapshots(con: sqlite3.Connection, cik: int, rows: list[dict]) -> int:
    if not rows:
        return 0
    fixed = ["cik", "period_end", "fp", "fy", "form", "duration_days"]
    cols = fixed + METRIC_COLUMNS
    ph = ",".join("?" * len(cols))
    updates = ",".join(f"{c}=excluded.{c}" for c in cols if c not in ("cik", "period_end", "fp"))
    sql = (f"INSERT INTO snapshots ({','.join(cols)}) VALUES ({ph}) "
           f"ON CONFLICT(cik, period_end, fp) DO UPDATE SET {updates}")
    con.executemany(sql, [
        [cik, r["period_end"], r["fp"], r.get("fy"), r.get("form"), r.get("duration_days")]
        + [r.get(m) for m in METRIC_COLUMNS]
        for r in rows
    ])
    return len(rows)


def replace_snapshots(con: sqlite3.Connection, cik: int, rows: list[dict]) -> int:
    """Atomically replace a company's stored snapshots so stale mislabeled periods cannot linger."""
    if not rows:
        return 0
    con.execute("DELETE FROM snapshots WHERE cik = ?", (cik,))
    return upsert_snapshots(con, cik, rows)


def replace_fact_ledger(con: sqlite3.Connection, cik: int, rows: list[dict]) -> int:
    """Replace a company's provenance ledger rows for its stored periods."""
    con.execute("DELETE FROM fact_ledger WHERE cik = ?", (cik,))
    if not rows:
        return 0
    con.executemany(
        """
        INSERT OR REPLACE INTO fact_ledger (
            cik, period_end, fp, fy, metric, filed_date, accession, form,
            taxonomy, concept, unit, duration_days, method, value, is_latest
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        [
            (
                cik, r["period_end"], r["fp"], r["fy"], r["metric"],
                r["filed_date"], r["accession"], r["form"], r["taxonomy"],
                r["concept"], r["unit"], r["duration_days"], r["method"],
                r["value"], r["is_latest"],
            )
            for r in rows
        ],
    )
    return len(rows)


def upsert_filings(con: sqlite3.Connection, rows: list[dict], ts: str) -> None:
    con.executemany(
        "INSERT INTO filings (cik,accession,form,filing_date,report_period,primary_document,filing_url,fetched_at) "
        "VALUES (:cik,:accession,:form,:filing_date,:report_period,:primary_document,:filing_url,:fetched_at) "
        "ON CONFLICT(cik,accession) DO UPDATE SET form=excluded.form, filing_date=excluded.filing_date, "
        "report_period=excluded.report_period, primary_document=excluded.primary_document, filing_url=excluded.filing_url, fetched_at=excluded.fetched_at",
        [{**row, "fetched_at": ts} for row in rows],
    )


def upsert_context(con: sqlite3.Connection, cik: int, extract: str, accession: str,
                   source_url: str, ts: str) -> None:
    con.execute("INSERT INTO company_context (cik,business_extract,business_accession,business_url,updated_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(cik) DO UPDATE SET business_extract=excluded.business_extract, business_accession=excluded.business_accession, business_url=excluded.business_url, updated_at=excluded.updated_at",
                (cik, extract, accession, source_url, ts))


def set_meta(con: sqlite3.Connection, key: str, val: str) -> None:
    con.execute("INSERT INTO meta (key, val) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET val=excluded.val", (key, val))


def get_meta(con: sqlite3.Connection, key: str) -> str | None:
    row = con.execute("SELECT val FROM meta WHERE key = ?", (key,)).fetchone()
    return row["val"] if row else None
