"""Shared pytest fixtures for the APIX test suite."""

import datetime

import pytest

from packages.shared.config import settings
from services.collectors import carrier_direct_scraper as cds_mod
from services.collectors.ota import easemytrip_scraper as emt_mod
from services.collectors.ota import ixigo_scraper as ixigo_mod


@pytest.fixture
def carrier_baseline(monkeypatch):
    """Route carrier direct scraping to the calibrated baseline.

    Keeps carrier/OTA/collection tests hermetic: no real airline sites, browser,
    or model inference even when Chromium is installed (which would otherwise
    make tests drive live scraping for minutes).
    """

    def fake(
        self,
        carrier_code,
        origin_airport,
        destination_airport,
        advance_days,
        search_date=None,
        db=None,
    ):
        return self._generate_authoritative_carrier_quotes(
            carrier_code=carrier_code,
            origin=origin_airport,
            dest=destination_airport,
            travel_date=search_date or datetime.date.today(),
            advance_days=advance_days,
        )

    # Generated prices are only passed on in the demo modes.
    monkeypatch.setattr(settings, "SCRAPE_MODE", "calibrated")
    monkeypatch.setattr(cds_mod.CarrierDirectScraper, "scrape_carrier_corridor", fake)

    # Ixigo and EaseMyTrip now drive a real Playwright browser (see
    # ixigo_scraper.py / easemytrip_scraper.py) -- route straight to each
    # one's calibrated generator so this fixture's "no real browser" contract
    # still holds for every OTA, not just carrier-direct.
    def make_fake_ota_execute(cls):
        def fake_execute(self, origin_airport, destination_airport, travel_date, advance_days):
            return self._generate_calibrated_quotes(
                origin_airport=origin_airport,
                destination_airport=destination_airport,
                travel_date=travel_date,
                advance_days=advance_days,
            )

        return fake_execute

    for module, cls_name in (
        (ixigo_mod, "IxigoScraper"),
        (emt_mod, "EaseMyTripScraper"),
    ):
        cls = getattr(module, cls_name)
        monkeypatch.setattr(cls, "_execute_scrape", make_fake_ota_execute(cls))

    return cds_mod


@pytest.fixture
def carrier_direct_live_fake(monkeypatch):
    """Simulates a genuinely successful live carrier-direct extraction.

    Unlike ``carrier_baseline`` (which routes to the calibrated fallback and is
    correctly downgraded to ``is_synthetic=True`` / ``feed_type`` preserved as
    ``CALIBRATED_BASELINE``), this fixture stands in for a real DOM/JSON scrape
    that actually returned fares -- ``feed_type="CARRIER_DIRECT"`` -- so tests
    that verify the *genuine* real-data persistence path stay hermetic without
    depending on live network access.
    """

    def fake(
        self,
        carrier_code,
        origin_airport,
        destination_airport,
        advance_days,
        search_date=None,
        db=None,
    ):
        travel_date = search_date or datetime.date.today()
        base = self._generate_authoritative_carrier_quotes(
            carrier_code=carrier_code,
            origin=origin_airport,
            dest=destination_airport,
            travel_date=travel_date,
            advance_days=advance_days,
        )
        for q in base:
            q["feed_type"] = "CARRIER_DIRECT"
            q["extraction_method"] = "DOM_BROWSER"
        return base

    monkeypatch.setattr(cds_mod.CarrierDirectScraper, "scrape_carrier_corridor", fake)
    return cds_mod
