"""FastAPI Router for Multi-OTA Scraping, Common Flights & Canonical Pricing.

Exposes endpoints for:
- /api/v1/ota/common-flights
- /api/v1/ota/dispersion-ranking
- /api/v1/ota/sources-status
"""

from typing import Any, Dict

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from database.session import get_db
from packages.statistics.canonical_pricer import CanonicalPricer
from packages.statistics.flight_matcher import FlightEntityMatcher
from services.collectors.health_service import CollectorHealthService
from services.collectors.ota.multi_source_orchestrator import MultiSourceFlightOrchestrator

# Listed for their fees; see _generate_calibrated_quotes in their scraper modules.
SITES_WITHOUT_COLLECTOR = {"MakeMyTrip India", "Yatra Online", "Cleartrip"}
NO_QUOTES_NOTE = (
    "No booking site could be read from this server just now. Stored fares from the "
    "scheduled collections are at /api/v1/quotes/live."
)

router = APIRouter(prefix="/api/v1/ota", tags=["Multi-OTA & Carrier Pricing"])
orchestrator = MultiSourceFlightOrchestrator()


@router.get("/common-flights")
def get_common_flights(
    route_code: str = Query("DEL-BOM", description="Corridor code, e.g. DEL-BOM"),
    horizon: int = Query(15, description="Advance purchase days, e.g. 1, 7, 15, 30, 45"),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """
    Returns common physical flights on a corridor with side-by-side prices across
    direct airlines and the top 6 Indian OTAs, including the MoSPI Canonical Median.
    """
    collection = orchestrator.collect_corridor_all_sources(
        route_code=route_code.upper(),
        advance_days=horizon,
        db=db,
    )

    clusters = FlightEntityMatcher.cluster_common_flights(collection["all_quotes"])
    priced_flights = [CanonicalPricer.price_common_flight(c) for c in clusters.values()]

    # Filter out empty and sort by departure time
    priced_flights = [f for f in priced_flights if f and f.get("canonical_median_fare")]
    priced_flights.sort(key=lambda x: str(x.get("departure_time", "")))

    return {
        "route_code": route_code.upper(),
        "horizon_days": horizon,
        "travel_date": collection["travel_date"],
        "total_quotes_scraped": len(collection["all_quotes"]),
        "note": None if collection["all_quotes"] else NO_QUOTES_NOTE,
        "carrier_quotes_count": collection["carrier_quotes_count"],
        "common_flights_count": len(priced_flights),
        "common_flights": priced_flights,
    }


@router.get("/dispersion-ranking")
def get_dispersion_ranking(
    route_code: str = Query("DEL-BOM", description="Corridor code"),
    horizon: int = Query(14, description="Advance purchase days"),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """
    Returns platform-level price dispersion rankings: convenience fee rankings,
    cheapest win rates, and average markups over direct carrier pricing.
    """
    collection = orchestrator.collect_corridor_all_sources(
        route_code=route_code.upper(),
        advance_days=horizon,
        db=db,
    )

    clusters = FlightEntityMatcher.cluster_common_flights(collection["all_quotes"])
    priced_flights = [CanonicalPricer.price_common_flight(c) for c in clusters.values()]
    priced_flights = [f for f in priced_flights if f and f.get("canonical_median_fare")]

    ranking = CanonicalPricer.compute_dispersion_ranking(priced_flights)
    ranking["route_code"] = route_code.upper()
    ranking["horizon_days"] = horizon

    return ranking


@router.get("/sources-status")
def get_sources_status(db: Session = Depends(get_db)) -> Dict[str, Any]:
    """
    Airlines and booking sites with their convenience fee and whether fares were
    really read from them in the last 24 hours.

    `NO_COLLECTOR` means that nothing in this project can read the site.
    """
    sources = [
        {
            "id": 5,
            "name": "Carrier Direct (IndiGo / Air India / SpiceJet / Akasa)",
            "domain": "airline.direct",
            "type": "CARRIER_DIRECT",
            "standard_convenience_fee": 0.0,
            "pricing_role": "Authoritative Base Tariff Benchmark",
        },
        {
            "id": 7,
            "name": "MakeMyTrip India",
            "domain": "makemytrip.com",
            "type": "OTA",
            "standard_convenience_fee": 420.0,
            "pricing_role": "High Volume OTA Benchmark (>50% Share)",
        },
        {
            "id": 8,
            "name": "Ixigo Flights",
            "domain": "ixigo.com",
            "type": "OTA",
            "standard_convenience_fee": 360.0,
            "pricing_role": "Tier-2/Tier-3 Multimodal Specialist",
        },
        {
            "id": 9,
            "name": "EaseMyTrip",
            "domain": "easemytrip.com",
            "type": "OTA",
            "standard_convenience_fee": 0.0,
            "pricing_role": "Zero Convenience Fee Consumer Baseline",
        },
        {
            "id": 10,
            "name": "Yatra Online",
            "domain": "yatra.com",
            "type": "OTA",
            "standard_convenience_fee": 399.0,
            "pricing_role": "Corporate & Consumer Booking Portal",
        },
        {
            "id": 11,
            "name": "Cleartrip",
            "domain": "cleartrip.com",
            "type": "OTA",
            "standard_convenience_fee": 349.0,
            "pricing_role": "Transparent Unbundled Aggregator",
        },
        {
            "id": 12,
            "name": "Skyscanner India",
            "domain": "skyscanner.co.in",
            "type": "METASEARCH",
            "standard_convenience_fee": 0.0,
            "pricing_role": "Multi-Channel Metasearch Discovery",
        },
    ]

    recent = CollectorHealthService.recent_real_fares(db)
    for source in sources:
        fares = recent.get(source["id"], {"count": 0})["count"]
        source["real_fares_24h"] = fares
        if source["name"] in SITES_WITHOUT_COLLECTOR:
            source["status"] = "NO_COLLECTOR"
        else:
            source["status"] = "HEALTHY" if fares else "NO_RECENT_DATA"

    return {
        "active_sources_count": sum(s["status"] == "HEALTHY" for s in sources),
        "carrier_direct_count": 4,
        "ota_count": 6,
        "sources": sources,
    }
