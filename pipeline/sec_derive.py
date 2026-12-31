"""Derive the facts that let a page say something, from the facts SEC filed.

Runs after each ingest. Everything here is arithmetic over `snapshots` — growth
rates, margins, streaks, where profit actually came from, and where a company
sits against its own history and its industry.

This exists so the observations layer never has to compute anything at render
time and never has to invent anything: if a number is not in `derived`, no
sentence on the page is allowed to state it.

Build in connection-local TEMP tables and publish by transactional replacement.
This keeps batch commits private and preserves the live schema, including
migrated column order. Avoid persistent WAL sidecars because the dev snapshot
job copies sec.db as a single file. Budget scratch and rollback journal space.
Readers can still wait during the final bulk copy, and separate statements
can straddle publication. Ingest and derive must still run sequentially.

    python -m pipeline.sec_derive --data-dir <dir>
"""
from __future__ import annotations

import argparse
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline import sec_schema  # noqa: E402

log = logging.getLogger("sec_derive")

# A quarter is only comparable to the same quarter a year earlier; comparing Q4
# retail to Q2 retail is noise, not signal.
GROWTH_WINDOW = 8          # quarters considered for "fastest in N"
MIN_SECTOR_PEERS = 5       # below this a percentile is not worth stating
PREVIOUS_QUARTER = {"Q1": "Q4", "Q2": "Q1", "Q3": "Q2", "Q4": "Q3"}


def _pct_change(now, then):
    if now is None or then is None or then == 0:
        return None
    return (now - then) / abs(then)


def _percentile(sorted_vals: list[float], v: float) -> float | None:
    """Fraction of peers at or below v. Simple rank, no interpolation."""
    if not sorted_vals:
        return None
    below = sum(1 for x in sorted_vals if x <= v)
    return below / len(sorted_vals)


def _quantiles(vals: list[float]) -> tuple[float, float, float]:
    s = sorted(vals)
    def q(p):
        if not s:
            return None
        i = min(int(p * (len(s) - 1) + 0.5), len(s) - 1)
        return s[i]
    return q(0.25), q(0.50), q(0.75)


def compute_for_company(rows: list[dict]) -> list[dict]:
    """rows = that company's snapshots, newest first. Returns derived rows."""
    by_key = {(r["fp"], r["fy"]): r for r in rows}
    ordered = sorted(rows, key=lambda r: r["period_end"])   # oldest first
    out: list[dict] = []

    # Growth history, so "fastest in N quarters" can be answered.
    growth_hist: list[tuple[str, float]] = []
    for r in ordered:
        prior = by_key.get((r["fp"], (r["fy"] or 0) - 1))
        g = _pct_change(r.get("revenue"), prior.get("revenue") if prior else None)
        if g is not None:
            growth_hist.append((r["period_end"], g))

    for r in ordered:
        prior_y = by_key.get((r["fp"], (r["fy"] or 0) - 1))
        # FY can share Q4's end date. Only an adjacent fiscal quarter qualifies.
        prev_q = None
        if r["fp"] in PREVIOUS_QUARTER and r["fy"]:
            prev_fy = r["fy"] - 1 if r["fp"] == "Q1" else r["fy"]
            prev_q = by_key.get((PREVIOUS_QUARTER[r["fp"]], prev_fy))
            if prev_q and prev_q["period_end"] >= r["period_end"]:
                prev_q = None
        rev, ni, oi = r.get("revenue"), r.get("net_income"), r.get("operating_income")
        gp, cl, ca = r.get("gross_profit"), r.get("current_liabilities"), r.get("current_assets")

        d: dict = {"cik": r["cik"], "period_end": r["period_end"], "fp": r["fp"]}
        d["revenue_yoy"] = _pct_change(rev, prior_y.get("revenue") if prior_y else None)
        d["revenue_qoq"] = _pct_change(rev, prev_q.get("revenue") if prev_q else None)
        d["net_income_yoy"] = _pct_change(ni, prior_y.get("net_income") if prior_y else None)
        d["operating_income_yoy"] = _pct_change(
            oi, prior_y.get("operating_income") if prior_y else None)

        d["gross_margin"] = gp / rev if rev and gp is not None else None
        d["operating_margin"] = oi / rev if rev and oi is not None else None
        d["net_margin"] = ni / rev if rev and ni is not None else None

        # Margin moves are stated in percentage points, not percent-of-percent.
        if prior_y and rev and prior_y.get("revenue"):
            po = (prior_y.get("operating_income") / prior_y["revenue"]
                  if prior_y.get("operating_income") is not None else None)
            pn = (prior_y.get("net_income") / prior_y["revenue"]
                  if prior_y.get("net_income") is not None else None)
            d["operating_margin_yoy_pp"] = (
                (d["operating_margin"] - po) * 100 if None not in (d["operating_margin"], po) else None)
            d["net_margin_yoy_pp"] = (
                (d["net_margin"] - pn) * 100 if None not in (d["net_margin"], pn) else None)

        # Return on equity and assets. These are how a bank is actually judged -
        # revenue and gross profit are tagged by 24.8% and 0.2% of bank filings
        # respectively, while equity and assets are tagged by 98% and 94%.
        # NOTE: for a quarter this is the QUARTER'S return, not an annualised
        # one. It is deliberately not multiplied by four; the page says which
        # period it covers and silently annualising would overstate it.
        eq, at = r.get("stockholders_equity"), r.get("total_assets")
        if ni is not None and eq:
            d["return_on_equity"] = ni / eq
        if ni is not None and at:
            d["return_on_assets"] = ni / at

        # Cash flow, profitability & balance-sheet ratios (v1 API + Financials)
        fcf = r.get("free_cash_flow")
        prior_fcf = prior_y.get("free_cash_flow") if prior_y else None
        if fcf is not None and rev:
            d["fcf_margin"] = fcf / rev
        d["fcf_yoy"] = _pct_change(fcf, prior_fcf)
        da = r.get("depreciation_amortization")
        if oi is not None and da is not None:
            d["ebitda"] = oi + da
        ltd, std, cash = r.get("long_term_debt"), r.get("short_term_debt"), r.get("cash")
        if cash is not None and (ltd is not None or std is not None):
            d["net_debt"] = (ltd or 0.0) + (std or 0.0) - cash
        if ca is not None and cl:
            d["current_ratio"] = ca / cl
        tl = r.get("total_liabilities")
        if tl is not None and eq and eq > 0:
            d["debt_to_equity"] = tl / eq

        # Where profit actually came from. GOOGL Q2 FY2026: operating income
        # $40.77B but net income $112.19B, because $97.98B arrived from
        # non-operating gains. A table of totals hides exactly this.
        if ni is not None and oi is not None:
            d["nonop_income"] = ni - oi
            pretax = abs(oi) + abs(ni - oi)
            d["nonop_share_pretax"] = (ni - oi) / pretax if pretax else None

        # Where this quarter's growth ranks among the recent window.
        if d["revenue_yoy"] is not None:
            window = [g for pe, g in growth_hist if pe <= r["period_end"]][-GROWTH_WINDOW:]
            if len(window) >= 3:
                d["rev_growth_rank_n"] = len(window)
                d["rev_growth_is_best"] = int(d["revenue_yoy"] >= max(window))
                d["rev_growth_is_worst"] = int(d["revenue_yoy"] <= min(window))

        # Consecutive year-over-year revenue declines up to and including this one.
        streak = 0
        for pe, g in reversed([(pe, g) for pe, g in growth_hist if pe <= r["period_end"]]):
            if g < 0:
                streak += 1
            else:
                break
        d["decline_streak"] = streak

        out.append(d)
    return out


def _classify_filer(sic: str | None) -> str:
    try:
        code = int(sic)
    except (TypeError, ValueError):
        return "operating"
    if 6020 <= code <= 6199:
        return "bank"
    if 6200 <= code <= 6299:
        return "broker"
    if 6300 <= code <= 6411:
        return "insurer"
    if 6500 <= code <= 6599:
        return "reit"
    if 6722 <= code <= 6799:
        return "investment"
    return "operating"


def build_sector_stats(con) -> int:
    """Quartiles per (sic, period_end, metric), including ROE/ROA for financial filers."""
    con.execute("DELETE FROM sector_stats")
    rows = con.execute("""
        SELECT c.sic, s.period_end,
               d.gross_margin, d.operating_margin, d.net_margin,
               d.fcf_margin, d.revenue_yoy, d.return_on_equity, d.return_on_assets
        FROM derived d
        JOIN snapshots s ON s.cik=d.cik AND s.period_end=d.period_end AND s.fp=d.fp
        JOIN companies c ON c.cik = d.cik
        WHERE c.sic IS NOT NULL AND s.fp <> 'FY'
    """).fetchall()
    metric_names = (
        "gross_margin", "operating_margin", "net_margin",
        "fcf_margin", "revenue_yoy", "return_on_equity", "return_on_assets",
    )
    buckets: dict[tuple, dict[str, list]] = {}
    for row in rows:
        sic, pe = row[0], row[1]
        b = buckets.setdefault((sic, pe), {m: [] for m in metric_names})
        for idx, k in enumerate(metric_names, start=2):
            v = row[idx]
            # Guard against extreme outliers that would skew quartiles.
            if v is not None and -10 < v < 10:
                b[k].append(v)
    n = 0
    for (sic, pe), metrics in buckets.items():
        for metric, vals in metrics.items():
            if len(vals) < MIN_SECTOR_PEERS:
                continue
            p25, p50, p75 = _quantiles(vals)
            con.execute("INSERT OR REPLACE INTO sector_stats "
                        "(sic, period_end, metric, p25, p50, p75, n) VALUES (?,?,?,?,?,?,?)",
                        (sic, pe, metric, p25, p50, p75, len(vals)))
            n += 1
    con.commit()
    return n


def attach_sector_position(con) -> int:
    """Percentile of each company's key ratios within its SIC industry that period."""
    peers: dict[tuple, list[float]] = {}
    rows = con.execute("""
            SELECT d.cik, d.period_end, d.fp, c.sic,
                   d.gross_margin, d.net_margin, d.operating_margin,
                   d.return_on_equity, d.return_on_assets
            FROM derived d JOIN companies c ON c.cik=d.cik
            WHERE c.sic IS NOT NULL""").fetchall()
    cols = ("gm", "nm", "om", "roe", "roa")
    for row in rows:
        sic, pe = row[3], row[1]
        for idx, tag in enumerate(cols, start=4):
            v = row[idx]
            if v is not None and -10 < v < 10:
                peers.setdefault((sic, pe, tag), []).append(v)
    for k in peers:
        peers[k].sort()

    n = 0
    for row in rows:
        cik, pe, fp, sic, gm, nm, om, roe, roa = row
        vals = (gm, nm, om, roe, roa)
        pcts = []
        max_peers = 0
        for tag, v in zip(cols, vals):
            p_list = peers.get((sic, pe, tag), [])
            if v is not None and len(p_list) >= MIN_SECTOR_PEERS:
                pcts.append(_percentile(p_list, v))
                if len(p_list) > max_peers:
                    max_peers = len(p_list)
            else:
                pcts.append(None)
        if not any(p is not None for p in pcts):
            continue
        con.execute(
            "UPDATE derived SET sector_gross_margin_pct=?, sector_net_margin_pct=?, "
            "sector_operating_margin_pct=?, sector_roe_pct=?, sector_roa_pct=?, "
            "sector_peers=? WHERE cik=? AND period_end=? AND fp=?",
            (*pcts, max_peers, cik, pe, fp),
        )
        n += 1
    con.commit()
    return n


def build_latest_company_metrics(con) -> int:
    """Materialize one summary row per company (latest quarter + TTM + latest filing)."""
    con.execute("DELETE FROM latest_company_metrics")
    filings_map = {
        r[0]: (r[1], r[2], r[3])
        for r in con.execute("""
            WITH ranked AS (
                SELECT cik, filing_date, form, report_period,
                       row_number() OVER (PARTITION BY cik ORDER BY filing_date DESC, accession DESC) rn
                FROM filings WHERE form IN ('10-K', '10-Q', '20-F', '40-F')
            )
            SELECT cik, filing_date, form, report_period FROM ranked WHERE rn = 1
        """)
    }
    tickers_map = {
        r[0]: r[1]
        for r in con.execute("""
            SELECT cik, ticker FROM (
                SELECT cik, ticker, row_number() OVER (PARTITION BY cik ORDER BY is_primary DESC, ticker ASC) rn
                FROM tickers
            ) WHERE rn = 1
        """)
    }
    # Compute TTM sums from the latest 4 discrete quarters per company.
    ttm_map: dict[int, tuple[float | None, float | None, float | None]] = {}
    q_rows = con.execute("""
        WITH q AS (
            SELECT cik, revenue, net_income, free_cash_flow,
                   row_number() OVER (PARTITION BY cik ORDER BY period_end DESC) rn
            FROM snapshots WHERE fp <> 'FY'
        )
        SELECT cik,
               CASE WHEN count(revenue) = 4 THEN sum(revenue) END,
               CASE WHEN count(net_income) = 4 THEN sum(net_income) END,
               CASE WHEN count(free_cash_flow) = 4 THEN sum(free_cash_flow) END
        FROM q WHERE rn <= 4
        GROUP BY cik
    """).fetchall()
    for cik, t_rev, t_ni, t_fcf in q_rows:
        ttm_map[cik] = (t_rev, t_ni, t_fcf)

    latest_rows = con.execute("""
        WITH ranked AS (
            SELECT s.cik, s.period_end, s.fp, s.fy,
                   s.revenue, s.operating_income, s.net_income, s.free_cash_flow,
                   s.total_assets, s.total_liabilities, s.stockholders_equity,
                   row_number() OVER (
                       PARTITION BY s.cik
                       ORDER BY (s.fp = 'FY') ASC, s.period_end DESC
                   ) rn
            FROM snapshots s
        )
        SELECT r.cik, c.name, c.ticker, c.sic, c.sic_description, c.exchange,
               r.period_end, r.fp, r.fy,
               r.revenue, d.revenue_yoy, r.operating_income, r.net_income, d.net_income_yoy,
               r.free_cash_flow, d.gross_margin, d.operating_margin, d.net_margin, d.fcf_margin,
               r.total_assets, r.total_liabilities, r.stockholders_equity,
               d.return_on_equity, d.return_on_assets
        FROM ranked r
        JOIN companies c ON c.cik = r.cik
        LEFT JOIN derived d ON d.cik = r.cik AND d.period_end = r.period_end AND d.fp = r.fp
        WHERE r.rn = 1
    """).fetchall()

    batch = []
    for row in latest_rows:
        cik = row[0]
        f_date, f_form, f_rep = filings_map.get(cik, (None, None, None))
        t_rev, t_ni, t_fcf = ttm_map.get(cik, (None, None, None))
        ticker = tickers_map.get(cik) or row[2]
        batch.append((
            cik, ticker, row[1], row[3], row[4], row[5], _classify_filer(row[3]),
            f_date, f_form, f_rep,
            row[6], row[7], row[8],
            row[9], row[10], row[11], row[12], row[13], row[14],
            row[15], row[16], row[17], row[18],
            row[19], row[20], row[21], row[22], row[23],
            t_rev, t_ni, t_fcf,
        ))
    con.executemany(
        """
        INSERT OR REPLACE INTO latest_company_metrics (
            cik, ticker, name, sic, sic_description, exchange, filer_class,
            latest_filing_date, latest_form, latest_report_period,
            period_end, fp, fy,
            revenue, revenue_yoy, operating_income, net_income, net_income_yoy,
            free_cash_flow, gross_margin, operating_margin, net_margin, fcf_margin,
            total_assets, total_liabilities, stockholders_equity,
            return_on_equity, return_on_assets,
            ttm_revenue, ttm_net_income, ttm_fcf
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        batch,
    )
    con.commit()
    return len(batch)


def rebuild_fts(con) -> int:
    """Search index over names + tickers. Rebuilt wholesale: bulk ingest would
    otherwise fire per-row triggers 289k times."""
    con.execute("DELETE FROM companies_fts")
    con.execute("""
        INSERT INTO companies_fts (name, ticker, cik)
        SELECT c.name, COALESCE((SELECT group_concat(t.ticker, ' ') FROM tickers t
                                 WHERE t.cik = c.cik), c.ticker), c.cik
        FROM companies c WHERE c.name IS NOT NULL
    """)
    return con.execute("SELECT count(*) FROM companies_fts").fetchone()[0]


def _setup_logging(data_dir: Path) -> None:
    """Log to the same file the ingest uses. The two stages run strictly in
    sequence, so a single appender is ever open, and keeping one file means the
    daily run reads as one story."""
    log_dir = data_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.FileHandler(log_dir / "sec_ingest.log", encoding="utf-8"),
                  logging.StreamHandler(sys.stdout)],
        force=True,
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default=str(Path(__file__).resolve().parent.parent / "data"))
    args = ap.parse_args()
    data_dir = Path(args.data_dir)
    _setup_logging(data_dir)

    con = sec_schema.connect(data_dir)
    sec_schema.create(con)
    con.row_factory = __import__("sqlite3").Row

    t0 = time.time()
    ciks: list = []
    written = 0
    try:
        ciks = [r[0] for r in con.execute("SELECT DISTINCT cik FROM snapshots")]
        log.info("deriving for %d companies", len(ciks))
        # SQLite resolves unqualified names to TEMP first. The existing
        # derivation and sector queries therefore operate only on this build.
        con.execute("CREATE TEMP TABLE derived AS SELECT * FROM main.derived WHERE 0")
        con.execute("CREATE UNIQUE INDEX temp.by_period ON derived(cik, period_end, fp)")
        con.execute("CREATE TEMP TABLE sector_stats AS SELECT * FROM main.sector_stats WHERE 0")
        con.execute("CREATE TEMP TABLE latest_company_metrics AS SELECT * FROM main.latest_company_metrics WHERE 0")
        for i, cik in enumerate(ciks, 1):
            rows = [dict(r) for r in con.execute(
                "SELECT * FROM snapshots WHERE cik=? ORDER BY period_end DESC", (cik,))]
            for d in compute_for_company(rows):
                cols = [k for k in d if d[k] is not None]
                con.execute(f"INSERT OR REPLACE INTO derived ({','.join(cols)}) "
                            f"VALUES ({','.join('?' * len(cols))})", [d[k] for k in cols])
                written += 1
            if i % 2000 == 0:
                con.commit()
                log.info("  %d/%d companies", i, len(ciks))
        con.commit()
        log.info("derived rows: %d", written)

        log.info("sector stats: %d", build_sector_stats(con))
        log.info("sector positions: %d", attach_sector_position(con))
        log.info("latest company metrics: %d", build_latest_company_metrics(con))
        # Swap all derived tables in one transaction. Never commit inside rebuild_fts.
        con.execute("BEGIN IMMEDIATE")
        for table in ("derived", "sector_stats", "latest_company_metrics"):
            con.execute(f"DELETE FROM main.{table}")
            con.execute(f"INSERT INTO main.{table} SELECT * FROM temp.{table}")
        log.info("fts rows: %d", rebuild_fts(con))
        sec_schema.set_meta(con, "derived_at",
                            datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S"))
        con.commit()
        note = "ok"
    except Exception as e:
        con.rollback()
        note = f"error: {e}"
        log.exception("derive failed")

    # The ingest writes its own row; without this one a derive that never ran -
    # or never finished - looked identical to a healthy day. That is exactly how
    # the -m invocation failed unnoticed.
    elapsed = time.time() - t0
    con.execute("INSERT INTO ingest_log (ts, mode, ciks_touched, rows_written, "
                "elapsed_s, note) VALUES (?,?,?,?,?,?)",
                (datetime.now(timezone.utc).isoformat(timespec="seconds"), "derive",
                 len(ciks), written, round(elapsed, 1), note))
    con.commit()
    con.close()

    log.info("derive: %d companies, %d rows in %.1fs (%s)", len(ciks), written, elapsed, note)
    return 0 if note == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
