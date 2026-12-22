"""Comparison of the index with MoSPI's official domestic airfare CPI."""

import csv
import os
from typing import Any, Dict, List, Optional

import numpy as np
from sqlalchemy.orm import Session

from packages.schemas.models import BenchmarkValue, IndexValue

# Not "CPI_AIRFARE_DOMESTIC": older databases hold made-up 2012-base values under that name.
AIRFARE_CPI = "CPI_AIRFARE_DOMESTIC_2024"
REFERENCE_CSV = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "reference", "mospi_cpi_benchmark.csv"
)

# A year covers one full festival and holiday cycle. With only a handful of
# months, two unrelated series can easily show a correlation above 0.9.
MIN_MONTHS_FOR_CORRELATION = 12
# A month is comparable when most of it was observed over most of the basket.
MIN_DAYS_PER_MONTH = 20
MIN_COVERAGE_PCT = 80.0
ALIGNMENT_ALERT_BELOW = 0.8
ALIGNMENT_ALERT_MONTHS = 3


def load_reference_csv(path: str = REFERENCE_CSV) -> List[Dict[str, Any]]:
    """Read the committed copy of the official series, oldest first."""
    with open(path, encoding="utf-8") as f:
        rows = [
            {"period": r["period"].strip(), "index_value": float(r["index_value"])}
            for r in csv.DictReader(f)
            if r["indicator_name"].strip() == AIRFARE_CPI
        ]
    return sorted(rows, key=lambda r: r["period"])


def next_month(period: str, months: int = 1) -> str:
    """'2026-12', 1 -> '2027-01'."""
    n = int(period[:4]) * 12 + int(period[5:7]) - 1 + months
    return f"{n // 12}-{n % 12 + 1:02d}"


def monthly_changes(series: Dict[str, float]) -> Dict[str, float]:
    """% change on the previous month, only where that month is also present."""
    return {
        month: (series[month] / series[previous] - 1.0) * 100.0
        for previous in series
        if (month := next_month(previous)) in series and series[previous] > 0
    }


def correlation(xs: List[float], ys: List[float]) -> Optional[float]:
    """Pearson r, or None when it is undefined (too short, or a constant series)."""
    if len(xs) < 3 or np.ptp(xs) == 0 or np.ptp(ys) == 0:
        return None
    return float(np.corrcoef(xs, ys)[0, 1])


def _confidence_interval(r: float, n: int) -> List[float]:
    """95% interval for r (Fisher transformation)."""
    z = np.arctanh(np.clip(r, -0.999999, 0.999999))
    half = 1.96 / np.sqrt(n - 3)
    return [round(float(np.tanh(z - half)), 3), round(float(np.tanh(z + half)), 3)]


class BenchmarkMatcherService:
    """Compares the monthly average index with the official airfare CPI."""

    METHODOLOGICAL_DISCLOSURE = (
        "Directional co-movement analysis. The benchmark is MoSPI's CPI item 'Airfare' "
        "(07.3.3.1.2.01, passenger transport by air, domestic; All India, Combined, 2024=100). "
        "It comes from MoSPI's retrospective survey collection, while this index averages daily "
        "online quotes for travel 15 days ahead on 10 routes, so levels are not expected to match. "
        f"No correlation is reported before {MIN_MONTHS_FOR_CORRELATION} complete shared months."
    )

    @classmethod
    def get_benchmark_series(
        cls, db: Session, indicator_name: str = AIRFARE_CPI
    ) -> List[Dict[str, Any]]:
        """Official series, oldest first; the committed copy if none is stored yet."""
        records = (
            db.query(BenchmarkValue)
            .filter(BenchmarkValue.indicator == indicator_name)
            .order_by(BenchmarkValue.period.asc())
            .all()
        )
        if records:
            return [{"period": r.period, "index_value": r.value} for r in records]
        if indicator_name == AIRFARE_CPI and os.path.exists(REFERENCE_CSV):
            return load_reference_csv()
        return []

    @classmethod
    def get_index_monthly(cls, db: Session, series: str = "TOTAL_PRICE") -> List[Dict[str, Any]]:
        """Monthly mean of the published daily headline.

        TOTAL_PRICE by default: a consumer price index measures what is paid,
        taxes included.
        """
        rows = (
            db.query(IndexValue.period_start, IndexValue.index_value, IndexValue.coverage_rate)
            .filter(
                IndexValue.index_series == series,
                IndexValue.series_type == "HEADLINE",
                IndexValue.index_type == "HEADLINE_T15",
                IndexValue.route_id.is_(None),
                IndexValue.index_value > 0,
            )
            .all()
        )
        months: Dict[str, List[Any]] = {}
        for row in rows:
            months.setdefault(f"{row.period_start:%Y-%m}", []).append(row)
        return [
            {
                "period": period,
                "index_value": float(np.mean([r.index_value for r in days])),
                "days": len({r.period_start for r in days}),
                "coverage_rate": float(np.mean([r.coverage_rate or 0.0 for r in days])),
            }
            for period, days in sorted(months.items())
        ]

    @classmethod
    def scorecard(cls, db: Session) -> Dict[str, Any]:
        """The comparison as it stands now, from stored data only."""
        return cls.calculate_directional_co_movement(
            cls.get_index_monthly(db), cls.get_benchmark_series(db)
        )

    @classmethod
    def calculate_directional_co_movement(
        cls,
        prototype_monthly: List[Dict[str, Any]],
        mospi_monthly: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Compare two monthly series of {'period': 'YYYY-MM', 'index_value': float}.

        Statistics use month-on-month changes, not levels: any two series that
        both rise over time have a high correlation of levels.
        """
        official = {r["period"]: float(r["index_value"]) for r in mospi_monthly}
        shared = sorted(
            (r for r in prototype_monthly if r["period"] in official), key=lambda r: r["period"]
        )
        ours_all = {r["period"]: float(r["index_value"]) for r in shared}
        complete = {
            r["period"]
            for r in shared
            if r.get("days", MIN_DAYS_PER_MONTH) >= MIN_DAYS_PER_MONTH
            and r.get("coverage_rate", 100.0) >= MIN_COVERAGE_PCT
        }

        ours_changes = monthly_changes({p: v for p, v in ours_all.items() if p in complete})
        official_changes = monthly_changes(official)
        paired = sorted(set(ours_changes) & set(official_changes))
        xs = [ours_changes[p] for p in paired]
        ys = [official_changes[p] for p in paired]
        matches = [(x > 0) == (y > 0) for x, y in zip(xs, ys)]

        if not shared:
            status = "NO_OVERLAP"
        elif len(complete) < MIN_MONTHS_FOR_CORRELATION:
            status = "TOO_FEW_MONTHS"
        else:
            status = "DIRECTIONAL_TRACKING"

        r = correlation(xs, ys) if status == "DIRECTIONAL_TRACKING" else None
        first = shared[0]["period"] if shared else None
        display_changes = monthly_changes(ours_all)
        return {
            "status": status,
            "benchmark_source": "MoSPI CPI, Airfare (domestic), All India Combined, 2024=100",
            "benchmark_latest_period": max(official, default=None),
            "overlapping_periods_count": len(shared),
            "complete_periods_count": len(complete),
            "required_periods_count": MIN_MONTHS_FOR_CORRELATION,
            "metrics": {
                "months_compared": len(paired),
                "months_same_direction": sum(matches),
                "directional_accuracy_pct": (
                    round(100.0 * sum(matches) / len(matches), 1) if r is not None else None
                ),
                "pearson_correlation_r": round(r, 3) if r is not None else None,
                "pearson_95_ci": _confidence_interval(r, len(xs)) if r is not None else None,
            },
            "regulatory_alignment_score": round(r, 3) if r is not None else None,
            "alignment_alert": cls._alignment_alert(xs, ys),
            "methodology_disclosure": cls.METHODOLOGICAL_DISCLOSURE,
            "comparative_series": [
                {
                    "period": p,
                    "prototype_monthly_index": round(ours_all[p], 2),
                    "mospi_cpi_airfare": round(official[p], 2),
                    "prototype_rebased": round(ours_all[p] / ours_all[first] * 100.0, 2),
                    "mospi_rebased": round(official[p] / official[first] * 100.0, 2),
                    "prototype_change_pct": _rounded(display_changes.get(p)),
                    "mospi_change_pct": _rounded(official_changes.get(p) if p != first else None),
                    "complete": p in complete,
                }
                for p in ours_all
            ],
        }

    @staticmethod
    def _alignment_alert(xs: List[float], ys: List[float]) -> bool:
        """True when r has been below the limit at each of the last three month-ends."""
        minimum = MIN_MONTHS_FOR_CORRELATION - 1  # 12 months give 11 changes
        if len(xs) < minimum + ALIGNMENT_ALERT_MONTHS - 1:
            return False
        ends = range(len(xs) - ALIGNMENT_ALERT_MONTHS + 1, len(xs) + 1)
        recent = [correlation(xs[:end], ys[:end]) for end in ends]
        return all(r is not None and r < ALIGNMENT_ALERT_BELOW for r in recent)


def _rounded(value: Optional[float]) -> Optional[float]:
    return round(value, 2) if value is not None else None
