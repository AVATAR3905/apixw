"""A forecast must name the models that made it, and the API must start without them."""

import datetime
import subprocess
import sys

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from packages.schemas.models import Base, IndexValue
from services.ml.ensemble import EnsembleForecaster, get_historical_index_data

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
