"""Google Flights results through SerpApi, a licensed API (https://serpapi.com/google-flights-api).

Google does not serve search results to datacenter addresses such as GitHub's
runners, so a cloud run cannot read the page itself. This is the backup for
those runs. It is off unless ``SERPAPI_KEY`` is set, and to stay inside a small
monthly quota it is only used for ``SERPAPI_HORIZONS`` (the T+15 headline by
default) when a pair has had no real fare for 24 hours.
"""

import datetime
from typing import Any, Dict, List, Optional

import requests

from packages.shared.config import settings

_ENDPOINT = "https://serpapi.com/search"


class GoogleFlightsApiError(Exception):
    """SerpApi rejected the request. The message never contains the API key."""


def is_enabled_for(advance_days: int) -> bool:
    horizons = {h.strip() for h in settings.SERPAPI_HORIZONS.split(",")}
    return bool(settings.SERPAPI_KEY) and str(advance_days) in horizons


def _parse_itinerary(itinerary: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    legs, price = itinerary.get("flights") or [], itinerary.get("price")
    if not legs or not price:
        return None
    carrier_code, _, number = str(legs[0].get("flight_number", "")).partition(" ")
    if not carrier_code or not number:
        return None
    departure = str((legs[0].get("departure_airport") or {}).get("time", ""))
    return {
        "carrier_code": carrier_code.upper(),
        "carrier_name": legs[0].get("airline") or carrier_code,
        "flight_number": f"{carrier_code.upper()}-{number}",
        "departure_time": departure[-5:],
        "stops": len(legs) - 1,
        "total_fare": float(price),
    }


def search(
    origin: str, destination: str, travel_date: datetime.date, advance_days: int
) -> List[Dict[str, Any]]:
    """Cheapest one-way economy fare per flight number, in INR."""
    try:
        response = requests.get(
            _ENDPOINT,
            params={
                "engine": "google_flights",
                "departure_id": origin,
                "arrival_id": destination,
                "outbound_date": travel_date.isoformat(),
                "type": "2",
                "currency": "INR",
                "gl": "in",
                "api_key": settings.SERPAPI_KEY,
            },
            timeout=60,
        )
        body = response.json()
    except (requests.RequestException, ValueError) as e:
        # str(e) can include the request URL, and with it the key.
        raise GoogleFlightsApiError(f"SerpApi request failed ({type(e).__name__})") from None
    if response.status_code != 200:
        raise GoogleFlightsApiError(f"SerpApi returned HTTP {response.status_code}")

    cheapest: Dict[str, Dict[str, Any]] = {}
    for itinerary in (body.get("best_flights") or []) + (body.get("other_flights") or []):
        flight = _parse_itinerary(itinerary)
        if flight is None:
            continue
        kept = cheapest.get(flight["flight_number"])
        if kept is None or flight["total_fare"] < kept["total_fare"]:
            cheapest[flight["flight_number"]] = flight
    return [
        {
            "source": "RPC_VALIDATOR_FALLBACK",
            "origin_airport": origin,
            "destination_airport": destination,
            "travel_date": travel_date.isoformat(),
            "advance_purchase_days": advance_days,
            "cabin_class": "ECONOMY",
            "fare_family": "BASIC",
            "extraction_method": "PARTNER_API",
            **flight,
        }
        for flight in cheapest.values()
    ]
