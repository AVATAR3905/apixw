"""Pages describe recent observed fares and do not read the whole history."""

import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from apps.api.main import app
from apps.api.routers.api_v1 import _response_cache
from database.session import get_db
from packages.schemas.models import Airline, Base, FareObservation, Route, Source
from packages.shared.config import settings
from packages.shared.time_utils import utcnow
from packages.statistics.recent_fares import recent_since
from services.collectors.health_service import CollectorHealthService
from services.scheduler.collection_scheduler import CollectionScheduler
from services.validation.dgca_benchmark_comparator import DGCABenchmarkComparator

LATEST = datetime.datetime(2026, 12, 22, 18, 30)


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    session.add_all([
        Source(id=1, name="Test", type="AGGREGATOR", access_method="API"),
        Source(id=10, name="Yatra Online", type="OTA", access_method="PLAYWRIGHT"),
        Airline(id=1, code="6E", name="IndiGo"),
        Route(id=1, route_code="DEL-BOM", origin="Delhi", destination="Mumbai",
              origin_airport="DEL", destination_airport="BOM", active=True),
    ])
    session.commit()
    app.dependency_overrides[get_db] = lambda: session
    _response_cache._cache.clear()
    yield session
    _response_cache._cache.clear()  # answers from this database must not reach other tests
    app.dependency_overrides.pop(get_db)
    session.close()


def add(db, days_ago, fare, ahead=1, score=95.0, **kind):
    seen = LATEST - datetime.timedelta(days=days_ago)
    db.add(FareObservation(**{
        "source_id": 1, "route_id": 1, "airline_id": 1, "flight_number": "6E-1",
        "search_timestamp": seen, "travel_date": seen.date() + datetime.timedelta(days=ahead),
        "advance_purchase_days": ahead, "base_fare": fare, "total_fare": fare,
        "is_synthetic": False, "quality_score": score, **kind,
    }))
    db.commit()


def test_recent_since_counts_back_from_the_newest_fare(db):
    assert recent_since(db, days=7) is None
    add(db, 0, 6000.0)
    assert recent_since(db, days=1) == datetime.datetime(2026, 12, 22)
    assert recent_since(db, days=7) == datetime.datetime(2026, 12, 16)


def test_pages_use_recent_observed_fares(db):
    add(db, 0, 6000.0)
    add(db, 0, 4000.0, ahead=45)
    add(db, 0, 100.0, is_synthetic=True)
    add(db, 0, 100.0, source_id=10)  # stored as observed, but nothing reads that site
    add(db, 0, 100.0, availability_status="SOLD_OUT")
    add(db, 100, 1000.0)
    client = TestClient(app)

    lead = client.get("/api/v1/lead-time?route_code=DEL-BOM").json()
    prices = {p["advance_days"]: p["price"] for p in lead["lead_time_curve"]}
    assert (prices[1], prices[45], prices[15]) == (6000.0, 4000.0, None)
    assert lead["carrier_escalations"] == [{"carrier": "6E", "surge_multiplier": 1.5}]

    quotes = client.get("/api/v1/analytics/volatility/DEL-BOM").json()["quotes"]
    assert {q["search_timestamp"][:10] for q in quotes} == {"2026-12-22"}

    (window,) = client.get("/api/v1/analytics/intraday-volatility/DEL-BOM").json()["windows"]
    assert (window["min_fare"], window["sample_count"]) == (4000.0, 2)


def test_price_pages_leave_out_fares_that_were_not_observed(db):
    base_day = datetime.datetime.fromisoformat(settings.BASE_PERIOD)
    for seen, fare in ((base_day, 5000.0), (LATEST, 6000.0)):
        for kind in ({}, {"is_synthetic": True}, {"source_id": 10}):
            add(db, 0, fare if not kind else 1600.0, ahead=15, search_timestamp=seen, **kind)
    client = TestClient(app)
    period = "route=DEL-BOM&date_from=2026-09-01&date_to=2026-12-31"

    points = client.get("/index?route=DEL-BOM&advance_purchase_days=15").json()["points"]
    assert [p["index_value"] for p in points] == [100.0, 120.0]
    cells = client.get(f"/analytics/heatmap?{period}").json()["cells"]
    assert [(c["min_fare_inr"], c["fare_count"]) for c in cells] == [(5000.0, 1), (6000.0, 1)]
    (point,) = client.get(f"/analytics/elasticity?{period}").json()["points"]
    assert (point["min_fare_inr"], point["fare_count"]) == (5000.0, 2)
    (corridor,) = client.get("/api/v1/corridors").json()
    detail = client.get("/api/v1/corridors/DEL-BOM").json()
    assert "1600" not in f"{corridor} {detail}"
    assert DGCABenchmarkComparator._route_base_fare(db, 1, "2026-12") == 5000.0


def test_pages_answer_with_an_empty_database(db):
    client = TestClient(app)
    lead = client.get("/api/v1/lead-time?route_code=DEL-BOM")
    assert (lead.status_code, lead.json()["surge_multiplier"]) == (200, None)
    assert client.get("/api/v1/analytics/volatility/DEL-BOM").json()["quotes"] == []
    assert client.get("/api/v1/data-quality").json()["score_distribution"] == []


def test_score_brackets_cover_every_score_once(db):
    for score in (100.0, 90.0, 89.9, 70.0, 50.0, 49.9, 0.0):
        add(db, 0, 5000.0, score=score)
    dist = TestClient(app).get("/api/v1/data-quality").json()["score_distribution"]
    assert [d["percentage"] for d in dist] == [28.6, 28.6, 14.3, 28.6]


def test_only_sites_that_can_be_read_count_as_collected(db):
    now = utcnow()
    for source_id in (1, 10):
        add(db, 0, 5000.0, ahead=15, source_id=source_id, search_timestamp=now)
    assert list(CollectorHealthService.recent_real_fares(db)) == [1]
    db.query(FareObservation).filter(FareObservation.source_id == 1).delete()
    db.commit()
    assert CollectionScheduler.pairs_with_recent_real_fares(db) == {}
