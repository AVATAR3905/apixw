"""Check which fare sources return real data from this machine.

Whether a source answers depends on where the request comes from, so run this on
the machine that will do the collecting. Nothing is written to the database.

    python scripts/probe_sources.py [ORIGIN DEST DAYS_AHEAD]

Without a route it asks for two, one of them not from Delhi: the search forms of
some sites start with Delhi filled in.
"""

import datetime
import logging
import os
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from services.collectors.carrier_direct_scraper import CarrierDirectScraper  # noqa: E402
from services.collectors.ota.ixigo_scraper import IxigoScraper  # noqa: E402
from services.collectors.real_fare_normalizer import is_modelled_quote  # noqa: E402
from services.collectors.real_flight_connector import RealFlightRPCConnector  # noqa: E402
from services.reference.mospi_cpi import fetch_airfare_cpi  # noqa: E402


def probe_route(origin: str, dest: str, days: int) -> int:
    """Print what each source returns, and count those that return real fares."""
    travel_date = datetime.date.today() + datetime.timedelta(days=days)
    probes = {
        "Google Flights": lambda: RealFlightRPCConnector().search_corridor_horizon(
            origin, dest, days
        ),
        "Akasa direct": lambda: CarrierDirectScraper().scrape_carrier_corridor(
            "QP", origin, dest, days
        ),
        "SpiceJet direct": lambda: CarrierDirectScraper().scrape_carrier_corridor(
            "SG", origin, dest, days
        ),
        "Ixigo": lambda: IxigoScraper()._execute_scrape(origin, dest, travel_date, days),
    }
    working = 0
    print(f"\nProbing {origin}-{dest}, {days} days ahead\n")
    for name, probe in probes.items():
        started = time.time()
        try:
            real = [q for q in probe() if not is_modelled_quote(q)]
            detail = f"{len(real)} real fares"
            if real:
                working += 1
                detail += f", cheapest INR {min(q['total_fare'] for q in real):,.0f}"
        except Exception as e:
            detail = f"FAILED: {e}"
        print(f"  {name:<16} {time.time() - started:5.1f}s  {detail}", flush=True)
    return working


def main() -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    args = sys.argv[1:]
    routes = [(args[0].upper(), args[1].upper(), int(args[2]))] if args else [
        ("DEL", "BOM", 15), ("BOM", "BLR", 15),
    ]
    working = sum(probe_route(*route) for route in routes)
    try:
        latest = fetch_airfare_cpi()[-1]
        print(f"  {'MoSPI airfare CPI':<16} latest {latest['period']}: {latest['index_value']}")
    except Exception as e:
        print(f"  {'MoSPI airfare CPI':<16} FAILED: {e}")
    return 0 if working else 1


if __name__ == "__main__":
    sys.exit(main())
