"""
Instance configuration router — /config

GET  /config          Returns all app_config key/value pairs (owner only)
PUT  /config/{key}    Updates a config value (owner only)
"""

import logging
from zoneinfo import available_timezones

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from src.core.app_config import _ACCEPTED_KEYS, invalidate, normalize_domains, read_all, set_config
from src.core.auth import UserOut, require_workspace_admin
from src.core.db import get_db
from src.repositories import audit_repo, tenant_repo

logger = logging.getLogger(__name__)
router = APIRouter()

_INT_KEYS = {
    "worker_poll_seconds",
    "gap_heal_poll_seconds",
    "gap_heal_stale_hours",
    "membership_reconcile_poll_seconds",
    "membership_reconcile_stale_hours",
    "pr_nudge_stale_days",
    "digest_poll_seconds",
    "webhook_requeue_poll_seconds",
    "dependabot_sla_critical_days",
    "dependabot_sla_high_days",
    "code_scanning_sla_critical_days",
    "code_scanning_sla_high_days",
    "scheduled_scan_poll_seconds",
    "automation_poll_seconds",
    "retention_webhook_deliveries_days",
    "retention_jobs_days",
    "retention_repo_events_days",
    "invitation_lifetime_days",
    "stale_scan_days",
}
# Retention windows in days: 0 switches that purge off, and nothing is kept longer than ten years.
_RETENTION_KEYS = {"retention_webhook_deliveries_days", "retention_jobs_days", "retention_repo_events_days"}
# Day and hour settings end up in `timedelta` arithmetic against `now`, which raises OverflowError for a huge
# value, so nothing is accepted beyond ten years.
_MAX_DAYS = 3650
_MAX_HOURS = _MAX_DAYS * 24
# Tighter caps for settings where ten years makes no sense.
_KEY_MAX = {"invitation_lifetime_days": 90, "stale_scan_days": 365}
_BOOL_KEYS = {"registration_enabled", "score_hygiene_checks"}
# key -> allowed values, for small closed-vocabulary settings.
_ENUM_KEYS = {
    "digest_cadence": {"off", "weekly", "monthly"},
    "digest_weekday": {"any", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"},
    "digest_hour": {"any", *(str(h) for h in range(24))},
    "pr_nudge_mode": {"off", "comment", "label"},
    "scheduled_scan_cadence": {"off", "daily", "weekly"},
    "pr_nudge_cadence": {"off", "daily", "weekly"},
    "dependabot_triage_cadence": {"off", "daily", "weekly"},
    "stale_cache_clear_cadence": {"off", "daily", "weekly"},
}


class ConfigValue(BaseModel):
    value: str


@router.get("", response_model=dict[str, str])
def get_all_config(_user: UserOut = Depends(require_workspace_admin)) -> dict[str, str]:
    """Return all instance config values. Owner only."""
    return read_all()


@router.put("/{key}", response_model=dict[str, str])
def update_config(
    key: str,
    body: ConfigValue,
    user: UserOut = Depends(require_workspace_admin),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    """Update a single config value. Owner only."""
    if key not in _ACCEPTED_KEYS:
        raise HTTPException(status_code=400, detail=f"Unknown config key: {key!r}")

    if key in _INT_KEYS:
        try:
            parsed_int = int(body.value)
        except ValueError:
            raise HTTPException(status_code=422, detail=f"{key} must be an integer")
        minimum = 0 if key in _RETENTION_KEYS else 1
        if parsed_int < minimum:
            raise HTTPException(status_code=422, detail=f"{key} must be at least {minimum}")
        maximum = _KEY_MAX.get(key) or (
            _MAX_DAYS if key.endswith("_days") else _MAX_HOURS if key.endswith("_hours") else None
        )
        if maximum is not None and parsed_int > maximum:
            raise HTTPException(status_code=422, detail=f"{key} must be at most {maximum}")

    if key in _BOOL_KEYS and body.value not in ("true", "false"):
        raise HTTPException(status_code=422, detail=f"{key} must be 'true' or 'false'")

    if key == "digest_timezone" and body.value not in available_timezones():
        raise HTTPException(status_code=422, detail=f"{key} must be a time zone name such as Europe/Berlin")

    value = body.value
    if key == "allowed_registration_domains":
        try:
            value = normalize_domains(value)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"{key}: {exc}")

    if key in _ENUM_KEYS and body.value not in _ENUM_KEYS[key]:
        allowed = ", ".join(sorted(_ENUM_KEYS[key]))
        raise HTTPException(status_code=422, detail=f"{key} must be one of: {allowed}")

    # Instance-wide setting: attributed to the acting admin's personal tenant (as token.save is).
    # The change and its audit row commit together.
    try:
        set_config(key, value, db=db)
        audit_repo.write(
            db, user.email, "config.update", key, {"value": value},
            tenant_id=tenant_repo.ensure_personal_tenant(db, user.id, commit=False).id, commit=False,
        )
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Failed to update config key %r", key)
        raise HTTPException(status_code=500, detail="Failed to update config")
    invalidate(key)
    return read_all()
