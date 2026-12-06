"""Periodically re-sync tenants whose activity_sync_cursors row has gone stale.

Reuses the install-time backfill job type (github.backfill_repo_events) unchanged --
gap-healing is that same job, triggered on a schedule instead of only at install time.

Also covers tenants with a connected installation but no cursor row at all -- meaning
the install-time backfill never got a job queued or never completed, with no other retry
mechanism. Treated as maximally stale, sourced from the installation row itself (see
_installation_account) since there's no cursor payload to read from.

Called from an asyncio background loop started in main.py's lifespan (see gap_heal_loop.py).
"""

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.orm import Session

from src.core.app_config import get_config
from src.core.db import set_session_tenant
from src.repositories import installation_repo
from src.services import backfill_service
from src.services.sweep_lock import has_blocking_job, try_acquire_sweep_slot
from src.services.token_resolution import NoGitHubTokenAvailable, resolve_org_token, resolve_personal_token

logger = logging.getLogger(__name__)

_JOB_TYPE = "github.backfill_repo_events"


def _read_stale_hours() -> int:
    raw = get_config("gap_heal_stale_hours", "6")
    try:
        return max(1, min(168, int(raw)))
    except ValueError:
        logger.warning("gap_heal_stale_hours %r is not an integer; using 6", raw)
        return 6


def _installation_account(db: Session, *, kind: str, org_id: int | None, personal_user_id: int | None) -> tuple[str | None, str | None]:
    """Resolve (account_login, account_type) for a tenant that has no activity_sync_cursors
    row yet -- the only source for that shape without a prior successful backfill is the
    connected installation itself. Returns (None, None) if none is connected."""
    installations = (
        installation_repo.list_for_org(db, org_id)
        if kind == "org"
        else installation_repo.list_for_user(db, personal_user_id)
    )
    installed = [i for i in installations if i.installation_id is not None]
    if not installed:
        return None, None
    return installed[0].account_login, installed[0].account_type


def run_gap_heal_sweep(db: Session) -> None:
    stale_hours = _read_stale_hours()
    cutoff = datetime.now(timezone.utc) - timedelta(hours=stale_hours)

    # tenants has no RLS of its own (it's the tenant identity table, not tenant-scoped data --
    # see migration 0030's table list), so this read needs no session tenant context.
    tenants = db.execute(text("SELECT id, kind, org_id, personal_user_id FROM tenants")).fetchall()

    for tenant_id, kind, org_id, personal_user_id in tenants:
        # activity_sync_cursors is RLS-enabled -- this must be set before reading this
        # tenant's own cursor row, one tenant at a time (see set_session_tenant's docstring).
        set_session_tenant(db, tenant_id)
        cursor_row = db.execute(
            text(
                "SELECT account_login, account_type, last_synced_at FROM activity_sync_cursors "
                "WHERE tenant_id = :tenant_id"
            ),
            {"tenant_id": tenant_id},
        ).fetchone()
        if cursor_row is None:
            # No cursor row means the install-time backfill never got a job queued or never
            # completed, with no other retry mechanism. Treat as maximally stale and give it
            # the same one-shot enqueue a stale cursor would get.
            account_login, account_type = _installation_account(
                db, kind=kind, org_id=org_id, personal_user_id=personal_user_id
            )
            if account_login is None:
                continue
        else:
            account_login, account_type, last_synced_at = cursor_row
            if last_synced_at is not None and last_synced_at >= cutoff:
                continue
        # Acquired before the active-job check so the whole check-then-enqueue window for
        # this tenant is mutually exclusive across concurrent sweep passes -- a losing
        # process skips this tenant this tick rather than re-deriving a stale answer.
        if not try_acquire_sweep_slot(db, _JOB_TYPE, tenant_id):
            continue
        if has_blocking_job(db, _JOB_TYPE, tenant_id, cutoff):
            db.commit()  # nothing to persist; releases the advisory lock promptly
            continue

        try:
            if kind == "org":
                token = resolve_org_token(db, org_id=org_id, account_login=account_login, client_token=None, for_job=True, read_only=True)
            else:
                token = resolve_personal_token(
                    db, owner_user_id=personal_user_id, account_login=account_login, client_token=None, for_job=True, read_only=True
                )
            backfill_service.enqueue(
                db, tenant_id=tenant_id, account_login=account_login, account_type=account_type, token=token
            )
        except NoGitHubTokenAvailable as exc:
            db.commit()  # nothing to persist; releases the advisory lock promptly
            logger.warning("gap-heal sweep skipping %s (tenant %d): %s", account_login, tenant_id, exc)
        except Exception:
            # A DB-level error here would leave this shared Session's transaction aborted --
            # roll back so the sweep can keep going for the remaining tenants.
            db.rollback()
            logger.exception("gap-heal sweep failed to enqueue a backfill for %s (tenant %d)", account_login, tenant_id)
