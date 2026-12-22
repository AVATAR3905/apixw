"""A forecast must name the models that made it, and the API must start without them."""

import datetime
import subprocess
import sys

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from packages.schemas.models import Base, ForecastSnapshot, IndexValue
from services.ml.ensemble import (
    EnsembleForecaster,
    get_historical_index_data,
    usable_history,
)
from services.ml.forecast_accuracy import persist_forecast_snapshot

START = datetime.date(2026, 10, 1)


def history(days=60):
    return [
        {"date": (START + datetime.timedelta(days=i)).isoformat(), "value": 100.0 + i % 7}
        for i in range(days)
    ]


def test_only_models_that_ran_are_reported():
    forecaster = EnsembleForecaster()
    forecaster.lgbm_trainer = None
    result = forecaster.forecast("BASE_FARE", "HEADLINE_T15", history(), horizon=7)
    assert result.ensemble_weights == {"statistical": 1.0}
    assert list(result.model_versions) == ["statistical"]
    assert len(result.points) == 7


def test_weights_are_rescaled_to_the_models_that_ran(monkeypatch):
    forecaster = EnsembleForecaster()
    flat = {q: [100.0] * 7 for q in ("p10", "p50", "p90")}
    monkeypatch.setattr(forecaster, "_get_timesfm_forecast", lambda *a: None)
    monkeypatch.setattr(
        forecaster, "_get_lgbm_forecast",
        lambda *a: {q: __import__("numpy").array(v) for q, v in flat.items()},
    )
    result = forecaster.forecast("BASE_FARE", "HEADLINE_T15", history(), horizon=7)
    assert result.ensemble_weights == {"lightgbm": 0.7, "statistical": 0.3}


def test_history_has_one_value_per_day():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        for series_type, value in (("HEADLINE", 100.0), ("CORE", 50.0)):
            db.add(IndexValue(
                index_series="BASE_FARE", series_type=series_type, index_type="HEADLINE_T15",
                period_start=START, period_end=START, index_value=value, coverage_rate=100.0,
            ))
        db.commit()
        assert [r["value"] for r in get_historical_index_data(db)] == [100.0]


def test_api_starts_without_loading_the_forecasting_libraries():
    code = (
        "import sys, apps.api.main; "
        "print([m for m in ('statsmodels', 'sklearn', 'lightgbm', 'paddle') if m in sys.modules])"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=90)
    assert done.returncode == 0, done.stderr[-800:]
    assert done.stdout.strip().splitlines()[-1] == "[]"


TODAY = datetime.date(2026, 12, 23)


def published(*days_ago):
    return [
        {"date": (TODAY - datetime.timedelta(days=d)).isoformat(), "value": 100.0 + d % 7}
        for d in sorted(days_ago, reverse=True)
    ]


@pytest.mark.parametrize(
    ("days_ago", "used"),
    [
        (range(0, 40), 40),  # complete
        ([d for d in range(0, 40) if d % 3], 26),  # single days missing
        ([*range(0, 20), *range(30, 60)], 20),  # only the part after the long gap
        (range(8, 60), 0),  # index not updated for over a week
        (range(0, 9), 0),  # too short
        ([*range(0, 5), *range(20, 60)], 0),  # too short since the last long gap
        ([], 0),
    ],
)
def test_history_with_gaps(days_ago, used):
    assert len(usable_history(published(*days_ago), today=TODAY)) == used


def test_missing_days_keep_the_weekly_rhythm():
    full = history(56)
    weekly = {h["date"]: h["value"] for h in history(63)[56:]}
    with_gaps = [h for i, h in enumerate(full) if i % 10 != 4]
    points = EnsembleForecaster().forecast("BASE_FARE", "HEADLINE_T15", with_gaps, 7).points
    assert [p.target_date.isoformat() for p in points] == list(weekly)
    assert max(abs(p.p50 - weekly[p.target_date.isoformat()]) for p in points) < 1.5


def test_a_forecast_that_only_repeats_the_last_value_says_so(monkeypatch):
    import statsmodels.tsa.seasonal

    def fail(*args, **kwargs):
        raise ValueError("no decomposition")

    monkeypatch.setattr(statsmodels.tsa.seasonal, "STL", fail)
    result = EnsembleForecaster().forecast("BASE_FARE", "HEADLINE_T15", history(), 3)
    assert result.model_versions == {"statistical": "last-value-repeated"}


def test_a_forecast_is_saved_once_a_day():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    result = EnsembleForecaster().forecast("BASE_FARE", "HEADLINE_T15", history(), 7)
    with sessionmaker(bind=engine)() as db:
        for _ in range(3):
            persist_forecast_snapshot(
                db, "BASE_FARE", "HEADLINE_T15", result.forecast_date, result.points
            )
        assert db.query(ForecastSnapshot).count() == 7
