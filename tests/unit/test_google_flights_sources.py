"""How Google Flights is asked: slowly, never again after a refusal, API as backup."""

import datetime

import pytest

from packages.shared.config import settings
from services.collectors import google_flights_api, real_flight_connector
from services.collectors.circuit_breaker import CircuitBreakerOpenError, CollectorException
from services.collectors.real_flight_connector import RealFlightRPCConnector

TRAVEL_DATE = datetime.date(2027, 1, 20)


@pytest.fixture
def google_page(monkeypatch, tmp_path):
    """Serve a fixed page instead of contacting Google; returns the request log."""
    requests_made = []

    def serve(html):
        def fetch(query):
            requests_made.append(query)
            return html

        monkeypatch.setattr("fast_flights.fetcher.fetch_flights_html", fetch)
        return RealFlightRPCConnector(raw_dir=str(tmp_path))

    monkeypatch.setattr(real_flight_connector, "REQUEST_SPACING_SECONDS", (0.0, 0.0))
    serve.requests_made = requests_made
    serve.folder = tmp_path
    return serve


def test_refused_search_is_not_repeated_and_the_page_is_kept(google_page):
    connector = google_page("<title>Verifying...</title>")
    for _ in range(3):
        with pytest.raises(CollectorException, match="bot-verification page"):
            connector.search_corridor_horizon("DEL", "BOM", 15)
    assert len(google_page.requests_made) == 3  # one request each, no retries

    with pytest.raises(CollectorException) as stopped:
        connector.search_corridor_horizon("DEL", "BOM", 15)
    assert isinstance(stopped.value.__cause__ or stopped.value.__context__, CircuitBreakerOpenError)
    assert len(google_page.requests_made) == 3
    saved = google_page.folder / real_flight_connector.UNREADABLE_PAGE_NAME
    assert "Verifying" in saved.read_text(encoding="utf-8")


def test_requests_are_spaced_out(monkeypatch, tmp_path):
    slept = []
    monkeypatch.setattr(real_flight_connector.time, "sleep", slept.append)
    monkeypatch.setattr(real_flight_connector.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(real_flight_connector, "REQUEST_SPACING_SECONDS", (5.0, 5.0))
    connector = RealFlightRPCConnector(raw_dir=str(tmp_path))
    connector._pace()
    connector._pace()
    assert slept == [0.0, 5.0]


def test_api_is_off_without_a_key_and_limited_to_its_horizons(monkeypatch):
    monkeypatch.setattr(settings, "SERPAPI_KEY", "")
    assert google_flights_api.is_enabled_for(15) is False
    monkeypatch.setattr(settings, "SERPAPI_KEY", "secret")
    assert google_flights_api.is_enabled_for(15) is True
    assert google_flights_api.is_enabled_for(30) is False


class _Response:
    def __init__(self, status_code, body):
        self.status_code, self._body = status_code, body

    def json(self):
        return self._body


def _itinerary(number, price):
    leg = {
        "flight_number": number,
        "airline": "IndiGo",
        "departure_airport": {"id": "DEL", "time": "2027-01-20 06:05"},
    }
    return {"flights": [leg], "price": price}


def test_api_response_is_read_like_the_page(monkeypatch):
    body = {
        "best_flights": [_itinerary("6E 6328", 6061)],
        "other_flights": [_itinerary("6E 6328", 5900), _itinerary("6E 449", None)],
    }
    monkeypatch.setattr(google_flights_api.requests, "get", lambda *a, **k: _Response(200, body))
    (quote,) = google_flights_api.search("DEL", "BOM", TRAVEL_DATE, 15)
    assert (quote["carrier_code"], quote["flight_number"]) == ("6E", "6E-6328")
    assert (quote["departure_time"], quote["total_fare"]) == ("06:05", 5900.0)


def test_api_errors_never_contain_the_key(monkeypatch):
    monkeypatch.setattr(settings, "SERPAPI_KEY", "secret")

    def fail(*args, **kwargs):
        raise google_flights_api.requests.ConnectionError("https://serpapi.com?api_key=secret")

    monkeypatch.setattr(google_flights_api.requests, "get", fail)
    with pytest.raises(google_flights_api.GoogleFlightsApiError) as error:
        google_flights_api.search("DEL", "BOM", TRAVEL_DATE, 15)
    assert "secret" not in str(error.value)

    monkeypatch.setattr(google_flights_api.requests, "get", lambda *a, **k: _Response(401, {}))
    with pytest.raises(google_flights_api.GoogleFlightsApiError, match="HTTP 401"):
        google_flights_api.search("DEL", "BOM", TRAVEL_DATE, 15)
