"""Render the Research page against synthetic SEC filings."""
import re
import sys
from html import unescape
from pathlib import Path

import pytest
from flask import Flask

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT))

from pipeline import sec_schema  # noqa: E402
from routes import sec_analysis  # noqa: E402


@pytest.fixture
def client(tmp_path, monkeypatch):
    con = sec_schema.connect(tmp_path)
    sec_schema.create(con)
    for cik, ticker, sic in [(1, "BANK", "6021"), (2, "BIZ", "7370")]:
        sec_schema.upsert_profile(con, cik, ticker, sic, None, None, None, [ticker], "2026-07-01")
        sec_schema.upsert_snapshots(con, cik, [
            dict(period_end="2026-06-30", fp="Q2", fy=2026, form="10-Q",
                 net_income=0, total_assets=2_000_000_000, stockholders_equity=300_000_000,
                 revenue=5000, operating_income=0, shares_outstanding=12500),
            dict(period_end="2026-03-31", fp="Q1", fy=2026, form="10-Q",
                 net_income=125, eps_basic=0.25, gross_profit=1000),
        ])
    con.execute("INSERT INTO derived (cik, period_end, fp) SELECT cik, period_end, fp FROM snapshots")
    con.execute("UPDATE derived SET return_on_equity=0, return_on_assets=0 WHERE cik=1 AND fp='Q2'")
    con.commit()
    con.close()
    monkeypatch.setattr(sec_analysis, "SEC_DB", sec_schema.db_path(tmp_path))
    app = Flask(__name__, template_folder=str(ROOT / "dashboard/templates"))
    app.testing = True
    app.register_blueprint(sec_analysis.bp)
    return app.test_client()


def history(client, ticker):
    response = client.get("/sec-analysis", query_string={"ticker": ticker, "mode": "research"})
    assert response.status_code == 200
    table = response.get_data(as_text=True).split("<h2>History</h2>")[1].split("</table>")[0]
    headings = re.findall(r"<th\b[^>]*>(.*?)</th>", unescape(table))
    rows = re.findall(r"<tr>(.*?)</tr>", table, re.S)
    cells = [re.findall(r"<td\b[^>]*>(.*?)</td>", row) for row in rows[1:]]
    assert [row[0].split("<")[0] for row in cells] == ["Q2 2026", "Q1 2026"]
    return headings, cells[0][1:], cells[1][1:]


def test_bank_history_uses_returns_and_balance_sheet_metrics(client):
    headings, latest, prior = history(client, "BANK")
    assert headings == ["Period", "Net income", "EPS (basic)", "Return on equity",
                        "Return on assets", "Total assets", "Stockholders' equity"]
    assert latest == ["$0", "—", "0.00%", "0.00%", "$2.00B", "$300.0M"]
    assert prior == ["$125", "$0.25", "—", "—", "—", "—"]


def test_operating_history_keeps_earlier_metrics_missing_from_latest(client):
    headings, latest, prior = history(client, "BIZ")
    assert headings == ["Period", "Revenue", "Gross profit", "Operating income",
                        "Net income", "EPS (basic)", "Shares outstanding"]
    assert latest == ["$5,000", "—", "$0", "$0", "—", "12,500"]
    assert prior == ["—", "$1,000", "—", "$125", "$0.25", "—"]
