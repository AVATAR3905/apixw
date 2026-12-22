"""Database engine and session management with PostgreSQL primary and SQLite fallback."""

import logging
import time
from importlib.util import find_spec

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from packages.schemas.models import Base
from packages.shared.config import settings

logger = logging.getLogger(__name__)


def normalized_url(url: str) -> str:
    """Accept the address as database hosts hand it out.

    SQLAlchemy does not know "postgres://", and reads "postgresql://" as a request
    for psycopg2, while the deployed API and the collector install psycopg 3.
    """
    scheme, separator, rest = url.partition("://")
    if separator and scheme in ("postgres", "postgresql"):
        driver = "+psycopg" if find_spec("psycopg") else ""
        return f"postgresql{driver}://{rest}"
    return url


def is_remote_database(url: str) -> bool:
    """True for a database on another machine, i.e. a real one and not a local setup."""
    try:
        return (make_url(url).host or "localhost") not in ("localhost", "127.0.0.1", "::1")
    except Exception:
        return False


db_url = normalized_url(settings.DATABASE_URL)

# Connect to database with resilient fallback
try:
    engine = create_engine(
        db_url,
        pool_pre_ping=True,
        pool_recycle=3600,
        echo=False,
        connect_args={"connect_timeout": 10} if db_url.startswith("postgresql") else {},
    )
    # Test connection
    with engine.connect() as conn:
        logger.info("Successfully connected to primary PostgreSQL database.")
except Exception as e:
    # Never log db_url or the driver's message: they carry credentials and host.
    if is_remote_database(db_url):
        # Keep the real engine. Swapping in an empty local file would leave this
        # process broken after the database is back; like this it recovers.
        logger.warning("Database not reachable at start-up (%s); will keep trying.", type(e).__name__)
    else:
        logger.warning(
            f"Could not connect to PostgreSQL ({type(e).__name__}). "
            "Falling back to local SQLite engine for development."
        )
        fallback_url = "sqlite:///./airfare_observatory.db"
        engine = create_engine(fallback_url, connect_args={"check_same_thread": False}, echo=False)
        logger.info(f"Initialized fallback SQLite engine at {fallback_url}.")

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _existing_columns(connection, table: str) -> set:
    """Return the set of column names that already exist on a table."""
    dialect = connection.dialect.name
    if dialect == "postgresql":
        rows = connection.execute(
            text("SELECT column_name FROM information_schema.columns WHERE table_name = :tbl"),
            {"tbl": table},
        )
    else:
        rows = connection.execute(text(f"PRAGMA table_info({table})"))
        return {str(r[1]) for r in rows}
    return {str(r[0]) for r in rows}


# Additive-only schema migrations (no destructive operations).
# Keeps existing databases compatible when new columns are introduced.
SCHEMA_ADDITIONS = {
    "sources": {
        "access_mode": "ALTER TABLE sources ADD COLUMN access_mode VARCHAR(20) DEFAULT 'PUBLIC'"
    },
    "fare_observations": {
        "extraction_method": (
            "ALTER TABLE fare_observations ADD COLUMN extraction_method VARCHAR(40) "
            "DEFAULT 'NETWORK'"
        )
    },
    "index_values": {
        "standard_error": "ALTER TABLE index_values ADD COLUMN standard_error FLOAT",
        "index_ci_lower": "ALTER TABLE index_values ADD COLUMN index_ci_lower FLOAT",
        "index_ci_upper": "ALTER TABLE index_values ADD COLUMN index_ci_upper FLOAT",
        "bootstrap_replications": (
            "ALTER TABLE index_values ADD COLUMN bootstrap_replications INTEGER"
        ),
        "variance_method": (
            "ALTER TABLE index_values ADD COLUMN variance_method VARCHAR(40)"
        ),
    },
}


def ensure_schema():
    """Add missing columns to already-created tables (lightweight migration)."""
    with engine.connect() as conn:
        for table, columns in SCHEMA_ADDITIONS.items():
            existing = _existing_columns(conn, table)
            for col_name, ddl in columns.items():
                if col_name in existing:
                    continue
                try:
                    conn.execute(text(ddl))
                    conn.commit()
                    logger.info("Added missing column %s.%s via ensure_schema.", table, col_name)
                except Exception as e:  # pragma: no cover - defensive
                    conn.rollback()
                    logger.warning("Could not add column %s.%s (%s).", table, col_name, e)


def wait_for_database(attempts: int = 5, delay: float = 15.0) -> str | None:
    """Wait until the database answers. Returns None, or the kind of error if it never did."""
    problem = None
    for attempt in range(attempts):
        if attempt:
            time.sleep(delay)
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return None
        except Exception as e:
            problem = type(e).__name__
            logger.warning("Database not reachable, attempt %d of %d (%s)", attempt + 1, attempts, problem)
    return problem


def init_db():
    """Create all database tables from SQLAlchemy declarative metadata."""
    Base.metadata.create_all(bind=engine)
    ensure_schema()


def get_db():
    """FastAPI Dependency providing a transactional database session."""
    db: Session = SessionLocal()
    try:
        yield db
    finally:
        db.close()
