from datetime import datetime, timedelta, timezone

from sqlalchemy import BigInteger, cast, delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, aliased

from src.core.db import AuditLog, NotificationDismissal

# Longer than the widest time-limited feed window. Standing automation failures can outlive it.
_KEEP_DAYS = 120


def get_dismissed(db: Session, user_id: int, tenant_id: int) -> dict[str, datetime]:
    """item_id -> when this user dismissed it, so an item whose own date moves later (a repeat permission drift
    keeps the installation's id) is not still treated as dismissed."""
    rows = db.execute(
        select(NotificationDismissal.item_id, NotificationDismissal.dismissed_at).where(
            NotificationDismissal.user_id == user_id, NotificationDismissal.tenant_id == tenant_id
        )
    )
    return {item_id: dismissed_at for item_id, dismissed_at in rows}


def dismiss(db: Session, user_id: int, tenant_id: int, item_id: str) -> None:
    """Mark one item read for this user, as of now. A repeat dismissal refreshes the time, so an item that changed
    since (a new permission drift keeps its id) can be dismissed again."""
    dismiss_many(db, user_id, tenant_id, [item_id])


def _active_failure_mark(tenant_id: int):
    # Both the first failure and older retry IDs belong to the active streak until the
    # same automation succeeds. Extract just validated digits so other item kinds yield NULL.
    attempt_id = cast(func.substring(NotificationDismissal.item_id, r"^automation_failed:([0-9]{1,18})$"), BigInteger)
    success = aliased(AuditLog)
    recovered = select(success.id).where(
        success.tenant_id == tenant_id,
        success.action == func.replace(AuditLog.action, ".scheduled_failed", ".scheduled"),
        success.id > AuditLog.id,
    ).correlate(AuditLog).exists()
    return select(AuditLog.id).where(
        AuditLog.id == attempt_id,
        AuditLog.tenant_id == tenant_id,
        AuditLog.action.endswith(".scheduled_failed", autoescape=True),
        ~recovered,
    ).correlate(NotificationDismissal).exists()


def dismiss_many(db: Session, user_id: int, tenant_id: int, item_ids: list[str]) -> None:
    """``dismiss`` for several items in one statement. Also prunes this user's marks for items long out of any window."""
    # The app's clock, not the database's: it is compared with item times the app also stamped (e.g.
    # ``permissions_changed_at``), so a skew between the two machines cannot reorder them.
    now = datetime.now(timezone.utc)
    if item_ids:
        stmt = insert(NotificationDismissal).values(
            [{"user_id": user_id, "tenant_id": tenant_id, "item_id": i, "dismissed_at": now} for i in item_ids]
        )
        db.execute(
            stmt.on_conflict_do_update(
                index_elements=["user_id", "tenant_id", "item_id"], set_={"dismissed_at": stmt.excluded.dismissed_at}
            )
        )
    db.execute(
        delete(NotificationDismissal).where(
            NotificationDismissal.user_id == user_id,
            NotificationDismissal.tenant_id == tenant_id,
            NotificationDismissal.dismissed_at < now - timedelta(days=_KEEP_DAYS),
            ~_active_failure_mark(tenant_id),
        )
    )
    db.commit()
