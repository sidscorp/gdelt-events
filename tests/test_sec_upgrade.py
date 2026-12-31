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
