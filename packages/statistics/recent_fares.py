"""Which stored fares were really observed, and which of them are recent."""

import datetime
from typing import Optional

from sqlalchemy import ColumnElement, func, select, true
from sqlalchemy.orm import Session

from packages.schemas.models import FareObservation, Source

# Nothing in this project can read these sites. Fares stored under their names came
# from a formula, although rows from before 2026-12-22 are marked as observed.
UNREAD_SITES = ("MakeMyTrip India", "Yatra Online", "Cleartrip")


def observed_fare() -> ColumnElement[bool]:
    """Condition for a fare that some site really showed."""
    unread = select(Source.id).where(Source.name.in_(UNREAD_SITES))
    return FareObservation.is_synthetic.is_(False) & FareObservation.source_id.not_in(unread)


def observed_or_demo(db: Session, day: Optional[datetime.date] = None) -> ColumnElement[bool]:
    """Condition for observed fares, or for every fare where none was observed at all.

    The second case is a demo database, or a single demo ``day`` such as the current
    base day. Observed and generated fares are never mixed.
    """
    query = db.query(FareObservation.id).filter(observed_fare())
    if day:
        query = query.filter(
            FareObservation.search_timestamp >= datetime.datetime.combine(day, datetime.time.min),
            FareObservation.search_timestamp <= datetime.datetime.combine(day, datetime.time.max),
        )
    return observed_fare() if query.first() else true()


def recent_since(db: Session, days: int) -> Optional[datetime.datetime]:
    """Start of the last ``days`` calendar days that end with the newest stored fare.

    The table grows by thousands of rows a day. Pages that read all of it became
    slower every day until they timed out, and averaged today's prices with old ones.
    """
    latest = db.query(func.max(FareObservation.search_timestamp)).scalar()
    if latest is None:
        return None
    first = latest.date() - datetime.timedelta(days=days - 1)
    return datetime.datetime.combine(first, datetime.time.min)
