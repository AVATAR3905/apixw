"""Real Flight Search Connector using Google Flights RPC (PRD Section 24, 25).

Functions as:
1. Pricing Validator: Cross-checks carrier direct prices for markups, discounts, and parity.
2. Resilient Fallback: Automatically provides live quotes if a carrier portal is down or rate-limited.
"""

import datetime
import hashlib
import json
import logging
import os
import random
import time
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from packages.schemas.models import RawPayload, Source
from packages.shared.time_utils import utcnow
from services.collectors.circuit_breaker import (
    CircuitBreaker,
    CollectorErrorCode,
    CollectorException,
)
from services.collectors.drift_detector import FareSchemaDriftDetector, record_drift
from services.collectors.google_flights_parser import (
    GoogleFlightsPageError,
    parse_google_flights,
)
from services.collectors.response_cache import get_fare_cache

logger = logging.getLogger(__name__)

UNREADABLE_PAGE_NAME = "unreadable_google_page.html"
REQUEST_SPACING_SECONDS = (5.0, 9.0)


class RealFlightRPCConnector:
    """Queries live flight quotes via Google Flights RPC endpoints."""

    SOURCE_NAME = "Google Flights RPC Validator & Fallback"

    def __init__(self, raw_dir: str = "data/raw/live/rpc"):
        self.raw_dir = raw_dir
        os.makedirs(raw_dir, exist_ok=True)
        self.circuit_breaker = CircuitBreaker(
            source_id=6,
            source_name=self.SOURCE_NAME,
            failure_threshold=3,
            recovery_timeout_seconds=1800.0,
        )
        self._next_request_at = 0.0

    def _pace(self) -> None:
        """Space requests out so a full basket stays a slow trickle, not a burst."""
        time.sleep(max(0.0, self._next_request_at - time.monotonic()))
        self._next_request_at = time.monotonic() + random.uniform(*REQUEST_SPACING_SECONDS)

    def search_corridor_horizon(
        self,
        origin_airport: str,
        destination_airport: str,
        advance_days: int,
        search_date: Optional[datetime.date] = None,
        db: Optional[Session] = None,
    ) -> List[Dict[str, Any]]:
        """
        Queries live flight offers for a city pair and horizon.
        Returns normalized raw flight quotes.
        """
        if search_date is None:
            search_date = datetime.date.today()

        travel_date = search_date + datetime.timedelta(days=advance_days)
        travel_date_str = travel_date.isoformat()

        from packages.shared.config import settings

        if settings.SCRAPE_MODE == "calibrated":
            # Deterministic offline behaviour: no network hit, no aggregator
            # markup audit possible — return nothing and let the reconciliation
            # layer fall back to the calibrated carrier baseline (DIRECT_ONLY).
            # Under "live" and "hybrid" modes the RPC feed runs live so the
            # parity table shows real aggregator prices vs the carrier baseline.
            logger.info(
                "SCRAPE_MODE=%s: RPC network feed skipped for %s->%s",
                settings.SCRAPE_MODE, origin_airport, destination_airport,
            )
            return []

        def _fetch():
            from fast_flights import FlightQuery, Passengers, create_query
            from fast_flights.fetcher import fetch_flights_html

            query = create_query(
                flights=[
                    FlightQuery(
                        date=travel_date_str,
                        from_airport=origin_airport.upper(),
                        to_airport=destination_airport.upper(),
                    )
                ],
                seat="economy",
                trip="one-way",
                passengers=Passengers(adults=1),
                currency="INR",
            )
            self._pace()
            html = fetch_flights_html(query)
            try:
                return parse_google_flights(html)
            except GoogleFlightsPageError as e:
                # Keep the latest unreadable page: when Google changes its layout,
                # this is what the parser has to be updated against.
                path = os.path.join(self.raw_dir, UNREADABLE_PAGE_NAME)
                with open(path, "w", encoding="utf-8") as f:
                    f.write(html)
                # Not retried: the same request gets the same page, and repeating
                # it after a bot check is exactly what not to do.
                raise CollectorException(CollectorErrorCode.PERMISSION_DENIED, str(e)) from e

        cache_key = f"rpc:{origin_airport.upper()}:{destination_airport.upper()}:{travel_date_str}"
        cache = get_fare_cache()
        cached = cache.get(cache_key)
        if cached is not None:
            return cached

        try:
            results = self.circuit_breaker.call(_fetch, db=db)
        except Exception as e:
            raise CollectorException(
                CollectorErrorCode.SOURCE_UNAVAILABLE,
                f"Google Flights RPC query failed for {origin_airport}->{destination_airport}: {e}",
            )

        quotes = []
        raw_items = []

        for r in results:
            quote_data = {
                "source": "RPC_VALIDATOR_FALLBACK",
                "origin_airport": origin_airport.upper(),
                "destination_airport": destination_airport.upper(),
                "travel_date": travel_date_str,
                "advance_purchase_days": advance_days,
                "cabin_class": "ECONOMY",
                "fare_family": "BASIC",
                "extraction_method": "RPC",
                **r,
            }
            quotes.append(quote_data)
            raw_items.append(quote_data)

        # Schema-drift alarm: fail loudly if the RPC record shape rotated.
        report = FareSchemaDriftDetector.detect(quotes)
        record_drift(report)
        FareSchemaDriftDetector.raise_if_drifting(report)

        if quotes:
            cache.set(cache_key, quotes)

        # Persist raw payload with SHA-256 hash
        self._store_raw_payload(db, raw_items, origin_airport, destination_airport, travel_date_str)
        return quotes

    def _store_raw_payload(
        self,
        db: Optional[Session],
        data: List[Dict[str, Any]],
        origin: str,
        dest: str,
        date_str: str,
    ):
        raw_json = json.dumps(data, sort_keys=True)
        payload_hash = hashlib.sha256(raw_json.encode("utf-8")).hexdigest()
        filename = f"rpc_{origin}_{dest}_{date_str}_{payload_hash[:10]}.json"
        filepath = os.path.join(self.raw_dir, filename)

        with open(filepath, "w", encoding="utf-8") as f:
            f.write(raw_json)

        if db:
            src = db.query(Source).filter(Source.name == self.SOURCE_NAME).first()
            if src:
                rp = RawPayload(
                    source_id=src.id,
                    payload_uri=filepath,
                    payload_hash=payload_hash,
                    content_type="application/json",
                    captured_at=utcnow(),
                )
                db.add(rp)
                db.commit()
