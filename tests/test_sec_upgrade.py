"""Offline tests for the upgraded Financials (/sec-analysis) page (#106)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from flask import Flask

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT))

from pipeline import reader_publication as rp  # noqa: E402
from pipeline import sec_schema  # noqa: E402
from routes import api_feed, sec_analysis  # noqa: E402


def _build_sec_db(tmp_path: Path) -> Path:
    con = sec_schema.connect(tmp_path)
    sec_schema.create(con)
    sec_schema.upsert_profile(
        con, 320193, "Apple Inc.", "3571", "Electronic Computers", "NASDAQ", "0930",
        ["AAPL"], "2026-12-30",
    )
    sec_schema.upsert_snapshots(con, 320193, [
        dict(period_end="2026-09-30", fp="Q4", fy=2026, form="10-K",
             revenue=94_900_000_000, gross_profit=43_800_000_000,
             operating_income=29_600_000_000, net_income=24_500_000_000,
             eps_basic=1.64, shares_outstanding=15_100_000_000,
             total_assets=365_000_000_000, total_liabilities=308_000_000_000,
             stockholders_equity=57_000_000_000),
        dict(period_end="2026-06-30", fp="Q3", fy=2026, form="10-Q",
             revenue=85_800_000_000, gross_profit=39_700_000_000,
             operating_income=25_350_000_000, net_income=21_450_000_000,
             eps_basic=1.40, shares_outstanding=15_250_000_000),
    ])
    con.execute(
        """
        INSERT INTO derived (cik, period_end, fp, revenue_yoy, net_income_yoy,
                             gross_margin, operating_margin, net_margin,
                             sector_gross_margin_pct, sector_net_margin_pct, sector_peers)
        VALUES (320193, '2026-09-30', 'Q4', 0.061, 0.082, 0.4615, 0.3119, 0.2582, 0.84, 0.91, 14)
        """
    )
    con.execute(
        """
        INSERT INTO sector_stats (sic, period_end, metric, p25, p50, p75, n)
        VALUES
          ('3571', '2026-09-30', 'gross_margin', 0.28, 0.39, 0.49, 14),
          ('3571', '2026-09-30', 'net_margin',   0.04, 0.11, 0.19, 14)
        """
    )
    sec_schema.upsert_filings(con, [
        dict(cik=320193, accession="0000320193-26-000106", form="10-K",
             filing_date="2026-11-01", report_period="2026-09-30",
             primary_document="aapl.htm", filing_url="https://www.sec.gov/Archives/edgar/data/320193/a.htm"),
    ], "2026-12-30")
    sec_schema.set_meta(con, "data_version", "2026-12-30")
    con.commit()
    con.close()
    return sec_schema.db_path(tmp_path)


def test_overview_and_research_render_masthead_kpis_chart_and_peers(tmp_path, monkeypatch):
    monkeypatch.setattr(sec_analysis, "SEC_DB", _build_sec_db(tmp_path))
    monkeypatch.setattr(api_feed, "get_db", lambda: None)
    monkeypatch.setattr(api_feed, "_feed_cache", {})
    app = Flask(__name__, template_folder=str(ROOT / "dashboard/templates"))
    app.register_blueprint(sec_analysis.bp)
    client = app.test_client()

    landing = client.get("/sec-analysis").get_data(as_text=True)
    assert "sec-topbar" in landing
    assert "1 filer" in landing
    assert "+6.1% YoY" in landing

    ov = client.get("/sec-analysis?ticker=AAPL&mode=overview").get_data(as_text=True)
    assert "sec-kpi-strip" in ov
    assert "Revenue trend" in ov
    assert "Open full Research breakdown" in ov
    assert "NASDAQ" in ov

    res = client.get("/sec-analysis?ticker=AAPL&mode=research").get_data(as_text=True)
    assert "Industry peer range" in res
    assert "84th percentile" in res
    assert "91st percentile" in res
    assert "14 peers" in res
    assert 'tabindex="0" role="region" aria-label="Historical filing periods"' in res
    assert sec_analysis._filer_class("6221")["label"] == "broker or investment firm"


def test_sec_news_pub_cache_hits_and_invalidates_on_generation_change(tmp_path, monkeypatch):
    pub_root = tmp_path / "pub"
    pub_root.mkdir()
    gen1 = "a" * 32
    gen2 = "b" * 32
    (pub_root / rp.MANIFEST).write_text(json.dumps({"generation": gen1}), encoding="utf-8")

    monkeypatch.setenv("GDELT_READER_ROOT", str(pub_root))
    sec_analysis.clear_news_pub_cache()

    calls = []

    def fake_api_articles():
        calls.append(1)
        return {"articles": [{"title": f"Story {len(calls)}", "url": "https://x.test/1",
                              "source": "Wire", "timestamp": "2026-12-30",
                              "event_url": "/event/c123", "n_sources": 4}]}

    monkeypatch.setattr(api_feed, "api_articles", fake_api_articles)

    app = Flask(__name__, template_folder=str(ROOT / "dashboard/templates"))
    with app.test_request_context("/sec-analysis"):
        first = sec_analysis._news_for("Apple Inc.")
        second = sec_analysis._news_for("Apple Inc.")
        assert len(calls) == 1
        assert first == second and first[0]["event_url"] == "/event/c123"

        # New generation invalidates cache immediately
        (pub_root / rp.MANIFEST).write_text(json.dumps({"generation": gen2}), encoding="utf-8")
        third = sec_analysis._news_for("Apple Inc.")
        assert len(calls) == 2 and third[0]["title"] == "Story 2"

    sec_analysis.clear_news_pub_cache()


def test_sec_upheaval_suggest_async_news_screener_peers_and_compare(tmp_path, monkeypatch):
    """Verify #109 features: FTS5 suggest, async news hydration, materialized screener, bank peers, compare."""
    from pipeline import sec_derive

    data_dir = tmp_path / "sec_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    con = sec_schema.connect(data_dir)
    sec_schema.create(con)

    # Operating leader + 5 operating peers in SIC 3571
    sec_schema.upsert_profile(con, 320193, "Apple Inc.", "3571", "Electronic Computers", "NASDAQ", "0930", ["AAPL"], "2026-12-31")
    sec_schema.replace_snapshots(con, 320193, [
        dict(period_end="2026-09-30", fp="Q4", fy=2026, form="10-K",
             revenue=100_000_000_000, cost_of_revenue=54_000_000_000, gross_profit=46_000_000_000,
             operating_income=32_000_000_000, net_income=26_000_000_000,
             operating_cash_flow=35_000_000_000, capex=3_000_000_000, free_cash_flow=32_000_000_000,
             cash=65_000_000_000, long_term_debt=85_000_000_000,
             total_assets=365_000_000_000, total_liabilities=300_000_000_000, stockholders_equity=65_000_000_000),
        dict(period_end="2026-09-30", fp="FY", fy=2026, form="10-K",
             revenue=400_000_000_000, gross_profit=184_000_000_000, operating_income=125_000_000_000,
             net_income=100_000_000_000, free_cash_flow=110_000_000_000),
        dict(period_end="2025-09-30", fp="FY", fy=2025, form="10-K",
             revenue=370_000_000_000, gross_profit=168_000_000_000, operating_income=112_000_000_000,
             net_income=92_000_000_000, free_cash_flow=98_000_000_000),
    ])
    sec_schema.replace_fact_ledger(con, 320193, [
        dict(period_end="2026-09-30", fp="Q4", fy=2026, metric="revenue", filed_date="2026-11-01",
             accession="0000320193-26-1", form="10-K", taxonomy="us-gaap", concept="Revenues",
             unit="USD", duration_days=92, method="direct", value=100_000_000_000, is_latest=1),
    ])
    sec_schema.upsert_filings(con, [
        dict(cik=320193, accession="0000320193-26-1", form="10-K", filing_date="2026-11-01",
             report_period="2026-09-30", primary_document="aapl.htm", filing_url="https://sec.gov/a"),
    ], "2026-12-31")

    for i in range(5):
        cik = 1000 + i
        sec_schema.upsert_profile(con, cik, f"Compute Co {i}", "3571", "Electronic Computers", "NYSE", "1231", [f"CMP{i}"], "2026-12-31")
        sec_schema.replace_snapshots(con, cik, [
            dict(period_end="2026-09-30", fp="Q4", fy=2026, form="10-Q",
                 revenue=10_000_000_000 * (i + 1), gross_profit=4_000_000_000 * (i + 1),
                 operating_income=2_000_000_000 * (i + 1), net_income=1_500_000_000 * (i + 1),
                 operating_cash_flow=2_200_000_000 * (i + 1), capex=300_000_000 * (i + 1),
                 free_cash_flow=1_900_000_000 * (i + 1), total_assets=50_000_000_000, stockholders_equity=25_000_000_000),
        ])

    # 5 banks in SIC 6021 so bank ROE/ROA peer range bars render
    for i in range(5):
        cik = 2000 + i
        sec_schema.upsert_profile(con, cik, f"Metro Bank {i}", "6021", "National Commercial Banks", "NYSE", "1231", [f"MBK{i}"], "2026-12-31")
        sec_schema.replace_snapshots(con, cik, [
            dict(period_end="2026-09-30", fp="Q3", fy=2026, form="10-Q",
                 net_income=500_000_000 * (i + 1), net_interest_income=1_200_000_000 * (i + 1),
                 deposits=80_000_000_000, total_assets=100_000_000_000,
                 total_liabilities=90_000_000_000, stockholders_equity=10_000_000_000),
        ])
    sec_schema.set_meta(con, "data_version", "20261231")
    con.commit()
    con.close()

    monkeypatch.setattr(sys, "argv", ["sec_derive", "--data-dir", str(data_dir)])
    monkeypatch.setattr(sec_derive, "_setup_logging", lambda _: None)
    assert sec_derive.main() == 0

    pub_root = tmp_path / "pub"
    pub_root.mkdir()
    (pub_root / rp.MANIFEST).write_text(json.dumps({"generation": "c" * 32}), encoding="utf-8")
    monkeypatch.setenv("GDELT_READER_ROOT", str(pub_root))
    sec_analysis.clear_news_pub_cache()

    news_calls = []

    def fake_api_articles():
        news_calls.append(1)
        return {"articles": [{"title": "Apple ships new Mac", "url": "https://x.test/mac",
                              "source": "Wire", "timestamp": "2026-12-31"}]}

    monkeypatch.setattr(sec_analysis, "SEC_DB", sec_schema.db_path(data_dir))
    monkeypatch.setattr(api_feed, "api_articles", fake_api_articles)

    app = Flask(__name__, template_folder=str(ROOT / "dashboard/templates"))
    app.register_blueprint(sec_analysis.bp)
    client = app.test_client()

    # 1. FTS5 live suggest
    sug = client.get("/api/sec/suggest?q=App").get_json()
    assert sug["results"][0]["ticker"] == "AAPL"

    # 2. Cold company SSR under GDELT_READER_ROOT does NOT block on DuckDB news; renders skeleton + H1 company title
    ov = client.get("/sec-analysis?ticker=AAPL&mode=overview").get_data(as_text=True)
    assert len(news_calls) == 0
    assert '<h1 class="sec-co-title">Apple Inc.' in ov
    assert 'aria-busy="true"' in ov and 'data-news-url="/api/sec/news?ticker=AAPL"' in ov
    assert "Free cash flow" in ov and "Operating cash flow" in ov
    assert "sec-margin-bars" in ov

    # 3. Async /api/sec/news hydrates and warms cache, so next SSR renders news inline
    nj = client.get("/api/sec/news?ticker=AAPL").get_json()
    assert nj["available"] is True and nj["articles"][0]["title"] == "Apple ships new Mac"
    assert len(news_calls) == 1
    ov_warm = client.get("/sec-analysis?ticker=AAPL&mode=overview").get_data(as_text=True)
    assert "Apple ships new Mac" in ov_warm and 'aria-busy="true"' not in ov_warm and len(news_calls) == 1

    # 4. Research mode: annual toggle, XBRL provenance, industry peers, bank ROE/ROA peer range
    res_ann = client.get("/sec-analysis?ticker=AAPL&mode=research&period=annual").get_data(as_text=True)
    assert "FY 2026" in res_ann and "FY 2025" in res_ann
    assert "Filing &amp; XBRL provenance" in res_ann and "Revenues" in res_ann
    assert "Top peers in SIC 3571" in res_ann and "CMP4" in res_ann

    bank_res = client.get("/sec-analysis?ticker=MBK2&mode=research").get_data(as_text=True)
    assert "Industry peer range" in bank_res and "Return on equity" in bank_res and "Net interest income" in bank_res

    # 5. Materialized Screener filters + aria-sort
    scr = client.get("/sec-analysis?view=metrics&filer_class=bank&metric_sort=roe_desc&dir=asc").get_data(as_text=True)
    assert 'aria-sort="ascending"' in scr and "Metro Bank" in scr and "Apple Inc." not in scr

    # 6. Head-to-head Compare mode
    cmp_html = client.get("/sec-analysis?compare=AAPL,CMP4").get_data(as_text=True)
    assert "Side-by-side comparison" in cmp_html and "Apple Inc." in cmp_html and "Compute Co 4" in cmp_html

    sec_analysis.clear_news_pub_cache()
