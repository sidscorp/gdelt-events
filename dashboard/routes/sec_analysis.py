"""SEC company financials, served from the local store — with context.

Reads data/sec.db (written by pipeline/sec_ingest + sec_derive). No HTTP in the
request path, so the first paint is server-rendered and survives any other host
being down.

The page's job is not to display figures; it is to make them mean something.
Three things do that, and all are computed rather than generated:

  * observations  - sentences from pipeline/sec_explain, built only from stored
                    numbers, so the page cannot state a figure nobody computed
  * charts        - inline SVG built here, no JS and no library, so they appear
                    in the HTML a crawler sees
  * news          - recent keyword matches from the rolling GDELT feed
                    (SSR when cached; hydrated asynchronously on cold misses
                    under isolated-reader mode so company pages open in <150ms).
"""
import copy
import logging
import re
import sqlite3
import threading
from collections import OrderedDict
from datetime import date, timedelta

from flask import Blueprint, render_template, request

from _paths import DATA_DIR
from pipeline import reader_publication
from pipeline.sec_explain import bars_takeaway, line_takeaway, observations
from sec_dates import format_date_context
from sec_search import search as company_search

bp = Blueprint("sec_analysis", __name__)
log = logging.getLogger("dashboard.sec")

SEC_DB = DATA_DIR / "sec.db"
PERIODS_SHOWN = 8
FILTERED_PERIODS_SHOWN = 16
CHART_PERIODS = 10
NEWS_LIMIT = 5
LANDING_PAGE_SIZE = 48

LANDING_SORTS = {
    "filed_desc": ("Most recently filed", "r.filing_date DESC, c.name COLLATE NOCASE ASC",
                   "latest_filing_date DESC, name COLLATE NOCASE ASC"),
    "filed_asc": ("Oldest filing", "r.filing_date ASC, c.name COLLATE NOCASE ASC",
                  "latest_filing_date ASC, name COLLATE NOCASE ASC"),
    "period_desc": ("Most recent reporting period", "r.report_period DESC, c.name COLLATE NOCASE ASC",
                    "latest_report_period DESC, name COLLATE NOCASE ASC"),
    "name_asc": ("Company name A–Z", "c.name COLLATE NOCASE ASC", "name COLLATE NOCASE ASC"),
    "name_desc": ("Company name Z–A", "c.name COLLATE NOCASE DESC", "name COLLATE NOCASE DESC"),
}

# (label, legacy_sql, lcm_column, default_dir)
METRIC_SORTS = {
    "revenue_desc": ("Revenue", "s.revenue DESC", "revenue", "desc"),
    "ttm_revenue_desc": ("TTM revenue", "s.revenue DESC", "ttm_revenue", "desc"),
    "revenue_growth_desc": ("Revenue YoY", "d.revenue_yoy DESC", "revenue_yoy", "desc"),
    "operating_income_desc": ("Operating income", "s.operating_income DESC", "operating_income", "desc"),
    "net_income_desc": ("Net income", "s.net_income DESC", "net_income", "desc"),
    "fcf_desc": ("Free cash flow", "s.net_income DESC", "free_cash_flow", "desc"),
    "net_margin_desc": ("Net margin", "d.net_margin DESC", "net_margin", "desc"),
    "fcf_margin_desc": ("FCF margin", "d.net_margin DESC", "fcf_margin", "desc"),
    "assets_desc": ("Total assets", "s.total_assets DESC", "total_assets", "desc"),
    "roe_desc": ("Return on equity", "d.return_on_equity DESC", "return_on_equity", "desc"),
    "roa_desc": ("Return on assets", "d.return_on_assets DESC", "return_on_assets", "desc"),
    "name_asc": ("Company name", "c.name COLLATE NOCASE ASC", "name", "asc"),
}

FILER_CLASS_OPTIONS = (
    ("", "All filers"),
    ("operating", "Operating"),
    ("bank", "Banks"),
    ("insurer", "Insurers"),
    ("broker", "Brokers"),
    ("reit", "REITs"),
    ("investment", "Investment"),
)

SUGGESTED = [("AAPL", "Apple"), ("MSFT", "Microsoft"), ("GOOGL", "Alphabet"),
             ("NVDA", "Nvidia"), ("TSLA", "Tesla"), ("JPM", "JPMorgan")]


def _connect():
    if not SEC_DB.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{SEC_DB}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        return con
    except sqlite3.Error:
        return None


def _has_table(con, name: str) -> bool:
    try:
        return bool(con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone())
    except sqlite3.Error:
        return False


def _has_lcm(con) -> bool:
    """True when the materialized latest_company_metrics table exists and is populated."""
    if not _has_table(con, "latest_company_metrics"):
        return False
    try:
        return bool(con.execute("SELECT 1 FROM latest_company_metrics LIMIT 1").fetchone())
    except sqlite3.Error:
        return False


def _fmt_usd(n):
    if n is None:
        return "—"
    a, sign = abs(n), "-" if n < 0 else ""
    if a >= 1e12:
        return f"{sign}${a / 1e12:,.2f}T"
    if a >= 1e9:
        return f"{sign}${a / 1e9:,.2f}B"
    if a >= 1e6:
        return f"{sign}${a / 1e6:,.1f}M"
    return f"{sign}${a:,.0f}"


def _fmt_pct(n, dp=1):
    return "—" if n is None else f"{n * 100:,.{dp}f}%"


def _fmt_num(n):
    return "—" if n is None else f"{n:,.0f}"


def _fmt_ratio(n):
    return "—" if n is None else f"{n:,.2f}x"


def _fmt_signed_pct(n):
    if n is None:
        return None
    return f"{'+' if n >= 0 else ''}{n * 100:,.1f}%"


# ── what kind of business is this? ───────────────────────────────────────────

FILER_CLASSES = {
    "bank": {
        "test": lambda sic: 6020 <= sic <= 6199,
        "key": "bank",
        "label": "bank",
        "leveraged_by_design": True,
        "framing": ("Banks earn from interest and fees rather than selling a product, so "
                    "they file no revenue or gross-profit line. What matters instead is "
                    "the return they make on the money entrusted to them."),
        "metrics": ["net_income", "eps_basic", "return_on_equity", "return_on_assets",
                    "total_assets", "stockholders_equity"],
    },
    "broker": {
        "test": lambda sic: 6200 <= sic <= 6299,
        "key": "broker",
        "label": "broker or investment firm",
        "leveraged_by_design": True,
        "framing": ("Security and commodity brokers, dealers, and trusts earn trading, "
                    "advisory, or fee income rather than product sales, so net income and "
                    "balance-sheet scale describe them better than gross margin."),
        "metrics": ["net_income", "eps_basic", "return_on_equity", "return_on_assets",
                    "total_assets", "stockholders_equity"],
    },
    "insurer": {
        "test": lambda sic: 6300 <= sic <= 6411,
        "key": "insurer",
        "label": "insurer",
        "leveraged_by_design": True,
        "framing": ("Insurers take in premiums and pay out claims, so their economics show "
                    "up in investment returns and reserves rather than in a gross margin."),
        "metrics": ["revenue", "net_income", "eps_basic", "return_on_equity",
                    "total_assets", "stockholders_equity"],
    },
    "reit": {
        "test": lambda sic: 6500 <= sic <= 6599,
        "key": "reit",
        "label": "real-estate company",
        "leveraged_by_design": False,
        "framing": ("Property companies report rental income and carry large asset bases, "
                    "so returns on assets say more than an operating margin would."),
        "metrics": ["revenue", "net_income", "eps_basic", "return_on_assets",
                    "total_assets", "stockholders_equity"],
    },
    "investment": {
        "test": lambda sic: 6722 <= sic <= 6799,
        "key": "investment",
        "label": "investment company",
        "leveraged_by_design": False,
        "framing": ("Investment vehicles report gains on holdings rather than trading "
                    "revenue, so income can swing with markets rather than operations."),
        "metrics": ["net_income", "eps_basic", "return_on_equity",
                    "total_assets", "stockholders_equity"],
    },
}
OPERATING = {
    "key": "operating",
    "label": "operating company",
    "framing": None,
    "metrics": ["revenue", "gross_profit", "operating_income", "net_income",
                "eps_basic", "shares_outstanding"],
}

METRIC_INFO = {
    "revenue": ("Revenue", "All money taken in from sales, before any costs are subtracted. The top line."),
    "gross_profit": ("Gross profit", "Revenue minus the direct cost of producing what was sold. What is left to cover everything else."),
    "operating_income": ("Operating income", "Profit from running the business itself \u2014 after wages, R&D and overheads, but before interest, investments and tax."),
    "net_income": ("Net income", "The bottom line: what remains after every cost, including tax and anything unrelated to normal operations."),
    "eps_basic": ("EPS (basic)", "Net income divided by shares outstanding \u2014 the profit attributable to one share."),
    "shares_outstanding": ("Shares outstanding", "How many shares exist. A falling count means buybacks; a rising one means dilution."),
    "return_on_equity": ("Return on equity", "Profit as a share of what shareholders have put in. The headline measure of how hard a bank makes its capital work."),
    "return_on_assets": ("Return on assets", "Profit as a share of everything the company holds. Low single digits is normal for a bank, which operates on borrowed money."),
    "total_assets": ("Total assets", "Everything the company owns \u2014 cash, loans, securities, property."),
    "stockholders_equity": ("Stockholders' equity", "The shareholders\u2019 residual claim: assets minus liabilities."),
}


def _filer_class(sic: str | None) -> dict:
    try:
        code = int(sic)
    except (TypeError, ValueError):
        return OPERATING
    for spec in FILER_CLASSES.values():
        if spec["test"](code):
            return spec
    return OPERATING


def _fmt_metric(key, value):
    if value is None:
        return "—"
    if key == "eps_basic":
        return f"${value:,.2f}"
    if key in ("return_on_equity", "return_on_assets", "gross_margin",
               "operating_margin", "net_margin", "fcf_margin"):
        return _fmt_pct(value, 2 if key in ("return_on_equity", "return_on_assets") else 1)
    if key == "shares_outstanding":
        return _fmt_num(value)
    if key in ("current_ratio", "debt_to_equity"):
        return _fmt_ratio(value)
    return _fmt_usd(value)


def _metric_rows(latest: dict, spec: dict) -> tuple[list[dict], list[str]]:
    """(rows worth showing, names of the ones this filer never reports)."""
    shown, missing = [], []
    for key in spec["metrics"]:
        name, definition = METRIC_INFO[key]
        v = latest.get(key)
        if v is None:
            missing.append(name)
            continue
        value = _fmt_metric(key, v)
        row = {"name": name, "definition": definition, "value": value, "key": key}
        if key == "revenue" and latest.get("revenue_yoy") is not None:
            row["delta"] = _fmt_signed_pct(latest["revenue_yoy"]) + " vs a year ago"
            row["dir"] = "up" if latest["revenue_yoy"] >= 0 else "down"
        if key == "net_income" and latest.get("net_income_yoy") is not None:
            row["delta"] = _fmt_signed_pct(latest["net_income_yoy"]) + " vs a year ago"
            row["dir"] = "up" if latest["net_income_yoy"] >= 0 else "down"
        if key in ("return_on_equity", "return_on_assets"):
            row["sub"] = "this period, not annualised"
        if key == "gross_profit" and latest.get("gross_margin") is not None:
            row["sub"] = _fmt_pct(latest["gross_margin"]) + " of revenue"
        if key == "operating_income" and latest.get("operating_margin") is not None:
            row["sub"] = _fmt_pct(latest["operating_margin"]) + " of revenue"
        shown.append(row)
    return shown, missing


def _margin_bars(latest: dict) -> list[dict]:
    """Compact horizontal profitability & return bars for Overview (no KPI duplication)."""
    candidates = [
        ("Gross margin", latest.get("gross_margin")),
        ("Operating margin", latest.get("operating_margin")),
        ("Net margin", latest.get("net_margin")),
        ("Free cash flow margin", latest.get("fcf_margin")),
    ]
    bars = []
    for label, val in candidates:
        if val is None:
            continue
        pct = float(val) * 100.0
        bars.append({
            "label": label,
            "value_fmt": _fmt_pct(val),
            "width_pct": round(min(100.0, max(2.0, abs(pct))), 1),
            "neg": pct < 0,
        })
    if not bars:
        for label, val in (
            ("Return on equity", latest.get("return_on_equity")),
            ("Return on assets", latest.get("return_on_assets")),
        ):
            if val is None:
                continue
            pct = float(val) * 100.0
            bars.append({
                "label": label,
                "value_fmt": _fmt_pct(val, 2),
                "width_pct": round(min(100.0, max(2.0, abs(pct) * 2.5)), 1),
                "neg": pct < 0,
            })
    return bars


def _cash_and_balance_details(latest: dict, lcm: dict | None, spec: dict) -> list[dict]:
    """Surface stored cash-flow, TTM, liquidity, and bank-specific figures."""
    items: list[dict] = []
    is_bank = spec.get("key") in ("bank", "broker")

    def add(label: str, val, fmt=_fmt_usd, *, sub: str | None = None):
        if val is None:
            return
        items.append({"label": label, "value": fmt(val), "sub": sub})

    if is_bank:
        add("Net interest income", latest.get("net_interest_income"))
        add("Interest income", latest.get("interest_income"))
        add("Non-interest income", latest.get("noninterest_income"))
        add("Deposits", latest.get("deposits"))
        add("Loans receivable", latest.get("loans_receivable"))
        add("Cash & equivalents", latest.get("cash"))
    else:
        add("Operating cash flow", latest.get("operating_cash_flow"))
        add("Capital expenditures", latest.get("capex"))
        fcf_sub = (_fmt_pct(latest["fcf_margin"]) + " of revenue"
                   if latest.get("fcf_margin") is not None else None)
        add("Free cash flow", latest.get("free_cash_flow"), sub=fcf_sub)
        if lcm:
            add("TTM revenue", lcm.get("ttm_revenue"), sub="latest 4 quarters")
            add("TTM free cash flow", lcm.get("ttm_fcf"), sub="latest 4 quarters")
        add("EBITDA", latest.get("ebitda"), sub="operating income + D&A")
        add("Cash & equivalents", latest.get("cash"))
        add("Long-term debt", latest.get("long_term_debt"))
        add("Net debt", latest.get("net_debt"), sub="debt minus cash")
        add("Current ratio", latest.get("current_ratio"), _fmt_ratio, sub="current assets / liabilities")
        add("Stock-based comp", latest.get("stock_based_comp"))
        add("Share repurchases", latest.get("share_repurchases"))
        add("Dividends paid", latest.get("dividends_paid"))

    return items


# ── charts: inline SVG, no dependencies ──────────────────────────────────────

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _short_label(pe: str) -> str:
    try:
        return f"{_MONTHS[int(pe[5:7]) - 1]} {pe[2:4]}"
    except (ValueError, IndexError):
        return pe[:7]


def _fmt_usd_compact(n):
    if n is None:
        return "—"
    a, sign = abs(n), "-" if n < 0 else ""
    if a >= 1e12:
        return f"{sign}${a / 1e12:,.1f}T"
    if a >= 1e9:
        return f"{sign}${a / 1e9:,.1f}B"
    if a >= 1e6:
        return f"{sign}${a / 1e6:,.0f}M"
    return f"{sign}${a:,.0f}"


def _bar_chart(periods: list[dict], key: str, label: str = "Values",
               width=560, height=152, *, basis_pref: str = "auto",
               max_bars: int = CHART_PERIODS, compact: bool = False) -> dict | None:
    """Bars for one metric over time, oldest left, ALL THE SAME PERIOD LENGTH."""
    quarters = [p for p in periods if p.get("fp") != "FY"]
    annual = [p for p in periods if p.get("fp") == "FY"]
    if basis_pref == "annual":
        chosen = annual if len([p for p in annual if p.get(key) is not None]) >= 2 else quarters
    elif basis_pref == "quarterly":
        chosen = quarters if len([p for p in quarters if p.get(key) is not None]) >= 2 else annual
    else:
        chosen = quarters if len([p for p in quarters if p.get(key) is not None]) >= 2 else annual
    basis = "quarterly" if chosen is quarters else "annual"
    chosen = chosen[:max_bars]
    fmt_fn = _fmt_usd_compact if compact else _fmt_usd

    pts = [(p["period_end"], p.get(key), p.get("fp")) for p in reversed(chosen)
           if p.get(key) is not None]
    if len(pts) < 2:
        return None
    vals = [v for _, v, _ in pts]
    hi, lo = max(vals), min(vals)
    hi = max(hi, 0)
    lo = min(lo, 0)
    span = (hi - lo) or 1
    pad_l, pad_t, pad_b = 4, 14, 16
    bw = (width - pad_l * 2) / len(pts)

    def y_of(v):
        return (height - pad_b) - ((v - lo) / span) * (height - pad_b - pad_t)

    zero_y = y_of(0)
    bars = []
    for i, (pe, v, fp) in enumerate(pts):
        y_val = y_of(v)
        top, h = min(y_val, zero_y), abs(y_val - zero_y)
        bars.append({
            "x": round(pad_l + i * bw + bw * 0.15, 1),
            "y": round(top, 1),
            "w": round(bw * 0.7, 1),
            "h": round(max(h, 1.5), 1),
            "neg": v < 0,
            "annual": fp == "FY",
            "label": pe[:4] if fp == "FY" else _short_label(pe),
            "value": fmt_fn(v),
            "cx": round(pad_l + i * bw + bw / 2, 1),
            "vy": round(y_val - 4 if v >= 0 else y_val + 10, 1),
            "latest": i == len(pts) - 1,
        })
    return {"bars": bars, "width": width, "height": height, "basis": basis,
            "zero_y": round(zero_y, 1),
            "hi_label": f"top value {_fmt_usd(hi)}" if hi > 0 else None,
            "hi_y": round(y_of(hi), 1),
            "take": bars_takeaway(label, vals, basis)}


def _line_chart(periods: list[dict], key: str, width=560, height=118,
                *, basis_pref: str = "auto") -> dict | None:
    """Margin trend as a polyline, with a dashed zero line when it crosses."""
    q = [p for p in periods if p.get("fp") != "FY"]
    a = [p for p in periods if p.get("fp") == "FY"]
    if basis_pref == "annual" and len([p for p in a if p.get(key) is not None]) >= 3:
        src = a[:CHART_PERIODS]
    elif len([p for p in q if p.get(key) is not None]) >= 3:
        src = q[:CHART_PERIODS]
    else:
        src = periods[:CHART_PERIODS]
    pts = [(p["period_end"], p.get(key)) for p in reversed(src) if p.get(key) is not None]
    if len(pts) < 3:
        return None
    vals = [v for _, v in pts]
    hi, lo = max(vals), min(vals)
    if hi == lo:
        hi, lo = hi + 0.01, lo - 0.01
    span = hi - lo
    pad = 6
    step = (width - pad * 2) / (len(pts) - 1)
    coords = [(round(pad + i * step, 1),
               round((height - pad) - ((v - lo) / span) * (height - pad * 2), 1))
              for i, (_, v) in enumerate(pts)]
    zero_y = None
    if lo < 0 < hi:
        zero_y = round((height - pad) - ((0 - lo) / span) * (height - pad * 2), 1)
    hi_y = round((height - pad) - ((hi - lo) / span) * (height - pad * 2), 1)
    lo_y = round((height - pad) - ((lo - lo) / span) * (height - pad * 2), 1)
    return {"points": " ".join(f"{x},{y}" for x, y in coords),
            "dots": [{"x": x, "y": y, "value": _fmt_pct(v), "label": pe[:7]}
                     for (x, y), (pe, v) in zip(coords, pts)],
            "first": {"x": coords[0][0], "y": coords[0][1],
                      "value": _fmt_pct(vals[0]), "label": _short_label(pts[0][0])},
            "last": {"x": coords[-1][0], "y": coords[-1][1],
                     "value": _fmt_pct(vals[-1]), "label": _short_label(pts[-1][0])},
            "width": width, "height": height, "zero_y": zero_y,
            "hi": _fmt_pct(hi), "lo": _fmt_pct(lo), "hi_y": hi_y, "lo_y": lo_y,
            "take": line_takeaway(vals)}


def _filing_pulse(con, days: int = 30) -> dict | None:
    """Compact 30-day bar sparkline of daily 10-K/10-Q/20-F volume for Landing."""
    try:
        latest_row = con.execute(
            "SELECT max(filing_date) FROM filings WHERE form IN ('10-K','10-Q','20-F')"
        ).fetchone()
        if not latest_row or not latest_row[0]:
            return None
        end_d = date.fromisoformat(latest_row[0][:10])
        start_d = end_d - timedelta(days=days - 1)
        counts = {
            r[0]: int(r[1])
            for r in con.execute(
                "SELECT filing_date, count(*) FROM filings "
                "WHERE form IN ('10-K','10-Q','20-F') AND filing_date >= ? AND filing_date <= ? "
                "GROUP BY filing_date",
                (start_d.isoformat(), end_d.isoformat()),
            )
        }
        if not counts:
            return None
        series = []
        total = 0
        for i in range(days):
            d = (start_d + timedelta(days=i)).isoformat()
            c = counts.get(d, 0)
            total += c
            series.append((d, c))
        mx = max((c for _, c in series), default=1) or 1
        w, h = 240, 34
        bw = w / days
        bars = [
            {
                "x": round(i * bw + 0.8, 1),
                "y": round(h - max(1.5, (c / mx) * (h - 4)), 1),
                "w": round(max(2.0, bw - 1.6), 1),
                "h": round(max(1.5, (c / mx) * (h - 4)), 1),
                "day": d,
                "count": c,
            }
            for i, (d, c) in enumerate(series)
        ]
        return {"bars": bars, "width": w, "height": h, "total": total, "days": days,
                "start": start_d.isoformat(), "end": end_d.isoformat()}
    except (sqlite3.Error, ValueError):
        return None


NEWS_DAYS = 7  # Stays within the indexed gal_recent window.

_NEWS_PUB_CACHE_MAX = 256
_NEWS_PUB_CACHE: OrderedDict = OrderedDict()
_NEWS_PUB_LOCK = threading.Lock()


def clear_news_pub_cache():
    with _NEWS_PUB_LOCK:
        _NEWS_PUB_CACHE.clear()


def _news_pub_get(key):
    with _NEWS_PUB_LOCK:
        hit = _NEWS_PUB_CACHE.get(key)
        if hit is None:
            return None
        _NEWS_PUB_CACHE.move_to_end(key)
        return copy.deepcopy(hit)


def _news_pub_put(key, value):
    with _NEWS_PUB_LOCK:
        _NEWS_PUB_CACHE[key] = copy.deepcopy(value)
        _NEWS_PUB_CACHE.move_to_end(key)
        while len(_NEWS_PUB_CACHE) > _NEWS_PUB_CACHE_MAX:
            _NEWS_PUB_CACHE.popitem(last=False)


def _clean_news_query(company_name: str) -> str:
    name = (company_name or "").strip()
    query = re.sub(r"[, ]+\b(incorporated|inc|corporation|corp|limited|ltd|plc)\.?$",
                   "", name, flags=re.I)
    if len(query) < 3:
        query = name
    return query


def _news_cache_key(company_name: str):
    query = _clean_news_query(company_name)
    if not query or "%" in query or "_" in query:
        return None, ""
    pub_root = reader_publication.configured_root()
    pub_gen = reader_publication.generation(pub_root) if pub_root else None
    if pub_root and pub_gen:
        return (str(pub_root.resolve()), pub_gen, query.casefold()), query
    return None, query


def _news_for(company_name: str) -> list[dict] | None:
    """Search the resolved SEC name. None means the local feed was unavailable."""
    import duckdb
    from flask import current_app, g

    from routes.api_feed import api_articles

    cache_key, query = _news_cache_key(company_name)
    if not query:
        return []
    if cache_key:
        cached = _news_pub_get(cache_key)
        if cached is not None:
            return cached

    params = dict(q=query, hours=NEWS_DAYS * 24, order="date", rollup=0,
                  per_page=NEWS_LIMIT, linked_headlines=1)
    with current_app.test_request_context("/api/articles", query_string=params):
        g.setdefault("_req_phases", {})
        try:
            response = current_app.make_response(api_articles())
        except duckdb.Error:
            log.exception("Recent coverage unavailable")
            return None
        if response.status_code != 200:
            return None
        articles = response.get_json()["articles"]
        if cache_key:
            _news_pub_put(cache_key, articles)
        return articles


def _peer_benchmarks(con, company: dict, latest: dict, spec: dict | None = None) -> list[dict]:
    """Build deterministic inline-SVG interquartile range bars from sector_stats."""
    sic = (company.get("sic") or "").strip()
    if not sic:
        return []
    is_fin = (spec or _filer_class(sic)).get("key") in ("bank", "broker", "insurer", "reit", "investment")
    if is_fin:
        specs = [
            ("return_on_equity", "Return on equity", "sector_roe_pct", 2),
            ("return_on_assets", "Return on assets", "sector_roa_pct", 2),
            ("net_margin", "Net margin", "sector_net_margin_pct", 1),
        ]
    else:
        specs = [
            ("gross_margin", "Gross margin", "sector_gross_margin_pct", 1),
            ("operating_margin", "Operating margin", "sector_operating_margin_pct", 1),
            ("net_margin", "Net margin", "sector_net_margin_pct", 1),
            ("fcf_margin", "Free cash flow margin", None, 1),
        ]
    out: list[dict] = []
    try:
        for metric_key, label, pct_col, dp in specs:
            val = latest.get(metric_key)
            if val is None:
                continue
            row = con.execute(
                """
                SELECT p25, p50, p75, n, period_end
                FROM sector_stats
                WHERE sic = ? AND metric = ? AND n >= 5
                  AND p25 IS NOT NULL AND p50 IS NOT NULL AND p75 IS NOT NULL
                ORDER BY (period_end = ?) DESC, period_end DESC
                LIMIT 1
                """,
                (sic, metric_key, latest.get("period_end") or ""),
            ).fetchone()
            if not row:
                continue
            p25, p50, p75, n_peers = float(row["p25"]), float(row["p50"]), float(row["p75"]), int(row["n"])
            if p75 < p25:
                continue
            lo = min(p25, val) - max(0.02, (p75 - p25) * 0.25)
            hi = max(p75, val) + max(0.02, (p75 - p25) * 0.25)
            span = (hi - lo) or 0.1
            pad_l, pad_r, width = 18.0, 18.0, 560.0
            usable = width - pad_l - pad_r

            def x_of(v: float) -> float:
                return round(pad_l + max(0.0, min(1.0, (v - lo) / span)) * usable, 1)

            x25, x50, x75, xco = x_of(p25), x_of(p50), x_of(p75), x_of(val)
            pct = latest.get(pct_col) if pct_col else None
            pct_label = None
            if pct is not None:
                p_int = max(1, min(99, int(round(float(pct) * 100))))
                suffix = "th" if 11 <= p_int <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(p_int % 10, "th")
                pct_label = f"{p_int}{suffix} percentile"
            out.append({
                "label": label,
                "value_fmt": _fmt_pct(val, dp),
                "p25_fmt": _fmt_pct(p25, dp),
                "p50_fmt": _fmt_pct(p50, dp),
                "p75_fmt": _fmt_pct(p75, dp),
                "peers_n": n_peers,
                "percentile": pct_label,
                "x25": x25,
                "x50": x50,
                "x75": x75,
                "band_w": round(max(4.0, x75 - x25), 1),
                "xco": xco,
                "width": int(width),
            })
    except sqlite3.Error:
        return []
    return out


def _industry_peers(con, company: dict, limit: int = 6) -> list[dict]:
    """Top peers in the same SIC from latest_company_metrics (for lateral discovery)."""
    sic = (company.get("sic") or "").strip()
    if not sic or not _has_lcm(con):
        return []
    try:
        rows = con.execute(
            """
            SELECT cik, ticker, name, period_end, fp, fy, revenue, revenue_yoy,
                   net_income, net_margin, return_on_equity, total_assets
            FROM latest_company_metrics
            WHERE sic = ? AND cik <> ? AND ticker IS NOT NULL AND ticker <> ''
            ORDER BY COALESCE(revenue, total_assets) DESC
            LIMIT ?
            """,
            (sic, company["cik"], limit),
        ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.Error:
        return []


def _provenance_rows(con, cik: int, period_end: str, fp: str) -> list[dict]:
    """Auditable XBRL concept provenance from fact_ledger for the latest period."""
    if not _has_table(con, "fact_ledger"):
        return []
    try:
        rows = con.execute(
            """
            SELECT metric, taxonomy, concept, filed_date, accession, method, value
            FROM fact_ledger
            WHERE cik = ? AND period_end = ? AND fp = ? AND is_latest = 1
            ORDER BY metric ASC
            LIMIT 24
            """,
            (cik, period_end, fp),
        ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.Error:
        return []


def _landing_stats(con) -> dict:
    """Compact deterministic counts for the landing masthead."""
    try:
        if _has_lcm(con):
            r = con.execute(
                "SELECT count(*), max(latest_filing_date) FROM latest_company_metrics"
            ).fetchone()
            return {"tracked_companies": r[0], "latest_filed": r[1]}
        tracked = con.execute("SELECT count(DISTINCT cik) FROM snapshots").fetchone()[0]
        latest_filed = con.execute(
            "SELECT max(filing_date) FROM filings WHERE form IN ('10-K', '10-Q')"
        ).fetchone()[0]
        return {"tracked_companies": tracked, "latest_filed": latest_filed}
    except sqlite3.Error:
        return {"tracked_companies": 0, "latest_filed": None}


def _derive_rows(con, cik: int) -> dict:
    return {(r["period_end"], r["fp"]): dict(r) for r in con.execute(
        "SELECT * FROM derived WHERE cik = ?", (cik,))}


def _format_lcm_card(row: dict) -> dict:
    card = {
        "cik": row["cik"],
        "name": row["name"],
        "ticker": row.get("ticker"),
        "form": row.get("latest_form"),
        "filing_date": row.get("latest_filing_date"),
        "report_period": row.get("latest_report_period") or row.get("period_end"),
        "filer_class": row.get("filer_class"),
        "sic": row.get("sic"),
        "sic_description": row.get("sic_description"),
        "_from_lcm": True,
    }
    if row.get("revenue") is not None:
        card["metric"] = _fmt_usd(row["revenue"])
        card["metric_label"] = "Revenue"
        yoy = row.get("revenue_yoy")
    elif row.get("net_income") is not None:
        card["metric"] = _fmt_usd(row["net_income"])
        card["metric_label"] = "Net income"
        yoy = row.get("net_income_yoy")
    else:
        card["metric"] = "—"
        card["metric_label"] = "No parsed figures"
        yoy = None
    if yoy is not None:
        card["metric_delta"] = _fmt_signed_pct(yoy) + " YoY"
        card["metric_dir"] = "up" if yoy >= 0 else "down"
    return card


def _filing_cards(con, *, sort: str = "filed_desc", limit: int = 12,
                  offset: int = 0) -> tuple[list[dict], int]:
    """One latest 10-K/10-Q/20-F per company, backed by latest_company_metrics when available."""
    sort = sort if sort in LANDING_SORTS else "filed_desc"
    if _has_lcm(con):
        lcm_order = LANDING_SORTS[sort][2]
        rows = [
            dict(r) for r in con.execute(
                f"SELECT * FROM latest_company_metrics "
                f"WHERE latest_filing_date IS NOT NULL AND latest_filing_date <> '' "
                f"ORDER BY {lcm_order} LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        ]
        total = con.execute(
            "SELECT count(*) FROM latest_company_metrics "
            "WHERE latest_filing_date IS NOT NULL AND latest_filing_date <> ''"
        ).fetchone()[0]
        if total > 0:
            return [_format_lcm_card(r) for r in rows], total

    order = LANDING_SORTS[sort][1]
    sql = """WITH ranked AS (
        SELECT f.*, row_number() over (PARTITION BY f.cik ORDER BY f.filing_date DESC, f.accession DESC) rn
        FROM filings f WHERE f.form IN ('10-K','10-Q')
      ) SELECT r.*, c.name, COALESCE((SELECT ticker FROM tickers t WHERE t.cik=r.cik ORDER BY is_primary DESC LIMIT 1),c.ticker) ticker
      FROM ranked r JOIN companies c ON c.cik=r.cik WHERE r.rn=1
      ORDER BY """ + order + " LIMIT ? OFFSET ?"
    count_sql = """WITH ranked AS (
        SELECT cik, row_number() over (PARTITION BY cik ORDER BY filing_date DESC, accession DESC) rn
        FROM filings WHERE form IN ('10-K','10-Q')
      ) SELECT count(*) FROM ranked r JOIN companies c ON c.cik=r.cik WHERE r.rn=1"""
    cards = [dict(r) for r in con.execute(sql, (limit, offset)).fetchall()]
    return cards, con.execute(count_sql).fetchone()[0]


def _add_card_metrics(con, cards: list[dict], *, collect_changes: bool = False) -> list[dict]:
    """Attach only values stored in SEC snapshots; skips N+1 queries on materialized cards."""
    if not collect_changes and cards and all(c.get("_from_lcm") for c in cards):
        return []
    notable = []
    for card in cards:
        if card.get("_from_lcm") and not collect_changes:
            continue
        rows = [dict(r) for r in con.execute(
            "SELECT s.*, d.* FROM snapshots s LEFT JOIN derived d USING(cik,period_end,fp) "
            "WHERE s.cik=? ORDER BY s.period_end DESC LIMIT 2", (card["cik"],))]
        if not rows:
            card["metric"], card["metric_label"] = "—", "No parsed figures"
            continue
        if not card.get("_from_lcm"):
            card["metric"] = (_fmt_usd(rows[0].get("revenue")) if rows[0].get("revenue") is not None
                              else _fmt_usd(rows[0].get("net_income")))
            card["metric_label"] = "Revenue" if rows[0].get("revenue") is not None else "Net income"
            yoy = rows[0].get("revenue_yoy") if rows[0].get("revenue") is not None else rows[0].get("net_income_yoy")
            if yoy is not None:
                card["metric_delta"] = _fmt_signed_pct(yoy) + " YoY"
                card["metric_dir"] = "up" if yoy >= 0 else "down"
        if collect_changes and len(rows) > 1:
            change = _notable_change(rows[0], rows[1])
            if change:
                notable.append({**card, "change": change})
    return notable


def _notable_updates_fast(con, limit: int = 8) -> list[dict]:
    """Scan recent filings via latest_company_metrics + derived in one query (<10ms)."""
    rows = con.execute(
        """
        SELECT l.*, d.rev_growth_is_best, d.decline_streak, d.net_margin_yoy_pp
        FROM latest_company_metrics l
        LEFT JOIN derived d ON d.cik = l.cik AND d.period_end = l.period_end AND d.fp = l.fp
        WHERE l.latest_filing_date IS NOT NULL AND l.latest_filing_date <> ''
        ORDER BY l.latest_filing_date DESC, l.name COLLATE NOCASE ASC
        LIMIT 80
        """
    ).fetchall()
    out = []
    for r in rows:
        rd = dict(r)
        change = _notable_change(rd, {})
        if not change:
            continue
        card = _format_lcm_card(rd)
        card["change"] = change
        out.append(card)
        if len(out) >= limit:
            break
    return out


def _metric_table_rows(con, *, sort: str = "revenue_desc", direction: str | None = None,
                       filer_class: str = "", sic: str = "", q: str = "",
                       limit: int = LANDING_PAGE_SIZE, offset: int = 0) -> tuple[list[dict], int]:
    """Latest quarterly metrics per company, materialized & filterable by class/SIC/search."""
    sort = sort if sort in METRIC_SORTS else "revenue_desc"
    spec = METRIC_SORTS[sort]
    eff_dir = direction if direction in ("asc", "desc") else spec[3]

    if _has_lcm(con):
        col = spec[2]
        order_expr = (f"name COLLATE NOCASE {'ASC' if eff_dir == 'asc' else 'DESC'}"
                      if col == "name" else f"{col} {'ASC' if eff_dir == 'asc' else 'DESC'}")
        conds = ["fp <> 'FY'"]
        params: list = []
        if filer_class and filer_class in {k for k, _ in FILER_CLASS_OPTIONS if k}:
            conds.append("filer_class = ?")
            params.append(filer_class)
        if sic and sic.isdigit():
            conds.append("sic = ?")
            params.append(sic)
        if q:
            like = f"%{q.strip()}%"
            conds.append("(name LIKE ? OR ticker LIKE ?)")
            params.extend([like, like])
        where = "WHERE " + " AND ".join(conds)
        total = con.execute(f"SELECT count(*) FROM latest_company_metrics {where}", params).fetchone()[0]
        rows = [
            dict(r) for r in con.execute(
                f"SELECT * FROM latest_company_metrics {where} "
                f"ORDER BY ({col} IS NULL) ASC, {order_expr} LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
        ]
        return rows, total

    order = spec[1]
    cte = """WITH latest AS (
        SELECT s.*, row_number() over (PARTITION BY s.cik ORDER BY s.period_end DESC) rn
        FROM snapshots s WHERE s.fp <> 'FY'
      ) """
    sql = cte + """SELECT s.*, d.revenue_yoy, d.net_margin, d.return_on_equity, d.return_on_assets,
        c.name, COALESCE((SELECT ticker FROM tickers t WHERE t.cik=s.cik ORDER BY is_primary DESC LIMIT 1),c.ticker) ticker
      FROM latest s JOIN companies c ON c.cik=s.cik
      LEFT JOIN derived d USING(cik,period_end,fp)
      WHERE s.rn=1
      ORDER BY (""" + order.split()[0] + " IS NULL) ASC, " + order + " LIMIT ? OFFSET ?"
    count_sql = cte + "SELECT count(*) FROM latest s JOIN companies c ON c.cik=s.cik WHERE s.rn=1"
    rows = [dict(row) for row in con.execute(sql, (limit, offset)).fetchall()]
    return rows, con.execute(count_sql).fetchone()[0]


def _notable_change(period: dict, prior: dict) -> str | None:
    """Conservative templates over stored financial inputs; never a percent ranking."""
    if prior and period.get("net_income") is not None and period["net_income"] < 0 and (prior.get("net_income") or 0) >= 0:
        return "Reported a net loss after a profitable comparable period"
    if period.get("rev_growth_is_best") and period.get("revenue_yoy") is not None:
        return f"Reported its highest stored comparable revenue growth: {_fmt_signed_pct(period['revenue_yoy'])} YoY"
    if (period.get("decline_streak") or 0) >= 2:
        return f"Revenue has declined year over year for {period['decline_streak']} comparable periods"
    if period.get("net_margin_yoy_pp") is not None and abs(period["net_margin_yoy_pp"]) >= 3.0:
        return f"Net margin changed {_fmt_signed_pct(period['net_margin_yoy_pp'] / 100.0)} percentage points from the comparable period"
    if period.get("net_margin_yoy_pp") is not None and 0.03 <= abs(period["net_margin_yoy_pp"]) < 1.0:
        return f"Net margin changed {_fmt_signed_pct(period['net_margin_yoy_pp'])} percentage points from the comparable period"
    return None


def _landing_data(con) -> tuple[list[dict], list[dict]]:
    try:
        cards, _ = _filing_cards(con)
        if _has_lcm(con):
            return cards, _notable_updates_fast(con, limit=8)
        notable = _add_card_metrics(con, cards, collect_changes=True)
        return cards, notable[:8]
    except sqlite3.Error as e:
        log.warning("SEC landing query failed: %s", e)
        return [], []


def _company_context(con, cik: int) -> tuple[dict | None, list[dict]]:
    context = con.execute("SELECT * FROM company_context WHERE cik=?", (cik,)).fetchone()
    filings = [dict(r) for r in con.execute("SELECT * FROM filings WHERE cik=? ORDER BY filing_date DESC LIMIT 5", (cik,))]
    return (dict(context) if context else None), filings


def _load_compare(con, raw: str) -> list[dict]:
    """Load 1-3 companies for side-by-side comparison (/sec-analysis?compare=AAPL,MSFT)."""
    terms = [t.strip() for t in re.split(r"[,;\s]+", raw or "") if t.strip()][:3]
    seen: set[int] = set()
    items: list[dict] = []
    has_lcm = _has_lcm(con)
    for t in terms:
        hits = company_search(con, t, limit=1)
        if not hits:
            continue
        co = dict(hits[0])
        if co["cik"] in seen:
            continue
        seen.add(co["cik"])
        snaps = [dict(r) for r in con.execute(
            "SELECT * FROM snapshots WHERE cik = ? ORDER BY period_end DESC LIMIT 16",
            (co["cik"],),
        )]
        if not snaps:
            continue
        der = _derive_rows(con, co["cik"])
        for p in snaps:
            d = der.get((p["period_end"], p["fp"]), {})
            p.update({k: v for k, v in d.items() if k not in ("cik", "period_end", "fp")})
        lcm = None
        if has_lcm:
            lr = con.execute("SELECT * FROM latest_company_metrics WHERE cik = ?", (co["cik"],)).fetchone()
            lcm = dict(lr) if lr else None
        spec = _filer_class(co.get("sic"))
        items.append({
            "company": co,
            "spec": spec,
            "latest": snaps[0],
            "lcm": lcm or {},
            "rev_chart": _bar_chart(snaps, "revenue", "Revenue", width=360, height=118, max_bars=6, compact=True),
            "ni_chart": _bar_chart(snaps, "net_income", "Net income", width=360, height=118, max_bars=6, compact=True),
        })
    return items


# ── Lightweight JSON helpers for progressive enhancement ─────────────────────

@bp.route("/api/sec/suggest")
def api_sec_suggest():
    from flask import jsonify

    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify({"results": []})
    try:
        limit = max(1, min(12, int(request.args.get("limit", "8"))))
    except ValueError:
        limit = 8
    con = _connect()
    if con is None:
        return jsonify({"results": []})
    try:
        hits = company_search(con, q, limit=limit)
        out = [
            {
                "cik": h["cik"],
                "ticker": h.get("ticker") or "",
                "name": h.get("name") or "",
                "sic": h.get("sic") or "",
                "sic_description": h.get("sic_description") or "",
                "filer_class": _filer_class(h.get("sic"))["label"],
            }
            for h in hits
        ]
        return jsonify({"results": out})
    finally:
        con.close()


@bp.route("/api/sec/news")
def api_sec_news():
    from flask import jsonify

    term = (request.args.get("ticker") or "").strip()
    if not term:
        return jsonify({"available": False, "news_days": NEWS_DAYS, "articles": []}), 400
    con = _connect()
    if con is None:
        return jsonify({"available": False, "news_days": NEWS_DAYS, "articles": []}), 503
    try:
        hits = company_search(con, term, limit=1)
        if not hits:
            return jsonify({"available": False, "news_days": NEWS_DAYS, "articles": []}), 404
        name = hits[0]["name"]
    finally:
        con.close()
    articles = _news_for(name)
    return jsonify({
        "available": articles is not None,
        "news_days": NEWS_DAYS,
        "articles": articles or [],
    })


# ── Main HTML route ──────────────────────────────────────────────────────────

@bp.route("/sec-analysis")
def sec_analysis():
    term = (request.args.get("ticker") or "").strip()
    compare_raw = (request.args.get("compare") or "").strip()
    mode = request.args.get("mode") if request.args.get("mode") in ("overview", "research") else "overview"
    period_view = request.args.get("period") if request.args.get("period") in ("all", "quarterly", "annual") else "all"
    browse = request.args.get("browse") == "all"
    metric_view = request.args.get("view") == "metrics"
    sort = request.args.get("sort") if request.args.get("sort") in LANDING_SORTS else "filed_desc"
    metric_sort = request.args.get("metric_sort") if request.args.get("metric_sort") in METRIC_SORTS else "revenue_desc"
    metric_dir = request.args.get("dir") if request.args.get("dir") in ("asc", "desc") else METRIC_SORTS[metric_sort][3]
    filer_filter = (request.args.get("filer_class") or "").strip().lower()
    if filer_filter not in {k for k, _ in FILER_CLASS_OPTIONS}:
        filer_filter = ""
    sic_filter = (request.args.get("sic") or "").strip()
    if sic_filter and not sic_filter.isdigit():
        sic_filter = ""
    table_q = (request.args.get("q") or "").strip()[:60]
    try:
        browse_page = max(1, int(request.args.get("page", "1")))
    except ValueError:
        browse_page = 1

    ctx = {
        "ticker": term, "compare_raw": compare_raw, "compare_items": [], "compare_rows": [],
        "suggested": SUGGESTED, "company": None, "periods": [],
        "latest": None, "error": None, "as_of": None, "alternatives": [],
        "observations": [], "matched_by": None, "news": [], "news_async": False,
        "news_days": NEWS_DAYS,
        "rev_chart": None, "ni_chart": None, "margin_chart": None,
        "overview_chart": None, "overview_chart_title": None, "overview_chart_cls": None,
        "peer_benchmarks": [], "industry_peers": [],
        "margin_bars": [], "cash_details": [], "provenance_rows": [],
        "landing_stats": {"tracked_companies": 0, "latest_filed": None},
        "filing_pulse": None,
        "metric_rows": [], "missing_metrics": [], "filer_label": None,
        "filer_key": None, "filer_framing": None, "bs": None,
        "recent_filings": [], "top_updates": [], "mode": mode, "period_view": period_view,
        "context": None,
        "browse": browse, "browse_sort": sort, "browse_sorts": LANDING_SORTS,
        "browse_page": browse_page, "browse_cards": [], "browse_total": 0,
        "metric_view": metric_view, "metric_sort": metric_sort, "metric_dir": metric_dir,
        "metric_sorts": METRIC_SORTS, "filer_filter": filer_filter,
        "filer_class_options": FILER_CLASS_OPTIONS, "sic_filter": sic_filter,
        "sic_filter_desc": None, "table_q": table_q,
        "metric_rows_table": [], "metric_total": 0,
        "filings": [], "latest_filing": None,
        "fmt_usd": _fmt_usd, "fmt_pct": _fmt_pct, "fmt_num": _fmt_num,
        "fmt_ratio": _fmt_ratio, "fmt_signed_pct": _fmt_signed_pct,
        "fmt_date_context": format_date_context,
    }

    con = _connect()
    if con is None:
        ctx["error"] = ("Financial data has not been collected yet — the pipeline "
                        "populates it on its next run.")
        return render_template("sec_analysis.html", **ctx)

    try:
        row = con.execute("SELECT val FROM meta WHERE key='data_version'").fetchone()
        ctx["as_of"] = row["val"] if row else None

        # Head-to-head comparison mode (/sec-analysis?compare=AAPL,MSFT)
        if compare_raw and not term:
            items = _load_compare(con, compare_raw)
            if not items:
                ctx["error"] = f"No companies matched “{compare_raw}”. Enter 2–3 comma-separated tickers such as AAPL,MSFT."
            else:
                ctx["compare_items"] = items
                ctx["compare_rows"] = [
                    ("Industry class", [it["spec"]["label"] for it in items], None),
                    ("Latest quarter revenue", [_fmt_usd(it["latest"].get("revenue")) for it in items], None),
                    ("TTM revenue (4Q)", [_fmt_usd(it["lcm"].get("ttm_revenue")) for it in items], None),
                    ("Revenue YoY", [_fmt_signed_pct(it["latest"].get("revenue_yoy")) or "—" for it in items],
                     [("up" if (it["latest"].get("revenue_yoy") or 0) >= 0 and it["latest"].get("revenue_yoy") is not None else ("down" if it["latest"].get("revenue_yoy") is not None else "")) for it in items]),
                    ("Operating income", [_fmt_usd(it["latest"].get("operating_income")) for it in items], None),
                    ("Net income", [_fmt_usd(it["latest"].get("net_income")) for it in items], None),
                    ("Free cash flow", [_fmt_usd(it["latest"].get("free_cash_flow")) for it in items], None),
                    ("TTM free cash flow", [_fmt_usd(it["lcm"].get("ttm_fcf")) for it in items], None),
                    ("Gross margin", [_fmt_pct(it["latest"].get("gross_margin")) for it in items], None),
                    ("Operating margin", [_fmt_pct(it["latest"].get("operating_margin")) for it in items], None),
                    ("Net margin", [_fmt_pct(it["latest"].get("net_margin")) for it in items], None),
                    ("FCF margin", [_fmt_pct(it["latest"].get("fcf_margin")) for it in items], None),
                    ("Cash & equivalents", [_fmt_usd(it["latest"].get("cash")) for it in items], None),
                    ("Net debt", [_fmt_usd(it["latest"].get("net_debt")) for it in items], None),
                    ("Total assets", [_fmt_usd(it["latest"].get("total_assets")) for it in items], None),
                    ("Return on equity", [_fmt_pct(it["latest"].get("return_on_equity"), 2) for it in items], None),
                    ("Return on assets", [_fmt_pct(it["latest"].get("return_on_assets"), 2) for it in items], None),
                ]
            return render_template("sec_analysis.html", **ctx)

        if not term:
            ctx["landing_stats"] = _landing_stats(con)
            if metric_view:
                if sic_filter:
                    srow = con.execute(
                        "SELECT sic_description FROM companies WHERE sic = ? AND sic_description IS NOT NULL LIMIT 1",
                        (sic_filter,),
                    ).fetchone()
                    ctx["sic_filter_desc"] = srow["sic_description"] if srow else None
                offset = (browse_page - 1) * LANDING_PAGE_SIZE
                rows, total = _metric_table_rows(
                    con, sort=metric_sort, direction=metric_dir,
                    filer_class=filer_filter, sic=sic_filter, q=table_q,
                    limit=LANDING_PAGE_SIZE, offset=offset,
                )
                if offset >= total and total:
                    browse_page = max(1, (total - 1) // LANDING_PAGE_SIZE + 1)
                    rows, total = _metric_table_rows(
                        con, sort=metric_sort, direction=metric_dir,
                        filer_class=filer_filter, sic=sic_filter, q=table_q,
                        limit=LANDING_PAGE_SIZE, offset=(browse_page - 1) * LANDING_PAGE_SIZE,
                    )
                ctx.update(browse_page=browse_page, metric_rows_table=rows, metric_total=total)
            elif browse:
                offset = (browse_page - 1) * LANDING_PAGE_SIZE
                cards, total = _filing_cards(con, sort=sort, limit=LANDING_PAGE_SIZE, offset=offset)
                if offset >= total and total:
                    browse_page = max(1, (total - 1) // LANDING_PAGE_SIZE + 1)
                    cards, total = _filing_cards(
                        con, sort=sort, limit=LANDING_PAGE_SIZE,
                        offset=(browse_page - 1) * LANDING_PAGE_SIZE,
                    )
                _add_card_metrics(con, cards)
                ctx.update(browse_page=browse_page, browse_cards=cards, browse_total=total)
            else:
                ctx["recent_filings"], ctx["top_updates"] = _landing_data(con)
                ctx["filing_pulse"] = _filing_pulse(con, days=30)
            return render_template("sec_analysis.html", **ctx)

        hits = company_search(con, term, limit=6)
        if not hits:
            ctx["error"] = (f"Nothing found for “{term}”. Try a ticker (AAPL), a company "
                            f"name (Apple), or part of one.")
            return render_template("sec_analysis.html", **ctx)

        best = dict(hits[0])
        if not best.get("exchange"):
            try:
                ex_row = con.execute("SELECT exchange FROM companies WHERE cik = ?", (best["cik"],)).fetchone()
                if ex_row and ex_row["exchange"]:
                    best["exchange"] = ex_row["exchange"]
            except sqlite3.Error:
                pass
        ctx["company"] = best
        ctx["alternatives"] = hits[1:]
        ctx["matched_by"] = best.get("match")

        # Fetch deeper window (up to 60 periods) so Quarterly/Annual views stay rich
        rows = con.execute(
            "SELECT * FROM snapshots WHERE cik = ? ORDER BY period_end DESC LIMIT 60",
            (best["cik"],),
        ).fetchall()
        if not rows:
            ctx["error"] = f"{best['name']} has no parsed financial periods yet."
            return render_template("sec_analysis.html", **ctx)

        der = _derive_rows(con, best["cik"])
        all_periods = []
        for r in rows:
            p = dict(r)
            d = der.get((p["period_end"], p["fp"]), {})
            p.update({k: v for k, v in d.items()
                      if k not in ("cik", "period_end", "fp")})
            months = 12 if p["fp"] == "FY" else 3
            p["label"] = f"{p['fp']} {p['fy']} · {months} months ended {p['period_end']}"
            p["short"] = f"{p['fp']} {p['fy']}"
            p["reporting_period_context"] = format_date_context(p["period_end"], label="Reporting period ended")
            all_periods.append(p)

        if period_view == "quarterly":
            shown_periods = [p for p in all_periods if p.get("fp") != "FY"][:FILTERED_PERIODS_SHOWN]
        elif period_view == "annual":
            shown_periods = [p for p in all_periods if p.get("fp") == "FY"][:FILTERED_PERIODS_SHOWN]
        else:
            shown_periods = all_periods[:PERIODS_SHOWN]

        ctx["periods"] = shown_periods or all_periods[:PERIODS_SHOWN]
        ctx["latest"] = all_periods[0]
        ctx["context"], ctx["filings"] = _company_context(con, best["cik"])
        ctx["latest_filing"] = ctx["filings"][0] if ctx["filings"] else None
        if ctx["latest_filing"]:
            ctx["latest_filing"]["filing_context"] = format_date_context(
                ctx["latest_filing"].get("filing_date"), label="Filed")
            ctx["latest_filing"]["report_context"] = format_date_context(
                ctx["latest_filing"].get("report_period"), label="Reporting period ended")
        for filing in ctx["filings"]:
            filing["filing_context"] = format_date_context(filing.get("filing_date"), label="Filed")
            filing["report_context"] = format_date_context(filing.get("report_period"), label="Reporting period ended")

        basis_pref = period_view if period_view in ("quarterly", "annual") else "auto"
        ctx["rev_chart"] = _bar_chart(all_periods, "revenue", "Revenue", basis_pref=basis_pref)
        ctx["ni_chart"] = _bar_chart(all_periods, "net_income", "Net income", basis_pref=basis_pref)
        ctx["margin_chart"] = _line_chart(all_periods, "operating_margin", basis_pref=basis_pref)

        spec = _filer_class(best.get("sic"))
        ctx["filer_label"] = spec["label"]
        ctx["filer_key"] = spec["key"]
        ctx["filer_framing"] = spec.get("framing")
        if "revenue" in spec["metrics"] and ctx["rev_chart"]:
            ctx["overview_chart"] = ctx["rev_chart"]
            ctx["overview_chart_title"] = "Revenue trend"
            ctx["overview_chart_cls"] = "rev"
        elif ctx["ni_chart"]:
            ctx["overview_chart"] = ctx["ni_chart"]
            ctx["overview_chart_title"] = "Net income trend"
            ctx["overview_chart_cls"] = "ni"
        elif ctx["rev_chart"]:
            ctx["overview_chart"] = ctx["rev_chart"]
            ctx["overview_chart_title"] = "Revenue trend"
            ctx["overview_chart_cls"] = "rev"

        lcm_row = None
        if _has_lcm(con):
            lr = con.execute("SELECT * FROM latest_company_metrics WHERE cik = ?", (best["cik"],)).fetchone()
            lcm_row = dict(lr) if lr else None

        ctx["metric_rows"], ctx["missing_metrics"] = _metric_rows(all_periods[0], spec)
        ctx["margin_bars"] = _margin_bars(all_periods[0])
        ctx["cash_details"] = _cash_and_balance_details(all_periods[0], lcm_row, spec)
        ctx["peer_benchmarks"] = _peer_benchmarks(con, best, all_periods[0], spec)
        ctx["industry_peers"] = _industry_peers(con, best, limit=6)
        ctx["provenance_rows"] = _provenance_rows(
            con, best["cik"], all_periods[0]["period_end"], all_periods[0]["fp"]
        )
        ctx["history_metrics"] = [(key, METRIC_INFO[key][0]) for key in spec["metrics"]]
        ctx["fmt_metric"] = _fmt_metric

        a = all_periods[0].get("total_assets")
        li, eq = all_periods[0].get("total_liabilities"), all_periods[0].get("stockholders_equity")
        if a and a > 0 and (li is not None or eq is not None):
            li = li if li is not None else (a - eq if eq is not None else None)
            eq = eq if eq is not None else (a - li if li is not None else None)
            if li is not None and eq is not None and li >= 0:
                ctx["bs"] = {
                    "assets": _fmt_usd(a), "liab": _fmt_usd(li), "eq": _fmt_usd(eq),
                    "liab_pct": round(100 * li / a, 1),
                    "eq_pct": round(100 * max(eq, 0) / a, 1),
                    "negative_equity": eq < 0,
                }

        obs_profile = dict(best)
        obs_profile["framed"] = bool(spec.get("framing"))
        obs_profile["leveraged_by_design"] = bool(spec.get("leveraged_by_design"))
        ctx["observations"] = observations(all_periods[0], der.get(
            (all_periods[0]["period_end"], all_periods[0]["fp"]), {}), obs_profile, limit=4)
    except sqlite3.Error as e:
        log.warning("sec.db read failed: %s", e)
        ctx["error"] = "Financial data is temporarily unavailable."
    finally:
        con.close()

    if ctx["latest"] and not ctx["error"]:
        from flask import current_app
        cache_key, _ = _news_cache_key(ctx["company"]["name"])
        cached = _news_pub_get(cache_key) if cache_key else None
        if cached is not None:
            ctx["news"] = cached
        elif (not current_app.testing) and request.args.get("news") != "sync":
            ctx["news_async"] = True
            ctx["news"] = []
        else:
            ctx["news"] = _news_for(ctx["company"]["name"])
    return render_template("sec_analysis.html", **ctx)
