"""Per-tick work for the leadership-digest loop.

Mirrors gap_heal_sweep.py's shape. Scope: org-kind tenants only (a personal tenant has
no leadership to summarise for). Opt-in and off by default via `digest_cadence`. "Is a
digest due" is derived from the newest `digest.sent` audit-log row, so no new table is
needed.
"""

import json
import logging
from datetime import date, datetime, timedelta, timezone
from typing import NamedTuple
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session

from src.core.app_config import get_config
from src.core.db import set_session_tenant
from src.repositories import audit_repo
from src.services import digest_service, email, notifications
from src.services.sweep_lock import try_acquire_sweep_slot

logger = logging.getLogger(__name__)

_SWEEP_KEY = "digest"
# A recipient whose sends keep failing is given up on for the period after this many tries (one per tick).
MAX_ATTEMPTS_PER_RECIPIENT = 3
# When every recipient was given up on, nobody got this period's digest. It is not recorded as sent: the
# sweep waits this long (a ``digest.failed`` row marks the start) and then tries each address again.
FAILURE_BACKOFF = timedelta(hours=6)
_CADENCE_DAYS = {"weekly": 7, "monthly": 30}
# An org that opts in while the instance cadence is off gets the gentlest setting, as with scheduled scans.
_OPT_IN_DEFAULT = "weekly"

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


class Schedule(NamedTuple):
    """When on a due day the digest goes out (``digest_weekday`` / ``digest_hour`` / ``digest_timezone``). The default
    is midnight UTC of the due day, any weekday."""

    weekday: int | None = None
    hour: int | None = None
    tz: ZoneInfo = ZoneInfo("UTC")


def read_schedule() -> Schedule:
    """The instance schedule; a value that is unset or unreadable means "no restriction" (the config route validates)."""
    day = get_config("digest_weekday", "any")
    hour = get_config("digest_hour", "any")
    name = get_config("digest_timezone", "UTC") or "UTC"
    try:
        tz = ZoneInfo(name)
    except (KeyError, ValueError, OSError):
        logger.warning("digest_timezone %r is not a time zone; using UTC", name)
        tz = ZoneInfo("UTC")
    return Schedule(
        WEEKDAYS.index(day) if day in WEEKDAYS else None,
        int(hour) if hour.isdigit() and int(hour) < 24 else None,
        tz,
    )


def _read_cadence() -> str | None:
    raw = (get_config("digest_cadence", "off") or "off").strip().lower()
    return raw if raw in _CADENCE_DAYS else None


def effective_cadence(override: bool | None, instance: str | None) -> str | None:
    """The cadence an org's digest goes out at, or None when it gets none: ``orgs.digest_enabled`` overrides
    the instance setting (True = on, False = off, NULL = follow the instance)."""
    if override is False:
        return None
    if instance in _CADENCE_DAYS:
        return instance
    return _OPT_IN_DEFAULT if override is True else None


def recipients_for(db: Session, tenant_id: int, chosen: list | None) -> list[str]:
    """Who the digest goes to: the admin's chosen addresses, each re-checked against the org's verified
    members (a removed, unverified or disabled member silently drops out), else every verified org admin whose
    account is not disabled."""
    if chosen is None:
        return _admin_recipients(db, tenant_id)
    allowed = notifications.verified_member_emails(db, tenant_id)
    return [e for e in chosen if isinstance(e, str) and e.lower() in allowed]


def _admin_recipients(db: Session, tenant_id: int) -> list[str]:
    rows = db.execute(
        text(
            "SELECT u.email FROM memberships m JOIN users u ON u.id = m.user_id "
            "WHERE m.tenant_id = :t AND m.role = 'admin' "
            "AND u.email IS NOT NULL AND u.email_verified = true AND u.disabled_at IS NULL"
        ),
        {"t": tenant_id},
    ).fetchall()
    return [r[0] for r in rows]


def _last_sent_at(db: Session, tenant_id: int) -> datetime | None:
    row = db.execute(
        text(
            "SELECT MAX(created_at) FROM audit_logs "
            "WHERE tenant_id = :t AND action = 'digest.sent'"
        ),
        {"t": tenant_id},
    ).fetchone()
    return row[0] if row else None


def last_failed_at(db: Session, tenant_id: int, since: datetime | None) -> datetime | None:
    """When the current period's last all-recipients-failed round was recorded (``digest.failed``)."""
    row = db.execute(
        text(
            "SELECT MAX(created_at) FROM audit_logs WHERE tenant_id = :t AND action = 'digest.failed' "
            "AND (CAST(:since AS timestamptz) IS NULL OR created_at > :since)"
        ),
        {"t": tenant_id, "since": since},
    ).fetchone()
    return row[0] if row else None


def last_sent_info(db: Session, tenant_id: int) -> tuple[datetime | None, int | None]:
    """When the newest scheduled digest went out and to how many recipients (from its ``digest.sent`` row)."""
    row = db.execute(
        text(
            "SELECT created_at, payload FROM audit_logs WHERE tenant_id = :t AND action = 'digest.sent' "
            "ORDER BY id DESC LIMIT 1"
        ),
        {"t": tenant_id},
    ).fetchone()
    if row is None:
        return None, None
    try:
        count = json.loads(row[1]).get("recipients")
    except (ValueError, AttributeError):
        count = None
    return row[0], count if isinstance(count, int) else None


def last_slot(db: Session, tenant_id: int) -> date | None:
    """The scheduled day the newest ``digest.sent`` row was for (rows written before it was recorded have none)."""
    row = db.execute(
        text(
            "SELECT payload FROM audit_logs WHERE tenant_id = :t AND action = 'digest.sent' ORDER BY id DESC LIMIT 1"
        ),
        {"t": tenant_id},
    ).fetchone()
    try:
        return date.fromisoformat(json.loads(row[0])["slot"])
    except (TypeError, ValueError, KeyError):
        return None


def _slot_on_or_before(day, schedule: Schedule):
    """The latest day up to ``day`` that the schedule sends on."""
    return day if schedule.weekday is None else day - timedelta(days=(day.weekday() - schedule.weekday) % 7)


def _due_at(
    last_sent: datetime | None, interval_days: int, now: datetime, schedule: Schedule, slot: date | None = None
) -> datetime:
    """The moment the next digest becomes due: the first chosen weekday and hour, in the chosen time zone, on or after
    ``interval_days`` after the slot the last one belonged to.

    Calendar days from the slot, not elapsed time from the send: the send lands on a poll tick after the due moment (or
    days late after an outage), and counting from it would slide the digest earlier, or skip the next chosen weekday."""

    def at(day) -> datetime:
        return datetime(day.year, day.month, day.day, schedule.hour or 0, tzinfo=schedule.tz)

    if last_sent is not None:
        if last_sent.tzinfo is None:
            last_sent = last_sent.replace(tzinfo=timezone.utc)
        day = slot
        if day is None:  # no recorded slot: work it out from the send itself
            local = last_sent.astimezone(schedule.tz)
            day = local.date()
            # A late-evening slot can be sent just after midnight: that send still belongs to the day before.
            if at(day) > local and local - at(day - timedelta(days=1)) < timedelta(hours=6):
                day -= timedelta(days=1)
            day = _slot_on_or_before(day, schedule)
        day += timedelta(days=interval_days)
        if schedule.weekday is not None:
            ahead = (schedule.weekday - day.weekday()) % 7
            # Monthly takes the nearest chosen weekday; always rounding forward would make it every five weeks.
            if interval_days > 7 and ahead > 3:
                ahead -= 7
            day += timedelta(days=ahead)
        return at(day)

    # Never sent: there is no last slot to count from, so the latest slot counts as due for a while. With no hour
    # chosen that is its whole day; with one, long enough for a poll (or two, after a restart) to land in it.
    step = timedelta(days=1 if schedule.weekday is None else 7)
    day = _slot_on_or_before(now.astimezone(schedule.tz).date(), schedule)
    if at(day) > now:
        day -= step
    window = timedelta(hours=24)
    if schedule.hour is not None:
        poll = get_config("digest_poll_seconds", "3600")
        seconds = min(max(int(poll), 300), 86400) if poll.isdigit() else 3600  # the loop's own clamp
        window = max(timedelta(hours=6), timedelta(seconds=seconds, hours=1))
    return at(day) if now - at(day) < window else at(day + step)


def next_due_at(
    last_sent: datetime | None, interval_days: int, now: datetime, schedule: Schedule = Schedule(),
    slot: date | None = None,
) -> datetime | None:
    """When the next digest becomes due, in UTC, or None when it is due already."""
    due = _due_at(last_sent, interval_days, now, schedule, slot)
    return due.astimezone(timezone.utc) if due > now else None


def _is_due(
    last_sent: datetime | None, now: datetime, interval_days: int, schedule: Schedule = Schedule(),
    slot: date | None = None,
) -> bool:
    return _due_at(last_sent, interval_days, now, schedule, slot) <= now


def _sending_slot(
    last_sent: datetime | None, interval_days: int, now: datetime, schedule: Schedule, slot: date | None
) -> date:
    """The scheduled day a digest going out ``now`` is for: the one that fell due, moved on by whole intervals
    after a long outage (and back one when a first digest's retries outlast its own day)."""
    due = _due_at(last_sent, interval_days, now, schedule, slot)
    return (due + timedelta(days=interval_days * ((now - due) // timedelta(days=interval_days)))).date()


def _started(db: Session, tenant_id: int) -> bool:
    """Whether a first digest is already part-way out: its retries must not wait for the chosen day to come round."""
    return db.execute(
        text(
            "SELECT 1 FROM audit_logs WHERE tenant_id = :t "
            "AND action IN ('digest.recipient_sent', 'digest.recipient_failed') "
            # An attempt abandoned long ago (digest switched off since) no longer overrides the chosen day.
            "AND created_at > now() - interval '7 days' LIMIT 1"
        ),
        {"t": tenant_id},
    ).first() is not None


def _due_now(db: Session, tenant_id: int, last_sent: datetime | None, now: datetime, interval_days: int, schedule: Schedule) -> bool:
    slot = last_slot(db, tenant_id) if last_sent is not None else None
    return _is_due(last_sent, now, interval_days, schedule, slot) or (last_sent is None and _started(db, tenant_id))


def _delivery_state(
    db: Session, tenant_id: int, since: datetime | None, failures_since: datetime | None = None
) -> tuple[set[str], dict[str, int]]:
    """Addresses already emailed in the current period, and failed attempts per address (lower-cased).
    The period is everything after the last ``digest.sent`` row; only failures after ``failures_since`` (the
    last ``digest.failed`` round) count toward the give-up limit, so a retry round starts with a clean slate."""
    rows = db.execute(
        text(
            "SELECT action, payload, created_at FROM audit_logs WHERE tenant_id = :t "
            "AND action IN ('digest.recipient_sent', 'digest.recipient_failed') "
            "AND (CAST(:since AS timestamptz) IS NULL OR created_at > :since)"
        ),
        {"t": tenant_id, "since": since},
    ).fetchall()
    done: set[str] = set()
    failures: dict[str, int] = {}
    for action, payload, created_at in rows:
        try:
            address = str(json.loads(payload).get("to", "")).lower()
        except (ValueError, AttributeError):
            continue
        if action == "digest.recipient_sent":
            done.add(address)
        elif failures_since is None or created_at > failures_since:
            failures[address] = failures.get(address, 0) + 1
    return done, failures


def _deliver(db, tenant_id, org_login, cadence, interval_days, recipients, content, now, schedule) -> None:
    """Email each recipient not yet served this period, recording every attempt as its own audit row so a
    partial SMTP failure retries only the failed addresses (up to MAX_ATTEMPTS_PER_RECIPIENT) and an audit
    failure can only repeat one address. ``digest.sent`` closes the period -- and the cadence -- once no
    recipient is left to try and at least one was reached. If none was, ``digest.failed`` marks the round and
    the addresses are tried again after FAILURE_BACKOFF; the period stays open.

    Each row is committed, which releases the transaction-scoped slot, so the slot is re-taken after every
    recipient and this tenant is abandoned (a peer replica is delivering) if it can't be, with the state
    re-read each round so nothing a peer sent is sent again."""
    waiting_for_first_success = False
    attempted: set[str] = set()  # one try per address per tick; a failed one waits for the next tick
    while True:
        last_sent = _last_sent_at(db, tenant_id)
        if not _due_now(db, tenant_id, last_sent, now, interval_days, schedule):
            db.commit()  # a peer closed the period
            return
        last_failed = last_failed_at(db, tenant_id, last_sent)
        if last_failed is not None and now - last_failed < FAILURE_BACKOFF:
            db.commit()  # every address was given up on a moment ago; wait before trying them again
            return
        done, failures = _delivery_state(db, tenant_id, last_sent, last_failed)
        # A failed first attempt released the slot. If a peer delivered in
        # between, its first success fixes the cutoff for this entire period.
        peer_delivered = waiting_for_first_success and bool(done)
        if peer_delivered:
            content = digest_service.build_digest(
                db, tenant_id=tenant_id, org_login=org_login, period_label=cadence,
                last_sent=last_sent, interval_days=interval_days,
            )
        if not attempted or peer_delivered:
            subject = digest_service.render_subject(content)
            body = digest_service.render_text(content)
            cutoff = content.fixes_through.isoformat() if content.fixes_through else None
        pending = [
            a for a in recipients if a.lower() not in done and failures.get(a.lower(), 0) < MAX_ATTEMPTS_PER_RECIPIENT
        ]
        if not pending:
            if not done:
                # Nobody was reached: closing the period as "sent" would drop a whole cadence interval of
                # digest and make the audit log claim a delivery. Mark the failed round and retry after a back-off.
                audit_repo.write(
                    db,
                    actor="system:digest",
                    action="digest.failed",
                    target=org_login,
                    payload={"cadence": cadence, "recipients": 0, "attempted": len(recipients)},
                    tenant_id=tenant_id,
                )
                return
            audit_repo.write(
                db,
                actor="system:digest",
                action="digest.sent",
                target=org_login,
                payload={
                    "cadence": cadence, "recipients": len(done), "score": content.latest_score,
                    "fixes_through": cutoff,
                    "slot": _sending_slot(last_sent, interval_days, now, schedule, last_slot(db, tenant_id)).isoformat(),
                },
                tenant_id=tenant_id,
            )
            return
        untried = [a for a in pending if a.lower() not in attempted]
        if not untried:
            db.commit()  # failures left for the next tick; release the slot
            return
        address = untried[0]
        attempted.add(address.lower())
        try:
            email.send_email(address, subject, body)
            action = "digest.recipient_sent"
        except Exception:
            logger.exception("digest sweep: failed to email %s for tenant %d", address, tenant_id)
            action = "digest.recipient_failed"
        waiting_for_first_success = not done and action == "digest.recipient_failed"
        payload = {"to": address}
        if action == "digest.recipient_sent":
            payload["fixes_through"] = cutoff
        audit_repo.write(
            db, actor="system:digest", action=action, target=org_login, payload=payload, tenant_id=tenant_id
        )
        if not try_acquire_sweep_slot(db, _SWEEP_KEY, tenant_id):
            return
        # The commit released the connection; the retaken one may be another pooled connection without
        # this tenant's RLS context, which would hide the audit rows the next round reads.
        set_session_tenant(db, tenant_id)


def run_digest_sweep(db: Session) -> None:
    instance = _read_cadence()
    if instance is None and not db.execute(text("SELECT 1 FROM orgs WHERE digest_enabled IS TRUE LIMIT 1")).first():
        return
    if not email.is_configured():
        logger.info("digest sweep: cadence=%s but SMTP is not configured; nothing sent", instance)
        return

    now = datetime.now(timezone.utc)
    schedule = read_schedule()

    # tenants has no RLS (identity table) -- read freely, then scope per tenant below.
    tenants = db.execute(
        text(
            "SELECT t.id, o.github_login, o.digest_enabled, o.digest_recipients "
            "FROM tenants t JOIN orgs o ON o.id = t.org_id WHERE t.kind = 'org'"
        )
    ).fetchall()

    for tenant_id, org_login, digest_enabled, digest_recipients in tenants:
        cadence = effective_cadence(digest_enabled, instance)
        if cadence is None:
            continue
        interval_days = _CADENCE_DAYS[cadence]
        try:
            set_session_tenant(db, tenant_id)

            # Serialise the check-then-send window across replicas (see sweep_lock.py).
            if not try_acquire_sweep_slot(db, _SWEEP_KEY, tenant_id):
                continue

            # Read the last-sent marker *after* taking the slot -- another replica may have
            # sent and committed between this tick's tenant query and now.
            last_sent = _last_sent_at(db, tenant_id)
            if not _due_now(db, tenant_id, last_sent, now, interval_days, schedule):
                db.commit()  # release the advisory slot; not due yet
                continue

            recipients = recipients_for(db, tenant_id, digest_recipients)
            if not recipients:
                db.commit()  # release the advisory lock; nothing to do for this tenant
                continue

            content = digest_service.build_digest(
                db, tenant_id=tenant_id, org_login=org_login, period_label=cadence,
                last_sent=last_sent, interval_days=interval_days,
            )
            if content.is_empty:
                db.commit()
                continue

            _deliver(db, tenant_id, org_login, cadence, interval_days, recipients, content, now, schedule)
        except Exception:
            db.rollback()
            logger.exception("digest sweep: iteration failed for tenant %d", tenant_id)
