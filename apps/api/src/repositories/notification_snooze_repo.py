from datetime import datetime, timedelta, timezone

from sqlalchemy import func, text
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


_MOVE_REPO_SQL = """
    WITH moved AS (
        DELETE FROM notification_snoozes
        WHERE tenant_id = :tenant_id AND scope = 'repo' AND lower(target) = :old
        RETURNING user_id, until
    )
    INSERT INTO notification_snoozes (user_id, tenant_id, scope, target, until)
    SELECT user_id, :tenant_id, 'repo', :new, max(until) FROM moved GROUP BY user_id
    ON CONFLICT (user_id, tenant_id, scope, target)
    DO UPDATE SET until = greatest(notification_snoozes.until, excluded.until)
"""


def rename_repo(db: Session, tenant_id: int, old_repo: str, new_repo: str) -> None:
    """Move every user's snooze of ``owner/name`` to the repository's new name; where one is already snoozed
    under the new name, the later end wins. Does not commit."""
    if old_repo.lower() != new_repo.lower():  # repo targets already match case-insensitively
        db.execute(text(_MOVE_REPO_SQL), {"tenant_id": tenant_id, "old": old_repo.lower(), "new": new_repo})


def rename_owner(db: Session, tenant_id: int, old_owner: str, new_owner: str) -> None:
    """The same for every repo snooze under a renamed org. Does not commit."""
    prefix = f"{old_owner.lower()}/"
    targets = (
        db.query(NotificationSnooze.target)
        .filter(
            NotificationSnooze.tenant_id == tenant_id,
            NotificationSnooze.scope == "repo",
            func.lower(NotificationSnooze.target).startswith(prefix, autoescape=True),
        )
        .distinct()
    )
    for (target,) in targets.all():
        rename_repo(db, tenant_id, target, f"{new_owner}/{target[len(prefix):]}")
