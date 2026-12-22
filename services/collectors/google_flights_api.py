"""Google Flights results through SerpApi (https://serpapi.com/google-flights-api).

Google does not serve search results to datacenter addresses such as GitHub's
runners, so a cloud run cannot read the page itself. SerpApi is an independent
company that reads Google and sells the results; it is not licensed by Google.

It is off unless ``SERPAPI_KEY`` is set. The free plan allows 250 searches a
month, so by default it is asked only for the T+15 headline, at most once per
pair per UTC day, and small routes share a search. That is 8 searches a day,
248 in a 31-day month.
"""

import datetime
from typing import Any, Dict, List, Optional

import requests

from packages.shared.config import settings

_ENDPOINT = "https://serpapi.com/search"

# Routes answered by one search with several arrival airports. Only the first of
# them costs a search: SerpApi repeats an identical one within the hour for free.
_SHARED_ARRIVALS = {"DEL": ("MAA", "IXS", "DHM")}


class GoogleFlightsApiError(Exception):
    """SerpApi rejected the request. The message never contains the API key."""


def is_enabled_for(advance_days: int) -> bool:
    horizons = {h.strip() for h in settings.SERPAPI_HORIZONS.split(",")}
    return bool(settings.SERPAPI_KEY) and str(advance_days) in horizons


def _parse_itinerary(itinerary: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    legs = itinerary.get("flights") or []
    try:
        price = float(itinerary.get("price") or 0)
    except (TypeError, ValueError):
        return None
    if not legs or price <= 0:
        return None
    carrier_code, _, number = str(legs[0].get("flight_number", "")).partition(" ")
    if not carrier_code or not number:
        return None
    departure = str((legs[0].get("departure_airport") or {}).get("time", ""))
    return {
        "destination_airport": (legs[-1].get("arrival_airport") or {}).get("id"),
        "carrier_code": carrier_code.upper(),
        "carrier_name": legs[0].get("airline") or carrier_code,
        "flight_number": f"{carrier_code.upper()}-{number}",
        "departure_time": departure[-5:],
        "stops": len(legs) - 1,
        "total_fare": price,
    }


def search(
    origin: str, destination: str, travel_date: datetime.date, advance_days: int
) -> List[Dict[str, Any]]:
    """Cheapest one-way economy fare per flight number, in INR."""
    shared = _SHARED_ARRIVALS.get(origin, ())
    arrivals = shared if destination in shared else (destination,)
    try:
        response = requests.get(
            _ENDPOINT,
            params={
                "engine": "google_flights",
                "departure_id": origin,
                "arrival_id": ",".join(arrivals),
                "outbound_date": travel_date.isoformat(),
                "type": "2",
                "currency": "INR",
                "gl": "in",
                "show_hidden": "true",
                "api_key": settings.SERPAPI_KEY,
            },
            timeout=60,
        )
        body = response.json()
    except (requests.RequestException, ValueError) as e:
        # str(e) can include the request URL, and with it the key.
        raise GoogleFlightsApiError(f"SerpApi request failed ({type(e).__name__})") from None
    if not isinstance(body, dict):
        raise GoogleFlightsApiError(f"SerpApi returned HTTP {response.status_code} without a result")
    failed = (body.get("search_metadata") or {}).get("status") == "Error"
    if response.status_code != 200 or failed:
        reason = str(body.get("error", "")).replace(settings.SERPAPI_KEY or "\0", "***")[:120]
        raise GoogleFlightsApiError(f"SerpApi returned HTTP {response.status_code}: {reason}")

    # Dollars stored as rupees would look like an 80-fold price drop.
    currency = (body.get("search_parameters") or {}).get("currency", "INR")
    if currency != "INR":
        raise GoogleFlightsApiError(f"SerpApi answered in {currency}, not INR")

    cheapest: Dict[str, Dict[str, Any]] = {}
    for itinerary in (body.get("best_flights") or []) + (body.get("other_flights") or []):
        flight = _parse_itinerary(itinerary)
        if flight is None or flight["destination_airport"] != destination:
            continue
        kept = cheapest.get(flight["flight_number"])
        if kept is None or flight["total_fare"] < kept["total_fare"]:
            cheapest[flight["flight_number"]] = flight
    return [
        {
            "source": "RPC_VALIDATOR_FALLBACK",
            "origin_airport": origin,
            "travel_date": travel_date.isoformat(),
            "advance_purchase_days": advance_days,
            "cabin_class": "ECONOMY",
            "fare_family": "BASIC",
            "extraction_method": "PARTNER_API",
            **flight,
        }
        for flight in cheapest.values()
    ]
