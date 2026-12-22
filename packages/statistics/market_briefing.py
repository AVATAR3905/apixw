"""Executive market briefing, built only from stored observations.

A figure that is not available is returned as None and its sentence is left
out. Nothing here may fall back to a typed-in number.
"""

import datetime
import logging
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from packages.schemas.models import Airline, FareObservation, IndexValue
from packages.shared.config import settings
from packages.shared.time_utils import utcnow
from packages.statistics.benchmark_matcher import (
    MIN_MONTHS_FOR_CORRELATION,
    BenchmarkMatcherService,
    next_month,
)
from packages.statistics.carrier_inflation import CarrierInflationService
from packages.statistics.recent_fares import observed_fare
from packages.statistics.volatility import VolatilityService

logger = logging.getLogger(__name__)

LEAD_TIME_ROUTE = "DEL-BOM"
NO_DATA = "Not enough collected data yet."


def _round(value: Any, digits: int = 2) -> Optional[float]:
    return round(float(value), digits) if value is not None else None


def _saving(near: Optional[float], far: Optional[float]) -> Optional[float]:
    return round((near - far) / near * 100, 1) if near and far else None


def _base_day() -> str:
    day = datetime.date.fromisoformat(settings.BASE_PERIOD)
    return f"{day.day} {day:%B %Y}"


class MarketBriefingService:
    """Summarises the headline, carriers, volatility and booking window in plain figures."""

    @classmethod
    def get_market_briefing(
        cls, db: Session, horizon_days: int = 15, series: str = "BASE_FARE"
    ) -> Dict[str, Any]:
        headline = cls._headline(db, horizon_days, series.upper())
        carriers = cls._carrier_power(db, horizon_days)
        volatility = cls._volatility(db, horizon_days)
        lead_time = cls._lead_time(db)
        return {
            "timestamp": datetime.datetime.now(datetime.UTC).isoformat(),
            "headline": headline,
            "carrier_power": carriers,
            "volatility": volatility,
            "lead_time": lead_time,
            "narrative": {
                "retail_context": cls._headline_text(headline),
                "carrier_summary": cls._carrier_text(carriers),
                "elasticity_summary": cls._lead_time_text(lead_time),
                "microstructure": cls._volatility_text(volatility),
                "monetary_policy": cls._official_cpi_text(db),
            },
        }

    @staticmethod
    def _headline(db: Session, horizon_days: int, series: str) -> Dict[str, Any]:
        row = (
            db.query(IndexValue)
            .filter(
                IndexValue.index_type == "HEADLINE_T15",
                IndexValue.index_series == series,
                IndexValue.series_type == "HEADLINE",
                IndexValue.route_id.is_(None),
            )
            .order_by(IndexValue.period_start.desc())
            .first()
        )
        value = _round(row.index_value) if row else None
        return {
            "index_value": value,
            "daily_change_pct": _round(row.daily_change_pct) if row else None,
            "weekly_change_pct": _round(row.weekly_change_pct) if row else None,
            "monthly_change_pct": _round(row.monthly_change_pct) if row else None,
            "vs_base_pct": _round(value - 100.0) if value is not None else None,
            "period_date": row.period_start.isoformat() if row else None,
            "anchor_horizon": f"T+{horizon_days}",
        }

    @staticmethod
    def _carrier_power(db: Session, horizon_days: int) -> Dict[str, Any]:
        data = CarrierInflationService.get_latest_carrier_inflation(db, horizon_days=horizon_days)
        # A carrier without routes carries a placeholder index of 100.
        ranked = [c for c in data["carriers"] if c["routes_covered"] > 0]
        ranked.sort(key=lambda c: c["index_value"], reverse=True)
        leader, value = (ranked[0], ranked[-1]) if ranked else ({}, {})
        min_fare = None
        if value:
            min_fare = (
                db.query(FareObservation.base_fare)
                .join(Airline, FareObservation.airline_id == Airline.id)
                .filter(
                    Airline.code == value["carrier_code"],
                    FareObservation.advance_purchase_days == horizon_days,
                    FareObservation.base_fare > 0,
                    observed_fare(),
                    FareObservation.search_timestamp >= utcnow() - datetime.timedelta(days=7),
                )
                .order_by(FareObservation.base_fare.asc())
                .limit(1)
                .scalar()
            )
        return {
            "inflation_leader": leader.get("carrier_name"),
            "inflation_leader_code": leader.get("carrier_code"),
            "inflation_leader_index": leader.get("index_value"),
            "inflation_leader_change_pct": leader.get("daily_change_pct"),
            "value_leader": value.get("carrier_name"),
            "value_leader_code": value.get("carrier_code"),
            "value_leader_index": value.get("index_value"),
            "value_leader_min_fare": _round(min_fare, 0),
            "carrier_spread_pts": _round(data["carrier_inflation_spread"], 1) if ranked else None,
            "carriers": [
                {
                    key: c[key]
                    for key in (
                        "carrier_code",
                        "carrier_name",
                        "index_value",
                        "daily_change_pct",
                        "routes_covered",
                    )
                }
                for c in ranked
            ],
        }

    @staticmethod
    def _volatility(db: Session, horizon_days: int) -> Dict[str, Any]:
        data = VolatilityService.get_network_volatility_summary(db, horizon_days=horizon_days)
        corridors: List[Dict[str, Any]] = data["corridors"]
        return {
            "average_network_spread_pct": (
                _round(data["average_network_spread_pct"], 1) if corridors else None
            ),
            "active_surge_corridors_count": data["active_surge_corridors_count"],
            "monitored_corridors_count": data["monitored_corridors_count"],
            "top_surge_corridors": [
                {
                    "route_code": c["route_code"],
                    "city_pair": f"{c['origin']} \u2192 {c['destination']}",
                    "origin": c["origin"],
                    "destination": c["destination"],
                    "corridor_type": c["corridor_type"],
                    "spread_pct": _round(c["spread_pct"], 1),
                    "min_price": _round(c["min_price"], 0),
                    "max_price": _round(c["max_price"], 0),
                    "median_price": _round(c["median_price"], 0),
                    "volatility_status": c["volatility_status"],
                }
                for c in corridors[:3]
            ],
        }

    @staticmethod
    def _lead_time(db: Session) -> Dict[str, Any]:
        from apps.api.routers.api_v1 import get_lead_time_analytics

        prices: Dict[int, Optional[float]] = {}
        try:
            data = get_lead_time_analytics(route_code=LEAD_TIME_ROUTE, db=db)
            prices = {p["advance_days"]: _round(p["price"], 0) for p in data["lead_time_curve"]}
        except Exception as e:
            logger.warning("Lead-time figures unavailable for the briefing: %s", e)
        t1, t30, t45 = prices.get(1), prices.get(30), prices.get(45)
        return {
            "route_code": LEAD_TIME_ROUTE,
            "surge_multiplier": round(t1 / t45, 2) if t1 and t45 else None,
            **{f"t{days}_price": prices.get(days) for days in (1, 7, 15, 30, 45)},
            "t30_savings_pct": _saving(t1, t30),
            "t45_savings_pct": _saving(t1, t45),
        }

    @staticmethod
    def _headline_text(h: Dict[str, Any]) -> str:
        if h["index_value"] is None:
            return NO_DATA
        side = "above" if h["vs_base_pct"] >= 0 else "below"
        text = (
            f"On {h['period_date']} the national index was {h['index_value']}, "
            f"{abs(h['vs_base_pct'])}% {side} its base of {_base_day()}."
        )
        if h["daily_change_pct"] is not None:
            text += f" It moved {h['daily_change_pct']:+.2f}% from the day before."
        return text

    @staticmethod
    def _carrier_text(c: Dict[str, Any]) -> str:
        if not c["inflation_leader"] or c["inflation_leader"] == c["value_leader"]:
            return NO_DATA
        fare = c["value_leader_min_fare"]
        lowest = f" (from \u20b9{int(fare):,} in the last 7 days)" if fare else ""
        return (
            f"Compared with each airline's own fares on {_base_day()} (= 100), "
            f"{c['inflation_leader']} is highest at {c['inflation_leader_index']:.1f} and "
            f"{c['value_leader']} lowest at {c['value_leader_index']:.1f}{lowest}."
        )

    @staticmethod
    def _lead_time_text(lt: Dict[str, Any]) -> str:
        saving = lt["t30_savings_pct"]
        if saving is None:
            return NO_DATA
        return (
            f"On {lt['route_code']}, the median fare is \u20b9{int(lt['t30_price']):,} when booked 30 "
            f"days ahead and \u20b9{int(lt['t1_price']):,} the day before: booking early costs "
            f"{abs(saving):.0f}% {'less' if saving >= 0 else 'more'}."
        )

    @staticmethod
    def _volatility_text(v: Dict[str, Any]) -> str:
        if v["average_network_spread_pct"] is None:
            return NO_DATA
        return (
            f"{v['active_surge_corridors_count']} of {v['monitored_corridors_count']} routes show high "
            f"price spread within the day; the highest fare averages "
            f"{v['average_network_spread_pct']}% above the lowest."
        )

    @staticmethod
    def _official_cpi_text(db: Session) -> str:
        """What MoSPI's own airfare index says, and how far a comparison can go."""
        official = {r["period"]: r["index_value"] for r in BenchmarkMatcherService.get_benchmark_series(db)}
        if not official:
            return NO_DATA
        latest = max(official)
        text = f"MoSPI's official domestic airfare index was {official[latest]:.2f} in {latest}"
        year_ago = official.get(next_month(latest, -12))
        if year_ago:
            change = (official[latest] / year_ago - 1.0) * 100.0
            text += f", {abs(change):.1f}% {'higher' if change >= 0 else 'lower'} than a year earlier"
        card = BenchmarkMatcherService.scorecard(db)
        r = card["metrics"]["pearson_correlation_r"]
        if r is not None:
            return (
                f"{text}. Monthly changes in this index and the official one have a correlation "
                f"of {r:.2f} over {card['complete_periods_count']} months."
            )
        return (
            f"{text}. This index shares {card['complete_periods_count']} complete months with it; "
            f"a correlation is reported from {MIN_MONTHS_FOR_CORRELATION}."
        )
