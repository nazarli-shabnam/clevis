from datetime import datetime, timedelta, timezone

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from src.core.db import NotificationSnooze


def _now() -> datetime:
    return datetime.now(timezone.utc)


def list_active(db: Session, user_id: int, tenant_id: int) -> list[NotificationSnooze]:
    return (
        db.query(NotificationSnooze)
        .filter(
            NotificationSnooze.user_id == user_id,
            NotificationSnooze.tenant_id == tenant_id,
            NotificationSnooze.until > _now(),
        )
        .order_by(NotificationSnooze.scope, NotificationSnooze.target)
        .all()
    )


def active(db: Session, user_id: int, tenant_id: int) -> tuple[set[str], list[str]]:
    """(snoozed kinds, snoozed repos) that have not ended yet."""
    rows = list_active(db, user_id, tenant_id)
    return {r.target for r in rows if r.scope == "kind"}, [r.target for r in rows if r.scope == "repo"]


def snooze(db: Session, user_id: int, tenant_id: int, scope: str, target: str, days: int) -> NotificationSnooze:
    """Snooze ``target`` for ``days`` from now; snoozing it again replaces the end time."""
    until = _now() + timedelta(days=days)
    stmt = insert(NotificationSnooze).values(user_id=user_id, tenant_id=tenant_id, scope=scope, target=target, until=until)
    stmt = stmt.on_conflict_do_update(
        index_elements=[NotificationSnooze.user_id, NotificationSnooze.tenant_id, NotificationSnooze.scope, NotificationSnooze.target],
        set_={"until": stmt.excluded.until},
    )
    db.execute(stmt)
    db.commit()
    return NotificationSnooze(user_id=user_id, tenant_id=tenant_id, scope=scope, target=target, until=until)


def cancel(db: Session, user_id: int, tenant_id: int, scope: str, target: str) -> bool:
    n = (
        db.query(NotificationSnooze)
        .filter_by(user_id=user_id, tenant_id=tenant_id, scope=scope, target=target)
        .delete(synchronize_session=False)
    )
    db.commit()
    return n > 0
