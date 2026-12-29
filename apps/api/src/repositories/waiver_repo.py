"""Read/write helpers for ``check_waivers``. Callers must set the tenant session context first
(``require_org_role`` does); RLS scopes every row by ``tenant_id``."""

from datetime import datetime, timedelta

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from src.core.db import CheckWaiver


# Everything but the register itself (``list_for_tenant``) ignores revoked waivers.
_live = CheckWaiver.revoked_at.is_(None)


def list_for_tenant(db: Session, tenant_id: int) -> list[CheckWaiver]:
    """The whole register, revoked waivers included."""
    return list(
        db.execute(
            select(CheckWaiver).where(CheckWaiver.tenant_id == tenant_id).order_by(CheckWaiver.expires_at, CheckWaiver.id)
        ).scalars()
    )


def active_for_tenant(db: Session, tenant_id: int, now: datetime) -> list[CheckWaiver]:
    return list(
        db.execute(
            select(CheckWaiver).where(CheckWaiver.tenant_id == tenant_id, CheckWaiver.expires_at > now, _live)
        ).scalars()
    )


def due_for_expiry_notice(db: Session, tenant_id: int, now: datetime) -> list[CheckWaiver]:
    return list(
        db.execute(
            select(CheckWaiver)
            .where(CheckWaiver.tenant_id == tenant_id, CheckWaiver.expires_at <= now, CheckWaiver.expiry_noted_at.is_(None), _live)
            .order_by(CheckWaiver.expires_at)
            .with_for_update()  # a revoke waits for the sweep, or has committed and is left out here
        ).scalars()
    )


def candidates_for_expiry_warning(
    db: Session, tenant_id: int, now: datetime, widest_window_days: int, *, lock: bool = False
) -> list[CheckWaiver]:
    """Unexpired waivers that lapse within the widest warning window and have not yet had every warning stage
    announced. The caller works out the stage each has reached (``services.waivers.warning_stage``). ``lock``
    takes row locks held to the end of the transaction, for a caller that is about to write a stage computed from
    these rows: a renewal then waits for it (or was already committed and is read here), so a stale stage can
    never be written over a renewed expiry."""
    stmt = (
        select(CheckWaiver)
        .where(
            CheckWaiver.tenant_id == tenant_id,
            CheckWaiver.expires_at > now,
            CheckWaiver.expires_at <= now + timedelta(days=widest_window_days),
            _live,
        )
        .order_by(CheckWaiver.expires_at)
    )
    if lock:
        stmt = stmt.with_for_update()
    return list(db.execute(stmt).scalars())


def get(db: Session, tenant_id: int, waiver_id: int) -> CheckWaiver | None:
    return db.execute(
        select(CheckWaiver).where(CheckWaiver.tenant_id == tenant_id, CheckWaiver.id == waiver_id, _live)
    ).scalar_one_or_none()


def count_active_for_tenant(db: Session, tenant_id: int, now: datetime) -> int:
    """Unexpired waivers only: an expired one no longer applies, so it must not hold a slot under the cap."""
    return db.execute(
        select(func.count()).select_from(CheckWaiver).where(CheckWaiver.tenant_id == tenant_id, CheckWaiver.expires_at > now, _live)
    ).scalar_one()


def create(db: Session, **fields) -> CheckWaiver:
    waiver = CheckWaiver(**fields)
    db.add(waiver)
    db.flush()
    return waiver


def revoke(db: Session, waiver: CheckWaiver, by: str, now: datetime) -> None:
    waiver.revoked_at, waiver.revoked_by = now, by
    db.flush()


_RENAME_SQL = """
    UPDATE {table}
    SET repos = ARRAY(
        SELECT DISTINCT CASE WHEN lower(r) = :old THEN :new ELSE r END FROM unnest(repos) AS r
    )
    WHERE tenant_id = :tenant_id AND repos IS NOT NULL {extra}
      AND :old = ANY (SELECT lower(x) FROM unnest(repos) AS x)
"""


def rename_repo(db: Session, tenant_id: int, old_name: str, new_name: str) -> int:
    """Rewrite a renamed repository inside the tenant's repo-scoped waivers *and pending waiver requests* (names
    match case-insensitively). A request still waiting for approval carries the same repo scope: left on the old
    name, approving it after the rename would create a waiver for a name that no longer exists (and that another
    repository could take over). Returns the number of waivers changed. Does not commit."""
    params = {"tenant_id": tenant_id, "old": old_name.lower(), "new": new_name}
    db.execute(text(_RENAME_SQL.format(table="waiver_requests", extra="AND status = 'pending'")), params)
    return db.execute(text(_RENAME_SQL.format(table="check_waivers", extra="")), params).rowcount
