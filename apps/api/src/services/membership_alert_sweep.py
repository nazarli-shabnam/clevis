"""Per-tick work for membership changes (#1516) and repositories made public (#2187).

The repository stream has its own advisory slot and cursor. It starts at zero because the webhook
writer and sweep ship together, so unlike membership rows there is no pre-feature history to skip.

Membership removals, demotions, GitHub-driven revocations and refused last-admin revocations are audited by
three different writers (the API's member routes, the OAuth-login reconcile, and the worker process, which cannot
send notifications), so this reads the audit rows themselves: every ``membership.*`` row of a tenant newer than
its last processed id is announced once to destinations subscribed to ``membership_changed``.

The watermark is the ``through_id`` payload of the tenant's newest ``membership_alerts.cursor`` audit row (the
digest sweep keeps its own marker the same way), so no table is needed. A tenant with no cursor starts from the
newest row it has: history is not replayed. Rows younger than ``_SETTLE_SECONDS`` wait for the next tick, so a
row whose transaction committed late is not passed over. Shape follows waiver_expiry_sweep.py.
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from threading import Event

from sqlalchemy import text
from sqlalchemy.orm import Session

from src.core.db import AuditLog, User, set_session_tenant
from src.repositories import audit_repo
from src.services import notifications
from src.services.sweep_lock import REPOSITORY_ALERTS, try_acquire_sweep_slot

logger = logging.getLogger(__name__)

_SWEEP_KEY = "membership_alerts"
ACTOR = "system:membership_alerts"
CURSOR_ACTION = "membership_alerts.cursor"  # deliberately outside the membership. prefix it scans
_SETTLE_SECONDS = 60
_MAX_PER_TICK = 200

# What each announced action means, as a sentence fragment after the subject.
_PHRASES = {
    "membership.update": "had their role changed",
    "membership.remove": "was removed from the organization",
    "membership.left": "left the organization",
    "membership.github_revoked": "lost access because GitHub no longer shows them in the organization",
    "membership.github_demoted": "was demoted to member because GitHub no longer shows them as an admin",
    "membership.github_revoke_refused": "should lose access (GitHub no longer shows them) but is the last admin, so it was refused",
    "membership.github_demote_refused": "should be demoted (GitHub no longer shows them as an admin) but is the last admin, so it was refused",
}


def _payload(row: AuditLog) -> dict:
    try:
        value = json.loads(row.payload) if row.payload else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _reconciled_members(db: Session, rows: list[AuditLog]) -> dict[str, str]:
    """Resolve a settled batch in one lookup, including members who already lost access."""
    targets = {}
    for row in rows:
        if row.actor != "github-reconcile" or row.action not in _PHRASES:
            continue
        if not row.target or not row.target.startswith("github_user:"):
            continue
        raw_id = row.target.removeprefix("github_user:")
        # Keep malformed targets out of the signed BIGINT lookup so the sweep can continue.
        if len(raw_id) <= 19 and raw_id.isascii() and raw_id.isdecimal() and int(raw_id) < 2**63:
            targets[row.target] = int(raw_id)
    if not targets:
        return {}
    users = db.query(User.github_user_id, User.github_login, User.email).filter(
        User.github_user_id.in_(set(targets.values()))
    )
    names = {github_id: login or email for github_id, login, email in users}
    return {target: names[github_id] for target, github_id in targets.items() if github_id in names}


def _subject(db: Session, row: AuditLog, org_login: str, payload: dict, reconciled: dict[str, str]) -> str:
    """Who the change is about. The API routes name the member by ``user_id`` and the actor is the admin; the
    OAuth reconcile acts as the member itself; the worker targets a login or a GitHub ID during reconciliation."""
    user_id = payload.get("user_id")
    if isinstance(user_id, int):
        member = db.get(User, user_id)
        return member.email if member is not None else f"user #{user_id}"
    if row.target and row.target != org_login:
        if row.actor == "github-reconcile":
            return reconciled.get(row.target, row.target)
        return row.target
    return row.actor


def _describe(db: Session, row: AuditLog, org_login: str, reconciled: dict[str, str]) -> dict | None:
    phrase = _PHRASES.get(row.action)
    if phrase is None:
        return None
    payload = _payload(row)
    out: dict = {
        "action": row.action,
        "subject": _subject(db, row, org_login, payload, reconciled),
        "by": row.actor,
        "detail": phrase,
        "at": row.created_at.isoformat() if row.created_at else None,
    }
    for key in ("previous_role", "role", "source", "via", "reason"):
        if payload.get(key) is not None:
            out[key] = payload[key]
    return out


def _cursor(db: Session, tenant_id: int, action: str = CURSOR_ACTION) -> int | None:
    row = (
        db.query(AuditLog)
        .filter(AuditLog.tenant_id == tenant_id, AuditLog.action == action)
        .order_by(AuditLog.id.desc())
        .first()
    )
    through = _payload(row).get("through_id") if row is not None else None
    return through if isinstance(through, int) else None


def _newest_membership_id(db: Session, tenant_id: int) -> int:
    row = (
        db.query(AuditLog.id)
        .filter(AuditLog.tenant_id == tenant_id, AuditLog.action.like("membership.%"))
        .order_by(AuditLog.id.desc())
        .first()
    )
    return row[0] if row else 0


def _publicized_repositories(db: Session, tenant_id: int, org_login: str, cutoff: datetime, stop: Event) -> None:
    cursor = "repository_alerts.cursor"
    for _ in range(_MAX_PER_TICK):
        if stop.is_set():
            return
        # Each cursor commit releases the transaction lock. Reclaim it and reread the cursor
        # in case another replica advanced it while this one was sending.
        if not try_acquire_sweep_slot(db, REPOSITORY_ALERTS, tenant_id):
            return
        last = _cursor(db, tenant_id, cursor) or 0
        row = (
            db.query(AuditLog.id, AuditLog.target, AuditLog.actor, AuditLog.created_at)
            .filter(AuditLog.tenant_id == tenant_id, AuditLog.action == "repository.made_public", AuditLog.id > last)
            .order_by(AuditLog.id)
            .first()
        )
        if stop.is_set() or row is None or row.created_at is None or row.created_at > cutoff:
            db.commit()
            return
        # Claim only this attempt. A shutdown during delivery must leave later rows pending.
        audit_repo.write(
            db, actor="system:repository_alerts", action=cursor, target=org_login,
            payload={"through_id": row.id}, tenant_id=tenant_id, commit=False,
        )
        # The insert can block. Leave it pending for the next worker if shutdown
        # arrived while it ran. Once commit starts, finish this delivery attempt.
        if stop.is_set():
            db.rollback()
            return
        db.commit()
        try:
            notifications.notify_repo_made_public(db, tenant_id, org_login, row.target, row.actor)
        except Exception:
            db.rollback()
            logger.exception("Repository visibility notification failed for audit row %d", row.id)


def run_repository_alert_sweep(db: Session, *, stop: Event | None = None) -> None:
    stop = stop or Event()
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=_SETTLE_SECONDS)
    tenants = db.execute(
        text("SELECT t.id, o.github_login FROM tenants t JOIN orgs o ON o.id = t.org_id WHERE t.kind = 'org'")
    ).fetchall()

    for tenant_id, org_login in tenants:
        if stop.is_set():
            return
        try:
            set_session_tenant(db, tenant_id)
            _publicized_repositories(db, tenant_id, org_login, cutoff, stop)
        except Exception:
            db.rollback()
            logger.exception("Repository alert sweep failed for tenant %d", tenant_id)


def run_membership_alert_sweep(db: Session) -> None:
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=_SETTLE_SECONDS)
    tenants = db.execute(
        text("SELECT t.id, o.github_login FROM tenants t JOIN orgs o ON o.id = t.org_id WHERE t.kind = 'org'")
    ).fetchall()

    for tenant_id, org_login in tenants:
        try:
            set_session_tenant(db, tenant_id)
            if not try_acquire_sweep_slot(db, _SWEEP_KEY, tenant_id):
                continue
            last = _cursor(db, tenant_id)
            if last is None:
                # First look at this tenant: remember where its history ends instead of announcing all of it.
                audit_repo.write(
                    db, actor=ACTOR, action=CURSOR_ACTION, target=org_login,
                    payload={"through_id": _newest_membership_id(db, tenant_id)}, tenant_id=tenant_id,
                )
                continue
            rows = (
                db.query(AuditLog)
                .filter(
                    AuditLog.tenant_id == tenant_id,
                    AuditLog.id > last,
                    AuditLog.action.like("membership.%"),
                )
                .order_by(AuditLog.id)
                .limit(_MAX_PER_TICK)
                .all()
            )
            # Only the unbroken run of settled rows: the cursor moves to the last one, so a settled row behind a
            # younger lower-id one (a slow transaction still committing) would carry the cursor past it for good.
            settled = []
            for r in rows:
                if r.created_at is None or r.created_at > cutoff:
                    break
                settled.append(r)
            rows = settled
            if not rows:
                db.commit()  # release the advisory slot
                continue
            reconciled = _reconciled_members(db, rows)
            changes = [c for c in (_describe(db, r, org_login, reconciled) for r in rows) if c is not None]
            # The cursor moves first, in its own commit: a delivery problem must not re-announce on the next tick.
            audit_repo.write(
                db, actor=ACTOR, action=CURSOR_ACTION, target=org_login,
                payload={"through_id": rows[-1].id, "announced": len(changes)}, tenant_id=tenant_id,
            )
            if changes:
                try:
                    notifications.notify_membership_changes(db, tenant_id, org_login, changes, actor=ACTOR)
                except Exception:
                    db.rollback()
                    logger.exception("notify_membership_changes failed for tenant %d", tenant_id)
        except Exception:
            db.rollback()
            logger.exception("membership alert sweep: iteration failed for tenant %d", tenant_id)
