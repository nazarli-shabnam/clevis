import os

from sqlalchemy import create_engine, text

from src.core.config import settings


def purge_audit_logs(where: str, params: dict) -> None:
    """Delete committed audit rows during a test's cleanup. The API role cannot (0122), so this connects as the
    owner: TEST_OWNER_DATABASE_URL where DATABASE_URL is the API role, else DATABASE_URL itself."""
    engine = create_engine(os.environ.get("TEST_OWNER_DATABASE_URL") or settings.database_url.get_secret_value())
    try:
        with engine.begin() as conn:
            conn.execute(text(f"DELETE FROM audit_logs WHERE {where}"), params)
    finally:
        engine.dispose()
