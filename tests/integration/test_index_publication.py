"""A national index value is published only when most of the basket has fares."""

import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from packages.schemas.models import (
    Airline,
    Base,
    FareObservation,
    IndexValue,
    Route,
    RouteWeight,
    Source,
)
from services.index_engine.calculator_service import DailyIndexCalculatorService

BASE_DAY = datetime.date(2026, 8, 1)
DAY = datetime.date(2026, 11, 10)
ROUTES = [f"DEL-X{i:02d}" for i in range(10)]


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    session.add(Source(id=1, name="Test source", type="AGGREGATOR", access_method="API"))
    session.add_all([Airline(id=1, code="6E", name="IndiGo"), Airline(id=2, code="AI", name="Air India")])
    for i, code in enumerate(ROUTES, start=1):
        session.add(Route(
            id=i, route_code=code, origin="Delhi", destination=code[4:], origin_airport="DEL",
            destination_airport=code[4:], active=True,
        ))
        session.add(RouteWeight(
            route_id=i, weight=0.1, passenger_volume=1000.0, period="2026-Q1", effective_from=BASE_DAY,
        ))
    session.commit()
    yield session
    session.close()


def add_fares(db, day, routes, fare):
    for i in range(1, routes + 1):
        for airline in (1, 2):
            db.add(
                FareObservation(
                    source_id=1, airline_id=airline, route_id=i, flight_number=f"X{airline}-10{i}",
                    search_timestamp=datetime.datetime.combine(day, datetime.time(6)),
                    travel_date=day + datetime.timedelta(days=15), advance_purchase_days=15,
                    cabin_class="ECONOMY", fare_family="BASIC", availability_status="AVAILABLE",
                    base_fare=fare, total_fare=fare * 1.2, is_synthetic=False,
                    feed_type="AGGREGATOR_RPC",
                )
            )
    db.commit()


def calculate(db, day):
    DailyIndexCalculatorService.calculate_day_indices(db, observation_date=day, base_date=BASE_DAY)


def national(db, day):
    rows = db.query(IndexValue).filter(
        IndexValue.period_start == day,
        IndexValue.route_id.is_(None),
        IndexValue.index_series == "BASE_FARE",
        IndexValue.series_type == "HEADLINE",
    )
    return [r.index_value for r in rows]


def routes_published(db, day):
    return db.query(IndexValue).filter(
        IndexValue.period_start == day,
        IndexValue.index_type == "ROUTE_LEVEL",
        IndexValue.index_series == "BASE_FARE",
    ).count()


def test_low_coverage_day_keeps_route_values_but_no_national_one(db):
    add_fares(db, BASE_DAY, 10, 5000.0)
    add_fares(db, DAY, 7, 6000.0)
    calculate(db, DAY)
    assert national(db, DAY) == []
    assert routes_published(db, DAY) == 7


def test_the_value_appears_once_enough_routes_are_collected(db):
    add_fares(db, BASE_DAY, 10, 5000.0)
    add_fares(db, DAY, 8, 6000.0)
    calculate(db, DAY)
    assert national(db, DAY) == [120.0]


def test_recalculating_removes_a_value_that_is_no_longer_supported(db):
    add_fares(db, BASE_DAY, 10, 5000.0)
    add_fares(db, DAY, 10, 6000.0)
    calculate(db, DAY)
    assert national(db, DAY) == [120.0]
    db.query(FareObservation).filter(
        FareObservation.route_id > 2,
        FareObservation.search_timestamp >= datetime.datetime.combine(DAY, datetime.time.min),
    ).delete()
    db.commit()
    calculate(db, DAY)
    assert national(db, DAY) == []


def test_changes_and_averages_ignore_the_core_series(db):
    """Both series have a row per day; the headline must be compared with itself."""
    for back in range(1, 8):
        day = DAY - datetime.timedelta(days=back)
        for series_type, value in (("CORE", 50.0), ("HEADLINE", 100.0)):
            db.add(IndexValue(
                index_series="BASE_FARE", series_type=series_type, index_type="HEADLINE_T15",
                lead_time_days=15, period_start=day, period_end=day, index_value=value,
                coverage_rate=100.0,
            ))
    add_fares(db, BASE_DAY, 10, 5000.0)
    add_fares(db, DAY, 10, 6000.0)
    calculate(db, DAY)
    row = db.query(IndexValue).filter(
        IndexValue.period_start == DAY, IndexValue.route_id.is_(None),
        IndexValue.index_series == "BASE_FARE", IndexValue.series_type == "HEADLINE",
    ).one()
    assert row.daily_change_pct == row.weekly_change_pct == 20.0
    assert row.moving_avg_28d == 100.0
