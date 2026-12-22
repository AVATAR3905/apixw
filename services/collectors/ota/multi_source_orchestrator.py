"""Unified Multi-Source Orchestrator: Flight Carriers, Top 6 OTAs & Licensed GDS Feeds.

Executes concurrent collection across:
1. Flight Carrier Official Portals: IndiGo (6E), Air India (AI), SpiceJet (SG), Akasa Air (QP)
2. Top 6 Indian OTAs: MakeMyTrip, Ixigo, EaseMyTrip, Yatra, Cleartrip, Skyscanner India
3. Licensed partner-API feeds (GDS): Amadeus Enterprise API, Sabre Developer
   Hub Flight Shop (Air India + IndiGo inventory)
"""

import datetime
import logging
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from packages.shared.config import settings
from services.collectors.carrier_direct_scraper import CarrierDirectScraper

# Importing these registers every built-in OTA scraper (see
# services/collectors/ota/registry.py) so collect_corridor_all_sources below
# can ask the registry which sources are actually approved+enabled, instead
# of hard-coding the list here (PRD US-014).
from services.collectors.ota import (  # noqa: F401
    cleartrip_scraper,
    easemytrip_scraper,
    ixigo_scraper,
    makemytrip_scraper,
    skyscanner_scraper,
    yatra_scraper,
)
from services.collectors.ota.amadeus_scraper import AmadeusScraper
from services.collectors.ota.registry import get_approved_ota_scrapers
from services.collectors.ota.sabre_scraper import SabreScraper
from services.collectors.real_fare_normalizer import is_modelled_quote

logger = logging.getLogger(__name__)


def observed_only(quotes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The quotes that were read from a site, without the generated ones."""
    return [q for q in quotes if not is_modelled_quote(q)]


class MultiSourceFlightOrchestrator:
    """Orchestrates comprehensive collection across airlines, OTAs, and licensed feeds."""

    def __init__(self):
        self.carrier_scraper = CarrierDirectScraper()
        # Licensed GDS / partner-API feeds (never scraped; no evasion tooling).
        self.partner_scrapers = [AmadeusScraper(), SabreScraper()]

    def collect_corridor_all_sources(
        self,
        route_code: str = "DEL-BOM",
        advance_days: int = 14,
        search_date: Optional[datetime.date] = None,
        db: Optional[Session] = None,
    ) -> Dict[str, Any]:
        """
        Executes end-to-end collection across all carriers and OTAs for a corridor and horizon.
        """
        if search_date is None:
            search_date = datetime.date.today()

        travel_date = search_date + datetime.timedelta(days=advance_days)
        parts = route_code.upper().split("-")
        origin, dest = parts[0], parts[1]

        all_quotes: List[Dict[str, Any]] = []
        carrier_quotes: List[Dict[str, Any]] = []
        ota_quotes_by_source: Dict[str, List[Dict[str, Any]]] = {}

        # 1. Scrape Direct Carriers (IndiGo, Air India, SpiceJet, Akasa Air)
        logger.info(f"Collecting direct carrier quotes for {route_code} (T+{advance_days})...")
        for carrier_code in ["6E", "AI", "SG", "QP"]:
            try:
                c_res = self.carrier_scraper.scrape_carrier_corridor(
                    carrier_code=carrier_code,
                    origin_airport=origin,
                    destination_airport=dest,
                    advance_days=advance_days,
                    search_date=search_date,
                    db=db,
                )
                # Attach source metadata only; never fabricate fares or schedules here.
                for q in c_res:
                    c_name = q.get("carrier_name", carrier_code)
                    q["source_id"] = 5
                    q["source_name"] = q.get("source_name", f"Carrier Direct ({c_name})")
                    q["source_domain"] = q.get(
                        "source_domain", f"{carrier_code.lower()}.airline.direct"
                    )
                    q["extraction_method"] = q.get(
                        "extraction_method",
                        "CALIBRATED_MODEL"
                        if q.get("feed_type") == "CALIBRATED_BASELINE"
                        else "DOM_BROWSER",
                    )

                carrier_quotes.extend(c_res)
                all_quotes.extend(c_res)
            except Exception as e:
                logger.error(f"Carrier scrape failed for {carrier_code}: {e}")

        # NOTE: No common-schedule or fare-decomposition fabrication is injected here.
        # Cross-flight comparability relies on real flight-number overlap across platforms.

        # 2. Scrape every OTA currently approved+enabled in the source
        # registry (PRD §4.4/§12 -- compliance gate, not a hard-coded list).
        for ota in get_approved_ota_scrapers(db) if db else []:
            logger.info(f"Collecting from {ota.source_name} for {route_code}...")
            try:
                o_res = ota.scrape_corridor(
                    origin_airport=origin,
                    destination_airport=dest,
                    travel_date=travel_date,
                    advance_days=advance_days,
                    db=db,
                )
                ota_quotes_by_source[ota.source_name] = o_res
                all_quotes.extend(o_res)
            except Exception as e:
                logger.error(f"OTA scrape failed for {ota.source_name}: {e}")
                ota_quotes_by_source[ota.source_name] = []

        # 3. Licensed GDS / partner-API feeds (Amadeus, Sabre). No evasion
        # tooling involved -- these are ToS-compliant partner APIs (see
        # services/collectors/ota/amadeus_scraper.py and
        # services/collectors/ota/sabre_scraper.py). Without credentials the
        # adapters degrade to the tagged calibrated fallback, which stays
        # marked synthetic downstream (extraction_method=CALIBRATED_MODEL).
        partner_quotes: List[Dict[str, Any]] = []
        partner_quotes_by_source: Dict[str, List[Dict[str, Any]]] = {}
        for partner in self.partner_scrapers:
            logger.info(f"Collecting from {partner.source_name} for {route_code}...")
            try:
                p_res = partner.scrape_corridor(
                    origin_airport=origin,
                    destination_airport=dest,
                    travel_date=travel_date,
                    advance_days=advance_days,
                    db=db,
                )
                partner_quotes_by_source[partner.source_name] = p_res
                partner_quotes.extend(p_res)
                all_quotes.extend(p_res)
            except Exception as e:
                logger.error(f"Partner API scrape failed for {partner.source_name}: {e}")
                partner_quotes_by_source[partner.source_name] = []

        # A site that cannot be read falls back to formula prices. Those are for
        # demos (SCRAPE_MODE calibrated or hybrid); in live mode they would pass
        # for what the site charges.
        if settings.SCRAPE_MODE == "live":
            carrier_quotes = observed_only(carrier_quotes)
            partner_quotes = observed_only(partner_quotes)
            all_quotes = observed_only(all_quotes)
            ota_quotes_by_source = {k: observed_only(v) for k, v in ota_quotes_by_source.items()}
            partner_quotes_by_source = {
                k: observed_only(v) for k, v in partner_quotes_by_source.items()
            }

        return {
            "route_code": route_code,
            "origin": origin,
            "destination": dest,
            "search_date": search_date.isoformat(),
            "travel_date": travel_date.isoformat(),
            "advance_days": advance_days,
            "total_quotes_collected": len(all_quotes),
            "carrier_quotes_count": len(carrier_quotes),
            "carrier_quotes": carrier_quotes,
            "ota_quotes_by_source": ota_quotes_by_source,
            "partner_quotes_count": len(partner_quotes),
            "partner_quotes_by_source": partner_quotes_by_source,
            "partner_quotes": partner_quotes,
            "all_quotes": all_quotes,
        }
