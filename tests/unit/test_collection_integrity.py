"""Modelled prices stay labelled, and a run that found no real fares says so."""

import datetime

import pytest

from database.session import SessionLocal
from packages.schemas.models import FareObservation
from packages.statistics.discrepancy_validator import CrossFeedDiscrepancyValidator
from scripts.collect_full_real_coverage import real_data_problem
from services.collectors.circuit_breaker import CircuitBreaker
from services.collectors.ota.cleartrip_scraper import CleartripScraper
from services.collectors.ota.makemytrip_scraper import MakeMyTripScraper
from services.collectors.ota.yatra_scraper import YatraScraper
from services.collectors.real_fare_normalizer import RealFareNormalizer, is_modelled_quote
from services.scheduler.collection_scheduler import CollectionScheduler

TRAVEL_DATE = datetime.date(2027, 1, 20)


@pytest.mark.parametrize("scraper_cls", [CleartripScraper, MakeMyTripScraper, YatraScraper])
def test_sites_without_a_live_collector_never_emit_real_quotes(scraper_cls):
    quotes = scraper_cls().scrape_corridor("DEL", "BOM", TRAVEL_DATE, 15)
    assert quotes
    assert all(is_modelled_quote(q) for q in quotes)


def test_untracked_airline_is_not_filed_under_indigo():
    quote = {
        "carrier_code": "9I", "flight_number": "9I-517", "total_fare": 4200.0,
        "departure_time": "07:00", "extraction_method": "RPC", "feed_type": "RPC_FALLBACK",
    }
    db = SessionLocal()
    try:
        before = db.query(FareObservation).count()
        result = CrossFeedDiscrepancyValidator.validate_and_reconcile(
            db=db, carrier_direct_quotes=[], rpc_quotes=[dict(quote)],
            route_code="BLR-HYD", travel_date=TRAVEL_DATE, advance_days=15,
        )
        assert result["primary_observations"] == []
        assert RealFareNormalizer.normalize_and_persist_observations(
            db=db, raw_quotes=[quote], route_code="BLR-HYD",
            travel_date=TRAVEL_DATE, advance_days=15,
        ) == []
        assert db.query(FareObservation).count() == before
    finally:
        db.rollback()
        db.close()


@pytest.mark.parametrize(
    ("now", "slot_hour"), [((0, 0), 0), ((5, 59), 0), ((6, 0), 6), ((13, 20), 12), ((23, 37), 18)]
)
def test_snapshot_slot_start(now, slot_hour):
    day = datetime.datetime(2026, 12, 22)
    assert CollectionScheduler.snapshot_slot_start(
        day.replace(hour=now[0], minute=now[1], second=7)
    ) == day.replace(hour=slot_hour)


def test_open_breaker_allows_a_retry_after_the_recovery_timeout():
    breaker = CircuitBreaker(1, "Test", failure_threshold=1, recovery_timeout_seconds=60)
    breaker._record_failure()
    assert breaker.allow_request() is False
    breaker.last_failure_time -= 61
    assert breaker.allow_request() is True
    assert breaker.state == "HALF_OPEN"


@pytest.mark.parametrize(
    ("attempted", "empty", "failed"), [(0, 0, False), (50, 25, False), (50, 26, True)]
)
def test_run_is_reported_failed_when_most_jobs_found_no_real_fares(attempted, empty, failed):
    summary = {"jobs_total": attempted, "jobs_without_real_quotes": empty}
    assert (real_data_problem(summary) is not None) is failed
