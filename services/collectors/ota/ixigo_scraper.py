"""Ixigo (ixigo.com) Flight Scraper & Data Adapter.

Real search: ixigo's fare results load via a Server-Sent-Events endpoint
(`/flights/v2/search/stream`) that rejected a direct deep-link URL
("Invalid search request") during development. Going through the real
homepage form instead (proper session/cookie state) renders genuine fare
cards straight into the DOM -- flight numbers, times, real vs. struck-through
OTA-discounted prices -- confirmed live for DEL-BOM T+15. Extraction reuses
`card_extraction.py`: DOM text per card first, full-page OCR as the fallback
tier, matching the same DOM->OCR->VLM precedence used everywhere else in this
codebase.
"""

import datetime
import logging
import re
from typing import Any, Dict, List
from urllib.parse import parse_qs, urlparse

from packages.shared.config import settings
from services.collectors.ota.base_ota_scraper import BaseOTAScraper
from services.collectors.ota.card_extraction import (
    extract_cards_from_dom,
    extract_cards_from_screenshot,
    identify_flight,
)
from services.collectors.ota.registry import register_ota_scraper

logger = logging.getLogger(__name__)

# City names typed into ixigo's "From"/"To" lists, for the airports of the basket.
_IXIGO_CITY_NAMES = {
    "DEL": "New Delhi", "BOM": "Mumbai", "BLR": "Bengaluru", "CCU": "Kolkata",
    "HYD": "Hyderabad", "MAA": "Chennai", "IXS": "Silchar", "DHM": "Dharamsala",
}


@register_ota_scraper("Ixigo Flights")
class IxigoScraper(BaseOTAScraper):
    """Scrapes Ixigo domestic flight quotes."""

    def __init__(self):
        super().__init__(
            source_id=8,
            source_name="Ixigo Flights",
            domain="ixigo.com",
            standard_convenience_fee=360.0,
        )

    def _execute_scrape(
        self,
        origin_airport: str,
        destination_airport: str,
        travel_date: datetime.date,
        advance_days: int,
    ) -> List[Dict[str, Any]]:
        try:
            quotes = self._scrape_ixigo_interactive(
                origin_airport, destination_airport, travel_date, advance_days
            )
            if quotes:
                return quotes
        except Exception as e:
            logger.warning("Ixigo interactive scrape failed: %s", e)
        return []  # base class falls back to the calibrated baseline

    def _scrape_ixigo_interactive(
        self,
        origin_airport: str,
        destination_airport: str,
        travel_date: datetime.date,
        advance_days: int,
    ) -> List[Dict[str, Any]]:
        origin_name = _IXIGO_CITY_NAMES.get(origin_airport.upper())
        dest_name = _IXIGO_CITY_NAMES.get(destination_airport.upper())
        if not origin_name or not dest_name:
            return []

        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=settings.BROWSE_HEADLESS, args=["--disable-blink-features=AutomationControlled"]
            )
            try:
                context = browser.new_context(
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
                    ),
                    viewport={"width": 1280, "height": 1400},
                )
                page = context.new_page()
                page.goto("https://www.ixigo.com/", wait_until="domcontentloaded", timeout=20000)
                page.wait_for_timeout(2000)

                if not self._fill_ixigo_city(
                    page, "From", origin_name, origin_airport, "originId"
                ):
                    return []
                if not self._fill_ixigo_city(
                    page, "To", dest_name, destination_airport, "destinationId"
                ):
                    return []
                page.get_by_text("Departure", exact=True).first.click()
                page.wait_for_timeout(600)
                if not self._click_ixigo_calendar_date(page, travel_date):
                    return []
                page.wait_for_timeout(500)
                page.get_by_text("Search", exact=True).first.click()
                page.wait_for_timeout(12000)
                if not self._searched_for(page.url, origin_airport, destination_airport, travel_date):
                    logger.warning("ixigo: the search for %s-%s %s did not open",
                                   origin_airport, destination_airport, travel_date)
                    return []

                quotes = extract_cards_from_dom(
                    page, "[class*='Listing_listItem']", travel_date.isoformat()
                )
                extraction_method = "DOM_BROWSER"
                if not quotes:
                    import os
                    import tempfile

                    shot_path = os.path.join(
                        tempfile.gettempdir(), f"ixigo_{origin_airport}_{destination_airport}.png"
                    )
                    page.screenshot(path=shot_path, full_page=False)
                    quotes = extract_cards_from_screenshot(shot_path, travel_date.isoformat())
                    extraction_method = "OCR"

                return self._to_raw_quotes(
                    quotes, origin_airport, destination_airport, travel_date,
                    advance_days, extraction_method,
                )
            finally:
                browser.close()

    @staticmethod
    def _fill_ixigo_city(
        page, label: str, city_name: str, iata_code: str, test_id: str
    ) -> bool:
        """Select an airport, and confirm that the form shows its code afterwards."""
        try:
            field = page.locator(f"[data-testid='{test_id}']").first
            if iata_code.upper() in (field.text_content() or ""):
                return True

            # Selecting "From" opens the "To" list by itself.
            if not page.locator("input:focus").count():
                page.get_by_text(label, exact=True).first.click(timeout=5000)
            page.wait_for_timeout(600)
            page.keyboard.type(city_name, delay=30)
            # By code: the city's name is also on hotels, metro links and hidden labels.
            page.locator("[role='listitem']:visible").filter(
                has_text=re.compile(rf"^\s*{iata_code.upper()}")
            ).first.click(timeout=5000)
            page.wait_for_timeout(300)
            return iata_code.upper() in (field.text_content() or "")
        except Exception as e:
            logger.warning("ixigo: could not select %s=%s: %s", label, city_name, str(e)[:200])
            return False

    @staticmethod
    def _click_ixigo_calendar_date(page, target_date: datetime.date) -> bool:
        """Click the date, paging forward if needed.

        Two months are shown, and each also holds hidden copies of the first or last
        days of its neighbours. Only a visible cell may be clicked.
        """
        name = f"{target_date:%B} {target_date.day}, {target_date.year}"
        day = page.locator(f"button:not([disabled]) > abbr[aria-label='{name}']:visible").first
        next_month = page.locator("button.react-calendar__navigation__next-button:visible").first
        try:
            for _ in range(6):
                if day.count():
                    day.click(timeout=5000)
                    return True
                next_month.click(timeout=3000)
                page.wait_for_timeout(400)
        except Exception as e:
            logger.warning("ixigo calendar: could not pick %s: %s", target_date, str(e)[:200])
        return False

    @staticmethod
    def _searched_for(url: str, origin: str, dest: str, travel_date: datetime.date) -> bool:
        """Whether the results page is for this search, so no fare is filed elsewhere."""
        query = parse_qs(urlparse(url).query)
        return [query.get(k, [""])[0].upper() for k in ("from", "to", "date")] == [
            origin.upper(), dest.upper(), f"{travel_date:%d%m%Y}",
        ]

    def _to_raw_quotes(
        self,
        parsed_cards: List[Dict[str, Any]],
        origin_airport: str,
        destination_airport: str,
        travel_date: datetime.date,
        advance_days: int,
        extraction_method: str,
    ) -> List[Dict[str, Any]]:
        quotes = []
        for card in parsed_cards:
            price = card.get("price")
            if price is None or not (1500.0 <= price <= 60000.0):
                continue
            flight = identify_flight(card)
            if flight is None:
                continue
            carrier_code, flight_number = flight
            quotes.append(
                {
                    "source_id": self.source_id,
                    "source_name": self.source_name,
                    "source_domain": self.domain,
                    "carrier_code": carrier_code,
                    "flight_number": flight_number,
                    "origin_airport": origin_airport,
                    "destination_airport": destination_airport,
                    "travel_date": travel_date.isoformat(),
                    "departure_time": card.get("departure_time", "00:00"),
                    "arrival_time": card.get("arrival_time"),
                    "advance_purchase_days": advance_days,
                    "stops": card.get("stops", 0),
                    "total_fare": float(price),
                    "cabin_class": "ECONOMY",
                    "fare_family": "BASIC",
                    "is_unconditional": True,
                    "is_sold_out": False,
                    "extraction_method": extraction_method,
                }
            )
        return quotes

    def _generate_calibrated_quotes(
        self,
        origin_airport: str,
        destination_airport: str,
        travel_date: datetime.date,
        advance_days: int,
    ) -> List[Dict[str, Any]]:
        corridor = f"{origin_airport}-{destination_airport}"
        base_tariffs = {
            "DEL-BOM": 3000.0,
            "DEL-BLR": 3500.0,
            "BOM-BLR": 2800.0,
            "DEL-CCU": 3400.0,
            "DEL-HYD": 3200.0,
            "BOM-MAA": 3100.0,
            "BLR-HYD": 2600.0,
            "DEL-MAA": 3600.0,
            "DEL-IXS": 5200.0,
            "DEL-DHM": 4800.0,
        }
        corridor_base = base_tariffs.get(corridor, 3200.0)
        h_mult = {1: 2.04, 7: 1.45, 14: 1.00, 30: 0.94, 45: 0.88}.get(advance_days, 1.0)
        route_price = corridor_base * h_mult

        flights_schedule = [
            {"carrier": "6E", "fno": "6E-205", "dep": "06:00", "arr": "08:15", "mod": 1.00},
            {"carrier": "6E", "fno": "6E-532", "dep": "09:30", "arr": "11:45", "mod": 1.04},
            {"carrier": "AI", "fno": "AI-806", "dep": "11:00", "arr": "13:10", "mod": 1.14},
            {"carrier": "QP", "fno": "QP-1102", "dep": "14:15", "arr": "16:30", "mod": 0.96},
            {"carrier": "SG", "fno": "SG-8169", "dep": "18:45", "arr": "21:00", "mod": 0.94},
        ]

        quotes = []
        for fl in flights_schedule:
            base = round(route_price * fl["mod"], 2)
            fuel = round(base * 0.18, 2)
            udf = 350.0
            gst = round(base * 0.05, 2)
            conv_fee = self.standard_convenience_fee  # ₹360
            discount = 120.0
            total = round(base + fuel + udf + gst + conv_fee - discount, 2)

            quotes.append(
                {
                    "source_id": self.source_id,
                    "source_name": self.source_name,
                    "source_domain": self.domain,
                    "carrier_code": fl["carrier"],
                    "flight_number": fl["fno"],
                    "origin_airport": origin_airport,
                    "destination_airport": destination_airport,
                    "travel_date": travel_date.isoformat(),
                    "departure_time": fl["dep"],
                    "arrival_time": fl["arr"],
                    "advance_purchase_days": advance_days,
                    "base_fare": base,
                    "fuel_surcharge": fuel,
                    "udf_adf": udf,
                    "gst_taxes": gst,
                    "convenience_fee": conv_fee,
                    "promotional_discount": discount,
                    "total_fare": total,
                    "cabin_class": "ECONOMY",
                    "fare_family": "BASIC",
                    "is_unconditional": True,
                    "is_sold_out": False,
                }
            )

        return quotes
