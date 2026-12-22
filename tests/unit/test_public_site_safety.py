"""What strangers can do and see on the public site."""

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from apps.api import write_access
from apps.api.main import app
from apps.api.routers import ota_router
from packages.shared.config import settings
from packages.statistics.recent_fares import UNREAD_SITES
from services.collectors.carrier_direct_scraper import CarrierDirectScraper
from services.collectors.ota import multi_source_orchestrator
from services.collectors.ota.makemytrip_scraper import MakeMyTripScraper

client = TestClient(app)
WRITES = [
    "/api/v1/collection/run",
    "/api/v1/collection/trigger-cycle",
    "/api/v1/live/collect",
    "/api/v1/ota/source-pair-audit",
    "/api/v1/validation/compute-source-correlation",
    "/api/v1/analytics/run-anomaly-detection",
]


@pytest.fixture
def public_site(monkeypatch):
    monkeypatch.setattr(write_access, "db_url", "postgresql+psycopg://u:p@db.example/x")
    monkeypatch.setattr(settings, "API_KEYS", "first, second")


@pytest.mark.parametrize("path", WRITES)
@pytest.mark.parametrize("headers", [{}, {"X-API-Key": "guess"}, {"X-API-Key": ""}])
def test_strangers_cannot_start_work_that_changes_data(public_site, path, headers):
    assert client.post(path, headers=headers).status_code == 403


def test_a_valid_key_or_a_local_database_is_enough(public_site, monkeypatch):
    write_access.require_write_access("second")
    monkeypatch.setattr(settings, "API_KEYS", "")
    with pytest.raises(HTTPException):
        write_access.require_write_access("")
    monkeypatch.setattr(write_access, "db_url", "postgresql+psycopg://u:p@localhost/x")
    write_access.require_write_access(None)


def test_every_route_that_changes_data_is_covered():
    posts = {p for p, ops in client.get("/openapi.json").json()["paths"].items() if "post" in ops}
    # One is disabled and stores nothing, the other only asks the language model.
    assert posts - {"/ingest/dummy", "/api/v1/ai/query"} == set(WRITES)


def test_generated_prices_are_not_shown_as_scraped(monkeypatch):
    monkeypatch.setattr(settings, "SCRAPE_MODE", "live")
    monkeypatch.setattr(
        CarrierDirectScraper, "scrape_carrier_corridor",
        lambda self, **k: [{"feed_type": "CALIBRATED_BASELINE", "total_fare": 7390.25}],
    )
    monkeypatch.setattr(
        multi_source_orchestrator, "get_approved_ota_scrapers", lambda db: [MakeMyTripScraper()]
    )
    answer = client.get("/api/v1/ota/common-flights?route_code=DEL-BOM").json()
    assert (answer["total_quotes_scraped"], answer["common_flights"]) == (0, [])
    assert answer["note"] == ota_router.NO_QUOTES_NOTE


def test_sites_nobody_reads_are_not_reported_healthy():
    sources = {s["name"]: s for s in client.get("/api/v1/ota/sources-status").json()["sources"]}
    for name in UNREAD_SITES:
        assert (sources[name]["status"], sources[name]["real_fares_24h"]) == ("NO_COLLECTOR", 0)
