"""Failed unattended automation runs, read from the audit trail (#1407).

A scheduled run records ``<name>.scheduled_failed`` (and ``<name>.scheduled`` when it succeeds), so how many runs in
a row have failed, and why, needs no table of its own: it is the failures since the newest success. The sweep alerts
destinations about a failing automation at most once a day (``<name>.failure_alerted`` marks the last time), and the
notification feed shows a standing item for each automation whose newest run failed.
"""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func
from sqlalchemy.orm import Session

from src.core.db import AuditLog

# Audit-action prefix (Automation.name) -> label used in messages.
AUTOMATION_LABELS = {
    "pr_nudge": "PR nudge",
    "dependabot_triage": "Dependabot triage",
    "stale_cache_clear": "Stale cache clear",
}
ALERT_INTERVAL = timedelta(days=1)


@dataclass
class AutomationFailure:
    name: str
    label: str
    audit_id: int  # first failure in the current streak
    latest_id: int
    at: datetime
    consecutive: int
    reason: str | None


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _reason(payload: str) -> str | None:
    try:
        error = json.loads(payload).get("error")
    except (ValueError, AttributeError):
        return None
    return error if isinstance(error, str) and error else None


def current_failure(db: Session, tenant_id: int, name: str) -> AutomationFailure | None:
    """The automation's failing streak, or None when its newest run did not fail (or it never failed)."""
    last_ok = (
        db.query(func.coalesce(func.max(AuditLog.id), 0))
        .filter(AuditLog.tenant_id == tenant_id, AuditLog.action == f"{name}.scheduled")
        .scalar_subquery()
    )
    # Read both ends in one snapshot. The first failure keys and dates the item, while the
    # latest explains what went wrong on the most recent attempt.
    streak = (
        db.query(
            func.first_value(AuditLog.id).over(order_by=AuditLog.id),
            AuditLog.id,
            func.first_value(AuditLog.created_at).over(order_by=AuditLog.id),
            func.count().over(),
            AuditLog.payload,
        )
        .filter(AuditLog.tenant_id == tenant_id, AuditLog.action == f"{name}.scheduled_failed", AuditLog.id > last_ok)
        .order_by(AuditLog.id.desc())
        .first()
    )
    if streak is None:
        return None
    first_id, latest_id, started_at, count, payload = streak
    return AutomationFailure(
        name, AUTOMATION_LABELS.get(name, name), first_id, latest_id, _aware(started_at), count, _reason(payload)
    )


def alert_due(db: Session, tenant_id: int, name: str, now: datetime) -> bool:
    """False when destinations were already told about this automation within ALERT_INTERVAL."""
    last = (
        db.query(func.max(AuditLog.created_at))
        .filter(AuditLog.tenant_id == tenant_id, AuditLog.action == f"{name}.failure_alerted")
        .scalar()
    )
    return last is None or now - _aware(last) >= ALERT_INTERVAL
