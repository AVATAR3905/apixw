"""Parser for the ``ds:1`` data block embedded in a Google Flights results page.

``fast_flights`` still builds the query and fetches the page. Its own parser is
not used because it loses real data on this feed (all confirmed on live pages,
2026-12-22):

* one flight without a price raises ``IndexError: list index out of range`` and
  discards every other flight on the page;
* the "Best departing flights" block (``payload[2]``) is never read, only
  "Other departing flights" (``payload[3]``);
* the marketing flight number is in the page but not exposed, so every IndiGo
  quote was stored as the same placeholder, ``6E-101``.
"""

import json
import re
from typing import Any, Dict, List, Optional

_BEST_FLIGHTS, _OTHER_FLIGHTS = 2, 3


class GoogleFlightsPageError(Exception):
    """The page holds no readable results block. The message says what came back."""


def _describe_page(html: str) -> str:
    """Short reason for an unreadable page, so run logs show *why* a feed failed."""
    lowered = html.lower()
    if "consent.google.com" in lowered or "before you continue" in lowered:
        return "consent page served instead of results"
    title = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    title_text = title.group(1).strip()[:80] if title else "none"
    if title_text.startswith("Verifying"):
        return "bot-verification page served instead of results"
    if title_text.startswith("Find Cheap Flights"):
        return "Google Flights home page served, so the search was ignored"
    if "unusual traffic" in lowered or "/sorry/" in lowered:
        return "automated-traffic block page served instead of results"
    return f"no readable flight data in page ({len(html)} bytes, title: {title_text})"


def _load_payload(html: str) -> List[Any]:
    from selectolax.lexbor import LexborHTMLParser

    script = LexborHTMLParser(html).css_first(r"script.ds\:1")
    text = script.text() if script is not None else ""
    if "data:" not in text:
        raise GoogleFlightsPageError(_describe_page(html))
    data = text.split("data:", 1)[1].rsplit(",", 1)[0]
    if data.endswith("errorHasStatus: true"):
        raise GoogleFlightsPageError("Google returned an error status for this search")
    try:
        payload = json.loads(data)
    except ValueError as e:
        raise GoogleFlightsPageError(f"results block is not valid JSON ({e})") from e
    if not isinstance(payload, list) or len(payload) <= _OTHER_FLIGHTS:
        raise GoogleFlightsPageError(_describe_page(html))
    return payload


def _parse_row(row: Any) -> Optional[Dict[str, Any]]:
    """One itinerary, or None when it has no price or an unreadable shape."""
    try:
        itinerary, price = row[0], row[1][0][1]
        legs = itinerary[2]
        first = legs[0]
        carrier_code, number = first[22][0], first[22][1]
        # Zero components are omitted: [8] is 08:00 and [None, 31] is 00:31.
        hour, minute = [*(first[8] or []), None, None][:2]
        if not price or not carrier_code or not number:
            return None
        return {
            "carrier_code": str(carrier_code).upper(),
            "carrier_name": str(itinerary[1][0]) if itinerary[1] else str(carrier_code),
            "flight_number": f"{str(carrier_code).upper()}-{number}",
            "departure_time": f"{hour or 0:02d}:{minute or 0:02d}",
            "stops": len(legs) - 1,
            "total_fare": float(price),
        }
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def parse_google_flights(html: str) -> List[Dict[str, Any]]:
    """Cheapest priced itinerary per flight number, best-flights block first.

    Returns ``[]`` when Google genuinely lists no flights. Raises
    ``GoogleFlightsPageError`` when the page is not a results page, or when it
    lists flights but none could be read (the record shape has changed).
    """
    payload = _load_payload(html)
    rows: List[Any] = []
    for section in (_BEST_FLIGHTS, _OTHER_FLIGHTS):
        block = payload[section]
        if block and block[0]:
            rows.extend(block[0])

    # Connecting itineraries can share a first leg, and therefore a flight number.
    # Keep the cheapest: the index is built from the lowest fare of each airline.
    cheapest: Dict[str, Dict[str, Any]] = {}
    for flight in map(_parse_row, rows):
        if flight is None:
            continue
        kept = cheapest.get(flight["flight_number"])
        if kept is None or flight["total_fare"] < kept["total_fare"]:
            cheapest[flight["flight_number"]] = flight

    if rows and not cheapest:
        raise GoogleFlightsPageError(f"{len(rows)} flights listed but none had a readable price")
    return list(cheapest.values())
