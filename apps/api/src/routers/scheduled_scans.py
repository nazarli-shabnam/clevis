"""Scheduled scans: the org's on/off switch, and "what changed since the previous scan".

Both read data a scan already stored. ``/analytics/changes`` compares the org's two latest scans check by
check, so it works the same whether a person, CI or the scheduler ran them.
"""

import json
from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from src.core.auth import UserOut, require_auth
from src.core.db import ScanResult, get_db
from src.core.rbac import OrgContext, require_org_role
from src.repositories import audit_repo, scan_results_repo
from src.schemas.analytics import (
    CheckChange,
    ScanChangesResponse,
    ScheduledScanSettings,
    ScheduledScanStatus,
    ScheduledScanUpdate,
)
from src.services import scheduled_scan_sweep as sweep
from src.services.scan_schedule import CADENCE_INTERVAL, effective_cadence, instance_cadence
from src.services.scan_service import comparable_scans

router = APIRouter()

_FAILING = {"fail", "error"}


def _settings(org) -> ScheduledScanSettings:
    instance = instance_cadence()
    cadence = effective_cadence(org.scheduled_scans, instance)
    return ScheduledScanSettings(
        enabled=org.scheduled_scans, effective=cadence is not None, cadence=cadence, instance_cadence=instance
    )


@router.get("/orgs/{org_login}/scheduled-scans", response_model=ScheduledScanSettings)
def get_scheduled_scans(ctx: OrgContext = Depends(require_org_role(min_role="admin"))):
    return _settings(ctx.org)


@router.put("/orgs/{org_login}/scheduled-scans", response_model=ScheduledScanSettings)
def set_scheduled_scans(
    body: ScheduledScanUpdate,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    if ctx.org.scheduled_scans != body.enabled:
        previous = ctx.org.scheduled_scans
        ctx.org.scheduled_scans = body.enabled
        audit_repo.write(
            db,
            actor=user.email,
            action="scheduled_scans.updated",
            target=ctx.org.github_login,
            payload={"enabled": body.enabled, "previous": previous},
            tenant_id=ctx.org.tenant_id,
            commit=False,
        )
        db.commit()
    return _settings(ctx.org)


def _last_failure(db: Session, tenant_id: int) -> tuple[datetime | None, str | None]:
    row = db.execute(
        text("SELECT created_at, payload FROM audit_logs WHERE tenant_id = :t AND action = 'scan.scheduled_failed' "
             "ORDER BY id DESC LIMIT 1"),
        {"t": tenant_id},
    ).first()
    if row is None:
        return None, None
    try:
        reason = json.loads(row[1]).get("reason")
    except (ValueError, AttributeError):
        reason = None
    return sweep._aware(row[0]), reason


@router.get("/orgs/{org_login}/scheduled-scans/status", response_model=ScheduledScanStatus)
def get_scheduled_scan_status(
    org_login: str,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    db: Session = Depends(get_db),
):
    """Mirrors the sweep's own due rules (``scheduled_scan_sweep._due_since``) so what is shown is what it will do."""
    org, tenant_id, now = ctx.org, ctx.org.tenant_id, datetime.now(timezone.utc)
    cadence = effective_cadence(org.scheduled_scans, instance_cadence())
    latest = scan_results_repo.latest_with_checks(db, org_login, tenant_id)
    last_scan = sweep._aware(datetime.fromisoformat(latest["scanned_at"])) if latest and latest["scanned_at"] else None
    failed_at, reason = _last_failure(db, tenant_id)
    status = dict(cadence=cadence, last_scan_at=last_scan, last_failure_at=failed_at, last_failure_reason=reason, next_due_at=None)
    if cadence is None:
        return ScheduledScanStatus(state="off", **status)
    if not sweep._has_installation(db, org.id):
        return ScheduledScanStatus(state="no_installation", **status)
    started = sweep._last_action_at(db, tenant_id, "scan.scheduled_started")
    # A start marker that a later failure (or scan) has superseded is not a scan in progress.
    if (
        started is not None
        and now - started < sweep.IN_PROGRESS_WINDOW
        and (last_scan is None or started > last_scan)
        and (failed_at is None or started > failed_at)
    ):
        return ScheduledScanStatus(state="running", **status)
    due = last_scan + CADENCE_INTERVAL[cadence] - sweep._GRACE if last_scan else now
    retry_at = failed_at + sweep.FAILURE_RETRY if failed_at is not None and now - failed_at < sweep.FAILURE_RETRY else None
    # "Retrying" only while the failure delay, not the cadence (e.g. a manual scan since), decides the next attempt.
    retrying = retry_at is not None and retry_at > due
    status["next_due_at"] = max(due, retry_at) if retry_at is not None else due
    return ScheduledScanStatus(state="retrying" if retrying else "scheduled", **status)


def _classify(old: dict | None, new: dict) -> str | None:
    """How one check moved between two scans; None when it did not change in a way worth showing."""
    # A waived check is an accepted risk, not a regression to chase: it is left out of the change list
    # (it keeps its "waived" badge on the Security page).
    was_failing = old is not None and old.get("status") in _FAILING and not old.get("waived")
    is_failing = new.get("status") in _FAILING and not new.get("waived")
    if is_failing and not was_failing:
        return "newly_failing"
    if is_failing and was_failing:
        return "still_failing"
    # Only a real failure that now passes counts as fixed: an earlier transient error is not a remediation.
    if old is not None and old.get("status") == "fail" and new.get("status") == "pass":
        return "newly_passing"
    return None


def _repos_of(check: dict) -> list[str]:
    value = check.get("value")
    repos = value.get("repos") if isinstance(value, dict) else None
    return [r for r in repos if isinstance(r, str)] if isinstance(repos, list) else []


@router.get("/orgs/{org_login}/analytics/changes", response_model=ScanChangesResponse)
def org_scan_changes(
    org_login: str,
    ctx: OrgContext = Depends(require_org_role(min_role="member")),
    db: Session = Depends(get_db),
):
    """The org's latest scan compared with the one before it."""
    rows = (
        db.query(ScanResult)
        .filter(func.lower(ScanResult.owner) == org_login.lower(), ScanResult.tenant_id == ctx.org.tenant_id)
        .order_by(ScanResult.created_at.desc(), ScanResult.id.desc())
        .limit(2)
        .all()
    )
    if not rows:
        return ScanChangesResponse(org=ctx.org.github_login, has_previous=False)
    latest = rows[0]
    if len(rows) == 1:
        return ScanChangesResponse(
            org=ctx.org.github_login, has_previous=False, scanned_at=latest.created_at, score=latest.score
        )
    previous = rows[1]
    # Stored blobs have no shape guarantee: a non-object element would make .get() raise (a 500).
    new_checks = [c for c in scan_results_repo._parse_checks(latest.checks_json) if isinstance(c, dict)]
    old_checks = [c for c in scan_results_repo._parse_checks(previous.checks_json) if isinstance(c, dict)]
    old_by_id = {c.get("id"): c for c in old_checks}

    changes: list[CheckChange] = []
    for check in new_checks:
        kind = _classify(old_by_id.get(check.get("id")), check)
        if kind is None:
            continue
        old = old_by_id.get(check.get("id"))
        changes.append(
            CheckChange(
                id=str(check.get("id")),
                title=str(check.get("title") or check.get("id")),
                severity=str(check.get("severity") or ""),
                change=kind,
                previous_status=old.get("status") if old else None,
                status=str(check.get("status")),
                repos=_repos_of(check),
            )
        )
    order = {"newly_failing": 0, "still_failing": 1, "newly_passing": 2}
    changes.sort(key=lambda c: (order[c.change], c.title))
    return ScanChangesResponse(
        org=ctx.org.github_login,
        has_previous=True,
        previous_scanned_at=previous.created_at,
        scanned_at=latest.created_at,
        previous_score=previous.score,
        score=latest.score,
        comparable=comparable_scans({"checks": old_checks}, {"checks": new_checks}),
        changes=changes,
    )
