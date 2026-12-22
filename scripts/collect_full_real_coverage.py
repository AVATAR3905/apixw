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

from database.session import SessionLocal  # noqa: E402
from services.scheduler.collection_scheduler import CollectionScheduler  # noqa: E402


def real_data_problem(summary: dict) -> str | None:
    """Why this run should be reported as failed, or None if it is healthy.

    Every job reports success even when all its sources were down, because a
    modelled baseline price is stored in their place. That kept runs green
    through a Google Flights outage from 2026-12-17.
    """
    attempted = summary["jobs_total"]
    empty = summary["jobs_without_real_quotes"]
    if attempted and empty > attempted / 2:
        return f"{empty} of {attempted} jobs collected no real fares from any source"
    return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--date",
        type=lambda s: datetime.date.fromisoformat(s),
        default=None,
        help="Search date (YYYY-MM-DD) to collect for. Defaults to today. "
             "Pinning this lets a retry loop keep targeting the same basket "
             "across a midnight rollover instead of silently starting a new one.",
    )
    args = parser.parse_args()
    search_date = args.date or datetime.date.today()
    print(f"\n[*] Starting full-basket real-data collection for {search_date} "
          f"(10 routes x 5 horizons = 50 corridor-jobs, each hitting SpiceJet, "
          f"Akasa, Google Flights RPC, Ixigo, EaseMyTrip)...\n")

    db = SessionLocal()
    try:
        scheduler = CollectionScheduler()
        summary = scheduler.trigger_collection_cycle(db, search_date=search_date)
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
