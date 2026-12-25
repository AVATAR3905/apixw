"""Take invented and misfiled fares out of the index history.

Until 2026-12-22 some collectors stored generated prices as if they had been
observed, and August 2026, including the index base day, is demo data only. Until
2026-12-25 fares of Akasa flights from Delhi were also stored for other routes.

Without options nothing is changed: the database is read in a read-only
transaction, the correction is carried out on a temporary copy, and the result is
printed. ``--apply`` writes exactly that result in one transaction, after copying
everything it replaces to ``*_before_correction`` tables. ``--restore`` puts those
copies back.

    python scripts/correct_invented_fares.py [--base 2026-09-25] [--apply | --restore]
"""

import argparse
import datetime
import os
import sys
import tempfile
from collections import Counter, defaultdict

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from sqlalchemy import String, cast, create_engine, false, func, insert, or_, select, text, update  # noqa: E402
from sqlalchemy.engine import Connection, Engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from packages.schemas.models import (  # noqa: E402
    Airline,
    Base,
    CarrierIndex,
    FareObservation,
    ForecastSnapshot,
    IndexValue,
    Route,
    RouteVolatilityRecord,
    RouteWeight,
    Source,
)
from packages.shared.config import settings  # noqa: E402
from packages.statistics.carrier_inflation import CarrierInflationService  # noqa: E402
from packages.statistics.index_engine import AirfareIndexEngine  # noqa: E402
from packages.statistics.recent_fares import UNREAD_SITES  # noqa: E402
from packages.statistics.volatility import VolatilityService  # noqa: E402
from services.index_engine.calculator_service import DailyIndexCalculatorService  # noqa: E402

# Skyscanner has a collector, but its key was never set up in this repository.
NEVER_COLLECTED = (*UNREAD_SITES, "Skyscanner India")
GENERATED_METHODS = ("CALIBRATED_MODEL", "SYNTHETIC")
GENERATED_FEEDS = ("CALIBRATED_BASELINE", "SYNTHETIC_BASELINE")

FARES = FareObservation.__table__
RECALCULATED = [IndexValue.__table__, CarrierIndex.__table__, RouteVolatilityRecord.__table__]
# Forecasts made from the old values cannot be scored against the new ones.
REPLACED = [*RECALCULATED, ForecastSnapshot.__table__]
FLAGGED_BACKUP = "fare_flags_before_correction"
HEADLINE_DAYS = 15


def backup_name(table) -> str:
    return f"{table.name}_before_correction"


def invented_fares(conn: Connection):
    """Condition for fares stored as observed that no site ever returned."""
    sources = conn.scalars(select(Source.id).where(Source.name.in_(NEVER_COLLECTED))).all()
    return FARES.c.is_synthetic.is_(False) & or_(
        FARES.c.source_id.in_(sources),
        FARES.c.extraction_method.in_(GENERATED_METHODS),
        FARES.c.feed_type.in_(GENERATED_FEEDS),
    )


def misfiled_fares(conn: Connection):
    """Condition for fares of Akasa flights from Delhi that were stored for another route.

    Akasa's search form had kept its default origin. Such a fare shows by its flight
    number, which the same collector also found from Delhi to the same destination.
    """
    akasa = (
        (FARES.c.feed_type == "CARRIER_DIRECT")
        & FARES.c.airline_id.in_(conn.scalars(select(Airline.id).where(Airline.code == "QP")).all())
    )
    routes = conn.execute(select(Route.id, Route.origin_airport, Route.destination_airport)).all()
    from_delhi = {dest: id_ for id_, origin, dest in routes if origin == "DEL"}
    misfiled = [false()]
    for id_, origin, dest in routes:
        if origin != "DEL" and dest in from_delhi:
            flights = conn.scalars(
                select(FARES.c.flight_number).distinct()
                .where(akasa, FARES.c.route_id == from_delhi[dest])
            ).all()
            misfiled.append((FARES.c.route_id == id_) & FARES.c.flight_number.in_(flights))
    return FARES.c.is_synthetic.is_(False) & akasa & or_(*misfiled)


def wrong_fares(conn: Connection):
    """Condition for every fare the correction takes out."""
    return invented_fares(conn) | misfiled_fares(conn)


def copy_observed_fares(conn: Connection, target: Engine) -> None:
    """Copy the reference tables and every genuinely observed fare to ``target``."""
    Base.metadata.create_all(target)
    observed = select(FARES).where(FARES.c.is_synthetic.is_(False), ~wrong_fares(conn))
    with target.begin() as copy:
        for query, table in [
            *((select(m.__table__), m.__table__) for m in (Source, Route, Airline, RouteWeight)),
            (observed, FARES),
        ]:
            for rows in conn.execute(query).mappings().partitions(5000):
                copy.execute(insert(table), [dict(r) for r in rows])


def observed_coverage(db: Session) -> dict:
    """{day: {days ahead: number of routes}} from the observed fares in ``db``."""
    day = func.date(FareObservation.search_timestamp)
    coverage: dict = defaultdict(dict)
    for d, ahead, routes in (
        db.query(day, FareObservation.advance_purchase_days,
                 func.count(func.distinct(FareObservation.route_id)))
        .filter(FareObservation.availability_status == "AVAILABLE", FareObservation.base_fare > 0)
        .group_by(day, FareObservation.advance_purchase_days)
    ):
        coverage[datetime.date.fromisoformat(str(d))][ahead] = routes
    return dict(sorted(coverage.items()))


def choose_base(coverage: dict, routes: int) -> datetime.date:
    """First day with observed headline fares for every route, and for 80% further out.

    Small routes are not always on sale 30 or 45 days ahead, so asking for all of
    them there would skip good days.
    """
    others = [h for h in DailyIndexCalculatorService.HORIZONS if h != HEADLINE_DAYS]
    for day, by_ahead in coverage.items():
        if by_ahead.get(HEADLINE_DAYS, 0) == routes and all(
            by_ahead.get(h, 0) * 100 >= routes * AirfareIndexEngine.MINIMUM_ACCEPTABLE_COVERAGE
            for h in others
        ):
            return day
    raise SystemExit("No day has observed fares for the whole basket; choose one with --base")


def recalculate(db: Session, days: list, base: datetime.date, live: Connection) -> None:
    """Calculate every day anew in the copy ``db``.

    This takes minutes, and Neon ends a transaction that is idle for five of them, so
    ``live`` is used once per day.
    """
    routes = db.query(Route).filter(Route.active).all()
    for day in days:
        live.execute(select(1))
        DailyIndexCalculatorService.calculate_day_indices(db, day, base_date=base)
        CarrierInflationService.calculate_carrier_indices(
            db, day, base_date=base, horizon_days=HEADLINE_DAYS
        )
        for route in routes:
            VolatilityService.calculate_corridor_volatility(
                db, route.id, calculation_date=day, horizon_days=HEADLINE_DAYS
            )


def headline(conn: Connection) -> dict:
    t = IndexValue.__table__
    rows = conn.execute(
        select(t.c.period_start, t.c.index_value).where(
            t.c.index_series == "TOTAL_PRICE", t.c.index_type == "HEADLINE_T15",
            t.c.series_type == "HEADLINE", t.c.route_id.is_(None),
        )
    )
    return {day: value for day, value in rows}


def write_correction(conn: Connection, corrected: Connection) -> None:
    """Back up, flag the wrong fares and swap in the recalculated values."""
    wrong = wrong_fares(conn)
    for table in REPLACED:
        conn.execute(text(f"CREATE TABLE {backup_name(table)} AS SELECT * FROM {table.name}"))
    ids = select(FARES.c.id).where(wrong)
    compiled = ids.compile(dialect=conn.dialect, compile_kwargs={"literal_binds": True})
    conn.execute(text(f"CREATE TABLE {FLAGGED_BACKUP} AS {compiled}"))
    conn.execute(update(FARES).where(wrong).values(is_synthetic=True))
    for table in REPLACED:
        conn.execute(table.delete())
    for table in RECALCULATED:
        for rows in corrected.execute(select(table)).mappings().partitions(1000):
            conn.execute(insert(table), [{k: v for k, v in r.items() if k != "id"} for r in rows])


def restore(conn: Connection) -> None:
    """Undo ``write_correction`` from its backup tables."""
    conn.execute(
        text(f"UPDATE {FARES.name} SET is_synthetic = :no "
             f"WHERE id IN (SELECT id FROM {FLAGGED_BACKUP})"), {"no": False},
    )
    for table in REPLACED:
        columns = ", ".join(c.name for c in table.columns if c.name != "id")
        conn.execute(table.delete())
        conn.execute(text(f"INSERT INTO {table.name} ({columns}) "
                          f"SELECT {columns} FROM {backup_name(table)}"))
        conn.execute(text(f"DROP TABLE {backup_name(table)}"))
    conn.execute(text(f"DROP TABLE {FLAGGED_BACKUP}"))


def report(conn: Connection, coverage: dict, base: datetime.date, new: dict) -> None:
    old = headline(conn)
    invented, misfiled = invented_fares(conn), misfiled_fares(conn)
    month = func.substr(cast(FARES.c.search_timestamp, String), 1, 7)
    counts: dict = defaultdict(Counter)
    for kind, condition in {
        "observed": FARES.c.is_synthetic.is_(False) & ~wrong_fares(conn),
        "invented, stored as observed": invented,
        "stored for the wrong route": misfiled,
        "marked as generated": FARES.c.is_synthetic.is_(True),
    }.items():
        for m, n in conn.execute(select(month, func.count()).where(condition).group_by(month)):
            counts[m][kind] = n
    print("\nStored fares by month")
    for m in sorted(counts):
        print(f"  {m}  " + "  ".join(f"{k}: {v:,}" for k, v in counts[m].items()))
    if conn.dialect.name == "postgresql":
        size = conn.scalar(text("SELECT pg_database_size(current_database())"))
        print(f"\nDatabase size: {size / 1e6:,.0f} MB")

    print(f"\nBase day: {settings.BASE_PERIOD} now, {base} after the correction (= 100)")
    print("\nDay         routes with observed fares T+1/7/15/30/45   index now -> corrected")
    for day in sorted(set(old) | set(coverage)):
        by_ahead = coverage.get(day, {})
        routes = "/".join(str(by_ahead.get(h, 0)) for h in DailyIndexCalculatorService.HORIZONS)
        before, after = (f"{v[day]:.2f}" if day in v else "-" for v in (old, new))
        print(f"  {day}  {routes:<16} {before:>8} -> {after:>8}")
    print(f"\nPublished days: {len(old)} now, {len(new)} after the correction")
    for table in REPLACED:
        print(f"  {table.name}: {conn.scalar(select(func.count()).select_from(table)):,} rows now")


def run(live: Engine, base: datetime.date | None, apply: bool) -> datetime.date:
    with tempfile.TemporaryDirectory() as folder:
        copy = create_engine(f"sqlite:///{os.path.join(folder, 'copy.db')}")
        try:
            # One transaction for reading and writing, so what is written was
            # calculated from exactly the fares that are in the database.
            options = {"isolation_level": "REPEATABLE READ", "postgresql_readonly": not apply}
            postgres = live.dialect.name == "postgresql"
            with live.connect().execution_options(**(options if postgres else {})) as conn:
                copy_observed_fares(conn, copy)
                with Session(copy) as db:
                    coverage = observed_coverage(db)
                    routes = db.query(Route).filter(Route.active).count()
                    base = base or choose_base(coverage, routes)
                    recalculate(db, list(coverage), base, conn)
                with copy.connect() as corrected:
                    report(conn, coverage, base, headline(corrected))
                    if apply:
                        write_correction(conn, corrected)
                        conn.commit()
                    else:
                        conn.rollback()
        finally:
            copy.dispose()
    print("\nWritten to the database." if apply else "\nPreview only: nothing was changed.")
    return base


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--base", type=datetime.date.fromisoformat, help="base day (= 100)")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--apply", action="store_true", help="write the correction")
    action.add_argument("--restore", action="store_true", help="undo an applied correction")
    args = parser.parse_args()

    from database.session import engine, wait_for_database

    problem = wait_for_database()
    if problem:
        print(f"::error title=Database unreachable::The database did not answer ({problem})")
        return 1
    if args.restore:
        with engine.begin() as conn:
            restore(conn)
        print("The values from before the correction are back.")
        return 0
    if args.apply and args.base != datetime.date.fromisoformat(settings.BASE_PERIOD):
        # Otherwise the next collection would go on calculating from the old base day.
        print("::error::--apply needs --base, equal to BASE_PERIOD in packages/shared/config.py")
        return 1
    run(engine, args.base, args.apply)
    return 0


if __name__ == "__main__":
    sys.exit(main())
