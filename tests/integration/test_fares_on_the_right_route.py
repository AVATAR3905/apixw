"""Fares are stored only for the route, and the day, they were found on."""

import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from packages.schemas.models import Airline, Base, Route, Source
from services.collectors.carrier_direct_scraper import CarrierDirectScraper
from services.collectors.ota.ixigo_scraper import IxigoScraper
from services.collectors.real_fare_normalizer import RealFareNormalizer

DAY = datetime.date(2027, 1, 9)
RESULTS = "https://www.ixigo.com/search/result/flight?from=BOM&to=BLR&date=09012027&adults=1"

# Like ixigo's calendar on 25 December: the December grid holds hidden copies of the
# first days of January, before the visible ones.
CALENDAR = """
<style>.other { visibility: hidden }</style>
<button class="react-calendar__navigation__next-button" onclick="february.hidden = false">›</button>
<div><button class="other"><abbr aria-label="January 9, 2027">9</abbr></button></div>
<div><button onclick="document.title = 'January 9'"><abbr aria-label="January 9, 2027">9</abbr></button></div>
<div id="february" hidden>
  <button onclick="document.title = 'February 8'"><abbr aria-label="February 8, 2027">8</abbr></button>
</div>
"""


def quote(origin="BOM", dest="BLR", number="QP-1139"):
    return {
        "carrier_code": "QP", "flight_number": number, "total_fare": 6030.0,
        "origin_airport": origin, "destination_airport": dest, "feed_type": "CARRIER_DIRECT",
        "extraction_method": "DOM_BROWSER",
    }


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all([
            Source(id=5, name="Carrier Direct Booking Scraper", type="AIRLINE",
                   access_method="PLAYWRIGHT"),
            Airline(id=1, code="QP", name="Akasa Air"),
            Route(id=1, route_code="BOM-BLR", origin="Mumbai", destination="Bengaluru",
                  origin_airport="BOM", destination_airport="BLR", active=True),
        ])
        session.commit()
        yield session


def test_a_fare_from_another_airport_is_not_stored(db):
    stored = RealFareNormalizer.normalize_and_persist_observations(
        db, [quote(), quote(origin="DEL", number="QP-1302")], "BOM-BLR", DAY, 15
    )
    assert [f.flight_number for f in stored] == ["QP-1139"]


def test_flights_from_another_airport_are_ignored(caplog):
    kept = CarrierDirectScraper._on_route(
        [quote(), quote(origin="DEL"), quote(origin="NMI")], "bom", "blr"
    )
    assert kept == [quote()]
    assert "ignored 2 flights on DEL-BLR, NMI-BLR" in caplog.text


@pytest.mark.parametrize(("url", "right"), [
    (RESULTS, True),
    (RESULTS.replace("BOM", "DEL"), False),
    (RESULTS.replace("0901", "1001"), False),
    ("https://www.ixigo.com/", False),
])
def test_ixigo_results_must_be_for_the_search(url, right):
    assert IxigoScraper._searched_for(url, "BOM", "BLR", DAY) is right


@pytest.mark.parametrize(("day", "clicked"), [
    (DAY, "January 9"), (datetime.date(2027, 2, 8), "February 8"),
])
def test_ixigo_calendar_ignores_hidden_copies_of_a_day(day, clicked):
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except sync_api.Error:
            pytest.skip("Chromium is not installed")
        page = browser.new_page()
        page.set_content(CALENDAR)
        assert IxigoScraper._click_ixigo_calendar_date(page, day)
        assert page.title() == clicked
        browser.close()
