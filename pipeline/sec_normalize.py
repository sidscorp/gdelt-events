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
}

# Balance-sheet stocks: point-in-time, no duration, never de-cumulated.
INSTANT_METRICS = frozenset({
    "total_assets", "total_liabilities", "current_assets", "current_liabilities",
    "stockholders_equity", "long_term_debt", "short_term_debt", "cash",
    "shares_outstanding",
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
    """Every usable fact per metric, from EVERY concept in the chain.

    The old code chose one concept up front and lived with it. Collecting all of
    them and ranking by chain position lets a filer switch tags mid-history
    without a metric silently going blank.
    """
    gaap = companyfacts.get("facts", {}).get("us-gaap", {})
    dei = companyfacts.get("facts", {}).get("dei", {})
    out: dict[str, list[Fact]] = {}

    for metric, chain in CONCEPT_CHAINS.items():
        facts: list[Fact] = []
        for rank, concept in enumerate(chain):
            node = gaap.get(concept) or dei.get(concept)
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


def _decumulate(facts: list[Fact], metric: str, end: date, fp: str) -> float | None:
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
        return cur.value - prev.value
    return None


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


def build_snapshots(companyfacts: dict, limit: int = 24) -> list[dict]:
    """companyfacts JSON -> per-period rows ready for the snapshots table."""
    all_facts = collect_facts(companyfacts)
    rows: list[dict] = []

    for end, fp, fy, form in periods(all_facts, limit=limit):
        row: dict = {
            "period_end": end.isoformat(), "fp": fp, "fy": fy, "form": form,
            "duration_days": _target_duration(fp),
        }
        for metric in CONCEPT_CHAINS:
            facts = all_facts.get(metric, [])
            chosen = pick(facts, metric, end, fp)
            if chosen is not None:
                row[metric] = chosen.value
                continue
            # No natively-correct fact: try de-cumulating a YTD figure.
            row[metric] = _decumulate(facts, metric, end, fp)

        # Gross profit is frequently not tagged even when both inputs are.
        if row.get("gross_profit") is None and row.get("revenue") is not None \
                and row.get("cost_of_revenue") is not None:
            row["gross_profit"] = row["revenue"] - row["cost_of_revenue"]
        rows.append(row)
    return rows


def load(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)
