"""The correction of the index history: preview changes nothing, and it can be undone."""

import datetime
import itertools

import pytest
from sqlalchemy import create_engine, event, func, inspect, select
from sqlalchemy.orm import Session

from packages.schemas.models import (
    Airline,
    Base,
    CarrierIndex,
    FareObservation,
    ForecastSnapshot,
    IndexValue,
    Route,
    RouteWeight,
    Source,
)
from scripts.correct_invented_fares import choose_base, misfiled_fares, restore, run

DEMO_DAY = datetime.date(2026, 8, 1)
FIRST_REAL_DAY = datetime.date(2026, 9, 9)
MIXED_DAY = datetime.date(2026, 10, 5)
ONE_ROUTE_DAY = datetime.date(2026, 10, 6)


@pytest.fixture
def live(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'live.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([
            Source(id=6, name="Google Flights", type="AGGREGATOR", access_method="RPC"),
            Source(id=7, name="MakeMyTrip India", type="OTA", access_method="PLAYWRIGHT"),
            Airline(id=1, code="6E", name="IndiGo"),
            Airline(id=2, code="AI", name="Air India"),
        ])
        for i, code in enumerate(("DEL-BOM", "DEL-BLR"), start=1):
            db.add(Route(id=i, route_code=code, origin="Delhi", destination=code[4:],
                         origin_airport="DEL", destination_airport=code[4:], active=True))
            db.add(RouteWeight(route_id=i, weight=0.5, passenger_volume=1.0, period="2026-Q1",
                               effective_from=DEMO_DAY))

        def fares(day, fare, routes=(1, 2), **kind):
            for route, airline in itertools.product(routes, (1, 2)):
                for ahead in (1, 7, 15, 30, 45):
                    db.add(FareObservation(**{
                        "source_id": 6, "route_id": route, "airline_id": airline,
                        "search_timestamp": datetime.datetime.combine(day, datetime.time(6)),
                        "travel_date": day + datetime.timedelta(days=ahead),
                        "advance_purchase_days": ahead, "flight_number": "6E-1",
                        "base_fare": fare, "total_fare": fare, "is_synthetic": False,
                        "feed_type": "RPC_FALLBACK", "extraction_method": "RPC", **kind,
                    }))

        fares(DEMO_DAY, 8000.0, is_synthetic=True, feed_type="CALIBRATED_BASELINE")
        fares(FIRST_REAL_DAY, 5000.0)
        fares(MIXED_DAY, 6000.0)
        fares(MIXED_DAY, 3000.0, source_id=7, feed_type="OTA_AGGREGATOR",
              extraction_method="NETWORK_XHR")
        fares(ONE_ROUTE_DAY, 6000.0, routes=(1,))
        for day in (DEMO_DAY, FIRST_REAL_DAY, MIXED_DAY, ONE_ROUTE_DAY):
            db.add(IndexValue(index_series="TOTAL_PRICE", index_type="HEADLINE_T15",
                              lead_time_days=15, period_start=day, period_end=day,
                              index_value=77.0, coverage_rate=100.0))
        db.add(CarrierIndex(carrier_code="6E", period_date=MIXED_DAY, horizon_days=15,
                            carrier_index_value=77.0, base_period_date=DEMO_DAY,
                            routes_covered=2))
        db.add(ForecastSnapshot(series="BASE_FARE", index_type="HEADLINE_T15", horizon_days=1,
                                forecast_date=MIXED_DAY, target_date=ONE_ROUTE_DAY, p50=77.0))
        db.commit()
    yield engine
    engine.dispose()


def contents(engine):
    with engine.connect() as conn:
        rows = {
            name: sorted(map(repr, (r[1:] for r in conn.execute(select(table)))))
            for name, table in Base.metadata.tables.items()
        }
    return inspect(engine).get_table_names(), rows


def published(engine):
    t = IndexValue.__table__
    with engine.connect() as conn:
        return dict(conn.execute(
            select(t.c.period_start, t.c.index_value).where(
                t.c.index_series == "TOTAL_PRICE", t.c.index_type == "HEADLINE_T15",
                t.c.route_id.is_(None), t.c.series_type == "HEADLINE",
            )
        ).all())


def test_preview_changes_nothing(live, capsys):
    before = contents(live)
    assert run(live, base=None, apply=False) == FIRST_REAL_DAY
    assert contents(live) == before
    assert "nothing was changed" in capsys.readouterr().out


def test_apply_uses_observed_fares_only_and_restore_undoes_it(live):
    before = contents(live)
    base = run(live, base=None, apply=True)
    # 6000 / 5000, without the 3000 "found" on a site that was never read. No value
    # for the demo day, and none for the day with a single route.
    assert published(live) == {FIRST_REAL_DAY: 100.0, MIXED_DAY: 120.0}
    with Session(live) as db:
        flagged = db.query(FareObservation).filter(
            FareObservation.source_id == 7, FareObservation.is_synthetic.is_(True)
        )
        assert flagged.count() == 20
        assert db.scalar(select(func.count(ForecastSnapshot.id))) == 0
        assert {c.base_period_date for c in db.query(CarrierIndex)} == {base}

    with live.begin() as conn:
        restore(conn)
    assert contents(live) == before


def test_akasa_flights_from_delhi_stored_for_another_route_are_found(live):
    day = datetime.datetime.combine(MIXED_DAY, datetime.time(6))
    with Session(live) as db:
        db.add_all([
            Source(id=5, name="Carrier Direct Booking Scraper", type="AIRLINE", access_method="WEB"),
            Airline(id=3, code="QP", name="Akasa Air"),
            Route(id=3, route_code="BOM-BLR", origin="Mumbai", destination="Bengaluru",
                  origin_airport="BOM", destination_airport="BLR", active=False),
        ])
        for route, flight, feed in [
            (2, "QP-1302", "CARRIER_DIRECT"),
            (3, "QP-1302", "CARRIER_DIRECT"),  # a Delhi flight: wrong
            (3, "QP-1139", "CARRIER_DIRECT"),
            (3, "QP-1302", "RPC_FALLBACK"),
        ]:
            db.add(FareObservation(
                source_id=5, route_id=route, airline_id=3, search_timestamp=day,
                travel_date=MIXED_DAY + datetime.timedelta(days=15), advance_purchase_days=15,
                flight_number=flight, base_fare=9000.0, total_fare=11000.0, is_synthetic=False,
                feed_type=feed, extraction_method="NETWORK_API",
            ))
        db.commit()
    f = FareObservation.__table__
    with live.connect() as conn:
        found = conn.execute(
            select(f.c.route_id, f.c.flight_number, f.c.feed_type).where(misfiled_fares(conn))
        ).all()
    assert found == [(3, "QP-1302", "CARRIER_DIRECT")]


def test_the_database_is_not_left_idle_during_the_calculation(live):
    pings = []
    event.listen(live, "before_cursor_execute",
                 lambda conn, cursor, sql, *_: pings.append(sql) if sql == "SELECT 1" else None)
    run(live, base=None, apply=False)
    assert len(pings) == 3  # one for each day with observed fares


def test_a_failed_correction_leaves_everything_as_it_was(live, monkeypatch):
    before = contents(live)

    def fail(*args):
        raise RuntimeError("connection lost")

    monkeypatch.setattr("scripts.correct_invented_fares.recalculate", fail)
    with pytest.raises(RuntimeError):
        run(live, base=None, apply=True)
    assert contents(live) == before


def test_the_base_day_needs_the_whole_basket():
    full = dict.fromkeys((1, 7, 15, 30, 45), 10)
    day = datetime.date(2026, 9, 9)
    later = day + datetime.timedelta(days=1)
    assert choose_base({day: {**full, 45: 9}}, 10) == day  # small routes sell later
    assert choose_base({day: {**full, 15: 9}, later: full}, 10) == later
    with pytest.raises(SystemExit):
        choose_base({day: {15: 10}}, 10)
