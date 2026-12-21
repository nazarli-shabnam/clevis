"""Whether the restricted `clevis_api` database role can read every table the API's models map.

Migrations only grant to `clevis_api` when the role already exists. An operator who creates it later (setting
`API_DB_PASSWORD` on an existing deployment) gets whatever `docker/provision-api-role-existing-deployment.sh`
lists, a hand-kept copy, so a table added by a later migration can be missing and the API fails with a late,
confusing "permission denied". Checking SELECT on every mapped table at startup turns that into one clear error.
Only this role is checked: any other role (the superuser of the default deployment) is not restricted.
"""

import logging

from sqlalchemy import text
from sqlalchemy.engine import Engine

from src.core.db import Base

logger = logging.getLogger(__name__)

API_ROLE = "clevis_api"

_QUERY = text(
    "SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename = ANY(:names) "
    "AND NOT has_table_privilege(current_user, format('%I.%I', schemaname, tablename), 'SELECT') "
    "ORDER BY tablename"
)

ERROR = (
    "The database role 'clevis_api' cannot read these tables, so requests that touch them will fail with "
    "'permission denied': %s. Re-run docker/provision-api-role-existing-deployment.sh against the database "
    "(see 'Enabling Row-Level Security enforcement' in docs/self-hosting.md)."
)


def missing_select_grants(engine: Engine) -> list[str] | None:
    """Mapped tables `clevis_api` cannot SELECT from; [] for any other role; None if it could not be determined."""
    try:
        with engine.connect() as conn:
            if conn.execute(text("SELECT current_user")).scalar() != API_ROLE:
                return []
            return list(conn.execute(_QUERY, {"names": list(Base.metadata.tables)}).scalars())
    except Exception:
        logger.warning("could not check the database role's table grants", exc_info=True)
        return None


def warn_if_grants_missing(engine: Engine) -> bool:
    """Log one error naming the missing grants. Best effort: never raises, never blocks startup.
    Returns True when the error was logged."""
    missing = missing_select_grants(engine)
    if not missing:
        return False
    logger.error(ERROR, ", ".join(missing))
    return True
