import json
from datetime import datetime

from sqlalchemy import exists, select, text
from sqlalchemy.orm import Session

from src.core.db import AuditLog


# Set in Session.info by rbac.audit_write_tenant for a caller acting on a connected org they do not belong to:
# (the caller's personal tenant, the org's tenant). Only audit rows read it; nothing else (jobs, notifications,
# reads) ever sees the org's tenant, so the outsider gains no access to it.
OUTSIDER_MIRROR_KEY = "audit_outsider_mirror"


def write(
    db: Session, actor: str, action: str, target: str, payload: dict, tenant_id: int | None = None,
    *, commit: bool = True,
) -> None:
    """commit=False flushes into the caller's transaction, so a mutation and its audit row
    commit (or roll back) together.

    A row written under the caller's personal tenant while OUTSIDER_MIRROR_KEY is set (an outsider's write
    against a connected org's repository) is also written under the org's tenant, marked ``outsider``, so the
    org's own audit log shows it."""
    # audit_logs RLS is strict equality on app.tenant_id, and many callers never set it. SET LOCAL
    # to exactly the value being written is safe (not caller-controlled) and scoped to this transaction.
    if tenant_id is not None:
        db.execute(text(f"SET LOCAL app.tenant_id = {int(tenant_id)}"))
    db.add(AuditLog(actor=actor, action=action, target=target, payload=json.dumps(payload), tenant_id=tenant_id))
    mirror = db.info.get(OUTSIDER_MIRROR_KEY)
    if mirror is not None and tenant_id is not None and tenant_id == mirror[0]:
        db.flush()
        db.execute(text(f"SET LOCAL app.tenant_id = {int(mirror[1])}"))
        db.add(
            AuditLog(
                actor=actor, action=action, target=target, tenant_id=mirror[1],
                payload=json.dumps({**payload, "outsider": True}),
            )
        )
        db.flush()
        # Back to the caller's own tenant for whatever the transaction does next.
        db.execute(text(f"SET LOCAL app.tenant_id = {int(tenant_id)}"))
    if commit:
        db.commit()
    else:
        db.flush()


def _like_escape(value: str) -> str:
    """Make `value` match literally inside a LIKE pattern (so a filter of "50%" isn't a wildcard)."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def list_for_tenant(
    db: Session,
    tenant_id: int,
    *,
    action_prefix: str | None = None,
    actor: str | None = None,
    target: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    before_id: int | None = None,
    limit: int = 100,
) -> list[AuditLog]:
    """One tenant's audit rows, newest first. The tenant is filtered explicitly (not only by the
    audit_logs RLS policy, which is inert for a superuser connection); rows with no tenant, such as
    those written before attribution existed, never match."""
    q = db.query(AuditLog).filter(AuditLog.tenant_id == tenant_id)
    if action_prefix:
        q = q.filter(AuditLog.action.like(f"{_like_escape(action_prefix)}%", escape="\\"))
    if actor:
        q = q.filter(AuditLog.actor.ilike(_like_escape(actor), escape="\\"))
    if target:
        q = q.filter(AuditLog.target.ilike(f"%{_like_escape(target)}%", escape="\\"))
    if since is not None:
        q = q.filter(AuditLog.created_at >= since)
    if until is not None:
        q = q.filter(AuditLog.created_at < until)
    if before_id is not None:
        q = q.filter(AuditLog.id < before_id)
    return q.order_by(AuditLog.id.desc()).limit(limit).all()


def list_invitation_declines(db: Session, tenant_id: int) -> list[tuple[str, datetime]]:
    """(invited address, when) of each invitation to the tenant's org that its invitee declined."""
    rows = (
        db.query(AuditLog.payload, AuditLog.created_at)
        .filter(AuditLog.tenant_id == tenant_id, AuditLog.action == "invitation.decline")
        .all()
    )
    return [(json.loads(payload)["email"], created_at) for payload, created_at in rows]


def list_for_admin(
    db: Session,
    *,
    action: str | None = None,
    action_prefix: str | None = None,
    actor: str | None = None,
    target: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    before_id: int | None = None,
    limit: int = 100,
) -> list[AuditLog]:
    """The instance-wide audit log, newest first, for workspace admins. Reads through the SECURITY DEFINER
    function from migrations 0075/0078 (there is no tenant context for audit_logs RLS to match); same
    filter semantics as `list_for_tenant`: action_prefix is a literal prefix, actor is an exact
    case-insensitive match, target is a substring."""
    return (
        db.query(AuditLog)
        .from_statement(
            text(
                "SELECT * FROM audit_logs_for_admin_filtered("
                ":action, :action_prefix, :actor, :target, :since, :until, :before_id, :limit)"
            )
        )
        .params(
            action=action or None,
            action_prefix=f"{_like_escape(action_prefix)}%" if action_prefix else None,
            actor=_like_escape(actor) if actor else None,
            target=f"%{_like_escape(target)}%" if target else None,
            since=since,
            until=until,
            before_id=before_id,
            limit=limit,
        )
        .all()
    )


# Audit actions written when an automation really ran (not a dry run or a settings save). Used for the
# "run your first automation" onboarding step.
AUTOMATION_RUN_ACTIONS = (
    "automation.workflow.dispatch",
    "branch_protection.bulk_apply",
    "dependabot_triage.run",
    "cache.clear.queued",
    "security.remediate",
    "security.remediate.bulk_apply",
    "workflow_lint.autofix_pr",
    "pr_nudge.sweep",
)


def has_any_action(db: Session, tenant_id: int, actions: tuple[str, ...]) -> bool:
    """Whether the tenant has at least one audit row for any of `actions`. The caller must have set the
    tenant session context (audit_logs RLS is strict equality on it)."""
    return db.execute(
        select(exists().where(AuditLog.tenant_id == tenant_id, AuditLog.action.in_(actions)))
    ).scalar_one()
