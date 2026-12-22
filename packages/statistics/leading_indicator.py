"""Does the index move before the official airfare CPI does?

Compares month-on-month changes of the monthly mean index with those of MoSPI's
airfare CPI, shifted by 0 to 2 months. The official series is monthly, so a lead
of a few weeks cannot be measured, and stretching it to weekly values would only
repeat each figure and make chance results look significant.
"""

from typing import Any, Dict, List

from sqlalchemy.orm import Session

from packages.statistics.benchmark_matcher import (
    AIRFARE_CPI,
    MIN_COVERAGE_PCT,
    MIN_DAYS_PER_MONTH,
    MIN_MONTHS_FOR_CORRELATION,
    BenchmarkMatcherService,
    correlation,
    monthly_changes,
    next_month,
)

MAX_LAG_MONTHS = 2
CLAIM_MIN_R = 0.6  # roughly where r differs from zero at the 5% level for 11 changes


def compute_lead_lag(index: Dict[str, float], cpi: Dict[str, float]) -> Dict[str, Any]:
    """Correlate index changes with official changes 0..2 months later.

    Both inputs are {"YYYY-MM": value}. A positive lag means the index moved first.
    """
    shared = sorted(set(index) & set(cpi))
    result: Dict[str, Any] = {
        "status": "INSUFFICIENT_ALIGNMENT",
        "aligned_months": len(shared),
        "required_aligned_months": MIN_MONTHS_FOR_CORRELATION,
        "lags": [],
        "best_lag_months": None,
        "claim": None,
    }
    if len(shared) < MIN_MONTHS_FOR_CORRELATION:
        return result

    ours, official = monthly_changes(index), monthly_changes(cpi)
    lags: List[Dict[str, Any]] = []
    for lag in range(MAX_LAG_MONTHS + 1):
        pairs = [(x, official[m]) for p, x in sorted(ours.items())
                 if (m := next_month(p, lag)) in official]
        if len(pairs) < MIN_MONTHS_FOR_CORRELATION - 1:
            continue
        r = correlation([x for x, _ in pairs], [y for _, y in pairs])
        if r is None:
            continue
        same = sum((x > 0) == (y > 0) for x, y in pairs)
        lags.append(
            {
                "lag_months": lag,
                "pearson_r": round(r, 3),
                "directional_accuracy_pct": round(100.0 * same / len(pairs), 1),
                "aligned_points": len(pairs),
            }
        )
    if not lags:
        return result

    best = max(lags, key=lambda x: x["pearson_r"])
    result.update(status="COMPLETED", lags=lags, best_lag_months=best["lag_months"])
    if best["lag_months"] > 0 and best["pearson_r"] >= CLAIM_MIN_R:
        result["claim"] = (
            f"Changes in this index came before changes in the official airfare CPI by "
            f"{best['lag_months']} month(s) (r = {best['pearson_r']:.2f}, "
            f"{best['aligned_points']} months)."
        )
    return result


class LeadingIndicatorService:
    """Runs the lead-lag comparison on stored data."""

    METHODOLOGY_DISCLOSURE = (
        "Month-on-month changes of the monthly mean index against MoSPI's CPI item 'Airfare' "
        "(domestic), 0 to 2 months later. The practical lead is timing: this index is available "
        "daily, while the official figure is published around the 12th of the following month."
    )

    @classmethod
    def get_leading_indicator(
        cls, db: Session, series: str = "TOTAL_PRICE", indicator: str = AIRFARE_CPI
    ) -> Dict[str, Any]:
        cpi = {
            r["period"]: r["index_value"]
            for r in BenchmarkMatcherService.get_benchmark_series(db, indicator)
        }
        index = {
            r["period"]: r["index_value"]
            for r in BenchmarkMatcherService.get_index_monthly(db, series)
            if r["days"] >= MIN_DAYS_PER_MONTH and r["coverage_rate"] >= MIN_COVERAGE_PCT
        }
        result = compute_lead_lag(index, cpi) if cpi else {"status": "NO_BENCHMARK", "claim": None}
        return {
            **result,
            "methodology_disclosure": cls.METHODOLOGY_DISCLOSURE,
            "benchmark_indicator": indicator,
            "prototype_series": series,
            "prototype_months": len(index),
            "benchmark_months": len(cpi),
        }
