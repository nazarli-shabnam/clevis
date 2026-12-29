"""Runtime config backed by the app_config table, cached in memory for 60s.

The cache is a module-level dict to avoid circular imports; a TTL race costs at most one extra DB read.
"""

import logging
import re
import time

from sqlalchemy import text

logger = logging.getLogger(__name__)

_ACCEPTED_KEYS = {
    "worker_poll_seconds",
    "registration_enabled",
    "allowed_registration_domains",
    "gap_heal_poll_seconds",
    "gap_heal_stale_hours",
    "membership_reconcile_poll_seconds",
    "membership_reconcile_stale_hours",
    "pr_nudge_stale_days",
    "pr_nudge_mode",
    "digest_poll_seconds",
    "digest_cadence",
    "digest_weekday",
    "digest_hour",
    "digest_timezone",
    "webhook_requeue_poll_seconds",
    "dependabot_sla_critical_days",
    "dependabot_sla_high_days",
    "code_scanning_sla_critical_days",
    "code_scanning_sla_high_days",
    "score_hygiene_checks",
    "scheduled_scan_cadence",
    "scheduled_scan_poll_seconds",
    "pr_nudge_cadence",
    "dependabot_triage_cadence",
    "stale_cache_clear_cadence",
    "automation_poll_seconds",
    "retention_webhook_deliveries_days",
    "retention_jobs_days",
    "retention_repo_events_days",
    "invitation_lifetime_days",
    "stale_scan_days",
}
_TTL = 60.0
_cache: dict[str, tuple[str, float]] = {}


def get_config(key: str, default: str = "") -> str:
    """Return the value for *key* from app_config, falling back to *default*."""
    now = time.monotonic()
    if key in _cache:
        val, ts = _cache[key]
        if now - ts < _TTL:
            return val

    # Import here to avoid circular dependency (db imports config)
    from src.core.db import SessionLocal  # noqa: PLC0415

    try:
        with SessionLocal() as db:
            row = db.execute(
                text("SELECT value FROM app_config WHERE key = :key"), {"key": key}
            ).fetchone()
        val = row[0] if row else default
    except Exception:
        # On a DB error (blip or missing SELECT grant) serve the last-known-good value rather than
        # flip a security setting like registration_enabled to its default. Don't refresh its timestamp.
        if key in _cache:
            logger.error("app_config read failed for key %r, serving last-known-good cached value", key)
            return _cache[key][0]
        logger.error("app_config read failed for key %r and no cached value exists, using default", key)
        return default

    _cache[key] = (val, now)
    return val


def registration_enabled(db) -> bool:
    """Whether self-signup is allowed, read straight from app_config in the caller's transaction.

    Unlike get_config this skips the per-process cache (a toggle made on another replica would
    otherwise take up to _TTL to apply) and a failed read raises instead of falling back to the
    permissive default, so signup fails closed. A missing row means the code default: enabled."""
    value = db.execute(text("SELECT value FROM app_config WHERE key = 'registration_enabled'")).scalar()
    return value is None or value == "true"


_DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")


def normalize_domains(raw: str) -> str:
    """Canonical form of the allowed-domains setting: lowercase, de-duplicated, comma-separated. Accepts commas,
    whitespace or newlines between entries and a leading '@'. Raises ValueError naming the first bad entry."""
    domains: list[str] = []
    for part in re.split(r"[,\s]+", raw.strip().lower()):
        domain = part.removeprefix("@")
        if not domain:
            continue
        if not _DOMAIN_RE.match(domain):
            raise ValueError(f"{part!r} is not a valid domain")
        if domain not in domains:
            domains.append(domain)
    return ",".join(domains)


def _allowed_registration_domains(db) -> set[str]:
    value = db.execute(text("SELECT value FROM app_config WHERE key = 'allowed_registration_domains'")).scalar()
    return {d for d in (value or "").lower().split(",") if d}


def registration_domains_restricted(db) -> bool:
    """Whether an allowed_registration_domains list is set (self-signup is limited to those domains)."""
    return bool(_allowed_registration_domains(db))


def email_domain_allowed(db, email: str) -> bool:
    """Whether `email` may self-register under the allowed_registration_domains list. Unset or empty keeps
    today's behaviour (anyone). The match is exact on the part after the last '@' (a subdomain must be listed
    itself). Read straight from app_config like registration_enabled, and a failed read raises, so it fails closed."""
    allowed = _allowed_registration_domains(db)
    return not allowed or email.rpartition("@")[2].lower() in allowed


def read_all() -> dict[str, str]:
    """Return all app_config rows as a plain dict (no caching)."""
    from src.core.db import SessionLocal  # noqa: PLC0415

    with SessionLocal() as db:
        rows = db.execute(text("SELECT key, value FROM app_config")).fetchall()
    return {r[0]: r[1] for r in rows}


_UPSERT_SQL = text(
    "INSERT INTO app_config (key, value, updated_at) VALUES (:key, :value, NOW()) "
    "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()"
)


def set_config(key: str, value: str, db=None) -> None:
    """Upsert *key* → *value* (re-creating a missing row) and invalidate its cache entry.

    With *db*, the write joins the caller's transaction and is NOT committed here: the caller
    commits (e.g. together with its audit row) and then calls :func:`invalidate`."""
    if key not in _ACCEPTED_KEYS:
        raise ValueError(f"Unknown config key: {key!r}")

    if db is not None:
        db.execute(_UPSERT_SQL, {"key": key, "value": value})
        return

    from src.core.db import SessionLocal  # noqa: PLC0415

    with SessionLocal() as own_db:
        own_db.execute(_UPSERT_SQL, {"key": key, "value": value})
        own_db.commit()

    invalidate(key)


def invalidate(key: str) -> None:
    _cache.pop(key, None)
