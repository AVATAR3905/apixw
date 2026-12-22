"""The live site and the collector must survive a badly pasted secret and a database outage."""

import os
import subprocess
import sys

import pytest

from database.session import is_remote_database, normalized_url
from packages.shared.config import Settings


@pytest.mark.parametrize("pasted", ["abc123", " abc123\n", '"abc123"', "'abc123'\r\n"])
def test_a_pasted_key_is_cleaned(pasted):
    assert Settings(SERPAPI_KEY=pasted, _env_file=None).SERPAPI_KEY == "abc123"


@pytest.mark.parametrize("scheme", ["postgres", "postgresql", "postgresql+psycopg"])
def test_database_address_works_as_the_host_shows_it(scheme):
    # The deployed API installs psycopg 3 only; SQLAlchemy's default is psycopg2.
    assert normalized_url(f"{scheme}://u:p@db.example/x") == "postgresql+psycopg://u:p@db.example/x"


@pytest.mark.parametrize(
    ("url", "remote"),
    [
        ("postgresql://u:p@ep-1.neon.tech/x", True),
        ("postgresql://u:p@localhost:5432/x", False),
        ("sqlite:///./x.db", False),
        ("not an address", False),
        ("", False),
    ],
)
def test_only_a_database_on_another_machine_is_remote(url, remote):
    assert is_remote_database(url) is remote


OUTAGE = """
import database.session as session
assert session.engine.url.get_backend_name() == "postgresql", "replaced by a local file"
assert session.wait_for_database(attempts=2, delay=0) is not None

from fastapi.testclient import TestClient
from apps.api.main import app

with TestClient(app, raise_server_exceptions=False) as client:
    assert client.get("/health").status_code == 200
    answer = client.get("/api/v1/index")
    assert answer.status_code == 503, answer.text
    assert answer.headers["retry-after"] == "60"
    assert "db.invalid" not in answer.text and "hunter2" not in answer.text
"""


def test_api_answers_503_while_the_database_is_down_and_keeps_the_real_engine(tmp_path):
    result = subprocess.run(
        [sys.executable, "-c", OUTAGE],
        env={**os.environ, "DATABASE_URL": "postgresql://u:hunter2@db.invalid/x"},
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert "hunter2" not in result.stdout + result.stderr
    assert "db.invalid" not in result.stdout
