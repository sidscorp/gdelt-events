"""Normalize SEC XBRL companyfacts into per-period financial snapshots.

Replaces the extraction in ~/projects/sec-analyzer/backend/metrics.py, which put
wrong numbers on gdeltmonitor.com/sec-analysis. Three bugs, all reproducible from
the cached companyfacts for CIK 0001652044 (Alphabet):

1. CONCEPTS WERE RESOLVED ONCE, GLOBALLY. The old resolver picked the first tag in
   a chain present anywhere in a filer's history, then used only that tag. Alphabet
   has 87 RevenueFromContractWithCustomerExcludingAssessedTax entries but none
   ending 2026-06-30 - recent periods use Revenues. So revenue came back None, and
   gross profit with it. Here every concept in the chain contributes points and the
   earliest chain entry that actually has a fact FOR THAT PERIOD wins.

2. FACT DURATION WAS NEVER READ. A 10-Q reports both the quarter and the
   year-to-date span under the same end date and the same fp:

       Revenues  end=2026-06-30 start=2026-01-01  180d  $229.69B   <- H1
       Revenues  end=2026-06-30 start=2026-04-01   90d  $119.80B   <- Q2

   The old code parsed `end` only, so the pick between them was arbitrary. That is
   how a quarter came to show net income of $140.23B, larger than the full prior
   year. Duration is now first-class and periods are selected by it.

3. DE-CUMULATION WAS APPLIED TO BALANCE-SHEET FACTS. Subtracting the prior period
   is right for flows and meaningless for stocks:

       CommonStockSharesOutstanding 2026-06-30  12,230,000,000
       CommonStockSharesOutstanding 2025-12-31  12,088,000,000
                                     difference     142,000,000   <- what shipped

   Instants are identified by `start is None` and never de-cumulated.

Stdlib only, matching the rest of pipeline/.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date

# ── concept chains ───────────────────────────────────────────────────────────
# Ordered fallbacks; filers change tags across years and across each other.
CONCEPT_CHAINS: dict[str, list[str]] = {
    # Revenues (consolidated top line) MUST outrank RevenueFromContractWithCustomer...
    # Under ASC 606, leasing/rental/finance/tower companies (e.g. URI, SBAC, ESP)
    # tag total revenue under Revenues and ONLY the non-lease contract sub-line
    # under RevenueFromContractWithCustomerExcludingAssessedTax.
    "revenue": [
        "Revenues",
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "RevenueFromContractWithCustomerIncludingAssessedTax",
        "SalesRevenueNet",
        "SalesRevenueGoodsNet",
        "RevenueNet",
    ],
    "cost_of_revenue": [
        "CostOfRevenue", "CostOfGoodsAndServicesSold", "CostOfServices",
        "CostOfGoodsSold", "CostOfSales",
    ],
    "gross_profit": ["GrossProfit"],
    "operating_income": ["OperatingIncomeLoss"],
    "net_income": ["NetIncomeLoss", "ProfitLoss", "NetIncomeLossAttributableToParent"],
    "eps_basic": ["EarningsPerShareBasic"],
    "eps_diluted": ["EarningsPerShareDiluted"],
    "total_assets": ["Assets"],
    # NOTE: LiabilitiesAndStockholdersEquity is deliberately NOT a fallback here.
    # It is liabilities PLUS equity - i.e. total assets - so a filer that doesn't
    # tag bare Liabilities would silently report assets as liabilities and blow up
    # debt_to_equity. Better to report nothing than something confidently wrong.
    "total_liabilities": ["Liabilities"],
    "current_assets": ["AssetsCurrent"],
    "current_liabilities": ["LiabilitiesCurrent"],
    "stockholders_equity": [
        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
        "StockholdersEquity",
    ],
    "long_term_debt": ["LongTermDebt", "LongTermDebtNoncurrent"],
    "short_term_debt": ["ShortTermBorrowings", "DebtCurrent"],
    "cash": ["CashAndCashEquivalentsAtCarryingValue", "Cash"],
    "operating_cash_flow": ["NetCashProvidedByUsedInOperatingActivities"],
    "shares_outstanding": [
        "CommonStockSharesOutstanding",
        "EntityCommonStockSharesOutstanding",
        # WeightedAverageNumberOfSharesOutstandingBasic is a DURATION fact, unlike
        # the two above; it is last so it is only used when no instant count exists.
        "WeightedAverageNumberOfSharesOutstandingBasic",
    ],
    "r_and_d_expense": ["ResearchAndDevelopmentExpense"],
    "sga_expense": ["SellingGeneralAndAdministrativeExpense"],
    "depreciation_amortization": [
        "DepreciationDepletionAndAmortization", "DepreciationAndAmortization",
    ],
    "interest_expense": ["InterestExpense", "InterestExpenseDebt"],
    # Cash flow & capital allocation
    "capex": [
        "PaymentsToAcquirePropertyPlantAndEquipment",
        "PaymentsToAcquireProductiveAssets",
    ],
    "free_cash_flow": [],  # Computed deterministically: operating_cash_flow - abs(capex)
    "dividends_paid": [
        "PaymentsOfDividends",
        "PaymentsOfDividendsCommonStock",
    ],
    "share_repurchases": ["PaymentsForRepurchaseOfCommonStock"],
    "stock_based_comp": [
        "ShareBasedCompensation",
        "AllocatedShareBasedCompensationExpense",
    ],
    # Working capital & balance sheet depth
    "accounts_receivable": [
        "AccountsReceivableNetCurrent",
        "ReceivablesNetCurrent",
    ],
    "inventory": ["InventoryNet"],
    "accounts_payable": ["AccountsPayableCurrent"],
    "deferred_revenue": [
        "ContractWithCustomerLiabilityCurrent",
        "DeferredRevenueCurrent",
    ],
    "goodwill": ["Goodwill"],
    "intangible_assets": [
        "IntangibleAssetsNetExcludingGoodwill",
        "FiniteLivedIntangibleAssetsNet",
    ],
    "retained_earnings": ["RetainedEarningsAccumulatedDeficit"],
    # Bank & financial-institution lines
    "net_interest_income": [
        "InterestIncomeExpenseNet",
        "InterestIncomeExpenseAfterProvisionForLoanLoss",
    ],
    "interest_income": [
        "InterestAndDividendIncomeOperating",
        "InterestIncomeOperating",
    ],
    "noninterest_income": ["NoninterestIncome"],
    "deposits": ["Deposits"],
    "loans_receivable": [
        "LoansAndLeasesReceivableNetReportedAmount",
        "NotesReceivableNet",
    ],
}

# IFRS (20-F / 40-F foreign private issuers) fallback chains, ranked after us-gaap.
IFRS_CONCEPT_CHAINS: dict[str, list[str]] = {
    "revenue": ["Revenue", "RevenueFromContractsWithCustomers"],
    "cost_of_revenue": ["CostOfSales"],
    "gross_profit": ["GrossProfit"],
    "operating_income": ["ProfitLossFromOperatingActivities"],
    "net_income": ["ProfitLoss", "ProfitLossAttributableToOwnersOfParent"],
    "eps_basic": ["BasicEarningsLossPerShare"],
    "eps_diluted": ["DilutedEarningsLossPerShare"],
    "total_assets": ["Assets"],
    "total_liabilities": ["Liabilities"],
    "current_assets": ["CurrentAssets"],
    "current_liabilities": ["CurrentLiabilities"],
    "stockholders_equity": ["Equity", "EquityAttributableToOwnersOfParent"],
    "long_term_debt": ["NoncurrentFinancialLiabilities"],
    "cash": ["CashAndCashEquivalents"],
    "operating_cash_flow": ["CashFlowsFromUsedInOperatingActivities"],
    "capex": ["PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities"],
    "dividends_paid": ["DividendsPaidClassifiedAsFinancingActivities"],
    "accounts_receivable": ["TradeAndOtherCurrentReceivables"],
    "inventory": ["Inventories"],
    "accounts_payable": ["TradeAndOtherCurrentPayables"],
    "goodwill": ["Goodwill"],
    "intangible_assets": ["IntangibleAssetsOtherThanGoodwill"],
    "retained_earnings": ["RetainedEarnings"],
    "r_and_d_expense": ["ResearchAndDevelopmentExpense"],
    "interest_expense": ["FinanceCosts"],
}

# Balance-sheet stocks: point-in-time, no duration, never de-cumulated.
INSTANT_METRICS = frozenset({
    "total_assets", "total_liabilities", "current_assets", "current_liabilities",
    "stockholders_equity", "long_term_debt", "short_term_debt", "cash",
    "shares_outstanding", "accounts_receivable", "inventory", "accounts_payable",
    "deferred_revenue", "goodwill", "intangible_assets", "retained_earnings",
    "deposits", "loans_receivable",
})
FLOW_METRICS = frozenset(CONCEPT_CHAINS) - INSTANT_METRICS

# Per-share values are ratios: they are NOT summed or de-cumulated arithmetically.
RATIO_METRICS = frozenset({"eps_basic", "eps_diluted"})

QUARTER_DAYS = 91
ANNUAL_DAYS = 365
DURATION_TOLERANCE = 20          # a "quarter" in practice runs 85-98 days
ANNUAL_TOLERANCE = 30


@dataclass(frozen=True)
class Fact:
    metric: str
    concept: str
    concept_rank: int            # position in the chain; lower wins
    value: float
    end: date
    start: date | None
    fy: int
    fp: str
    form: str
    filed: date | None = None
    taxonomy: str = "us-gaap"
    accession: str = ""
    unit: str = "USD"

    @property
    def duration_days(self) -> int | None:
        if self.start is None:
            return None
        return (self.end - self.start).days

    @property
    def is_instant(self) -> bool:
        return self.start is None


def _parse_date(s: str | None) -> date | None:
    try:
        return date.fromisoformat(s) if s else None
    except (ValueError, TypeError):
        return None


def collect_facts(companyfacts: dict) -> dict[str, list[Fact]]:
    """Every usable fact per metric, from EVERY concept in the us-gaap/dei/ifrs-full chains.

    The old code chose one concept up front and lived with it. Collecting all of
    them and ranking by chain position lets a filer switch tags mid-history
    without a metric silently going blank.
    """
    all_tax = companyfacts.get("facts", {})
    gaap = all_tax.get("us-gaap", {})
    dei = all_tax.get("dei", {})
    ifrs = all_tax.get("ifrs-full", {})
    out: dict[str, list[Fact]] = {}

    for metric, chain in CONCEPT_CHAINS.items():
        facts: list[Fact] = []
        sources: list[tuple[int, str, str, dict | None]] = []
        for rank, concept in enumerate(chain):
            if concept in gaap:
                sources.append((rank, "us-gaap", concept, gaap.get(concept)))
            elif concept in dei:
                sources.append((rank, "dei", concept, dei.get(concept)))
        ifrs_base = len(chain) + 10
        for idx, concept in enumerate(IFRS_CONCEPT_CHAINS.get(metric, ())):
            if concept in ifrs:
                sources.append((ifrs_base + idx, "ifrs-full", concept, ifrs.get(concept)))

        for rank, taxonomy, concept, node in sources:
            if not node:
                continue
            for unit, entries in (node.get("units") or {}).items():
                # USD, shares, USD/shares are the units we model. Anything else
                # (pure, EUR, ...) is a different measure - skip rather than mix.
                if unit not in ("USD", "shares", "USD/shares"):
                    continue
                for e in entries:
                    val, end = e.get("val"), _parse_date(e.get("end"))
                    if val is None or end is None:
                        continue
                    facts.append(Fact(
                        metric=metric, concept=concept, concept_rank=rank,
                        value=float(val), end=end, start=_parse_date(e.get("start")),
                        fy=int(e.get("fy") or 0), fp=(e.get("fp") or ""),
                        form=(e.get("form") or ""), filed=_parse_date(e.get("filed")),
                        taxonomy=taxonomy, accession=(e.get("accn") or ""), unit=unit,
                    ))
        out[metric] = facts
    return out


def _target_duration(fp: str) -> int:
    return ANNUAL_DAYS if fp == "FY" else QUARTER_DAYS


def _duration_ok(days: int, fp: str) -> bool:
    tol = ANNUAL_TOLERANCE if fp == "FY" else DURATION_TOLERANCE
    return abs(days - _target_duration(fp)) <= tol


def _filed_ord(f: Fact) -> int:
    return f.filed.toordinal() if f.filed else 0


def pick(facts: list[Fact], metric: str, end: date, fp: str) -> Fact | None:
    """The single best fact for one metric in one period.

    Instants match on end date alone. Flows must match the period's natural
    duration - this is what stops a 180-day year-to-date figure being served as a
    quarter. Ties break on chain rank, duration fit, then the most recently
    filed value (so restatements and amendments win over stale initial filings).
    """
    candidates = [f for f in facts if f.end == end]
    if not candidates:
        return None

    if metric in INSTANT_METRICS:
        inst = [f for f in candidates if f.is_instant]
        # shares_outstanding falls back to the weighted-average duration fact
        pool = inst or candidates
        return sorted(pool, key=lambda f: (f.concept_rank, -_filed_ord(f), -f.fy))[0]

    sized = [f for f in candidates
             if f.duration_days is not None and _duration_ok(f.duration_days, fp)]
    if not sized:
        return None
    return sorted(
        sized,
        key=lambda f: (
            f.concept_rank,
            abs(f.duration_days - _target_duration(fp)),
            -_filed_ord(f),
            -f.fy,
        ),
    )[0]


def _decumulate_with_source(facts: list[Fact], metric: str, end: date, fp: str) -> tuple[float, Fact] | None:
    """Fallback for filers that report ONLY year-to-date in their 10-Qs.

    Qn = YTD(Qn) - YTD(Q(n-1)). Only ever called for flow metrics, and never for
    per-share ratios, where the subtraction is not meaningful. Requires both
    operands to come from the same XBRL concept and span a single quarter
    (91 +/- 20 days) so a missing prior quarter never yields a 6-month total.
    """
    if metric in INSTANT_METRICS or metric in RATIO_METRICS or fp == "FY":
        return None
    ytd = [f for f in facts
           if f.end == end and f.duration_days and f.duration_days > QUARTER_DAYS + DURATION_TOLERANCE]
    if not ytd:
        return None
    for cur in sorted(ytd, key=lambda f: (f.concept_rank, -_filed_ord(f), -f.duration_days)):
        if cur.start is None:
            continue
        # The prior stretch must share the exact concept and fiscal-year start,
        # and end one quarter (~91 +/- 20 days) before cur.end.
        prior = [
            f for f in facts
            if f.concept == cur.concept
            and f.start == cur.start
            and f.end < cur.end
            and f.duration_days
            and abs((cur.end - f.end).days - QUARTER_DAYS) <= DURATION_TOLERANCE
        ]
        if not prior:
            continue
        prev = sorted(prior, key=lambda f: (abs((cur.end - f.end).days - QUARTER_DAYS), -_filed_ord(f)))[0]
        return cur.value - prev.value, cur
    return None


def _decumulate(facts: list[Fact], metric: str, end: date, fp: str) -> float | None:
    res = _decumulate_with_source(facts, metric, end, fp)
    return res[0] if res is not None else None


def _infer_fye_month(fy_ends: list[date]) -> int:
    """Infer the company's fiscal-year-end month from its annual period ends."""
    if not fy_ends:
        return 12
    # Most recent annual period end defines the active fiscal calendar.
    latest = max(fy_ends)
    # 52/53-week calendars ending Jan 1..7 belong to the December fiscal year.
    if latest.month == 1 and latest.day <= 7:
        return 12
    return latest.month


def _infer_quarter_fp_fy(end: date, fye_month: int) -> tuple[str, int]:
    """Compute canonical (Q1..Q4, fy) from period_end and fiscal-year-end month."""
    eff_month = 12 if (end.month == 1 and end.day <= 7 and fye_month == 12) else end.month
    eff_year = end.year - 1 if (end.month == 1 and end.day <= 7 and fye_month == 12) else end.year
    months_after = (eff_month - fye_month - 1) % 12
    q_num = (months_after // 3) + 1
    fy = eff_year + (1 if eff_month > fye_month else 0)
    return f"Q{q_num}", fy


def _infer_fy_year(end: date, candidates: list[Fact]) -> int:
    """Determine the true fiscal year for an annual fact ending at ``end``.

    SEC comparative rows inside later 10-Ks carry the *later* filing's fy.
    Trust a filing's fy only when it was filed shortly after ``end`` (original
    filing, not a comparative column); otherwise derive from ``end.year``.
    """
    orig = [
        f for f in candidates
        if f.fy and f.filed and -15 <= (f.filed - end).days <= 160
        and abs(f.fy - end.year) <= 1
    ]
    if orig:
        best = sorted(orig, key=lambda f: (f.filed, f.fy))[0]
        return best.fy
    # 52/53-week calendars ending in the first week of January belong to end.year - 1.
    if end.month == 1 and end.day <= 7:
        return end.year - 1
    # Fall back to the earliest plausible fy within 1 year of end.year, else end.year.
    plausible = [f.fy for f in candidates if f.fy and abs(f.fy - end.year) <= 1]
    if plausible:
        return min(plausible)
    return end.year


def periods(all_facts: dict[str, list[Fact]], limit: int = 24) -> list[tuple[date, str, int, str]]:
    """Reporting periods worth building a snapshot for, newest first.

    Driven by income-statement flows and keyed by ``(end, is_annual)`` rather
    than ``(end, filing_fp)`` so comparative columns from later 10-Qs/10-Ks can
    never spawn duplicate rows for the same quarter or stamp a prior fiscal year
    with a later filing's ``fy`` (#35).
    """
    buckets: dict[tuple[date, bool], list[Fact]] = {}
    for metric in ("revenue", "net_income", "operating_income"):
        for f in all_facts.get(metric, []):
            dur = f.duration_days
            if dur is None:
                continue
            if _duration_ok(dur, "FY"):
                buckets.setdefault((f.end, True), []).append(f)
            elif _duration_ok(dur, "Q1"):
                buckets.setdefault((f.end, False), []).append(f)

    fy_ends = [end for (end, is_annual) in buckets if is_annual]
    fye_month = _infer_fye_month(fy_ends)

    resolved: list[tuple[date, str, int, str]] = []
    for (end, is_annual), facts in buckets.items():
        if is_annual:
            fy = _infer_fy_year(end, facts)
            forms = [f.form for f in facts if f.form]
            form = "10-K" if any(fm.startswith("10-K") for fm in forms) else (forms[0] if forms else "10-K")
            resolved.append((end, "FY", fy, form))
        else:
            # Prefer an original 10-Q filing for this quarter (filed within ~150d of end)
            orig_q = [
                f for f in facts
                if f.fp in ("Q1", "Q2", "Q3")
                and f.fy
                and f.filed and -15 <= (f.filed - end).days <= 160
                and abs(f.fy - end.year) <= 1
            ]
            if orig_q:
                best = sorted(orig_q, key=lambda f: (f.filed, f.fy))[0]
                fp, fy, form = best.fp, best.fy, best.form or "10-Q"
            else:
                # Comparative-only quarter or Q4 standalone 90-day fact from a 10-K
                fp, fy = _infer_quarter_fp_fy(end, fye_month)
                # If this quarter matches an FY end, adopt that FY's exact fiscal year
                for fy_end in fy_ends:
                    if abs((end - fy_end).days) <= 7:
                        fp = "Q4"
                        fy = _infer_fy_year(fy_end, buckets[(fy_end, True)])
                        break
                forms = [f.form for f in facts if f.form]
                form = ("10-Q" if fp != "Q4" and any(fm.startswith("10-Q") for fm in forms)
                        else (forms[0] if forms else ("10-K" if fp == "Q4" else "10-Q")))
            resolved.append((end, fp, fy, form))

    # Deduplicate any accidental (end, fp) collision and sort newest first (FY before Q4 on same end).
    dedup: dict[tuple[date, str], tuple[date, str, int, str]] = {}
    for item in resolved:
        dedup.setdefault((item[0], item[1]), item)
    ordered = sorted(dedup.values(), key=lambda t: (t[0], 1 if t[1] == "FY" else 0), reverse=True)
    return ordered[:limit]


def _matching_versions(facts: list[Fact], metric: str, end: date, fp: str, chosen: Fact) -> list[Fact]:
    """All filed versions matching the winning concept & period for point-in-time history."""
    out: dict[tuple[str, str], Fact] = {}
    for f in facts:
        if f.end != end or f.concept != chosen.concept or f.taxonomy != chosen.taxonomy:
            continue
        if metric in INSTANT_METRICS:
            if chosen.is_instant and not f.is_instant:
                continue
        else:
            if f.duration_days is None or not _duration_ok(f.duration_days, fp):
                continue
        filed_s = f.filed.isoformat() if f.filed else ""
        key = (filed_s, f.accession)
        prev = out.get(key)
        if prev is None or (f.duration_days or 0) == (chosen.duration_days or 0):
            out[key] = f
    return list(out.values())


def build_snapshots_with_ledger(companyfacts: dict, limit: int = 60) -> tuple[list[dict], list[dict]]:
    """companyfacts JSON -> (snapshots rows, fact_ledger provenance & point-in-time rows)."""
    all_facts = collect_facts(companyfacts)
    rows: list[dict] = []
    ledger: list[dict] = []

    for end, fp, fy, form in periods(all_facts, limit=limit):
        end_iso = end.isoformat()
        row: dict = {
            "period_end": end_iso, "fp": fp, "fy": fy, "form": form,
            "duration_days": _target_duration(fp),
        }
        chosen_by_metric: dict[str, Fact] = {}
        for metric in CONCEPT_CHAINS:
            facts = all_facts.get(metric, [])
            if not facts:
                row[metric] = None
                continue
            chosen = pick(facts, metric, end, fp)
            if chosen is not None:
                row[metric] = chosen.value
                chosen_by_metric[metric] = chosen
                chosen_key = (chosen.filed.isoformat() if chosen.filed else "", chosen.accession)
                for ver in _matching_versions(facts, metric, end, fp, chosen):
                    v_filed = ver.filed.isoformat() if ver.filed else ""
                    ledger.append({
                        "period_end": end_iso,
                        "fp": fp,
                        "fy": fy,
                        "metric": metric,
                        "filed_date": v_filed,
                        "accession": ver.accession,
                        "form": ver.form or form,
                        "taxonomy": ver.taxonomy,
                        "concept": ver.concept,
                        "unit": ver.unit,
                        "duration_days": ver.duration_days,
                        "method": "direct",
                        "value": ver.value,
                        "is_latest": 1 if (v_filed, ver.accession) == chosen_key else 0,
                    })
                continue
            # No natively-correct fact: try de-cumulating a YTD figure.
            dec = _decumulate_with_source(facts, metric, end, fp)
            if dec is not None:
                val, src = dec
                row[metric] = val
                chosen_by_metric[metric] = src
                ledger.append({
                    "period_end": end_iso,
                    "fp": fp,
                    "fy": fy,
                    "metric": metric,
                    "filed_date": src.filed.isoformat() if src.filed else "",
                    "accession": src.accession,
                    "form": src.form or form,
                    "taxonomy": src.taxonomy,
                    "concept": src.concept,
                    "unit": src.unit,
                    "duration_days": _target_duration(fp),
                    "method": "decumulated",
                    "value": val,
                    "is_latest": 1,
                })
            else:
                row[metric] = None

        # Gross profit is frequently not tagged even when both inputs are.
        if row.get("gross_profit") is None and row.get("revenue") is not None \
                and row.get("cost_of_revenue") is not None:
            gp_val = row["revenue"] - row["cost_of_revenue"]
            row["gross_profit"] = gp_val
            src = chosen_by_metric.get("revenue") or chosen_by_metric.get("cost_of_revenue")
            ledger.append({
                "period_end": end_iso, "fp": fp, "fy": fy, "metric": "gross_profit",
                "filed_date": (src.filed.isoformat() if src and src.filed else ""),
                "accession": (src.accession if src else ""),
                "form": (src.form if src and src.form else form),
                "taxonomy": "derived", "concept": "revenue - cost_of_revenue",
                "unit": "USD", "duration_days": _target_duration(fp),
                "method": "computed", "value": gp_val, "is_latest": 1,
            })

        # Free cash flow = operating cash flow - capital expenditures (positive outflow in GAAP).
        if row.get("operating_cash_flow") is not None and row.get("capex") is not None:
            fcf_val = row["operating_cash_flow"] - abs(row["capex"])
            row["free_cash_flow"] = fcf_val
            src = chosen_by_metric.get("operating_cash_flow") or chosen_by_metric.get("capex")
            ledger.append({
                "period_end": end_iso, "fp": fp, "fy": fy, "metric": "free_cash_flow",
                "filed_date": (src.filed.isoformat() if src and src.filed else ""),
                "accession": (src.accession if src else ""),
                "form": (src.form if src and src.form else form),
                "taxonomy": "derived", "concept": "operating_cash_flow - abs(capex)",
                "unit": "USD", "duration_days": _target_duration(fp),
                "method": "computed", "value": fcf_val, "is_latest": 1,
            })

        rows.append(row)
    return rows, ledger


def build_snapshots(companyfacts: dict, limit: int = 24) -> list[dict]:
    """companyfacts JSON -> per-period rows ready for the snapshots table."""
    rows, _ = build_snapshots_with_ledger(companyfacts, limit=limit)
    return rows


def load(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)
