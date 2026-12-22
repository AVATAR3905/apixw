"""Official domestic airfare CPI from MoSPI's open data API (no key needed).

Item 294 "Airfare" (07.3.3.1.2.01, "Passenger transport by air, domestic"),
All India, Combined, base 2024=100. MoSPI adds a month around the 12th of the
next one and can revise recent months, so every refresh re-reads the series.
"""

import datetime
import logging
from typing import Any, Dict, List

import requests
from sqlalchemy.orm import Session

from packages.schemas.models import BenchmarkValue
from packages.statistics.benchmark_matcher import AIRFARE_CPI, load_reference_csv

logger = logging.getLogger(__name__)

API_URL = "https://api.mospi.gov.in/api/cpi/getCPIData"
QUERY = {
    "base_year": "2024",
    "series": "Current",
    "item_code": "294",
    "state_code": "1",  # All India
    "sector_code": "3",  # Combined (rural + urban)
    "limit": "100",  # the API rejects large pages
    "Format": "JSON",
}


class MospiDataError(Exception):
    """MoSPI answered, but not with the airfare series this project expects."""


def fetch_airfare_cpi(timeout: float = 30.0) -> List[Dict[str, Any]]:
    """Return [{"period": "YYYY-MM", "index_value": float}], oldest first."""
    rows: List[Dict[str, Any]] = []
    page = pages = 1
    while page <= pages:
        response = requests.get(API_URL, params={**QUERY, "page": page}, timeout=timeout)
        response.raise_for_status()
        payload = response.json()
        rows += payload.get("data") or []
        pages = min(int((payload.get("meta_data") or {}).get("totalPages") or 1), 10)
        page += 1

    series: Dict[str, float] = {}
    for row in rows:
        # Checked rather than trusted: a silently renumbered item code would
        # otherwise compare airfares with the price of something else.
        expected = (row.get("item"), row.get("sector"), row.get("state"), row.get("base_year"))
        if expected != ("Airfare", "Combined", "All India", "2024"):
            raise MospiDataError(f"unexpected row {expected}")
        # A month can be listed before its value is; it is picked up once it has one.
        if str(row.get("index") or "").strip().upper() in ("", "-", "NA", "N/A", "NULL"):
            continue
        month = datetime.datetime.strptime(f"{row['month']} {row['year']}", "%B %Y")
        value = float(row["index"])
        if not 10 < value < 1000:
            raise MospiDataError(f"implausible index {value} for {month:%Y-%m}")
        series[f"{month:%Y-%m}"] = value
    if not series:
        raise MospiDataError("no airfare rows returned")
    return [{"period": p, "index_value": v} for p, v in sorted(series.items())]


def store_airfare_cpi(db: Session, rows: List[Dict[str, Any]]) -> Dict[str, int]:
    """Insert new months and update revised ones. Existing months are never dropped."""
    stored = {
        r.period: r
        for r in db.query(BenchmarkValue).filter(BenchmarkValue.indicator == AIRFARE_CPI).all()
    }
    added = revised = 0
    for row in rows:
        current = stored.get(row["period"])
        if current is None:
            db.add(
                BenchmarkValue(
                    indicator=AIRFARE_CPI,
                    period=row["period"],
                    value=row["index_value"],
                    base_year="2024",
                    source="MoSPI eSankhyiki API",
                    source_version="CPI item 07.3.3.1.2.01",
                )
            )
            added += 1
        elif current.value != row["index_value"]:
            current.value = row["index_value"]
            revised += 1
    db.commit()
    return {"months": len(rows), "added": added, "revised": revised}


def refresh_airfare_cpi(db: Session) -> Dict[str, Any]:
    """Update the stored series; on failure keep what is stored, or start from the CSV.

    Never raises: the benchmark must not be able to stop a fare collection.
    """
    try:
        try:
            rows, origin = fetch_airfare_cpi(), "MoSPI API"
        except Exception as e:
            logger.warning("MoSPI API unavailable (%s); using data/reference instead", e)
            if db.query(BenchmarkValue).filter(BenchmarkValue.indicator == AIRFARE_CPI).first():
                return {"source": "unchanged", "error": str(e)}
            rows, origin = load_reference_csv(), "data/reference CSV"
        return {"source": origin, "latest": rows[-1]["period"], **store_airfare_cpi(db, rows)}
    except Exception as e:
        db.rollback()
        logger.warning("Could not update the official airfare CPI: %s", e)
        return {"source": "failed", "error": str(e)}
