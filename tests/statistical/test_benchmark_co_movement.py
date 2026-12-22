"""The comparison with MoSPI's airfare CPI must only report what the data supports."""

import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from packages.schemas.models import Base, BenchmarkValue, IndexValue
from packages.statistics.benchmark_matcher import (
    AIRFARE_CPI,
    BenchmarkMatcherService,
    load_reference_csv,
    monthly_changes,
    next_month,
)
from packages.statistics.leading_indicator import compute_lead_lag
from services.reference import mospi_cpi

compare = BenchmarkMatcherService.calculate_directional_co_movement

# 15 months of uneven changes (%), so that no lag matches another by accident.
CHANGES = [3, -2, 5, 1, -4, 6, -1, 2, -5, 4, 7, -3, 2, -6]


def months(count, start="2026-01"):
    return [next_month(start, i) for i in range(count)]


def series(changes, start="2026-01", base=100.0):
    values = [base]
    for pct in changes:
        values.append(values[-1] * (1 + pct / 100))
    return [{"period": p, "index_value": v} for p, v in zip(months(len(values), start), values)]


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def api_row(month="November", year="2026", index="148.00", **changes):
    row = {"item": "Airfare", "sector": "Combined", "state": "All India", "base_year": "2024",
           "month": month, "year": year, "index": index}
    return {**row, **changes}


@pytest.fixture
def mospi_api(monkeypatch):
    """Serve the given pages in place of the MoSPI API."""
    pages = []

    class Response:
        def __init__(self, rows):
            self.rows = rows

        def raise_for_status(self):
            pass

        def json(self):
            return {"data": self.rows, "meta_data": {"totalPages": len(pages)}}

    monkeypatch.setattr(
        mospi_cpi.requests, "get", lambda url, params, timeout: Response(pages[params["page"] - 1])
    )
    return pages


def test_no_statistics_without_shared_months():
    card = compare([], series(CHANGES))
    assert card["status"] == "NO_OVERLAP"
    assert card["comparative_series"] == []
    assert card["metrics"]["pearson_correlation_r"] is None
    assert "Directional co-movement analysis" in card["methodology_disclosure"]


def test_few_months_are_shown_but_not_correlated():
    """Even identical series get no correlation before a full year."""
    card = compare(series(CHANGES[:10]), series(CHANGES[:10], base=150.0))
    assert card["status"] == "TOO_FEW_MONTHS"
    assert card["complete_periods_count"] == 11
    assert card["metrics"]["months_same_direction"] == card["metrics"]["months_compared"] == 10
    assert card["metrics"]["pearson_correlation_r"] is None
    assert card["regulatory_alignment_score"] is None
    assert card["alignment_alert"] is False
    assert card["comparative_series"][1]["mospi_rebased"] == 103.0


def test_a_year_of_months_is_correlated_whatever_the_base():
    card = compare(series(CHANGES[:11]), series(CHANGES[:11], base=150.0))
    assert card["status"] == "DIRECTIONAL_TRACKING"
    assert card["metrics"]["pearson_correlation_r"] == pytest.approx(1.0)
    assert card["metrics"]["directional_accuracy_pct"] == 100.0


def test_two_rising_series_are_not_called_aligned():
    """Levels of two rising series correlate above 0.99; their changes do not."""
    ours = series([1, 3, 1, 3, 1, 3, 1, 3, 1, 3, 1, 3, 1, 3])
    official = series([3, 1, 3, 1, 3, 1, 3, 1, 3, 1, 3, 1, 3, 1])
    card = compare(ours, official)
    assert card["metrics"]["pearson_correlation_r"] < 0
    assert card["alignment_alert"] is True


def test_incomplete_months_are_shown_but_not_counted():
    ours = series(CHANGES[:3])
    ours[1].update(days=12, coverage_rate=100.0)
    ours[2].update(days=30, coverage_rate=60.0)
    card = compare(ours, series(CHANGES[:3]))
    assert [r["complete"] for r in card["comparative_series"]] == [True, False, False, True]
    assert card["metrics"]["months_compared"] == 0


def test_changes_are_not_taken_across_a_missing_month():
    assert monthly_changes({"2025-12": 100.0, "2026-01": 110.0, "2026-03": 200.0}) == {
        "2026-01": pytest.approx(10.0)
    }


def test_index_months_use_only_the_national_headline(db):
    def add(day, value, **changes):
        row = {"index_series": "TOTAL_PRICE", "series_type": "HEADLINE", "index_type": "HEADLINE_T15",
               "lead_time_days": 15, "coverage_rate": 100.0}
        date = datetime.date(2026, 10, day)
        db.add(IndexValue(period_start=date, period_end=date, index_value=value, **{**row, **changes}))

    add(1, 120.0)
    add(2, 130.0)
    add(1, 500.0, series_type="CORE")
    add(1, 500.0, index_series="BASE_FARE")
    add(1, 500.0, index_type="SUB_T7")
    db.commit()
    assert BenchmarkMatcherService.get_index_monthly(db) == [
        {"period": "2026-10", "index_value": 125.0, "days": 2, "coverage_rate": 100.0}
    ]


def test_lead_lag_finds_a_one_month_lead_and_needs_a_year():
    official = {r["period"]: r["index_value"] for r in series(CHANGES, start="2026-02")}
    index = {r["period"]: r["index_value"] for r in series(CHANGES)}
    result = compute_lead_lag(index, official)
    assert result["status"] == "COMPLETED"
    assert result["best_lag_months"] == 1
    assert "1 month(s)" in result["claim"]

    first_months = months(8)
    short = compute_lead_lag({p: index[p] for p in first_months}, official)
    assert short["status"] == "INSUFFICIENT_ALIGNMENT"
    assert short["claim"] is None


def test_fetch_reads_every_page_and_sorts(mospi_api):
    mospi_api += [[api_row()], [api_row("December", "2025", "124.23")]]
    assert mospi_cpi.fetch_airfare_cpi() == [
        {"period": "2025-12", "index_value": 124.23},
        {"period": "2026-11", "index_value": 148.0},
    ]


@pytest.mark.parametrize("rows", [[], [api_row(item="Rail fare")], [api_row(index="0")]])
def test_fetch_refuses_an_unexpected_answer(mospi_api, rows):
    mospi_api.append(rows)
    with pytest.raises(mospi_cpi.MospiDataError):
        mospi_cpi.fetch_airfare_cpi()


@pytest.mark.parametrize("empty", [None, "", "-", "NA"])
def test_a_month_listed_before_its_value_is_skipped(mospi_api, empty):
    mospi_api.append([api_row("October", index="154.95"), api_row(index=empty)])
    assert mospi_cpi.fetch_airfare_cpi() == [{"period": "2026-10", "index_value": 154.95}]


def test_refresh_adds_new_months_and_applies_revisions(db, mospi_api):
    mospi_api.append([api_row("October", index="154.95")])
    assert mospi_cpi.refresh_airfare_cpi(db)["added"] == 1
    mospi_api[0] = [api_row("October", index="155.10"), api_row()]
    result = mospi_cpi.refresh_airfare_cpi(db)
    assert (result["added"], result["revised"], result["latest"]) == (1, 1, "2026-11")
    assert BenchmarkMatcherService.get_benchmark_series(db) == [
        {"period": "2026-10", "index_value": 155.10},
        {"period": "2026-11", "index_value": 148.0},
    ]


def test_made_up_values_from_older_databases_are_never_used(db):
    db.add(BenchmarkValue(indicator="CPI_AIRFARE_DOMESTIC", period="2025-11", value=156.4))
    db.commit()
    assert BenchmarkMatcherService.get_benchmark_series(db) == load_reference_csv()


def test_refresh_survives_an_unreachable_api(db, monkeypatch):
    def refuse(*args, **kwargs):
        raise ConnectionError("no route to host")

    monkeypatch.setattr(mospi_cpi.requests, "get", refuse)
    assert mospi_cpi.refresh_airfare_cpi(db)["source"] == "data/reference CSV"
    stored = db.query(BenchmarkValue).filter(BenchmarkValue.indicator == AIRFARE_CPI).count()
    assert stored == len(load_reference_csv()) >= 23
    assert mospi_cpi.refresh_airfare_cpi(db)["source"] == "unchanged"
