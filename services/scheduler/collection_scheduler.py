"""Automated Collection Scheduler for multi-route, multi-horizon search jobs (PRD Section 14, 39)."""

import datetime
from collections import Counter
from typing import Any, Dict, Optional

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import func
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from database.session import SessionLocal
from packages.schemas.models import CollectionJob, FareObservation, IndexValue, Route, Source
from packages.shared.time_utils import utcnow
from packages.statistics.recent_fares import observed_fare
from services.collectors.base import BaseConnector
from services.collectors.circuit_breaker import CircuitBreaker
from services.collectors.live_connector import LiveFlightConnector

# Importing these registers every built-in OTA scraper (see
# services/collectors/ota/registry.py) before the loop below asks the
# registry which sources are actually approved+enabled to run.
from services.collectors.ota import (  # noqa: F401
    cleartrip_scraper,
    easemytrip_scraper,
    ixigo_scraper,
    makemytrip_scraper,
    skyscanner_scraper,
    yatra_scraper,
)
from services.collectors.ota.registry import get_approved_ota_scrapers
from services.collectors.real_fare_normalizer import RealFareNormalizer, is_modelled_quote


class CollectionScheduler:
    """Orchestrates scheduled multi-horizon collection jobs across active domestic corridors."""

    HORIZONS = [1, 7, 15, 30, 45]
    HEADLINE_HORIZON = 15
    SLOT_HOURS = 6
    PARTIAL = "PARTIAL"  # error_code: some real fares stored, but not Google's

    def __init__(self, connector: Optional[BaseConnector] = None):
        self.connector = connector
        self.scheduler = BackgroundScheduler()
        self.is_running = False

    @classmethod
    def snapshot_slot_start(cls, now: datetime.datetime) -> datetime.datetime:
        """Start of the 6-hour UTC collection slot containing ``now``."""
        return now.replace(
            hour=now.hour - now.hour % cls.SLOT_HOURS, minute=0, second=0, microsecond=0
        )

    @staticmethod
    def pairs_with_recent_real_fares(db: Session, hours: int = 24) -> Counter:
        """Routes with an observed fare in the last ``hours``, counted per days-ahead value."""
        pairs = (
            db.query(FareObservation.advance_purchase_days, FareObservation.route_id)
            .filter(
                FareObservation.search_timestamp >= utcnow() - datetime.timedelta(hours=hours),
                observed_fare(),
            )
            .distinct()
        )
        return Counter(horizon for horizon, _ in pairs)

    def trigger_collection_cycle(
        self,
        db: Session,
        search_date: Optional[datetime.date] = None,
        connector: Optional[BaseConnector] = None,
    ) -> Dict[str, Any]:
        """
        Executes a complete collection cycle:
        10 active routes x 5 horizons = 50 standardized collection jobs.
        """
        if search_date is None:
            # UTC, like the stored timestamps, so collectors in different time
            # zones fill the same day's basket.
            search_date = utcnow().date()

        active_connector = connector or self.connector
        if not active_connector:
            active_connector = LiveFlightConnector()

        routes = db.query(Route).filter(Route.active).all()
        source = db.query(Source).filter(Source.id == active_connector.source_id).first()
        source_id = source.id if source else active_connector.source_id

        # Resume support: a run that crashes partway (confirmed to happen --
        # an unhandled Node/Playwright-side crash can kill the whole process)
        # always restarted from route #1 with no memory of what it already
        # finished, so the same later routes in the fixed iteration order
        # were shortchanged every time. Two parts to fixing that:
        #
        # 1. Any job still PENDING from an earlier run of this same
        #    route/horizon/date/source never reached a terminal status --
        #    its owning process died before updating it -- so mark it FAILED
        #    (not retried in place; a fresh job below covers the retry) rather
        #    than leaving it as a permanent zombie that "trigger_collection_
        #    cycle does not abort on one job crashing" tests would otherwise
        #    keep finding.
        # 2. Skip creating a new job for any route/horizon that already has a
        #    COMPLETED job for this exact date/source -- so a resumed run
        #    fast-forwards past already-done work (a cheap DB query) straight
        #    to the point an earlier run actually stopped at, instead of
        #    re-scraping everything from DEL-BOM again.
        db.query(CollectionJob).filter(
            CollectionJob.search_date == search_date,
            CollectionJob.source_id == source_id,
            CollectionJob.status == "PENDING",
        ).update(
            {"status": "FAILED", "error_message": "Orphaned: owning process did not complete it"},
            synchronize_session=False,
        )
        db.commit()

        # Each calendar day has four 6-hour snapshot slots (00, 06, 12 and 18
        # UTC). A pair is done once it completes inside the current slot, so
        # backup triggers and crash-resumes stay cheap no-ops while the next
        # slot always re-collects everything. This replaces a rolling 5h30m
        # window: a run lasts up to ~1h40m, so pairs finished late in one run
        # were still "fresh" when the next began (on 2026-12-22 the 06:00 run
        # skipped 32 of 50 pairs for that reason).
        slot_start = self.snapshot_slot_start(utcnow())
        completed_today = {
            (row.route_id, row.advance_days)
            for row in db.query(CollectionJob.route_id, CollectionJob.advance_days).filter(
                CollectionJob.search_date == search_date,
                CollectionJob.source_id == source_id,
                CollectionJob.status == "COMPLETED",
                func.coalesce(CollectionJob.completed_at, CollectionJob.created_at) >= slot_start,
            )
        }

        # Pairs that already got airline-site fares this slot while Google was down.
        partial_this_slot = {
            (row.route_id, row.advance_days)
            for row in db.query(CollectionJob.route_id, CollectionJob.advance_days).filter(
                CollectionJob.search_date == search_date,
                CollectionJob.source_id == source_id,
                CollectionJob.status == "FAILED",
                CollectionJob.error_code == self.PARTIAL,
                CollectionJob.created_at >= slot_start,
            )
        }

        jobs_created = 0
        jobs_success = 0
        jobs_failed = 0
        jobs_skipped_already_done = 0
        total_quotes = 0
        real_quotes_by_source: Counter = Counter()
        carrier_breakers: Dict[str, CircuitBreaker] = {}

        from services.collectors.dual_feed_runner import run_dual_feed_collection
        from services.collectors.real_flight_connector import RealFlightRPCConnector

        rpc_connector = RealFlightRPCConnector() if connector is None else None

        # Built once per cycle so each scraper keeps its circuit-breaker state
        # between jobs. Rebuilding them per job reset the failure count, so a
        # dead site cost its full timeout on all 50 jobs. Skipped when a test
        # passes an explicit connector, which keeps the suite off the network.
        ota_scrapers = get_approved_ota_scrapers(db) if connector is None else []

        # Headline horizon first: if a source stops answering partway through, the
        # pairs behind the published index are the ones already collected.
        pairs = [
            (route, horizon)
            for horizon in sorted(self.HORIZONS, key=lambda h: h != self.HEADLINE_HORIZON)
            for route in routes
        ]
        for route, horizon in pairs:
            if (route.id, horizon) in completed_today:
                jobs_skipped_already_done += 1
                continue

            travel_date = search_date + datetime.timedelta(days=horizon)

            # Create Job Record
            job = CollectionJob(
                route_id=route.id,
                source_id=source_id,
                search_date=search_date,
                travel_date=travel_date,
                advance_days=horizon,
                status="PENDING",
                attempt_count=1,
                created_at=utcnow(),
            )
            db.add(job)
            db.commit()
            db.refresh(job)
            jobs_created += 1

            if connector is not None:
                try:
                    res = active_connector.execute_job(db, job)
                    if res.success:
                        job.status = "COMPLETED"
                        job.completed_at = utcnow()
                        jobs_success += 1
                        total_quotes += res.quotes_parsed
                    else:
                        job.status = "FAILED"
                        jobs_failed += 1
                except Exception as e:
                    job.status = "FAILED"
                    job.error_message = str(e)
                    jobs_failed += 1
            else:
                # Production collection: carrier-direct sites plus Google Flights.
                real_quotes_in_job = 0
                google_answered = False
                problems = []
                try:
                    reconciliation = run_dual_feed_collection(
                        route_code=route.route_code,
                        advance_days=horizon,
                        search_date=search_date,
                        carrier_breakers=carrier_breakers,
                        rpc_connector=rpc_connector,
                    )
                    observations = reconciliation.get("primary_observations", [])
                    total_quotes += len(observations)
                    for q in observations:
                        if not is_modelled_quote(q):
                            real_quotes_by_source[q.get("feed_type", "UNKNOWN")] += 1
                            real_quotes_in_job += 1
                    rpc_error = reconciliation.get("rpc_error")
                    google_answered = rpc_error is None
                    if rpc_error:
                        problems.append(rpc_error)
                except Exception as e:
                    db.rollback()
                    problems.append(str(e))

                # OTA collection: every scraper registered in
                # services/collectors/ota/registry.py whose `sources` row
                # is currently approved+enabled (see PRD US-014 -- adding
                # a new permitted OTA means registering its scraper class
                # and approving its DB row, not editing this loop).
                for ota in ota_scrapers:
                    try:
                        ota_quotes = ota.scrape_corridor(
                            origin_airport=route.route_code.split("-")[0],
                            destination_airport=route.route_code.split("-")[1],
                            travel_date=travel_date,
                            advance_days=horizon,
                            db=db,
                        )
                        real_ota_quotes = [
                            q for q in ota_quotes if q.get("feed_type") == "OTA_AGGREGATOR"
                            and not is_modelled_quote(q)
                        ]
                        if real_ota_quotes:
                            persisted = RealFareNormalizer.normalize_and_persist_observations(
                                db=db,
                                raw_quotes=real_ota_quotes,
                                route_code=route.route_code,
                                travel_date=travel_date,
                                advance_days=horizon,
                            )
                            total_quotes += len(persisted)
                            real_quotes_by_source[ota.source_name] += len(persisted)
                            real_quotes_in_job += len(persisted)
                    except Exception as e:
                        print(
                            f"[!] Warning: {ota.source_name} OTA collection failed for "
                            f"{route.route_code} T+{horizon}: {e}"
                        )

                # Done means Google answered, even if only to say that nothing is on
                # sale. Otherwise the job stays FAILED and the next trigger in this
                # slot (GitHub's or a local machine's) retries exactly the missing
                # pairs. Fares from other sources are stored either way, and are
                # accepted as enough after one such retry.
                retried = (route.id, horizon) in partial_this_slot
                if google_answered or (real_quotes_in_job and retried):
                    job.status = "COMPLETED"
                    job.completed_at = utcnow()
                    jobs_success += 1
                else:
                    job.status = "FAILED"
                    job.error_code = self.PARTIAL if real_quotes_in_job else "NO_REAL_FARES"
                    job.error_message = "; ".join(problems)[:500] or "No source returned fares"
                    jobs_failed += 1
            db.commit()

        # Chain automated DailyIndexCalculatorService, CarrierInflationService, and VolatilityService
        from packages.statistics.carrier_inflation import CarrierInflationService
        from packages.statistics.volatility import VolatilityService
        from services.index_engine.calculator_service import DailyIndexCalculatorService

        computed_indices = []
        carrier_indices = []
        volatility_records = 0
        # The index is the point of the run: the caller fails the run if this is set.
        index_error = None
        try:
            computed_indices = DailyIndexCalculatorService.calculate_day_indices(
                db=db,
                observation_date=search_date,
                methodology_version="APIX-2.0",
                weight_version="DGCA_2026_V1",
            )
        except Exception as e:
            # Without the rollback every later query on this session would fail too.
            db.rollback()
            # A database driver's message can name the server, and the logs are public.
            index_error = type(e).__name__
            if not isinstance(e, DBAPIError):
                index_error += f": {e}"[:300]
            print(f"[!] Warning: Automated post-collection index calculation error: {index_error}")

        try:
            carrier_indices = CarrierInflationService.calculate_carrier_indices(
                db=db,
                observation_date=search_date,
                horizon_days=15,
            )
        except Exception as e:
            db.rollback()
            print(
                f"[!] Warning: Automated post-collection carrier inflation calculation error: {e}"
            )

        try:
            for route in routes:
                res = VolatilityService.calculate_corridor_volatility(
                    db=db,
                    route_id=route.id,
                    calculation_date=search_date,
                    horizon_days=15,
                    save_to_db=True,
                )
                if res:
                    volatility_records += 1
        except Exception as e:
            db.rollback()
            print(f"[!] Warning: Automated post-collection volatility calculation error: {e}")

        covered = self.pairs_with_recent_real_fares(db)
        latest = (
            db.query(func.max(IndexValue.period_start))
            .filter(
                IndexValue.index_type == f"HEADLINE_T{self.HEADLINE_HORIZON}",
                IndexValue.series_type == "HEADLINE",
                IndexValue.route_id.is_(None),
                IndexValue.period_start <= search_date,
            )
            .scalar()
        )
        return {
            "index_age_days": (search_date - latest).days if latest else None,
            "search_date": search_date.isoformat(),
            "jobs_total": jobs_created,
            "jobs_skipped_already_done": jobs_skipped_already_done,
            "jobs_success": jobs_success,
            "jobs_failed": jobs_failed,
            "total_quotes_ingested": total_quotes,
            "real_quotes_ingested": sum(real_quotes_by_source.values()),
            "real_quotes_by_source": dict(real_quotes_by_source),
            "headline_routes_with_real_fares_24h": covered[self.HEADLINE_HORIZON],
            "headline_routes_expected": len(routes),
            "pairs_with_real_fares_24h": sum(covered.values()),
            "pairs_expected": len(routes) * len(self.HORIZONS),
            "indices_computed": len(computed_indices),
            "index_error": index_error,
            "carrier_indices_computed": len(carrier_indices),
            "volatility_corridors_analyzed": volatility_records,
        }

    def start(self, cron_hour: int = 18, cron_minute: int = 0, multi_snapshot: bool = True):
        """Starts background APScheduler daily cron.

        If multi_snapshot=True, schedules snapshots at 06:00, 12:00, 18:00 (MoSPI anchor), and 23:00 IST.
        """
        if not self.is_running:
            if multi_snapshot:
                # 4 Daily Yield Snapshots
                for hour in [6, 12, 18, 23]:
                    self.scheduler.add_job(
                        func=self._cron_task,
                        trigger="cron",
                        hour=hour,
                        minute=0,
                        id=f"airfare_snapshot_{hour:02d}00",
                        replace_existing=True,
                    )
            else:
                self.scheduler.add_job(
                    func=self._cron_task,
                    trigger="cron",
                    hour=cron_hour,
                    minute=cron_minute,
                    id="daily_airfare_collection",
                    replace_existing=True,
                )
            self.scheduler.start()
            self.is_running = True

    def stop(self):
        """Shuts down scheduler gracefully."""
        if self.is_running:
            self.scheduler.shutdown(wait=False)
            self.is_running = False

    def _cron_task(self):
        """Internal worker called by cron schedule."""
        db = SessionLocal()
        try:
            self.trigger_collection_cycle(db)
        finally:
            db.close()
