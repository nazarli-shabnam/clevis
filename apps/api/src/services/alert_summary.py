"""Aggregate the stored alert inventory for machine callers, without exposing individual alerts."""

from datetime import datetime, timedelta

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from src.core.db import GitHubInstallation, SecurityAlert, SecurityAlertSync
from src.services import dependabot_burndown as burndown
from src.services.backfill_service import ALERT_SYNC_TTL


def by_kind(db: Session, tenant_id: int, now: datetime) -> dict:
    # While delivery is suspended, even a recent listing can be frozen.
    suspended = db.query(GitHubInstallation.id).filter(
        GitHubInstallation.tenant_id == tenant_id, GitHubInstallation.suspended_at.isnot(None),
    ).first()
    if suspended is not None:
        return {kind: {"synced": False, "severities": None} for kind in burndown.KINDS}

    # A completed listing for one repo or kind says nothing about the rest. Include
    # webhook-only repos in the expected set, even if their listing never succeeded.
    repos = set()
    fresh = {kind: set() for kind in burndown.KINDS}
    for sync in db.query(SecurityAlertSync).filter(
        SecurityAlertSync.tenant_id == tenant_id, SecurityAlertSync.kind.in_(burndown.KINDS),
    ):
        repo = sync.repo.lower()
        repos.add(repo)
        if sync.synced_at >= now - ALERT_SYNC_TTL:
            fresh[sync.kind].add(repo)

    windows = burndown.sla_by_kind()
    counts = {
        kind: {s: {"open": 0, "breaches": 0, "sla_days": limits.get(s)} for s in burndown.SEVERITIES}
        for kind, limits in windows.items()
    }
    # Match summarize's strict age > window. Group in Postgres so the result size
    # depends on the number of repos and severities, not on the number of alerts.
    overdue = or_(*(
        and_(SecurityAlert.kind == kind, SecurityAlert.severity == severity,
             SecurityAlert.created_at < now - timedelta(days=days))
        for kind, limits in windows.items() for severity, days in limits.items() if days is not None
    ))
    keys = (SecurityAlert.repo, SecurityAlert.kind, SecurityAlert.severity)
    rows = db.query(*keys, func.count(), func.count().filter(overdue)).filter(
        SecurityAlert.tenant_id == tenant_id, SecurityAlert.kind.in_(burndown.KINDS), SecurityAlert.state == "open",
    ).group_by(*keys)
    for repo, kind, severity, total, breaches in rows:
        repos.add(repo.lower())
        if severity in counts[kind]:
            counts[kind][severity]["open"] += total
            counts[kind][severity]["breaches"] += breaches

    result = {}
    for kind in burndown.KINDS:
        synced = bool(repos) and fresh[kind] == repos
        result[kind] = {"synced": synced, "severities": counts[kind] if synced else None}
    return result
