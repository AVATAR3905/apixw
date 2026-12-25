"""One-shot full-basket real-data collection: 10 routes x 5 advance-purchase
horizons (T+1/7/15/30/45), using every verified-working live source (SpiceJet
and Akasa carrier-direct, the Google Flights RPC validator, and the Ixigo /
EaseMyTrip OTA scrapers). Delegates to CollectionScheduler.trigger_collection_cycle
so a manual run and the automated 4x-daily cron share identical logic.
"""

import argparse
import datetime
import logging
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)

from database.session import SessionLocal, engine, wait_for_database  # noqa: E402
from packages.shared.config import settings  # noqa: E402
from packages.shared.time_utils import utcnow  # noqa: E402
from packages.statistics.index_engine import AirfareIndexEngine  # noqa: E402
from services.reference.mospi_cpi import refresh_airfare_cpi  # noqa: E402
from services.scheduler.collection_scheduler import CollectionScheduler  # noqa: E402


def real_data_problem(summary: dict) -> str | None:
    """Why this run should be reported as failed, or None if the data is healthy.

    Judged on what the database holds for the last 24 hours, not on this run
    alone, so one collector may miss a slot as long as another one covers it.
    Only the T+15 headline counts: it is what gets published, and the other
    days-ahead values may be collected less often to stay within an API quota.
    """
    covered = summary["headline_routes_with_real_fares_24h"]
    expected = summary["headline_routes_expected"]
    if covered * 100 < expected * AirfareIndexEngine.MINIMUM_ACCEPTABLE_COVERAGE:
        return (
            f"only {covered} of {expected} routes have a real T+15 fare from the last 24h; "
            "too few to publish the index"
        )
    if summary.get("index_error"):
        return f"fares were stored but the index could not be calculated ({summary['index_error']})"
    # One day may be missed; the usual reason is that only one airline could be read.
    age = summary.get("index_age_days", 0)
    if age is None or age > 1:
        found = ", ".join(f"{k} {n}" for k, n in summary.get("real_quotes_by_source", {}).items())
        when = "never published" if age is None else f"last published {age} days ago"
        return (
            f"the index was {when}, because too few airlines could be read "
            f"(fares found in this run: {found or 'none'})"
        )
    return None


def storage_problem(configured: set, backend: str) -> bool:
    """True when a database was configured but the session fell back to local SQLite."""
    return "DATABASE_URL" in configured and backend == "sqlite"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--date",
        type=lambda s: datetime.date.fromisoformat(s),
        default=None,
        help="Search date (YYYY-MM-DD) to collect for. Defaults to today in UTC. "
             "Pinning this lets a retry loop keep targeting the same basket "
             "across a midnight rollover instead of silently starting a new one.",
    )
    args = parser.parse_args()
    if storage_problem(settings.model_fields_set, engine.url.get_backend_name()):
        print("::error title=Database unreachable::DATABASE_URL is set but could not be "
              "reached; stopping instead of collecting into a local SQLite file")
        return 1
    unreachable = wait_for_database()
    if unreachable:
        print(f"::error title=Database unreachable::The database did not answer ({unreachable}); "
              "nothing was collected")
        return 1
    search_date = args.date or utcnow().date()
    print(f"\n[*] Starting full-basket real-data collection for {search_date} "
          f"(10 routes x 5 horizons = 50 corridor-jobs, each hitting SpiceJet, "
          f"Akasa, Google Flights RPC, Ixigo, EaseMyTrip)...\n")

    db = SessionLocal()
    try:
        scheduler = CollectionScheduler()
        summary = scheduler.trigger_collection_cycle(db, search_date=search_date)
        summary["official_airfare_cpi"] = refresh_airfare_cpi(db)
        print("\n" + "=" * 80)
        print(" FULL-BASKET COLLECTION COMPLETE")
        print("=" * 80)
        for k, v in summary.items():
            print(f"  {k}: {v}")
        print("=" * 80 + "\n")
        problem = real_data_problem(summary)
        if problem:
            # Collected data is already saved; this only marks the run as failed.
            print(f"::error title=Real fare collection degraded::{problem}")
            return 1
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
