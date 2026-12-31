"""Versioned read-only SEC Fundamentals Data API (/v1/sec/*) (#108).

Reads data/sec.db strictly read-only. Enforces SHA-256 API key auth and
Free / Dev / Pro tier policies via dashboard/sec_api_auth.py, emits ETags keyed
on sec.db meta.data_version, and exposes an OpenAPI 3.1 schema at
/v1/sec/openapi.json. Zero LLM calls anywhere.
"""
from __future__ import annotations

import logging
import re
import sqlite3
from datetime import date

from flask import Blueprint, Response, jsonify, request

import sec_api_auth as auth
from pipeline.sec_derive import _classify_filer
from pipeline.sec_explain import observations
from pipeline.sec_normalize import CONCEPT_CHAINS
from routes import sec_analysis as sec_ui
from sec_search import search as company_search

bp = Blueprint("api_sec_v1", __name__, url_prefix="/v1/sec")
log = logging.getLogger("dashboard.sec_api_v1")
_HEALTH_CACHE: tuple[tuple[str | None, str | None], dict] | None = None

DISCLAIMER = "Filing-derived SEC EDGAR figures only; no market prices, estimates, or investment advice."
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

SCREENER_SORTS = {
    "revenue_desc": "revenue DESC",
    "revenue_yoy_desc": "revenue_yoy DESC",
    "operating_income_desc": "operating_income DESC",
    "net_income_desc": "net_income DESC",
    "free_cash_flow_desc": "free_cash_flow DESC",
    "gross_margin_desc": "gross_margin DESC",
    "operating_margin_desc": "operating_margin DESC",
    "net_margin_desc": "net_margin DESC",
    "fcf_margin_desc": "fcf_margin DESC",
    "assets_desc": "total_assets DESC",
    "roe_desc": "return_on_equity DESC",
    "roa_desc": "return_on_assets DESC",
    "ttm_revenue_desc": "ttm_revenue DESC",
    "ttm_fcf_desc": "ttm_fcf DESC",
    "filed_desc": "latest_filing_date DESC",
    "name_asc": "name COLLATE NOCASE ASC",
}

DERIVED_FIELDS = (
    "revenue_yoy", "revenue_qoq", "net_income_yoy", "operating_income_yoy",
    "gross_margin", "operating_margin", "net_margin",
    "operating_margin_yoy_pp", "net_margin_yoy_pp",
    "nonop_income", "nonop_share_pretax",
    "return_on_equity", "return_on_assets",
    "fcf_margin", "fcf_yoy", "ebitda", "net_debt",
    "current_ratio", "debt_to_equity",
    "sector_gross_margin_pct", "sector_operating_margin_pct",
    "sector_net_margin_pct", "sector_roe_pct", "sector_roa_pct",
    "sector_peers",
)


def _extract_key() -> str | None:
    hdr = (request.headers.get("Authorization") or "").strip()
    if hdr.lower().startswith("bearer "):
        return hdr[7:].strip()
    return (request.headers.get("X-API-Key") or "").strip() or None


def _err(status: int, code: str, message: str, headers: dict | None = None):
    resp = jsonify({"error": {"code": code, "message": message}})
    resp.status_code = status
    for k, v in (headers or {}).items():
        resp.headers[k] = v
    return resp


def _auth():
    try:
        return auth.authenticate_and_meter(_extract_key())
    except auth.AuthError as exc:
        return None, _err(exc.status, exc.code, exc.message, exc.headers)


def _open_sec():
    return sec_ui._connect()


def _meta(con, acct: dict | None = None, extra: dict | None = None) -> dict:
    ver = None
    derived_at = None
    try:
        for k, v in con.execute("SELECT key, val FROM meta WHERE key IN ('data_version', 'derived_at')"):
            if k == "data_version":
                ver = v
            elif k == "derived_at":
                derived_at = v
    except sqlite3.Error:
        pass
    out = {
        "api_version": "v1",
        "data_version": ver,
        "derived_at": derived_at,
        "disclaimer": DISCLAIMER,
    }
    if acct:
        out["tier"] = acct["tier"]
    if extra:
        out.update(extra)
    return out


def _json_with_etag(payload: dict, rate_headers: dict, data_version: str | None, *, cache_s: int = 300):
    tier = (payload.get("meta") or {}).get("tier", "pub")
    etag = f'"{data_version or "0"}:{tier}:{request.full_path}"'
    if request.headers.get("If-None-Match") == etag:
        resp = Response("", status=304)
        resp.headers["ETag"] = etag
        for k, v in rate_headers.items():
            resp.headers[k] = v
        return resp
    resp = jsonify(payload)
    resp.headers["ETag"] = etag
    resp.headers["Cache-Control"] = f"private, max-age={cache_s}"
    for k, v in rate_headers.items():
        resp.headers[k] = v
    return resp


def _resolve_company(con, identifier: str) -> dict | None:
    ident = (identifier or "").strip()
    if not ident:
        return None
    row = None
    if ident.isdigit():
        row = con.execute("SELECT * FROM companies WHERE cik = ?", (int(ident),)).fetchone()
    else:
        up = ident.upper()
        row = con.execute(
            """
            SELECT c.* FROM tickers t JOIN companies c ON c.cik = t.cik
            WHERE t.ticker = ? ORDER BY t.is_primary DESC LIMIT 1
            """,
            (up,),
        ).fetchone()
        if not row:
            row = con.execute(
                "SELECT * FROM companies WHERE upper(ticker) = ? LIMIT 1", (up,)
            ).fetchone()
    if not row:
        return None
    co = dict(row)
    tickers = [
        {"ticker": r["ticker"], "is_primary": bool(r["is_primary"]), "exchange": r["exchange"]}
        for r in con.execute(
            "SELECT ticker, is_primary, exchange FROM tickers WHERE cik = ? ORDER BY is_primary DESC, ticker ASC",
            (co["cik"],),
        )
    ]
    co["tickers"] = tickers
    if tickers and not co.get("ticker"):
        co["ticker"] = tickers[0]["ticker"]
    co["filer_class"] = _classify_filer(co.get("sic"))
    return co


def _table_exists(con, name: str) -> bool:
    return bool(con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone())


def _allowed_metrics(policy: dict) -> tuple[str, ...]:
    if policy.get("all_metrics"):
        return tuple(sorted(CONCEPT_CHAINS))
    return auth.CORE_METRICS


# ── Public endpoints ─────────────────────────────────────────────────────────

@bp.route("/health")
def v1_health():
    global _HEALTH_CACHE
    con = _open_sec()
    if con is None:
        return _err(503, "sec_db_unavailable", "SEC fundamentals database is not available.")
    try:
        meta = _meta(con)
        ver_key = (meta.get("data_version"), meta.get("derived_at"))
        if _HEALTH_CACHE and _HEALTH_CACHE[0] == ver_key:
            counts = _HEALTH_CACHE[1]
        else:
            counts = {
                "status": "ok",
                "companies": con.execute("SELECT count(*) FROM companies").fetchone()[0],
                "snapshots": con.execute("SELECT count(*) FROM snapshots").fetchone()[0],
                "fact_ledger_rows": (
                    con.execute("SELECT count(*) FROM fact_ledger").fetchone()[0]
                    if _table_exists(con, "fact_ledger") else 0
                ),
                "screener_companies": (
                    con.execute("SELECT count(*) FROM latest_company_metrics").fetchone()[0]
                    if _table_exists(con, "latest_company_metrics") else 0
                ),
            }
            _HEALTH_CACHE = (ver_key, counts)
        return jsonify({"meta": meta, "data": counts})
    finally:
        con.close()


@bp.route("/openapi.json")
def v1_openapi():
    return jsonify({
        "openapi": "3.1.0",
        "info": {
            "title": "GDELT Monitor SEC Fundamentals Data API",
            "version": "1.0.0",
            "description": (
                "Filing-derived SEC EDGAR fundamentals with per-metric XBRL provenance, "
                "point-in-time restatement history, SIC peer distributions, and optional "
                "GDELT news signals. Zero market prices or LLM text."
            ),
        },
        "servers": [{"url": "/v1/sec"}],
        "components": {
            "securitySchemes": {
                "BearerAuth": {"type": "http", "scheme": "bearer"},
                "ApiKeyAuth": {"type": "apiKey", "in": "header", "name": "X-API-Key"},
            },
        },
        "security": [{"BearerAuth": []}, {"ApiKeyAuth": []}],
        "paths": {
            "/health": {"get": {"summary": "Dataset health and row counts", "security": []}},
            "/openapi.json": {"get": {"summary": "OpenAPI 3.1 schema", "security": []}},
            "/companies/search": {"get": {"summary": "Search filers by ticker or company name (Free+)"}},
            "/companies/{id}": {"get": {"summary": "Company profile, tickers, business extract, latest filing (Free+)"}},
            "/companies/{id}/financials": {"get": {"summary": "Standardized quarterly/annual financials with optional provenance (Dev+) and point-in-time as_of (Pro)"}},
            "/companies/{id}/ttm": {"get": {"summary": "Trailing-12-month sums across latest 4 discrete quarters (Dev+)"}},
            "/companies/{id}/insights": {"get": {"summary": "Deterministic observations and SIC peer range benchmarks (Free+)"}},
            "/companies/{id}/filings": {"get": {"summary": "Recent SEC 10-K/10-Q/20-F filings with EDGAR links (Free+)"}},
            "/companies/{id}/restatements": {"get": {"summary": "Historical restatement diffs across filed_date versions (Pro)"}},
            "/companies/{id}/signals": {"get": {"summary": "Cross-domain GDELT news coverage mentioning the filer (Dev+)"}},
            "/screener": {"get": {"summary": "Multi-filter fundamental screener over latest_company_metrics (Free+)"}},
            "/sectors/{sic}": {"get": {"summary": "SIC industry quartile benchmarks and top filers (Free+)"}},
        },
    })


# ── Authenticated endpoints ──────────────────────────────────────────────────

@bp.route("/companies/search")
def v1_search():
    acct, hdrs = _auth()
    if acct is None:
        return hdrs
    q = (request.args.get("q") or "").strip()
    if not q:
        return _err(400, "missing_query", "Parameter 'q' is required.", hdrs)
    try:
        limit = max(1, min(25, int(request.args.get("limit", "10"))))
    except ValueError:
        limit = 10
    con = _open_sec()
    if con is None:
        return _err(503, "sec_db_unavailable", "SEC database unavailable.", hdrs)
    try:
        hits = company_search(con, q, limit=limit)
        data = [
            {
                "cik": h["cik"],
                "ticker": h.get("ticker"),
                "name": h.get("name"),
                "sic": h.get("sic"),
                "sic_description": h.get("sic_description"),
                "filer_class": _classify_filer(h.get("sic")),
                "match": h.get("match"),
            }
            for h in hits
        ]
        meta = _meta(con, acct, {"query": q, "count": len(data)})
        return _json_with_etag({"meta": meta, "data": data}, hdrs, meta["data_version"])
    finally:
        con.close()


@bp.route("/companies/<identifier>")
def v1_company(identifier: str):
    acct, hdrs = _auth()
    if acct is None:
        return hdrs
    con = _open_sec()
    if con is None:
        return _err(503, "sec_db_unavailable", "SEC database unavailable.", hdrs)
    try:
        co = _resolve_company(con, identifier)
        if not co:
            return _err(404, "company_not_found", f"No SEC filer found for {identifier!r}.", hdrs)
        ctx_row = con.execute(
            "SELECT business_extract, business_accession, business_url FROM company_context WHERE cik = ?",
            (co["cik"],),
        ).fetchone()
        latest_filing = con.execute(
            "SELECT accession, form, filing_date, report_period, filing_url "
            "FROM filings WHERE cik = ? ORDER BY filing_date DESC, accession DESC LIMIT 1",
            (co["cik"],),
        ).fetchone()
        latest_summary = None
        if _table_exists(con, "latest_company_metrics"):
            lcm = con.execute(
                "SELECT period_end, fp, fy, revenue, revenue_yoy, net_income, net_income_yoy, "
                "free_cash_flow, gross_margin, operating_margin, net_margin, "
                "return_on_equity, return_on_assets, ttm_revenue, ttm_net_income, ttm_fcf "
                "FROM latest_company_metrics WHERE cik = ?",
                (co["cik"],),
            ).fetchone()
            if lcm:
                latest_summary = dict(lcm)
        data = {
            "cik": co["cik"],
            "ticker": co.get("ticker"),
            "name": co.get("name"),
            "sic": co.get("sic"),
            "sic_description": co.get("sic_description"),
            "exchange": co.get("exchange"),
            "fiscal_year_end": co.get("fiscal_year_end"),
            "filer_class": co["filer_class"],
            "tickers": co["tickers"],
            "business_extract": ctx_row["business_extract"] if ctx_row else None,
            "business_url": ctx_row["business_url"] if ctx_row else None,
            "latest_filing": dict(latest_filing) if latest_filing else None,
            "latest_summary": latest_summary,
        }
        meta = _meta(con, acct)
        return _json_with_etag({"meta": meta, "data": data}, hdrs, meta["data_version"])
    finally:
        con.close()


@bp.route("/companies/<identifier>/financials")
def v1_financials(identifier: str):
    acct, hdrs = _auth()
    if acct is None:
        return hdrs
    policy = acct["policy"]

    period_arg = (request.args.get("period") or "quarterly").strip().lower()
    if period_arg not in ("quarterly", "annual", "both"):
        return _err(400, "invalid_period", "Parameter 'period' must be quarterly, annual, or both.", hdrs)

    include_prov = request.args.get("include_provenance") in ("1", "true", "yes")
    if include_prov and not policy["allow_provenance"]:
        return _err(
            403, "tier_upgrade_required",
            "Per-metric XBRL provenance requires the 'dev' or 'pro' tier.", hdrs,
        )

    as_of = (request.args.get("as_of") or "").strip() or None
    if as_of:
        if not policy["allow_pit"]:
            return _err(
                403, "tier_upgrade_required",
                "Point-in-time (as_of) queries require the 'pro' tier.", hdrs,
            )
        if not _DATE_RE.match(as_of):
            return _err(400, "invalid_as_of", "Parameter 'as_of' must be YYYY-MM-DD.", hdrs)

    try:
        req_limit = int(request.args.get("limit", str(min(8, policy["max_periods"]))))
    except ValueError:
        req_limit = 8
    limit = max(1, min(req_limit, policy["max_periods"]))

    con = _open_sec()
    if con is None:
        return _err(503, "sec_db_unavailable", "SEC database unavailable.", hdrs)
    try:
        co = _resolve_company(con, identifier)
        if not co:
            return _err(404, "company_not_found", f"No SEC filer found for {identifier!r}.", hdrs)

        allowed = _allowed_metrics(policy)
        fp_clause = ""
        if period_arg == "quarterly":
            fp_clause = "AND fp <> 'FY'"
        elif period_arg == "annual":
            fp_clause = "AND fp = 'FY'"

        if as_of:
            if not _table_exists(con, "fact_ledger"):
                return _err(503, "ledger_unavailable", "Point-in-time fact ledger has not been built yet.", hdrs)
            rows = con.execute(
                f"""
                WITH ranked AS (
                    SELECT period_end, fp, fy, metric, filed_date, accession, form,
                           taxonomy, concept, unit, duration_days, method, value,
                           row_number() OVER (
                               PARTITION BY period_end, fp, metric
                               ORDER BY filed_date DESC, accession DESC
                           ) AS rn
                    FROM fact_ledger
                    WHERE cik = ? AND filed_date <> '' AND filed_date <= ? {fp_clause}
                )
                SELECT period_end, fp, fy, metric, filed_date, accession, form,
                       taxonomy, concept, unit, duration_days, method, value
                FROM ranked WHERE rn = 1
                ORDER BY period_end DESC, (fp = 'FY') DESC
                """,
                (co["cik"], as_of),
            ).fetchall()
            grouped: dict[tuple[str, str], dict] = {}
            for r in rows:
                if r["metric"] not in allowed:
                    continue
                key = (r["period_end"], r["fp"])
                entry = grouped.setdefault(key, {
                    "period_end": r["period_end"],
                    "fp": r["fp"],
                    "fy": r["fy"],
                    "form": r["form"],
                    "filed_date": r["filed_date"],
                    "metrics": {},
                    "provenance": {} if include_prov else None,
                })
                if r["filed_date"] > (entry["filed_date"] or ""):
                    entry["filed_date"] = r["filed_date"]
                entry["metrics"][r["metric"]] = r["value"]
                if include_prov:
                    entry["provenance"][r["metric"]] = {
                        "taxonomy": r["taxonomy"],
                        "concept": r["concept"],
                        "accession": r["accession"],
                        "filed_date": r["filed_date"],
                        "unit": r["unit"],
                        "duration_days": r["duration_days"],
                        "method": r["method"],
                    }
            items = list(grouped.values())[:limit]
            for it in items:
                m = it["metrics"]
                if "gross_profit" not in m and "gross_profit" in allowed and "revenue" in m and "cost_of_revenue" in m:
                    m["gross_profit"] = m["revenue"] - m["cost_of_revenue"]
                if "free_cash_flow" not in m and "free_cash_flow" in allowed and "operating_cash_flow" in m and "capex" in m:
                    m["free_cash_flow"] = m["operating_cash_flow"] - abs(m["capex"])
                if not include_prov:
                    it.pop("provenance", None)
        else:
            snaps = con.execute(
                f"SELECT * FROM snapshots WHERE cik = ? {fp_clause} "
                f"ORDER BY period_end DESC, (fp = 'FY') DESC LIMIT ?",
                (co["cik"], limit),
            ).fetchall()
            der_map = {
                (r["period_end"], r["fp"]): dict(r)
                for r in con.execute("SELECT * FROM derived WHERE cik = ?", (co["cik"],))
            }
            prov_map: dict[tuple[str, str], dict] = {}
            if include_prov and _table_exists(con, "fact_ledger") and snaps:
                for lr in con.execute(
                    "SELECT period_end, fp, metric, taxonomy, concept, accession, filed_date, unit, duration_days, method "
                    "FROM fact_ledger WHERE cik = ? AND is_latest = 1",
                    (co["cik"],),
                ):
                    if lr["metric"] not in allowed:
                        continue
                    prov_map.setdefault((lr["period_end"], lr["fp"]), {})[lr["metric"]] = {
                        "taxonomy": lr["taxonomy"],
                        "concept": lr["concept"],
                        "accession": lr["accession"],
                        "filed_date": lr["filed_date"],
                        "unit": lr["unit"],
                        "duration_days": lr["duration_days"],
                        "method": lr["method"],
                    }
            items = []
            for s in snaps:
                sd = dict(s)
                key = (sd["period_end"], sd["fp"])
                der = der_map.get(key, {})
                metrics = {m: sd[m] for m in allowed if m in sd and sd[m] is not None}
                derived_out = {f: der[f] for f in DERIVED_FIELDS if f in der and der[f] is not None}
                rec = {
                    "period_end": sd["period_end"],
                    "fp": sd["fp"],
                    "fy": sd["fy"],
                    "form": sd["form"],
                    "duration_days": sd["duration_days"],
                    "metrics": metrics,
                    "derived": derived_out,
                }
                if include_prov:
                    rec["provenance"] = prov_map.get(key, {})
                items.append(rec)

        meta = _meta(con, acct, {
            "company": {
                "cik": co["cik"], "ticker": co.get("ticker"), "name": co.get("name"),
                "sic": co.get("sic"), "filer_class": co["filer_class"],
            },
            "period": period_arg,
            "as_of": as_of,
            "limit": limit,
            "max_periods_for_tier": policy["max_periods"],
            "count": len(items),
        })
        return _json_with_etag({"meta": meta, "data": items}, hdrs, meta["data_version"])
    finally:
        con.close()


@bp.route("/companies/<identifier>/ttm")
def v1_ttm(identifier: str):
    acct, hdrs = _auth()
    if acct is None:
        return hdrs
    if not acct["policy"]["allow_ttm"]:
        return _err(403, "tier_upgrade_required", "TTM rollups require the 'dev' or 'pro' tier.", hdrs)
    con = _open_sec()
    if con is None:
        return _err(503, "sec_db_unavailable", "SEC database unavailable.", hdrs)
    try:
        co = _resolve_company(con, identifier)
        if not co:
            return _err(404, "company_not_found", f"No SEC filer found for {identifier!r}.", hdrs)
        quarters = [
            dict(r) for r in con.execute(
                "SELECT * FROM snapshots WHERE cik = ? AND fp <> 'FY' ORDER BY period_end DESC LIMIT 4",
                (co["cik"],),
            )
        ]
        if len(quarters) < 4:
            return _err(404, "insufficient_quarters", "At least 4 discrete quarterly filings are required for TTM.", hdrs)
        flow_keys = (
            "revenue", "cost_of_revenue", "gross_profit", "operating_income",
            "net_income", "operating_cash_flow", "capex", "free_cash_flow",
            "dividends_paid", "share_repurchases", "stock_based_comp",
            "r_and_d_expense", "sga_expense", "depreciation_amortization",
            "interest_expense", "net_interest_income", "interest_income", "noninterest_income",
        )
        ttm_flows = {}
        for k in flow_keys:
            vals = [q.get(k) for q in quarters]
            if all(v is not None for v in vals):
                ttm_flows[k] = sum(vals)
        latest_bs = {
            k: quarters[0].get(k)
            for k in ("total_assets", "total_liabilities", "stockholders_equity", "cash",
                      "long_term_debt", "short_term_debt", "shares_outstanding")
            if quarters[0].get(k) is not None
        }
        ratios = {}
        rev = ttm_flows.get("revenue")
        if rev:
            if "gross_profit" in ttm_flows:
                ratios["gross_margin"] = ttm_flows["gross_profit"] / rev
            if "operating_income" in ttm_flows:
                ratios["operating_margin"] = ttm_flows["operating_income"] / rev
            if "net_income" in ttm_flows:
                ratios["net_margin"] = ttm_flows["net_income"] / rev
            if "free_cash_flow" in ttm_flows:
                ratios["fcf_margin"] = ttm_flows["free_cash_flow"] / rev
        meta = _meta(con, acct, {"company": {"cik": co["cik"], "ticker": co.get("ticker"), "name": co.get("name")}})
        return _json_with_etag({
            "meta": meta,
            "data": {
                "periods_included": [{"period_end": q["period_end"], "fp": q["fp"], "fy": q["fy"]} for q in quarters],
                "ttm_flows": ttm_flows,
                "ttm_ratios": ratios,
                "latest_balance_sheet": latest_bs,
            },
        }, hdrs, meta["data_version"])
    finally:
        con.close()


@bp.route("/companies/<identifier>/insights")
def v1_insights(identifier: str):
    acct, hdrs = _auth()
    if acct is None:
        return hdrs
    con = _open_sec()
    if con is None:
        return _err(503, "sec_db_unavailable", "SEC database unavailable.", hdrs)
    try:
        co = _resolve_company(con, identifier)
        if not co:
            return _err(404, "company_not_found", f"No SEC filer found for {identifier!r}.", hdrs)
        row = con.execute(
            "SELECT * FROM snapshots WHERE cik = ? ORDER BY period_end DESC, (fp = 'FY') DESC LIMIT 1",
            (co["cik"],),
        ).fetchone()
        if not row:
            return _err(404, "no_financials", f"{co['name']} has no parsed financial periods.", hdrs)
        snap = dict(row)
        der_row = con.execute(
            "SELECT * FROM derived WHERE cik = ? AND period_end = ? AND fp = ?",
            (co["cik"], snap["period_end"], snap["fp"]),
        ).fetchone()
        der = dict(der_row) if der_row else {}
        spec = sec_ui._filer_class(co.get("sic"))
        profile = dict(co, framed=bool(spec.get("framing")),
                       leveraged_by_design=bool(spec.get("leveraged_by_design")))
        obs = [
            {"kind": o.kind, "text": o.text, "basis": o.basis}
            for o in observations(snap, der, profile, limit=6)
        ]
        # Pull peer benchmarks across both operating margins and bank/REIT returns
        peer_metrics = []
        if co.get("sic"):
            for mkey, pct_col in (
                ("gross_margin", "sector_gross_margin_pct"),
                ("operating_margin", "sector_operating_margin_pct"),
                ("net_margin", "sector_net_margin_pct"),
                ("fcf_margin", None),
                ("return_on_equity", "sector_roe_pct"),
                ("return_on_assets", "sector_roa_pct"),
            ):
                val = der.get(mkey)
                if val is None:
                    continue
                sr = con.execute(
                    "SELECT p25, p50, p75, n, period_end FROM sector_stats "
                    "WHERE sic = ? AND metric = ? AND n >= 5 "
                    "ORDER BY (period_end = ?) DESC, period_end DESC LIMIT 1",
                    (co["sic"], mkey, snap["period_end"]),
                ).fetchone()
                if sr:
                    peer_metrics.append({
                        "metric": mkey,
                        "company_value": val,
                        "percentile": der.get(pct_col) if pct_col else None,
                        "sector_p25": sr["p25"],
                        "sector_p50": sr["p50"],
                        "sector_p75": sr["p75"],
                        "peers_n": sr["n"],
                        "sector_period_end": sr["period_end"],
                    })
        meta = _meta(con, acct, {"company": {"cik": co["cik"], "ticker": co.get("ticker"), "name": co.get("name")}})
        return _json_with_etag({
            "meta": meta,
            "data": {
                "period_end": snap["period_end"],
                "fp": snap["fp"],
                "fy": snap["fy"],
                "filer_class": co["filer_class"],
                "observations": obs,
                "peer_benchmarks": peer_metrics,
            },
        }, hdrs, meta["data_version"])
    finally:
        con.close()


@bp.route("/companies/<identifier>/filings")
def v1_filings(identifier: str):
    acct, hdrs = _auth()
    if acct is None:
        return hdrs
    try:
        limit = max(1, min(50, int(request.args.get("limit", "10"))))
    except ValueError:
        limit = 10
    con = _open_sec()
    if con is None:
        return _err(503, "sec_db_unavailable", "SEC database unavailable.", hdrs)
    try:
        co = _resolve_company(con, identifier)
        if not co:
            return _err(404, "company_not_found", f"No SEC filer found for {identifier!r}.", hdrs)
        rows = [
            dict(r) for r in con.execute(
                "SELECT accession, form, filing_date, report_period, primary_document, filing_url "
                "FROM filings WHERE cik = ? ORDER BY filing_date DESC, accession DESC LIMIT ?",
                (co["cik"], limit),
            )
        ]
        meta = _meta(con, acct, {"company": {"cik": co["cik"], "ticker": co.get("ticker"), "name": co.get("name")}, "count": len(rows)})
        return _json_with_etag({"meta": meta, "data": rows}, hdrs, meta["data_version"])
    finally:
        con.close()


@bp.route("/companies/<identifier>/restatements")
def v1_restatements(identifier: str):
    acct, hdrs = _auth()
    if acct is None:
        return hdrs
    if not acct["policy"]["allow_restatements"]:
        return _err(403, "tier_upgrade_required", "Restatement diffs require the 'pro' tier.", hdrs)
    try:
        limit = max(1, min(100, int(request.args.get("limit", "25"))))
    except ValueError:
        limit = 25
    con = _open_sec()
    if con is None:
        return _err(503, "sec_db_unavailable", "SEC database unavailable.", hdrs)
    try:
        co = _resolve_company(con, identifier)
        if not co:
            return _err(404, "company_not_found", f"No SEC filer found for {identifier!r}.", hdrs)
        if not _table_exists(con, "fact_ledger"):
            return _err(503, "ledger_unavailable", "Fact ledger has not been populated yet.", hdrs)
        rows = con.execute(
            """
            SELECT period_end, fp, fy, metric, filed_date, accession, form, concept, value
            FROM fact_ledger
            WHERE cik = ? AND method = 'direct' AND filed_date <> ''
            ORDER BY period_end DESC, fp, metric, filed_date ASC, accession ASC
            """,
            (co["cik"],),
        ).fetchall()
        grouped: dict[tuple[str, str, str], list[dict]] = {}
        for r in rows:
            grouped.setdefault((r["period_end"], r["fp"], r["metric"]), []).append(dict(r))
        diffs = []
        for (pe, fp, metric), vers in grouped.items():
            if len(vers) < 2:
                continue
            first, last = vers[0], vers[-1]
            if first["value"] == last["value"]:
                continue
            delta = last["value"] - first["value"]
            pct = (delta / abs(first["value"])) if first["value"] else None
            diffs.append({
                "period_end": pe,
                "fp": fp,
                "fy": last["fy"],
                "metric": metric,
                "concept": last["concept"],
                "initial": {
                    "value": first["value"],
                    "filed_date": first["filed_date"],
                    "accession": first["accession"],
                    "form": first["form"],
                },
                "latest": {
                    "value": last["value"],
                    "filed_date": last["filed_date"],
                    "accession": last["accession"],
                    "form": last["form"],
                },
                "delta": delta,
                "delta_pct": pct,
                "versions_count": len(vers),
            })
        diffs.sort(key=lambda d: (d["latest"]["filed_date"], d["period_end"]), reverse=True)
        diffs = diffs[:limit]
        meta = _meta(con, acct, {"company": {"cik": co["cik"], "ticker": co.get("ticker"), "name": co.get("name")}, "count": len(diffs)})
        return _json_with_etag({"meta": meta, "data": diffs}, hdrs, meta["data_version"])
    finally:
        con.close()


@bp.route("/companies/<identifier>/signals")
def v1_signals(identifier: str):
    acct, hdrs = _auth()
    if acct is None:
        return hdrs
    if not acct["policy"]["allow_signals"]:
        return _err(403, "tier_upgrade_required", "Cross-domain GDELT news signals require 'dev' or 'pro' tier.", hdrs)
    con = _open_sec()
    if con is None:
        return _err(503, "sec_db_unavailable", "SEC database unavailable.", hdrs)
    try:
        co = _resolve_company(con, identifier)
        if not co:
            return _err(404, "company_not_found", f"No SEC filer found for {identifier!r}.", hdrs)
        meta = _meta(con, acct, {"company": {"cik": co["cik"], "ticker": co.get("ticker"), "name": co.get("name")}})
    finally:
        con.close()

    news = sec_ui._news_for(co["name"])
    return _json_with_etag({
        "meta": meta,
        "data": {
            "news_days": sec_ui.NEWS_DAYS,
            "news_available": news is not None,
            "news": news or [],
        },
    }, hdrs, meta["data_version"], cache_s=120)


@bp.route("/screener")
def v1_screener():
    acct, hdrs = _auth()
    if acct is None:
        return hdrs
    policy = acct["policy"]
    con = _open_sec()
    if con is None:
        return _err(503, "sec_db_unavailable", "SEC database unavailable.", hdrs)
    try:
        if not _table_exists(con, "latest_company_metrics"):
            return _err(503, "screener_unavailable", "Materialized screener table not built yet.", hdrs)
        sort_key = (request.args.get("sort") or "revenue_desc").strip()
        if sort_key not in SCREENER_SORTS:
            return _err(400, "invalid_sort", f"Unknown sort {sort_key!r}; valid: {sorted(SCREENER_SORTS)}.", hdrs)
        order_sql = SCREENER_SORTS[sort_key]
        sort_col = order_sql.split()[0]

        conds, params = [], []
        fc = (request.args.get("filer_class") or "").strip().lower()
        if fc:
            conds.append("filer_class = ?")
            params.append(fc)
        sic = (request.args.get("sic") or "").strip()
        if sic:
            conds.append("sic = ?")
            params.append(sic)
        if request.args.get("ticker_only", "1") == "1":
            conds.append("ticker IS NOT NULL AND ticker <> ''")
        for arg, col, op in (
            ("min_revenue", "revenue", ">="),
            ("max_revenue", "revenue", "<="),
            ("min_yoy", "revenue_yoy", ">="),
            ("min_net_margin", "net_margin", ">="),
            ("min_fcf_margin", "fcf_margin", ">="),
            ("min_roe", "return_on_equity", ">="),
        ):
            raw = request.args.get(arg)
            if raw not in (None, ""):
                try:
                    conds.append(f"{col} {op} ?")
                    params.append(float(raw))
                except ValueError:
                    return _err(400, "invalid_filter", f"Numeric filter {arg!r} is invalid.", hdrs)

        where = ("WHERE " + " AND ".join(conds)) if conds else ""
        try:
            page = max(1, int(request.args.get("page", "1")))
            per_page = max(1, min(policy["max_per_page"], int(request.args.get("per_page", "25"))))
        except ValueError:
            page, per_page = 1, 25
        offset = (page - 1) * per_page

        total = con.execute(f"SELECT count(*) FROM latest_company_metrics {where}", params).fetchone()[0]
        rows = [
            dict(r) for r in con.execute(
                f"SELECT * FROM latest_company_metrics {where} "
                f"ORDER BY ({sort_col} IS NULL) ASC, {order_sql} LIMIT ? OFFSET ?",
                [*params, per_page, offset],
            )
        ]
        meta = _meta(con, acct, {
            "sort": sort_key,
            "pagination": {"page": page, "per_page": per_page, "total": total},
        })
        return _json_with_etag({"meta": meta, "data": rows}, hdrs, meta["data_version"])
    finally:
        con.close()


@bp.route("/sectors/<sic>")
def v1_sector(sic: str):
    acct, hdrs = _auth()
    if acct is None:
        return hdrs
    sic_clean = (sic or "").strip()
    if not sic_clean.isdigit():
        return _err(400, "invalid_sic", "SIC code must be numeric (e.g. 3571, 6021).", hdrs)
    con = _open_sec()
    if con is None:
        return _err(503, "sec_db_unavailable", "SEC database unavailable.", hdrs)
    try:
        pe = (request.args.get("period_end") or "").strip()
        if not pe:
            r = con.execute(
                "SELECT max(period_end) FROM sector_stats WHERE sic = ?", (sic_clean,)
            ).fetchone()
            pe = r[0] if r else None
        if not pe:
            return _err(404, "sector_not_found", f"No sector benchmark rows found for SIC {sic_clean}.", hdrs)
        stats = [
            dict(r) for r in con.execute(
                "SELECT metric, p25, p50, p75, n, period_end FROM sector_stats "
                "WHERE sic = ? AND period_end = ? ORDER BY metric ASC",
                (sic_clean, pe),
            )
        ]
        top_companies = []
        if _table_exists(con, "latest_company_metrics"):
            top_companies = [
                dict(r) for r in con.execute(
                    "SELECT cik, ticker, name, period_end, fp, fy, revenue, net_income, "
                    "gross_margin, net_margin, return_on_equity, total_assets "
                    "FROM latest_company_metrics WHERE sic = ? AND ticker IS NOT NULL "
                    "ORDER BY COALESCE(revenue, total_assets) DESC LIMIT 15",
                    (sic_clean,),
                )
            ]
        desc_row = con.execute(
            "SELECT sic_description FROM companies WHERE sic = ? AND sic_description IS NOT NULL LIMIT 1",
            (sic_clean,),
        ).fetchone()
        meta = _meta(con, acct, {"sic": sic_clean, "period_end": pe})
        return _json_with_etag({
            "meta": meta,
            "data": {
                "sic": sic_clean,
                "sic_description": desc_row["sic_description"] if desc_row else None,
                "filer_class": _classify_filer(sic_clean),
                "period_end": pe,
                "benchmarks": stats,
                "top_companies": top_companies,
            },
        }, hdrs, meta["data_version"])
    finally:
        con.close()
