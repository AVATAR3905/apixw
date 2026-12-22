"""Unit and API tests for MarketBriefingService and /analytics/market-briefing endpoint."""

from fastapi.testclient import TestClient

from apps.api.main import app
from database.session import SessionLocal
from packages.statistics.market_briefing import MarketBriefingService

client = TestClient(app)


def test_market_briefing_service():
    """Verifies that MarketBriefingService generates dynamic, data-driven synthesis."""
    db = SessionLocal()
    try:
        data = MarketBriefingService.get_market_briefing(db, horizon_days=15)

        # 1. Headline
        assert "headline" in data
        assert data["headline"]["index_value"] > 0
        assert data["headline"]["anchor_horizon"] == "T+15"

        # 2. Carrier Power
        assert "carrier_power" in data
        assert data["carrier_power"]["inflation_leader"] in (
            "Air India",
            "IndiGo",
            "SpiceJet",
            "Akasa Air",
        )
        assert data["carrier_power"]["value_leader"] in (
            "Air India",
            "IndiGo",
            "SpiceJet",
            "Akasa Air",
        )
        # Only fares from the last 7 days count, so an old test database has none.
        min_fare = data["carrier_power"]["value_leader_min_fare"]
        assert min_fare is None or min_fare > 1000.0
        assert data["carrier_power"]["carrier_spread_pts"] >= 0.0

        # 3. Volatility
        assert "volatility" in data
        assert data["volatility"]["average_network_spread_pct"] > 0.0
        assert data["volatility"]["monitored_corridors_count"] == 10
        assert len(data["volatility"]["top_surge_corridors"]) > 0

        # 4. Lead-Time Elasticity
        assert "lead_time" in data
        assert data["lead_time"]["surge_multiplier"] > 0
        assert data["lead_time"]["t30_savings_pct"] is not None  # negative before a festival

        # 5. Dynamic Narrative
        assert "narrative" in data
        assert len(data["narrative"]["retail_context"]) > 20
        assert len(data["narrative"]["carrier_summary"]) > 20
        assert len(data["narrative"]["elasticity_summary"]) > 20
        assert len(data["narrative"]["microstructure"]) > 20
        assert len(data["narrative"]["monetary_policy"]) > 20

    finally:
        db.close()


def test_market_briefing_api_endpoint():
    """Verifies that /analytics/market-briefing returns 200 with structured JSON."""
    res = client.get("/api/v1/analytics/market-briefing?horizon=15&series=BASE_FARE")
    assert res.status_code == 200
    payload = res.json()

    assert payload["headline"]["anchor_horizon"] == "T+15"
    assert payload["carrier_power"]["carrier_spread_pts"] >= 0.0
    assert len(payload["volatility"]["top_surge_corridors"]) >= 1
    assert payload["lead_time"]["surge_multiplier"] > 0
    assert "retail_context" in payload["narrative"]


def test_briefing_has_no_figures_when_there_is_no_data():
    """An empty database must not produce numbers, whichever they are."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from packages.schemas.models import Base

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as empty:
        data = MarketBriefingService.get_market_briefing(empty)

    figures = {**data["headline"], **data["carrier_power"], **data["lead_time"]}
    labels = {"anchor_horizon", "route_code"}
    assert {k: v for k, v in figures.items() if v and k not in labels} == {}
    assert data["volatility"]["average_network_spread_pct"] is None
    for name in ("retail_context", "carrier_summary", "elasticity_summary", "microstructure"):
        assert data["narrative"][name] == "Not enough collected data yet."


def test_briefing_uses_the_real_lead_time_curve():
    from apps.api.routers.api_v1 import get_lead_time_analytics

    db = SessionLocal()
    try:
        curve = {
            p["advance_days"]: p["price"]
            for p in get_lead_time_analytics(route_code="DEL-BOM", db=db)["lead_time_curve"]
        }
        lead_time = MarketBriefingService.get_market_briefing(db)["lead_time"]
        assert curve[1] and lead_time["t1_price"] == round(curve[1], 0)
        assert lead_time["t30_price"] == round(curve[30], 0)
    finally:
        db.close()
