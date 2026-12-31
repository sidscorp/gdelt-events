"""Offline tests for SEC Data API v1 (#108): Phase 1 schema/pipeline + Phase 2 /v1/sec/* routes."""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest
from flask import Flask

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT))

from pipeline import sec_derive, sec_normalize, sec_schema  # noqa: E402
import sec_api_auth  # noqa: E402
from routes import api_sec_v1, sec_analysis  # noqa: E402
import serve as dash_serve  # noqa: E402


# ── Helpers for synthetic SEC EDGAR companyfacts ─────────────────────────────

def _fact_entry(val, end, *, start=None, filed="2026-02-01", accn="0000000001-26-000001",
                form="10-Q", fp="Q1", fy=2026):
    item = {"val": val, "end": end, "filed": filed, "accn": accn, "form": form, "fp": fp, "fy": fy}
    if start is not None:
        item["start"] = start
    return item


def _make_operating_companyfacts(rev_q4_initial=100_000_000, rev_q4_restated=108_000_000):
    """4 quarters + 1 annual period, with a restatement on Q3 2025 revenue and FCF inputs."""
    rev_units = [
        # 4 discrete quarters in FY2025 + Q1 2026
        _fact_entry(80_000_000, "2025-03-31", start="2025-01-01", filed="2025-05-01", accn="0001-25-01", form="10-Q", fp="Q1", fy=2025),
        _fact_entry(85_000_000, "2025-06-30", start="2025-04-01", filed="2025-08-01", accn="0001-25-02", form="10-Q", fp="Q2", fy=2025),
        # Initial Q3 2025 revenue later restated in 10-K/A
        _fact_entry(rev_q4_initial, "2025-09-30", start="2025-07-01", filed="2025-11-01", accn="0001-25-03", form="10-Q", fp="Q3", fy=2025),
        _fact_entry(rev_q4_restated, "2025-09-30", start="2025-07-01", filed="2026-02-20", accn="0001-26-04", form="10-K/A", fp="Q3", fy=2025),
        _fact_entry(95_000_000, "2025-12-31", start="2025-10-01", filed="2026-02-15", accn="0001-26-01", form="10-K", fp="Q4", fy=2025),
        _fact_entry(368_000_000, "2025-12-31", start="2025-01-01", filed="2026-02-15", accn="0001-26-01", form="10-K", fp="FY", fy=2025),
        # Prior year Q4 2024 for YoY growth
        _fact_entry(80_000_000, "2024-12-31", start="2024-10-01", filed="2025-02-15", accn="0001-25-00", form="10-K", fp="Q4", fy=2024),
        _fact_entry(310_000_000, "2024-12-31", start="2024-01-01", filed="2025-02-15", accn="0001-25-00", form="10-K", fp="FY", fy=2024),
    ]
    def _q_series(q_vals, fy25, q4_24, fy24):
        return [
            _fact_entry(q_vals[0], "2025-03-31", start="2025-01-01", filed="2025-05-01", accn="0001-25-01", form="10-Q", fp="Q1", fy=2025),
            _fact_entry(q_vals[1], "2025-06-30", start="2025-04-01", filed="2025-08-01", accn="0001-25-02", form="10-Q", fp="Q2", fy=2025),
            _fact_entry(q_vals[2], "2025-09-30", start="2025-07-01", filed="2025-11-01", accn="0001-25-03", form="10-Q", fp="Q3", fy=2025),
            _fact_entry(q_vals[3], "2025-12-31", start="2025-10-01", filed="2026-02-15", accn="0001-26-01", form="10-K", fp="Q4", fy=2025),
            _fact_entry(fy25, "2025-12-31", start="2025-01-01", filed="2026-02-15", accn="0001-26-01", form="10-K", fp="FY", fy=2025),
            _fact_entry(q4_24, "2024-12-31", start="2024-10-01", filed="2025-02-15", accn="0001-25-00", form="10-K", fp="Q4", fy=2024),
            _fact_entry(fy24, "2024-12-31", start="2024-01-01", filed="2025-02-15", accn="0001-25-00", form="10-K", fp="FY", fy=2024),
        ]
    def _inst_series(vals):
        dates = [("2025-03-31", "2025-05-01", "Q1", 2025), ("2025-06-30", "2025-08-01", "Q2", 2025),
                 ("2025-09-30", "2025-11-01", "Q3", 2025), ("2025-12-31", "2026-02-15", "FY", 2025)]
        return [_fact_entry(v, end, filed=fl, accn=f"0001-{fy}-{fp}", form="10-K" if fp == "FY" else "10-Q", fp=fp, fy=fy)
                for v, (end, fl, fp, fy) in zip(vals, dates)]

    return {
        "facts": {
            "us-gaap": {
                "Revenues": {"units": {"USD": rev_units}},
                "CostOfRevenue": {"units": {"USD": _q_series([30_000_000, 32_000_000, 40_000_000, 35_000_000], 137_000_000, 31_000_000, 120_000_000)}},
                "OperatingIncomeLoss": {"units": {"USD": _q_series([20_000_000, 22_000_000, 28_000_000, 26_000_000], 96_000_000, 20_000_000, 75_000_000)}},
                "NetIncomeLoss": {"units": {"USD": _q_series([16_000_000, 18_000_000, 22_000_000, 20_000_000], 76_000_000, 15_000_000, 60_000_000)}},
                "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": _q_series([22_000_000, 24_000_000, 30_000_000, 28_000_000], 104_000_000, 20_000_000, 80_000_000)}},
                "PaymentsToAcquirePropertyPlantAndEquipment": {"units": {"USD": _q_series([4_000_000, 5_000_000, 6_000_000, 5_000_000], 20_000_000, 4_000_000, 16_000_000)}},
                "DepreciationDepletionAndAmortization": {"units": {"USD": _q_series([3_000_000, 3_000_000, 3_000_000, 3_000_000], 12_000_000, 2_500_000, 10_000_000)}},
                "Assets": {"units": {"USD": _inst_series([480_000_000, 490_000_000, 500_000_000, 520_000_000])}},
                "Liabilities": {"units": {"USD": _inst_series([180_000_000, 185_000_000, 190_000_000, 200_000_000])}},
                "StockholdersEquity": {"units": {"USD": _inst_series([300_000_000, 305_000_000, 310_000_000, 320_000_000])}},
                "AssetsCurrent": {"units": {"USD": _inst_series([190_000_000, 195_000_000, 200_000_000, 210_000_000])}},
                "LiabilitiesCurrent": {"units": {"USD": _inst_series([70_000_000, 72_000_000, 75_000_000, 70_000_000])}},
                "CashAndCashEquivalentsAtCarryingValue": {"units": {"USD": _inst_series([90_000_000, 95_000_000, 100_000_000, 110_000_000])}},
                "LongTermDebtNoncurrent": {"units": {"USD": _inst_series([80_000_000, 80_000_000, 80_000_000, 80_000_000])}},
                "AccountsReceivableNetCurrent": {"units": {"USD": _inst_series([35_000_000, 36_000_000, 38_000_000, 40_000_000])}},
                "InventoryNet": {"units": {"USD": _inst_series([18_000_000, 19_000_000, 20_000_000, 21_000_000])}},
                "ContractWithCustomerLiabilityCurrent": {"units": {"USD": _inst_series([12_000_000, 13_000_000, 14_000_000, 15_000_000])}},
            },
        }
    }


def _make_ifrs_companyfacts():
    """Synthetic 20-F foreign filer using ifrs-full tags."""
    return {
        "facts": {
            "ifrs-full": {
                "Revenue": {"units": {"USD": [
                    _fact_entry(500_000_000, "2025-12-31", start="2025-01-01", filed="2026-03-10", accn="0009-26-01", form="20-F", fp="FY", fy=2025),
                ]}},
                "ProfitLoss": {"units": {"USD": [
                    _fact_entry(90_000_000, "2025-12-31", start="2025-01-01", filed="2026-03-10", accn="0009-26-01", form="20-F", fp="FY", fy=2025),
                ]}},
                "CashFlowsFromUsedInOperatingActivities": {"units": {"USD": [
                    _fact_entry(120_000_000, "2025-12-31", start="2025-01-01", filed="2026-03-10", accn="0009-26-01", form="20-F", fp="FY", fy=2025),
                ]}},
                "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities": {"units": {"USD": [
                    _fact_entry(30_000_000, "2025-12-31", start="2025-01-01", filed="2026-03-10", accn="0009-26-01", form="20-F", fp="FY", fy=2025),
                ]}},
                "Assets": {"units": {"USD": [
                    _fact_entry(900_000_000, "2025-12-31", filed="2026-03-10", accn="0009-26-01", form="20-F", fp="FY", fy=2025),
                ]}},
                "Equity": {"units": {"USD": [
                    _fact_entry(450_000_000, "2025-12-31", filed="2026-03-10", accn="0009-26-01", form="20-F", fp="FY", fy=2025),
                ]}},
            }
        }
    }


# ── Phase 1 tests: Normalization, IFRS, fact_ledger, schema migration, derive ─

def test_phase1_fcf_working_capital_and_ledger_restatement():
    snaps, ledger = sec_normalize.build_snapshots_with_ledger(_make_operating_companyfacts(), limit=60)
    by_key = {(s["period_end"], s["fp"]): s for s in snaps}

    q3 = by_key[("2025-09-30", "Q3")]
    # Latest filing wins on snapshot (restated 108M vs initial 100M)
    assert q3["revenue"] == 108_000_000
    # Computed free cash flow = OCF (30M) - abs(capex 6M) = 24M
    assert q3["capex"] == 6_000_000
    assert q3["free_cash_flow"] == 24_000_000
    # Computed gross profit = 108M - 40M = 68M
    assert q3["gross_profit"] == 68_000_000
    # New working-capital instant metrics captured
    assert q3["accounts_receivable"] == 38_000_000
    assert q3["inventory"] == 20_000_000
    assert q3["deferred_revenue"] == 14_000_000

    # Fact ledger records BOTH the initial 100M and restated 108M revenue facts
    rev_q3_rows = [r for r in ledger if r["period_end"] == "2025-09-30" and r["fp"] == "Q3" and r["metric"] == "revenue"]
    assert len(rev_q3_rows) == 2
    by_filed = {r["filed_date"]: r for r in rev_q3_rows}
    assert by_filed["2025-11-01"]["value"] == 100_000_000
    assert by_filed["2025-11-01"]["is_latest"] == 0
    assert by_filed["2026-02-20"]["value"] == 108_000_000
    assert by_filed["2026-02-20"]["is_latest"] == 1
    assert by_filed["2026-02-20"]["taxonomy"] == "us-gaap"

    # Computed FCF also appears in fact_ledger with method='computed'
    fcf_q3 = [r for r in ledger if r["period_end"] == "2025-09-30" and r["fp"] == "Q3" and r["metric"] == "free_cash_flow"]
    assert len(fcf_q3) == 1
    assert fcf_q3[0]["method"] == "computed"
    assert fcf_q3[0]["value"] == 24_000_000


def test_phase1_ifrs_fallback_normalization():
    snaps, ledger = sec_normalize.build_snapshots_with_ledger(_make_ifrs_companyfacts(), limit=60)
    assert len(snaps) == 1
    fy = snaps[0]
    assert fy["fp"] == "FY"
    assert fy["revenue"] == 500_000_000
    assert fy["net_income"] == 90_000_000
    assert fy["operating_cash_flow"] == 120_000_000
    assert fy["capex"] == 30_000_000
    assert fy["free_cash_flow"] == 90_000_000
    assert fy["total_assets"] == 900_000_000
    assert fy["stockholders_equity"] == 450_000_000

    rev_led = [r for r in ledger if r["metric"] == "revenue"]
    assert rev_led[0]["taxonomy"] == "ifrs-full"
    assert rev_led[0]["concept"] == "Revenue"


def test_phase1_schema_migrates_legacy_db(tmp_path):
    """Older sec.db missing Phase 1 columns gets auto-migrated cleanly by sec_schema.create()."""
    db = sec_schema.db_path(tmp_path)
    con = sqlite3.connect(str(db))
    con.executescript("""
        CREATE TABLE snapshots (cik INTEGER, period_end TEXT, fp TEXT, fy INTEGER, revenue REAL, PRIMARY KEY (cik, period_end, fp));
        CREATE TABLE derived (cik INTEGER, period_end TEXT, fp TEXT, gross_margin REAL, PRIMARY KEY (cik, period_end, fp));
    """)
    con.commit()
    con.close()

    con2 = sec_schema.connect(tmp_path)
    sec_schema.create(con2)
    snap_cols = {r[1] for r in con2.execute("PRAGMA table_info(snapshots)")}
    der_cols = {r[1] for r in con2.execute("PRAGMA table_info(derived)")}
    tables = {r[0] for r in con2.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    con2.close()

    assert {"capex", "free_cash_flow", "net_interest_income", "deposits", "goodwill"}.issubset(snap_cols)
    assert {"fcf_margin", "fcf_yoy", "ebitda", "net_debt", "current_ratio", "debt_to_equity", "sector_operating_margin_pct"}.issubset(der_cols)
    assert {"fact_ledger", "latest_company_metrics"}.issubset(tables)


# ── Fixture building a realistic multi-company sec.db via real sec_derive ────

def _build_api_fixture(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    """Create sec.db (with operating companies + 5 banks for peer stats) and sec_api_accounts.db."""
    data_dir = tmp_path / "sec_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    con = sec_schema.connect(data_dir)
    sec_schema.create(con)

    # 1) Primary operating company: ACME (CIK 1001, SIC 3571) with 4 quarters + FY + restatement
    sec_schema.upsert_profile(con, 1001, "Acme Corp", "3571", "Electronic Computers", "NASDAQ", "1231", ["ACME"], "2026-12-31")
    snaps, ledger = sec_normalize.build_snapshots_with_ledger(_make_operating_companyfacts(), limit=60)
    sec_schema.replace_snapshots(con, 1001, snaps)
    sec_schema.replace_fact_ledger(con, 1001, ledger)
    sec_schema.upsert_filings(con, [
        dict(cik=1001, accession="0001-26-04", form="10-K/A", filing_date="2026-02-20",
             report_period="2025-09-30", primary_document="acme-a.htm", filing_url="https://www.sec.gov/1001/a"),
        dict(cik=1001, accession="0001-26-01", form="10-K", filing_date="2026-02-15",
             report_period="2025-12-31", primary_document="acme-k.htm", filing_url="https://www.sec.gov/1001/k"),
    ], "2026-12-31")
    con.execute(
        "INSERT INTO company_context (cik, business_extract, business_url, updated_at) "
        "VALUES (1001, 'Acme builds industrial sensors.', 'https://www.sec.gov/1001/k', '2026-12-31')"
    )

    # 2) Add 5 peer operating companies in SIC 3571 so sector_stats meets n >= 5
    for idx in range(5):
        cik = 1100 + idx
        tkr = f"OP{idx}"
        rev = 100_000_000 * (idx + 1)
        gp = rev * (0.30 + idx * 0.08)
        oi = rev * (0.10 + idx * 0.05)
        ni = rev * (0.06 + idx * 0.04)
        ocf = rev * (0.15 + idx * 0.04)
        capex = rev * 0.04
        sec_schema.upsert_profile(con, cik, f"Peer Tech {idx}", "3571", "Electronic Computers", "NYSE", "1231", [tkr], "2026-12-31")
        sec_schema.replace_snapshots(con, cik, [dict(
            period_end="2025-12-31", fp="Q4", fy=2025, form="10-K", duration_days=92,
            revenue=rev, gross_profit=gp, operating_income=oi, net_income=ni,
            operating_cash_flow=ocf, capex=capex, free_cash_flow=ocf - capex,
            total_assets=rev * 3, total_liabilities=rev * 1.2, stockholders_equity=rev * 1.8,
        )])

    # 3) Add 5 banks in SIC 6021 so bank ROE/ROA sector_stats meets n >= 5
    for idx in range(5):
        cik = 2100 + idx
        tkr = f"BK{idx}"
        assets = 10_000_000_000 * (idx + 1)
        equity = assets * 0.10
        ni = equity * (0.02 + idx * 0.008)  # quarterly ROE 2%..5.2%
        sec_schema.upsert_profile(con, cik, f"First Bank {idx}", "6021", "National Commercial Banks", "NYSE", "1231", [tkr], "2026-12-31")
        sec_schema.replace_snapshots(con, cik, [dict(
            period_end="2025-12-31", fp="Q4", fy=2025, form="10-K", duration_days=92,
            net_income=ni, net_interest_income=ni * 2.5, deposits=assets * 0.75,
            loans_receivable=assets * 0.55, total_assets=assets,
            total_liabilities=assets - equity, stockholders_equity=equity,
        )])

    sec_schema.set_meta(con, "data_version", "2026-12-31-test")
    con.commit()
    con.close()

    # Run real sec_derive pipeline (tests Phase 1 derived metrics + latest_company_metrics atomicity)
    monkeypatch.setattr(sys, "argv", ["sec_derive", "--data-dir", str(data_dir)])
    monkeypatch.setattr(sec_derive, "_setup_logging", lambda _: None)
    rc = sec_derive.main()
    assert rc == 0

    accounts_db = tmp_path / "sec_api_accounts.db"
    return sec_schema.db_path(data_dir), accounts_db


@pytest.fixture
def api_env(tmp_path, monkeypatch):
    sec_db, accounts_db = _build_api_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(sec_analysis, "SEC_DB", sec_db)
    monkeypatch.setattr(sec_api_auth, "ACCOUNTS_DB", accounts_db)
    sec_api_auth.reset_rpm_windows()

    app = Flask(__name__)
    app.register_blueprint(api_sec_v1.bp)
    client = app.test_client()

    free_tok, free_info = sec_api_auth.mint_key("free@test.dev", "free", db_path=accounts_db)
    dev_tok, dev_info = sec_api_auth.mint_key("dev@test.dev", "dev", db_path=accounts_db)
    pro_tok, pro_info = sec_api_auth.mint_key("pro@test.dev", "pro", db_path=accounts_db)
    return {
        "client": client,
        "app": app,
        "sec_db": sec_db,
        "accounts_db": accounts_db,
        "free": (free_tok, free_info),
        "dev": (dev_tok, dev_info),
        "pro": (pro_tok, pro_info),
    }


# ── Phase 1 derive verification against real SQLite output ───────────────────

def test_phase1_derive_populates_new_ratios_and_screener(api_env):
    con = sqlite3.connect(str(api_env["sec_db"]))
    con.row_factory = sqlite3.Row
    der = dict(con.execute(
        "SELECT * FROM derived WHERE cik = 1001 AND period_end = '2025-12-31' AND fp = 'FY'"
    ).fetchone())
    # FY2025: OCF=104M, capex=20M -> FCF=84M; rev=368M -> fcf_margin = 84/368
    assert der["fcf_margin"] == pytest.approx(84 / 368, rel=1e-4)
    # FY2024 FCF = 80M - 16M = 64M -> fcf_yoy = (84 - 64) / 64 = 0.3125
    assert der["fcf_yoy"] == pytest.approx(0.3125, rel=1e-4)
    # EBITDA = operating_income (96M) + D&A (12M) = 108M
    assert der["ebitda"] == pytest.approx(108_000_000)
    # net_debt = long_term_debt (80M) - cash (110M) = -30M
    assert der["net_debt"] == pytest.approx(-30_000_000)
    # current_ratio = 210M / 70M = 3.0
    assert der["current_ratio"] == pytest.approx(3.0)
    # debt_to_equity (total_liabilities / equity) = 200M / 320M = 0.625
    assert der["debt_to_equity"] == pytest.approx(0.625)

    # latest_company_metrics built with TTM sums across 4 discrete quarters
    lcm = dict(con.execute("SELECT * FROM latest_company_metrics WHERE cik = 1001").fetchone())
    # Q1..Q4 revenue: 80 + 85 + 108 + 95 = 368M; FCF: 18 + 19 + 24 + 23 = 84M
    assert lcm["ttm_revenue"] == pytest.approx(368_000_000)
    assert lcm["ttm_fcf"] == pytest.approx(84_000_000)
    assert lcm["filer_class"] == "operating"

    # Bank sector_stats include ROE and ROA
    bank_metrics = {
        r["metric"] for r in con.execute("SELECT metric FROM sector_stats WHERE sic = '6021'")
    }
    assert {"return_on_equity", "return_on_assets"}.issubset(bank_metrics)
    con.close()


# ── Phase 2 API tests: Public, Auth, Metering, ETag, Tiers, PIT, Screener ────

def test_v1_public_health_and_openapi(api_env):
    c = api_env["client"]
    h = c.get("/v1/sec/health")
    assert h.status_code == 200
    body = h.get_json()
    assert body["data"]["status"] == "ok"
    assert body["data"]["companies"] == 11
    assert body["data"]["fact_ledger_rows"] > 0
    assert body["data"]["screener_companies"] == 11

    spec = c.get("/v1/sec/openapi.json")
    assert spec.status_code == 200
    assert spec.get_json()["openapi"] == "3.1.0"
    assert "/companies/{id}/financials" in spec.get_json()["paths"]


def test_v1_auth_headers_revocation_etag_and_rate_limits(api_env):
    c = api_env["client"]
    free_tok, free_info = api_env["free"]

    # Missing & invalid keys -> 401
    assert c.get("/v1/sec/companies/ACME").status_code == 401
    assert c.get("/v1/sec/companies/ACME", headers={"Authorization": "Bearer sec_bogus"}).status_code == 401

    # Bearer works & returns rate-limit headers + ETag
    r1 = c.get("/v1/sec/companies/ACME", headers={"Authorization": f"Bearer {free_tok}"})
    assert r1.status_code == 200
    assert r1.headers["X-RateLimit-Tier"] == "free"
    assert r1.headers["X-RateLimit-Limit"] == "250"
    assert int(r1.headers["X-RateLimit-Remaining"]) == 249
    etag = r1.headers["ETag"]
    assert etag

    # X-API-Key + If-None-Match -> 304 Not Modified
    r2 = c.get("/v1/sec/companies/ACME", headers={"X-API-Key": free_tok, "If-None-Match": etag})
    assert r2.status_code == 304
    assert r2.headers["ETag"] == etag

    # RPM limit enforced (free tier = 10 req/min; we already made 2 requests above)
    for _ in range(8):
        ok = c.get("/v1/sec/companies/ACME", headers={"X-API-Key": free_tok})
        assert ok.status_code == 200
    limited = c.get("/v1/sec/companies/ACME", headers={"X-API-Key": free_tok})
    assert limited.status_code == 429
    assert limited.get_json()["error"]["code"] == "rate_limit_exceeded"
    assert "Retry-After" in limited.headers

    # Daily quota enforced
    sec_api_auth.reset_rpm_windows()
    con = sqlite3.connect(str(api_env["accounts_db"]))
    con.execute("UPDATE api_keys SET daily_limit = 10 WHERE key_id = ?", (free_info["key_id"],))
    con.commit()
    con.close()
    over_daily = c.get("/v1/sec/companies/ACME", headers={"X-API-Key": free_tok})
    assert over_daily.status_code == 429
    assert over_daily.get_json()["error"]["code"] == "daily_quota_exceeded"
    assert over_daily.headers["X-RateLimit-Remaining"] == "0"

    # Revoked key -> 401
    assert sec_api_auth.revoke_key(free_info["key_id"], db_path=api_env["accounts_db"]) is True
    assert c.get("/v1/sec/companies/ACME", headers={"X-API-Key": free_tok}).status_code == 401


def test_v1_tier_gating_free_dev_pro(api_env, monkeypatch):
    c = api_env["client"]
    free_tok = api_env["free"][0]
    dev_tok = api_env["dev"][0]
    pro_tok = api_env["pro"][0]

    # Free tier: core metrics only (no capex/free_cash_flow), max_periods=8, gated endpoints 403
    rf = c.get("/v1/sec/companies/ACME/financials?period=both&limit=50", headers={"X-API-Key": free_tok})
    assert rf.status_code == 200
    fbody = rf.get_json()
    assert fbody["meta"]["limit"] == 8
    assert fbody["meta"]["max_periods_for_tier"] == 8
    first_metrics = fbody["data"][0]["metrics"]
    assert "revenue" in first_metrics
    assert "free_cash_flow" not in first_metrics
    assert "capex" not in first_metrics

    assert c.get("/v1/sec/companies/ACME/financials?include_provenance=1", headers={"X-API-Key": free_tok}).status_code == 403
    assert c.get("/v1/sec/companies/ACME/financials?as_of=2025-11-15", headers={"X-API-Key": free_tok}).status_code == 403
    assert c.get("/v1/sec/companies/ACME/ttm", headers={"X-API-Key": free_tok}).status_code == 403
    assert c.get("/v1/sec/companies/ACME/restatements", headers={"X-API-Key": free_tok}).status_code == 403
    assert c.get("/v1/sec/companies/ACME/signals", headers={"X-API-Key": free_tok}).status_code == 403

    # Dev tier: all 37 metrics + provenance + TTM + signals, but PIT and restatements still 403
    rd = c.get("/v1/sec/companies/ACME/financials?period=quarterly&include_provenance=1", headers={"X-API-Key": dev_tok})
    assert rd.status_code == 200
    dbody = rd.get_json()
    q3 = next(p for p in dbody["data"] if p["period_end"] == "2025-09-30")
    assert q3["metrics"]["free_cash_flow"] == 24_000_000
    assert q3["provenance"]["revenue"]["concept"] == "Revenues"
    assert q3["provenance"]["revenue"]["filed_date"] == "2026-02-20"
    assert q3["provenance"]["free_cash_flow"]["method"] == "computed"

    rttm = c.get("/v1/sec/companies/ACME/ttm", headers={"X-API-Key": dev_tok})
    assert rttm.status_code == 200
    ttm = rttm.get_json()["data"]
    assert ttm["ttm_flows"]["revenue"] == 368_000_000
    assert ttm["ttm_flows"]["free_cash_flow"] == 84_000_000
    assert ttm["ttm_ratios"]["fcf_margin"] == pytest.approx(84 / 368, rel=1e-4)

    monkeypatch.setattr(sec_analysis, "_news_for", lambda name: [{"title": "Acme earnings beat", "source": "Wire"}])
    rsig = c.get("/v1/sec/companies/ACME/signals", headers={"X-API-Key": dev_tok})
    assert rsig.status_code == 200
    assert rsig.get_json()["data"]["news"][0]["title"] == "Acme earnings beat"

    assert c.get("/v1/sec/companies/ACME/financials?as_of=2025-11-15", headers={"X-API-Key": dev_tok}).status_code == 403
    assert c.get("/v1/sec/companies/ACME/restatements", headers={"X-API-Key": dev_tok}).status_code == 403

    # Pro tier: point-in-time as_of returns initial 100M before 2026-02-20 and restated 108M after!
    # Also verify empty filed_date rows in fact_ledger never leak future periods into historical as_of.
    con_pit = sqlite3.connect(str(api_env["sec_db"]))
    con_pit.execute(
        "INSERT INTO fact_ledger (cik, period_end, fp, fy, metric, filed_date, accession, form, taxonomy, concept, unit, duration_days, method, value, is_latest) "
        "VALUES (1001, '2026-06-30', 'Q2', 2026, 'free_cash_flow', '', '', '10-Q', 'derived', 'operating_cash_flow - abs(capex)', 'USD', 91, 'computed', 999999, 1)"
    )
    con_pit.commit()
    con_pit.close()

    r_before = c.get("/v1/sec/companies/ACME/financials?period=quarterly&as_of=2025-11-15&include_provenance=1",
                     headers={"X-API-Key": pro_tok})
    assert r_before.status_code == 200
    before_periods = [p["period_end"] for p in r_before.get_json()["data"]]
    assert "2026-06-30" not in before_periods
    assert all(p["filed_date"] and p["filed_date"] <= "2025-11-15" for p in r_before.get_json()["data"])
    q3_before = next(p for p in r_before.get_json()["data"] if p["period_end"] == "2025-09-30")
    assert q3_before["metrics"]["revenue"] == 100_000_000
    assert q3_before["provenance"]["revenue"]["filed_date"] == "2025-11-01"

    r_after = c.get("/v1/sec/companies/ACME/financials?period=quarterly&as_of=2026-03-01",
                    headers={"X-API-Key": pro_tok})
    assert r_after.status_code == 200
    q3_after = next(p for p in r_after.get_json()["data"] if p["period_end"] == "2025-09-30")
    assert q3_after["metrics"]["revenue"] == 108_000_000

    # Pro restatements diff endpoint
    r_rest = c.get("/v1/sec/companies/ACME/restatements", headers={"X-API-Key": pro_tok})
    assert r_rest.status_code == 200
    diffs = r_rest.get_json()["data"]
    assert len(diffs) == 1
    assert diffs[0]["metric"] == "revenue"
    assert diffs[0]["initial"]["value"] == 100_000_000
    assert diffs[0]["latest"]["value"] == 108_000_000
    assert diffs[0]["delta"] == 8_000_000
    assert diffs[0]["delta_pct"] == pytest.approx(0.08)


def test_v1_search_insights_filings_screener_and_sectors(api_env):
    c = api_env["client"]
    dev_tok = api_env["dev"][0]
    hdr = {"X-API-Key": dev_tok}

    # Search
    rs = c.get("/v1/sec/companies/search?q=Acme", headers=hdr)
    assert rs.status_code == 200
    assert rs.get_json()["data"][0]["ticker"] == "ACME"

    # Lookup by CIK as well as ticker
    rcik = c.get("/v1/sec/companies/1001", headers=hdr)
    assert rcik.status_code == 200
    assert rcik.get_json()["data"]["business_extract"] == "Acme builds industrial sensors."
    summary = rcik.get_json()["data"]["latest_summary"]
    assert summary["revenue"] == 95_000_000
    assert summary["ttm_revenue"] == 368_000_000

    # Insights (operating + bank peer benchmarks)
    ri_op = c.get("/v1/sec/companies/ACME/insights", headers=hdr)
    assert ri_op.status_code == 200
    op_peers = {p["metric"]: p for p in ri_op.get_json()["data"]["peer_benchmarks"]}
    assert "gross_margin" in op_peers and op_peers["gross_margin"]["peers_n"] >= 5

    ri_bk = c.get("/v1/sec/companies/BK2/insights", headers=hdr)
    assert ri_bk.status_code == 200
    bk_peers = {p["metric"]: p for p in ri_bk.get_json()["data"]["peer_benchmarks"]}
    assert {"return_on_equity", "return_on_assets"}.issubset(bk_peers)

    # Filings
    rfil = c.get("/v1/sec/companies/ACME/filings", headers=hdr)
    assert rfil.status_code == 200
    assert len(rfil.get_json()["data"]) == 2
    assert rfil.get_json()["data"][0]["form"] == "10-K/A"

    # Screener filters + sort
    rscr = c.get("/v1/sec/screener?filer_class=operating&min_revenue=250000000&min_fcf_margin=0.10&sort=revenue_desc", headers=hdr)
    assert rscr.status_code == 200
    sdata = rscr.get_json()["data"]
    assert len(sdata) >= 3
    revs = [row["revenue"] for row in sdata]
    assert revs == sorted(revs, reverse=True)
    assert all(row["filer_class"] == "operating" and row["revenue"] >= 250_000_000 for row in sdata)

    # Sector endpoint
    rsec = c.get("/v1/sec/sectors/6021", headers=hdr)
    assert rsec.status_code == 200
    sec_body = rsec.get_json()["data"]
    assert sec_body["filer_class"] == "bank"
    assert len(sec_body["top_companies"]) == 5
    assert any(b["metric"] == "return_on_equity" for b in sec_body["benchmarks"])


def test_v1_split_app_allows_public_and_blocks_worker(api_env):
    from werkzeug.test import Client
    from werkzeug.wrappers import Response

    pub = Client(dash_serve.split_app(api_env["app"], worker=False), Response)
    wrk = Client(dash_serve.split_app(api_env["app"], worker=True), Response)

    assert pub.get("/v1/sec/health").status_code == 200
    assert wrk.get("/v1/sec/health").status_code == 404
