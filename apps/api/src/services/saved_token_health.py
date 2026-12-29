"""Health probe for saved GitHub PATs (#1739).

An expired or revoked PAT was only discovered when a scan or job failed. This asks GitHub (``GET /user``, which every
token type can call) whether the token still works, reads its scopes and expiry from the response headers, and
records the result on the ``saved_tokens`` row. It runs when a token is saved and then on a slow fixed schedule
(``saved_token_health_loop``); Settings shows the result and the notification feed warns before the token dies.

Never raises on a bad token: "invalid" and "unknown" are results. The GitHub call is made without holding a database
transaction, and a result is dropped if the token was re-saved while the probe was running."""

import logging
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx
from cryptography.fernet import InvalidToken
from sqlalchemy import text, update
from sqlalchemy.orm import Session

from src.core._crypto import decrypt_job_token
from src.core.config import settings
from src.core.db import SavedToken, Tenant, set_session_tenant

logger = logging.getLogger(__name__)

_TIMEOUT_SECONDS = 10
# GitHub's own header for a token that expires, e.g. "2026-12-31 00:00:00 UTC". Absent for a token that never does.
# Some tokens send a numeric offset instead of the "UTC" name ("2026-12-31 14:05:00 -0500"), which go-github also
# parses; both forms name the same instant.
_EXPIRY_HEADER = "github-authentication-token-expiration"
# ``"%Y-%m-%d %H:%M:%S UTC"`` names UTC by name (strptime leaves it naive, so it is pinned to UTC below);
# ``"%Y-%m-%d %H:%M:%S %z"`` carries a numeric offset that strptime makes tz-aware, so it is converted to UTC.
_EXPIRY_FORMATS = (("%Y-%m-%d %H:%M:%S UTC", False), ("%Y-%m-%d %H:%M:%S %z", True))


@dataclass(frozen=True)
class Probe:
    status: str  # "ok" | "invalid" | "unknown"
    scopes: str | None = None
    expires_at: datetime | None = None
    error: str | None = None


def _parse_expiry(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    for fmt, aware in _EXPIRY_FORMATS:
        try:
            parsed = datetime.strptime(text, fmt)
        except ValueError:
            continue
        return parsed.astimezone(timezone.utc) if aware else parsed.replace(tzinfo=timezone.utc)
    return None


def probe_token(token: str) -> Probe:
    try:
        response = httpx.get(
            f"{settings.github_api_base}/user",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        return Probe("unknown", error=f"Could not reach GitHub ({type(exc).__name__}).")
    if response.status_code == 401:
        return Probe("invalid", error="GitHub rejected the token: it is expired, revoked or wrong.")
    if response.status_code != 200:
        # Rate limits, a GitHub outage or an SSO block say nothing about the token itself.
        return Probe("unknown", error=f"GitHub answered {response.status_code}, so the token could not be checked.")
    scopes = response.headers.get("x-oauth-scopes", "").strip()
    return Probe("ok", scopes=scopes or None, expires_at=_parse_expiry(response.headers.get(_EXPIRY_HEADER)))


def probe_encrypted(encrypted_token: str) -> Probe:
    try:
        token = decrypt_job_token(encrypted_token, settings.job_secret_key.get_secret_value())
    except InvalidToken:
        return Probe("invalid", error="The saved token cannot be decrypted with the current JOB_SECRET_KEY. Save it again.")
    return probe_token(token)


def record(db: Session, row_id: int, tenant_id: int | None, probed_ciphertext: str, probe: Probe) -> None:
    """Store `probe` on the row, unless it was deleted or re-saved (a different ciphertext) since it was read.
    ``updated_at`` is left alone: it means "the token was changed", which a probe does not do."""
    if tenant_id is not None:
        set_session_tenant(db, tenant_id)  # saved_tokens' write policy checks the row's tenant
    else:
        db.info.pop("tenant_id", None)  # a row with no tenant is only visible without one
    row = db.get(SavedToken, row_id)
    if row is None or row.encrypted_token != probed_ciphertext:
        db.rollback()
        return
    now = datetime.now(timezone.utc)
    values: dict = {
        "health_status": probe.status,
        "health_checked_at": now,
        "health_error": probe.error,
        "updated_at": SavedToken.updated_at,
    }
    # An expiry learned now dates the feed's expiring warning (a token saved long ago may first reveal one inside
    # the warning window), so it counts as a change like a new status does.
    newly_learned_expiry = probe.status == "ok" and probe.expires_at is not None and row.expires_at is None
    if row.health_status != probe.status or newly_learned_expiry:
        values["health_changed_at"] = now
    if probe.status == "ok":  # an inconclusive probe must not erase what an earlier one learned
        values["scopes"] = probe.scopes
        values["expires_at"] = probe.expires_at
    # The ciphertext is part of the predicate: a re-save between the read above and here wins, and this result
    # (about the old token) is dropped.
    db.execute(update(SavedToken).where(SavedToken.id == row_id, SavedToken.encrypted_token == probed_ciphertext).values(**values))
    db.commit()


def check_saved_token(db: Session, row: SavedToken) -> None:
    """Probe one saved token and record the result. Best effort: a failure is logged, never raised, because the
    caller (saving a token) must not fail on a health check."""
    row_id, tenant_id, encrypted = row.id, row.tenant_id, row.encrypted_token
    db.rollback()  # reading the expired row opened a transaction; none may stay open while GitHub answers
    try:
        record(db, row_id, tenant_id, encrypted, probe_encrypted(encrypted))
    except Exception:
        logger.exception("saved token health probe failed for row %s", row_id)
        db.rollback()


def run_saved_token_health_sweep(db: Session) -> None:
    """Probe every saved token. One transaction reads them, none is open while GitHub answers."""
    db.info.pop("tenant_id", None)
    rows = [(r.id, r.tenant_id, r.encrypted_token) for r in db.query(SavedToken).filter(SavedToken.tenant_id.is_(None))]
    # saved_tokens is tenant-isolated (RLS): read each tenant's rows with that tenant set.
    for tenant_id in [t for (t,) in db.query(Tenant.id).filter(Tenant.kind == "org").order_by(Tenant.id)]:
        db.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant_id)})
        rows += [
            (r.id, r.tenant_id, r.encrypted_token)
            for r in db.query(SavedToken).filter(SavedToken.tenant_id == tenant_id)
        ]
    db.rollback()
    for row_id, tenant_id, encrypted in rows:
        try:
            record(db, row_id, tenant_id, encrypted, probe_encrypted(encrypted))
        except Exception:
            logger.exception("saved token health probe failed for row %s", row_id)
            db.rollback()
