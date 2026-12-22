"""Who may start work that changes the stored data."""

import secrets
from typing import Optional

from fastapi import Header, HTTPException

from database.session import db_url, is_remote_database
from packages.shared.config import settings


def require_write_access(x_api_key: Optional[str] = Header(None)) -> None:
    """Allow it on a local database, or with one of ``API_KEYS``.

    On the public site anyone could otherwise start a collection there, which marks
    the unfinished jobs of the one running on GitHub as failed.
    """
    if not is_remote_database(db_url):
        return
    keys = [k.strip() for k in settings.API_KEYS.split(",") if k.strip()]
    if x_api_key and any(secrets.compare_digest(x_api_key.encode(), k.encode()) for k in keys):
        return
    raise HTTPException(
        status_code=403,
        detail="This endpoint changes stored data and needs a valid X-API-Key. "
        "Collection runs on a schedule and does not need it.",
    )
