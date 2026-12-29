"""Read/write helpers for ``notification_destinations``. Callers must set the tenant session
context first (``require_org_role`` does); RLS scopes every row by ``tenant_id``."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta

from sqlalchemy import case, func, select, update
from sqlalchemy.orm import Session

from src.core.db import NotificationDestination


def list_for_tenant(db: Session, tenant_id: int) -> list[NotificationDestination]:
    return list(
        db.execute(
            select(NotificationDestination)
            .where(NotificationDestination.tenant_id == tenant_id)
            .order_by(NotificationDestination.id)
        ).scalars()
    )


def count_for_tenant(db: Session, tenant_id: int) -> int:
    return db.execute(
        select(func.count()).select_from(NotificationDestination).where(NotificationDestination.tenant_id == tenant_id)
    ).scalar_one()


def get(
    db: Session, tenant_id: int, destination_id: int, *, for_update: bool = False
) -> NotificationDestination | None:
    stmt = select(NotificationDestination).where(
        NotificationDestination.tenant_id == tenant_id, NotificationDestination.id == destination_id
    )
    if for_update:
        stmt = stmt.with_for_update()
    return db.execute(stmt).scalar_one_or_none()


def create(db: Session, **fields) -> NotificationDestination:
    dest = NotificationDestination(**fields)
    db.add(dest)
    db.flush()
    return dest


def delete(db: Session, dest: NotificationDestination) -> None:
    db.delete(dest)
    db.flush()


def claim_for_alert(db: Session, destination_id: int, cooldown: timedelta) -> bool:
    """Atomically mark a destination as alerted now; False if it was already alerted within ``cooldown``.

    One conditional UPDATE, so of two concurrent scans only one claims the row (the other re-evaluates
    the WHERE after the first commits). Committed here so the claim is visible before we message."""
    claimed = db.execute(
        update(NotificationDestination)
        .where(
            NotificationDestination.id == destination_id,
            (NotificationDestination.last_notified_at.is_(None))
            | (NotificationDestination.last_notified_at < func.now() - cooldown),
        )
        .values(last_notified_at=func.now())
    ).rowcount
    db.commit()
    return claimed == 1


def release_alert_claim(db: Session, destination_id: int) -> None:
    """Undo a claim after a failed delivery so the next drop can retry instead of waiting out the cooldown."""
    db.execute(
        update(NotificationDestination).where(NotificationDestination.id == destination_id).values(last_notified_at=None)
    )
    db.commit()


# Status written by pause_if_failing: the destination is switched off (``enabled`` false) and says why.
PAUSED_STATUS = "paused"


def pause_if_failing(db: Session, destination_id: int, threshold: int, *, commit: bool = True) -> int | None:
    """Switch an enabled destination off once ``consecutive_failures`` has reached ``threshold`` and mark it
    ``last_status = 'paused'`` (the failure count and last error stay, so the admin sees why). One conditional
    UPDATE, so of several concurrent failing sends exactly one gets the failure count it paused at (the rest get
    None) and announces it. ``commit=False`` leaves the transaction open so the caller can audit the pause in it.
    Re-enabling it (PATCH ``enabled``) clears the health fields like any re-enable."""
    paused_at = db.execute(
        update(NotificationDestination)
        .where(
            NotificationDestination.id == destination_id,
            NotificationDestination.enabled.is_(True),
            NotificationDestination.consecutive_failures >= threshold,
        )
        .values(enabled=False, last_status=PAUSED_STATUS)
        .returning(NotificationDestination.consecutive_failures)
    ).scalar_one_or_none()
    if commit:
        db.commit()
    return paused_at


def record_delivery(
    db: Session, destination_id: int, ok: bool, detail: str, *, count_failure: bool = True
) -> None:
    """Record one send attempt on the destination: status, short reason, time and the consecutive-failure
    count (reset by a success). One atomic UPDATE so concurrent sends cannot lose an increment. A paused
    destination keeps its marker, error, attempt timestamp and count until an admin re-enables it, so a
    test send or a send that was already in flight cannot hide why it was paused or make a dismissed
    ``destination_paused`` item unread again. Manual sends pass ``count_failure=False`` so failed probes
    record health without advancing the auto-pause counter."""
    paused = NotificationDestination.last_status == PAUSED_STATUS
    failure_count = (
        NotificationDestination.consecutive_failures + 1
        if count_failure
        else NotificationDestination.consecutive_failures
    )
    db.execute(
        update(NotificationDestination)
        .where(NotificationDestination.id == destination_id)
        .values(
            last_status=case((paused, PAUSED_STATUS), else_="ok" if ok else "failed"),
            last_error=case((paused, NotificationDestination.last_error), else_=None if ok else detail[:300]),
            last_attempt_at=case((paused, NotificationDestination.last_attempt_at), else_=func.now()),
            consecutive_failures=case(
                (paused, NotificationDestination.consecutive_failures),
                else_=0 if ok else failure_count,
            ),
        )
    )
    db.commit()


def rewrite_repo_globs(db: Session, tenant_id: int, renamed: Callable[[str], str | None]) -> None:
    """Rewrite the entries of the tenant's destination repo filters after a rename: ``renamed`` gets each
    lower-cased entry (without its "!") and returns its new name, or None to keep it. A repository rename leaves a
    wildcard pattern as typed (it never equals a name); an org rename moves the owner of an "old/*" pattern too. Rows are locked against a concurrent edit; does not commit."""
    query = db.query(NotificationDestination).filter(
        NotificationDestination.tenant_id == tenant_id, NotificationDestination.repo_glob.isnot(None)
    )
    for dest in query.with_for_update().populate_existing():
        entries, changed = [], False
        for raw in dest.repo_glob.split(","):
            entry = raw.strip()
            bang = "!" if entry.startswith("!") else ""
            new = renamed(entry[len(bang):].strip().lower())
            entries.append(entry if new is None else bang + new)
            changed = changed or new is not None
        if changed:
            dest.repo_glob = ",".join(entries)
