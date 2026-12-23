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
    audit_id: int  # newest failed run's audit row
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
    failed = (
        db.query(AuditLog)
        .filter(AuditLog.tenant_id == tenant_id, AuditLog.action == f"{name}.scheduled_failed")
        .order_by(AuditLog.id.desc())
        .first()
    )
    if failed is None:
        return None
    last_ok = (
        db.query(func.max(AuditLog.id))
        .filter(AuditLog.tenant_id == tenant_id, AuditLog.action == f"{name}.scheduled")
        .scalar()
    )
    if last_ok is not None and last_ok > failed.id:
        return None
    since = last_ok or 0
    count = (
        db.query(func.count(AuditLog.id))
        .filter(AuditLog.tenant_id == tenant_id, AuditLog.action == f"{name}.scheduled_failed", AuditLog.id > since)
        .scalar()
    )
    return AutomationFailure(name, AUTOMATION_LABELS.get(name, name), failed.id, _aware(failed.created_at), count, _reason(failed.payload))


def alert_due(db: Session, tenant_id: int, name: str, now: datetime) -> bool:
    """False when destinations were already told about this automation within ALERT_INTERVAL."""
    last = (
        db.query(func.max(AuditLog.created_at))
        .filter(AuditLog.tenant_id == tenant_id, AuditLog.action == f"{name}.failure_alerted")
        .scalar()
    )
    return last is None or now - _aware(last) >= ALERT_INTERVAL
