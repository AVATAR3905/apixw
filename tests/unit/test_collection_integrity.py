"""Modelled prices stay labelled, and a run that found no real fares says so."""

import datetime

import pytest
from sqlalchemy import text

from database.session import SessionLocal
from packages.schemas.models import CollectionJob, FareObservation, Source
from packages.shared.time_utils import utcnow
from packages.statistics.discrepancy_validator import CrossFeedDiscrepancyValidator
from scripts.collect_full_real_coverage import real_data_problem, storage_problem
from services.collectors.circuit_breaker import CircuitBreaker
from services.collectors.health_service import CollectorHealthService
from services.collectors.ota.card_extraction import identify_flight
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


@pytest.mark.parametrize(("covered", "failed"), [(10, False), (8, False), (7, True), (0, True)])
def test_run_is_reported_failed_when_real_fares_are_stale(covered, failed):
    summary = {"headline_routes_with_real_fares_24h": covered, "headline_routes_expected": 10}
    assert (real_data_problem(summary) is not None) is failed


def test_run_is_reported_failed_when_the_index_could_not_be_calculated():
    summary = {
        "headline_routes_with_real_fares_24h": 10,
        "headline_routes_expected": 10,
        "index_error": "ValueError: bad weights",
    }
    assert "bad weights" in real_data_problem(summary)


@pytest.mark.parametrize(("age", "failed"), [(0, False), (1, False), (2, True), (None, True)])
def test_run_is_reported_failed_when_the_index_is_not_updated(age, failed):
    summary = {
        "headline_routes_with_real_fares_24h": 10,
        "headline_routes_expected": 10,
        "index_age_days": age,
    }
    assert (real_data_problem(summary) is not None) is failed


def test_unreachable_database_is_not_replaced_by_a_local_file():
    assert storage_problem({"DATABASE_URL"}, "sqlite") is True
    assert storage_problem({"DATABASE_URL"}, "postgresql") is False
    assert storage_problem(set(), "sqlite") is False  # local development default


class _FakeRun:
    """Stands in for one job's dual-feed collection, without any network."""

    def __init__(self, monkeypatch, result):
        self.calls = 0
        self.result = result
        monkeypatch.setattr(
            "services.collectors.dual_feed_runner.run_dual_feed_collection", self
        )
        monkeypatch.setattr(
            "services.scheduler.collection_scheduler.get_approved_ota_scrapers", lambda db: []
        )
        # One horizon and no index recalculation: this is about job status only.
        monkeypatch.setattr(CollectionScheduler, "HORIZONS", [15])
        monkeypatch.setattr(
            "services.index_engine.calculator_service.DailyIndexCalculatorService"
            ".calculate_day_indices",
            lambda **kwargs: [],
        )

    def __call__(self, **kwargs):
        self.calls += 1
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


REAL = {"feed_type": "RPC_FALLBACK", "extraction_method": "RPC"}
MODELLED = {"feed_type": "CALIBRATED_BASELINE", "extraction_method": "CALIBRATED_MODEL"}


@pytest.mark.parametrize(
    ("result", "status", "calls_on_retry"),
    [
        ({"primary_observations": [REAL], "rpc_error": None}, "COMPLETED", 0),
        ({"primary_observations": [], "rpc_error": None}, "COMPLETED", 0),
        ({"primary_observations": [], "rpc_error": "page unreadable"}, "FAILED", 10),
        ({"primary_observations": [MODELLED], "rpc_error": "page unreadable"}, "FAILED", 10),
        (RuntimeError("page unreadable"), "FAILED", 10),
    ],
)
def test_only_jobs_without_an_answer_are_retried(monkeypatch, result, status, calls_on_retry):
    cycle_date = datetime.date(2026, 9, 6)
    db = SessionLocal()
    jobs = db.query(CollectionJob).filter(CollectionJob.search_date == cycle_date)
    jobs.delete()
    db.commit()
    fares_before = db.query(FareObservation).count()
    try:
        run = _FakeRun(monkeypatch, result)
        CollectionScheduler().trigger_collection_cycle(db, search_date=cycle_date)
        assert run.calls == 10
        assert {j.status for j in jobs} == {status}
        if status == "FAILED":
            assert {j.error_message for j in jobs} == {"page unreadable"}

        run.calls = 0
        CollectionScheduler().trigger_collection_cycle(db, search_date=cycle_date)
        assert run.calls == calls_on_retry
        assert db.query(FareObservation).count() == fares_before
    finally:
        jobs.delete()
        db.commit()
        db.close()


def test_a_failed_index_calculation_is_reported_and_the_run_goes_on(monkeypatch):
    cycle_date = datetime.date(2026, 9, 5)
    db = SessionLocal()
    jobs = db.query(CollectionJob).filter(CollectionJob.search_date == cycle_date)
    try:
        _FakeRun(monkeypatch, {"primary_observations": [REAL], "rpc_error": None})

        def fail(db, **kwargs):
            # Also leaves the session unusable, as a real database error does.
            db.execute(text("SELECT * FROM no_such_table"))

        monkeypatch.setattr(
            "services.index_engine.calculator_service.DailyIndexCalculatorService"
            ".calculate_day_indices",
            fail,
        )
        summary = CollectionScheduler().trigger_collection_cycle(db, search_date=cycle_date)
        assert summary["index_error"] == "OperationalError"
        assert summary["jobs_success"] == 10
    finally:
        db.rollback()
        jobs.delete()
        db.commit()
        db.close()


def test_partial_answer_is_retried_once_then_accepted(monkeypatch):
    """Google down but an airline site up: one more try for Google, then move on."""
    cycle_date = datetime.date(2026, 9, 7)
    db = SessionLocal()
    jobs = db.query(CollectionJob).filter(CollectionJob.search_date == cycle_date)
    jobs.delete()
    db.commit()
    try:
        run = _FakeRun(monkeypatch, {"primary_observations": [REAL], "rpc_error": "down"})
        calls = []
        for _ in range(3):
            run.calls = 0
            CollectionScheduler().trigger_collection_cycle(db, search_date=cycle_date)
            calls.append(run.calls)
        assert calls == [10, 10, 0]
    finally:
        jobs.delete()
        db.commit()
        db.close()


@pytest.mark.parametrize(
    ("shown", "expected"),
    [
        ("6E-6047", ("6E", "6E-6047")),
        ("9i 817", ("9I", "9I-817")),  # Alliance Air, once stored as IndiGo
        ("AI2421", ("AI", "AI-2421")),
        (None, None),
        ("IndiGo", None),
    ],
)
def test_airline_comes_from_the_flight_number(shown, expected):
    assert identify_flight({"flight_number": shown, "airline_name": "IndiGo"}) == expected


def test_source_health_reports_only_observed_fares():
    db = SessionLocal()
    try:
        source = db.query(Source).filter(Source.type.notin_(("GOVERNMENT_DATA", "SYNTHETIC_FEED"))).first()
        source.enabled = True
        now = utcnow()
        quiet = CollectorHealthService.get_source_health(db, source.id, recent={})
        assert (quiet["health_status"], quiet["real_fares_24h"]) == ("NO_RECENT_DATA", 0)
        working = CollectorHealthService.get_source_health(
            db, source.id, recent={source.id: {"count": 7, "latest": now}}
        )
        assert working["health_status"] != "NO_RECENT_DATA"
        assert (working["real_fares_24h"], working["last_real_fare_at"]) == (7, now.isoformat())
    finally:
        db.rollback()
        db.close()
