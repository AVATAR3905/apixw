"""Google Flights page parsing: nothing priced is lost, nothing is mislabelled."""

import json

import pytest

from services.collectors.google_flights_parser import (
    GoogleFlightsPageError,
    parse_google_flights,
)


def _row(code, number, price, departure=(9, 5), airline="IndiGo", legs=1):
    leg = [None] * 23
    leg[8] = list(departure)
    leg[22] = [code, number, None, airline]
    return [[code, [airline], [leg] * legs], [[None, price] if price is not None else []]]


def _page(best, other):
    payload = [None, None, [best] if best else None, [other]]
    block = f"AF_initDataCallback({{key: 'ds:1', data:{json.dumps(payload)}, sideChannel: {{}}}});"
    return f'<html><body><script class="ds:1">{block}</script></body></html>'


def test_reads_best_and_other_sections_with_real_flight_numbers():
    flights = parse_google_flights(
        _page([_row("6E", "6328", 6061)], [_row("AI", "9", 7000, airline="Air India", legs=2)])
    )
    assert [f["flight_number"] for f in flights] == ["6E-6328", "AI-9"]
    assert flights[1] == {
        "carrier_code": "AI",
        "carrier_name": "Air India",
        "flight_number": "AI-9",
        "departure_time": "09:05",
        "stops": 1,
        "total_fare": 7000.0,
    }


def test_one_unpriced_flight_does_not_discard_the_rest():
    flights = parse_google_flights(_page([], [_row("6E", "1", None), _row("6E", "2", 5000)]))
    assert [f["flight_number"] for f in flights] == ["6E-2"]


def test_omitted_time_components_mean_zero():
    flights = parse_google_flights(
        _page([], [_row("6E", "1", 5000, (8,)), _row("6E", "2", 5000, (None, 31))])
    )
    assert [f["departure_time"] for f in flights] == ["08:00", "00:31"]


def test_shared_first_leg_keeps_the_cheapest_itinerary():
    flights = parse_google_flights(_page([_row("6E", "1", 9000)], [_row("6E", "1", 6500)]))
    assert [f["total_fare"] for f in flights] == [6500.0]


def test_no_flights_listed_is_an_empty_result():
    assert parse_google_flights(_page([], None)) == []


@pytest.mark.parametrize(
    ("html", "reason"),
    [
        ("<html>Our systems have detected unusual traffic</html>", "block page"),
        ("<html><form action='https://consent.google.com/save'></form></html>", "consent page"),
        ("<html><script class='ds:1'>AF_initDataCallback({});</script></html>", "no readable flight data"),
        ("<title>Verifying...</title>", "bot-verification page"),
        ("<title>Find Cheap Flights Worldwide</title>", "search was ignored"),
        (_page([], [_row("6E", "1", None)]), "none had a readable price"),
    ],
)
def test_unreadable_page_says_why(html, reason):
    with pytest.raises(GoogleFlightsPageError, match=reason):
        parse_google_flights(html)
