"""GitHub App webhook receiver: POST /webhooks/github verifies X-Hub-Signature-256 and
handles installation.deleted (purge), installation.new_permissions_accepted
(permissions refresh) and installation.suspend/unsuspend (recorded, and suspension and
uninstall are announced). installation.created is deliberately a no-op. A bounded set of other event types is durably queued for apps/worker's
event-processor fleet.
"""

import hashlib
import hmac
import json
import logging
import uuid
from datetime import datetime, timezone

import anyio
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.core.db import Org, SessionLocal, User, WebhookDelivery, get_db, set_session_tenant
from src.core.rate_limit import rate_limit
from src.core.redis_client import get_redis_client
from src.repositories import (
    audit_repo,
    automation_settings_repo,
    installation_repo,
    notification_repo,
    notification_snooze_repo,
    org_repo,
    pending_installation_repo,
    repo_move_repo,
    security_alert_repo,
    waiver_repo,
)
from src.services import github_app, github_app_credentials, notifications, webhook_rejections
from src.services.sweep_lock import lock_repository_alert_writer

logger = logging.getLogger(__name__)

router = APIRouter()

# Two families of durably-queued event types (X-GitHub-Event header names, not GitHub
# Events API `type` strings, hence "create" not "CreateEvent"):
#   - Activity Feed events (push/pull_request/issues/release/create) -- normalized into
#     repo_events/repo_event_daily_counts.
#   - Security alert events (dependabot_alert/code_scanning_alert/secret_scanning_alert)
#     -- normalized into security_alerts. Requires the App's Dependabot/Code scanning/
#     Secret scanning alerts: read permissions -- see docs/self-hosting.md.
#   - Org membership / repo access events (member/organization) -- normalized into
#     org_members/repo_collaborators. Requires the App's Members: read permission.
# An ingested event accumulates in webhook_deliveries with status="queued" until its
# consumer exists -- that's the expected handoff state, not a bug.
#
# membership/team are deliberately NOT subscribed: team-based repo access normalization
# doesn't exist yet, and ingesting them anyway had no bound. Re-add once that consumer exists.
_INGESTED_EVENT_TYPES = {
    "push",
    "pull_request",
    "issues",
    "release",
    "create",
    "dependabot_alert",
    "code_scanning_alert",
    "secret_scanning_alert",
    "member",
    "organization",
}

# Subscribed but handled inline instead of queued (see the `repository` branch in the receiver). The App
# only receives events it subscribes to, so every registration path (the manifest flow, the Settings status
# page) must use this full set, not just the queued one.
_HANDLED_EVENT_TYPES = {"repository"}
# installation_target (a personal account rename) is handled too but not listed: GitHub does not document that a
# manifest accepts it, and a rejected name would break App creation. GitHub sign-in applies the rename as well.
SUBSCRIBED_EVENT_TYPES = _INGESTED_EVENT_TYPES | _HANDLED_EVENT_TYPES

# Redis Stream key the ingestion path XADDs onto; the worker's consumer group reads
# from this same key.
_WEBHOOK_STREAM_KEY = "webhook_events"

# Approximate cap so the stream can't grow unbounded if the consumer group ever falls
# behind or stops -- the webhook_deliveries row (not the stream entry) is the real
# source of truth; webhook_requeue_sweep.py's staleness check recovers a row trimmed
# before consumption. 50k is generous headroom; the recovery sweep protects against
# real data loss, not this trim.
_WEBHOOK_STREAM_MAXLEN = 50_000

# GitHub caps webhook deliveries around 25MB; refuse anything larger long before that
# so a body this endpoint (unauthenticated until the signature check passes) can't be
# used to exhaust memory. Enforced by counting streamed bytes, not Content-Length.
_MAX_BODY_BYTES = 5 * 1024 * 1024


async def _read_bounded_body(request: Request) -> bytes:
    chunks = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > _MAX_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Webhook payload too large")
        chunks.append(chunk)
    return b"".join(chunks)


def _verify_signature(raw_body: bytes, signature_header: str | None, secret: str) -> bool:
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    provided = signature_header.removeprefix("sha256=")
    # Compare as bytes, not str — hmac.compare_digest raises TypeError on a str with
    # non-ASCII characters (attacker-controlled here), which would otherwise 500.
    return hmac.compare_digest(expected.encode(), provided.encode("utf-8", errors="replace"))


# Throttles only requests that fail the signature check (junk traffic). Validly signed
# deliveries are never limited: GitHub's egress IPs are shared across many installations and
# a dropped delivery is not retried automatically.
_failed_signature_limit = rate_limit(max_requests=120, window_seconds=60)


@router.post("/webhooks/github")
async def github_webhook(request: Request, background: BackgroundTasks, db: Session = Depends(get_db)):
    # May read the stored App from the database (cached a few seconds): off the event loop.
    secret = await anyio.to_thread.run_sync(github_app_credentials.webhook_secret)
    if not secret:
        raise HTTPException(status_code=503, detail="GitHub webhook secret not configured")

    signature = request.headers.get("X-Hub-Signature-256")
    if not signature or not signature.startswith("sha256="):
        # Cheap reject before streaming the body: unsigned traffic never costs a 5MB read.
        _failed_signature_limit(request)  # first: a flood past the limit must not cost Redis I/O
        await anyio.to_thread.run_sync(webhook_rejections.record_rejection)
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    raw_body = await _read_bounded_body(request)
    if not _verify_signature(raw_body, signature, secret):
        _failed_signature_limit(request)  # first: a flood past the limit must not cost Redis I/O
        await anyio.to_thread.run_sync(webhook_rejections.record_rejection)
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    try:
        payload = json.loads(raw_body)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Malformed webhook payload")
    if not isinstance(payload, dict):
        # Valid JSON but not an object ([], null, "x", 1): every handler below calls payload.get().
        raise HTTPException(status_code=400, detail="Malformed webhook payload")

    event = request.headers.get("X-GitHub-Event", "")
    delivery_id = request.headers.get("X-GitHub-Delivery", "")

    # Everything past this point is blocking I/O (Postgres commits, a synchronous Redis XADD with a
    # 2s timeout). Run it in a worker thread so a slow dependency stalls this one delivery, not
    # every in-flight request (health checks included) on the event loop.
    announce: list[tuple] = []
    await anyio.to_thread.run_sync(_dispatch_event, db, event, delivery_id, raw_body, payload, announce)
    for args in announce:
        background.add_task(_announce_access, *args)

    return {"ok": True}


def _dispatch_event(
    db: Session, event: str, delivery_id: str, raw_body: bytes, payload: dict, announce: list[tuple] | None = None
) -> None:
    """Act on one verified webhook delivery. Synchronous: callers run it off the event loop. Handlers add
    ``_announce_access`` arguments to ``announce``, sent after the response."""
    announce = [] if announce is None else announce
    if event == "installation" and payload.get("action") == "deleted":
        _handle_installation_deleted(db, payload, announce)
    elif event == "installation" and payload.get("action") == "new_permissions_accepted":
        _handle_installation_permissions_accepted(db, payload)
    elif event == "installation" and payload.get("action") in {"suspend", "unsuspend"}:
        _apply_once(db, raw_body, "installation.suspension", lambda: _handle_installation_suspension(db, payload, announce))
    elif event == "installation" and payload.get("action") == "created":
        _handle_installation_created(db, payload)
    # installation.created only records a *notice* (pending_installations): rows are still only ever written to
    # github_installations by the authenticated sync endpoints, which independently verify the installation_id
    # genuinely belongs to the claimed account, and that the caller is a live GitHub admin of it, before
    # persisting. Creating a row from this webhook would trust GitHub's payload alone to decide which Clevis
    # org/user it belongs to, with no ownership check.
    #
    # installation_repositories has nothing to sync yet -- github_installations tracks
    # the installation itself, not per-repo access. Accepted (200) so GitHub doesn't retry.
    elif event == "installation_target" and payload.get("action") == "renamed" and payload.get("target_type") == "User":
        _apply_once(db, raw_body, "installation_target", lambda: _handle_personal_account_renamed(db, payload))
    elif event == "repository" and payload.get("action") == "publicized":
        _apply_once(db, raw_body, "repository.publicized", lambda: _handle_repository_publicized(db, payload))
    elif event == "repository" and payload.get("action") in {"renamed", "transferred"}:
        _apply_once(db, raw_body, "repository", lambda: _handle_repository_moved(db, payload))
    elif event == "repository" and payload.get("action") == "deleted":
        # Nothing opts the name into automations or holds open alerts once the repository is gone; close now
        # rather than when the next backfill notices (~a month).
        _apply_once(db, raw_body, "repository.deleted", lambda: _handle_repository_deleted(db, payload))
    elif event in _INGESTED_EVENT_TYPES:
        if event == "organization" and payload.get("action") == "renamed":
            _apply_once(db, raw_body, "organization", lambda: _handle_organization_renamed(db, payload))
        _handle_ingested_event(db, event, delivery_id, raw_body, payload)


# How long a *completed* rename/move delivery is remembered. GitHub redelivers within days, so a week covers its
# retries and keeps the Redis keys few (renames are rare). The cost: a rename whose signed body is byte-identical
# to one applied within this window (an org renamed A->B, back to A, and to B again) is ignored the second time,
# since GitHub's payload carries no timestamp to tell it from a replay, and the org keeps its previous login.
_APPLIED_DELIVERY_TTL_SECONDS = 7 * 24 * 3600
# An attempt that is still running holds a short "applying" mark. It only keeps a duplicate delivery from racing
# the first, and it expires by itself, so an attempt that died (process killed, Redis delete failed) is retryable
# on the next delivery instead of looking applied for a week.
_APPLYING_TTL_SECONDS = 300


def _apply_once(db: Session, raw_body: bytes, scope: str, apply) -> None:
    """Run an inline webhook handler unless this exact signed body was already applied.

    Keyed by a hash of the verified body, not X-GitHub-Delivery: that header is not covered by the
    signature, so a replayed old delivery could carry any id. `scope` is the handler that was selected (the event
    header is not signed either), so a body first sent under the wrong event name cannot mark it applied for the
    right handler. Without this, replaying an old
    ``organization.renamed`` would rename the org back. The long-lived "applied" mark is written only after
    the handler's changes are committed, and only when the handler did not report ``False`` (a conflict that
    may clear later, which must stay retryable); while it runs a short "applying" mark, owned by this attempt,
    stops a concurrent duplicate. If Redis can't be reached the handler still runs (the behaviour before this
    check). Known limit: an attempt that outlives the applying mark's TTL can overlap a retry; the mark is
    sized far above a handler's runtime, and the owner check keeps the late attempt from clearing the retry's mark.
    """
    digest = hashlib.sha256(raw_body).hexdigest()
    applied_key, applying_key = f"webhook:applied:{scope}:{digest}", f"webhook:applying:{scope}:{digest}"
    owner = uuid.uuid4().hex
    try:
        client = get_redis_client()
        if client.exists(applied_key):
            logger.info("Ignoring an already-applied rename/move webhook delivery")
            return
        if not client.set(applying_key, owner, nx=True, ex=_APPLYING_TTL_SECONDS):
            # Another attempt is running, or one died within the mark's lifetime: answer so GitHub redelivers
            # instead of treating a rename that may never have been applied as done.
            logger.info("A rename/move webhook delivery is already being applied; asking for a redelivery")
            raise HTTPException(status_code=503, detail="This delivery is being processed; retry shortly")
    except HTTPException:
        raise
    except Exception:
        logger.warning("Could not check webhook replay state in Redis; applying the delivery", exc_info=True)
        apply()
        return

    def release() -> None:
        # Only our own mark: after its TTL a retry may hold it, and clearing that one would let a third attempt in.
        try:
            if client.get(applying_key) in (owner, owner.encode()):
                client.delete(applying_key)
        except Exception:
            logger.warning("Could not clear the webhook applying mark; it expires on its own", exc_info=True)

    try:
        try:
            already_applied = client.exists(applied_key)  # applied while we were taking the mark
        except Exception:
            logger.warning("Could not re-check webhook replay state in Redis; applying the delivery", exc_info=True)
            already_applied = False
        if already_applied:
            logger.info("Ignoring an already-applied rename/move webhook delivery")
            return
        done = apply() is not False
        db.commit()  # the rename is durable before it is recorded as applied
        if done:
            try:
                client.set(applied_key, "1", ex=_APPLIED_DELIVERY_TTL_SECONDS)
            except Exception:
                logger.warning("Could not record the applied webhook delivery in Redis", exc_info=True)
    finally:
        release()


def _resolve_event_installation_id(payload: dict) -> int | None:
    installation_id = (payload.get("installation") or {}).get("id")
    if not isinstance(installation_id, int) or isinstance(installation_id, bool):
        return None
    return installation_id


def _handle_ingested_event(db: Session, event: str, delivery_id: str, raw_body: bytes, payload: dict) -> None:
    installation_id = _resolve_event_installation_id(payload)

    tenant_id = None
    if installation_id is not None:
        # SECURITY DEFINER lookup -- this receiver never has an authenticated session,
        # so it never has app.tenant_id set to look this up the normal way.
        tenant_id = db.execute(
            text("SELECT resolve_installation_tenant_id(:installation_id)"), {"installation_id": installation_id}
        ).scalar()

    row = WebhookDelivery(
        tenant_id=tenant_id,
        delivery_id=delivery_id,
        event_type=event,
        installation_id=installation_id,
        payload=raw_body,
        status="queued",
    )
    db.add(row)
    db.commit()
    db.refresh(row)

    try:
        client = get_redis_client()
        client.xadd(
            _WEBHOOK_STREAM_KEY,
            {
                "delivery_row_id": row.id,
                "event_type": event,
                "tenant_id": tenant_id if tenant_id is not None else "",
            },
            maxlen=_WEBHOOK_STREAM_MAXLEN,
            approximate=True,
        )
    except Exception:
        # A transient Redis blip isn't GitHub's retry problem -- the payload is already
        # durably stored above. Mark it so the re-enqueue sweep can find it; still 200 to GitHub.
        logger.exception("Failed to enqueue webhook_deliveries row %s onto Redis stream %s", row.id, _WEBHOOK_STREAM_KEY)
        # Conditional: if XADD raised after Redis accepted the entry (a client timeout), the worker may already
        # have set the row to processed, and an unconditional write would send it through the requeue sweep again.
        db.query(WebhookDelivery).filter(WebhookDelivery.id == row.id, WebhookDelivery.status == "queued").update(
            {"status": "queue_failed"}, synchronize_session=False
        )
        db.commit()


def _handle_installation_permissions_accepted(db: Session, payload: dict) -> None:
    """An org owner approved the App's updated permission request on GitHub. The payload
    carries the full `installation` object including its now-current `permissions` dict —
    persist it so the "some automations need extra access" notice clears on its own."""
    installation = payload.get("installation") or {}
    installation_id = installation.get("id")
    if not isinstance(installation_id, int) or isinstance(installation_id, bool):
        logger.warning("installation.new_permissions_accepted has a missing/non-integer id: %r", installation_id)
        return
    permissions = installation.get("permissions")
    if not isinstance(permissions, dict):
        logger.warning("installation.new_permissions_accepted %s has no permissions object", installation_id)
        return

    updated, changed = installation_repo.update_permissions(db, installation_id=installation_id, permissions=permissions)
    if changed:
        # Tokens minted before the grant lack the new permission: stop handing them out (this installation only).
        github_app.forget_installation_tokens(installation_id)
    # Only write an audit entry when permissions actually changed -- GitHub redelivers
    # webhooks on retry, and without this check a redelivery would write a duplicate audit
    # row for the same approval. permissions_synced_at is still bumped either way.
    if updated and changed:
        # update_permissions already set the session tenant context via the SECURITY
        # DEFINER resolver; re-read it here so the audit row is attributed under RLS.
        tenant_id = db.execute(
            text("SELECT resolve_installation_tenant_id(:iid)"), {"iid": installation_id}
        ).scalar()
        audit_repo.write(
            db,
            actor="github-webhook",
            action="installation.permissions_accepted",
            target=str(installation_id),
            payload={"installation_id": installation_id, "permissions": permissions},
            tenant_id=tenant_id,
        )


def _as_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _as_login(value: object) -> str | None:
    return value[:100] if isinstance(value, str) and value else None


def _handle_installation_created(db: Session, payload: dict) -> None:
    """Remember an organization installation nobody has connected, so Settings can offer it to the owner who
    approved it and tell the member who asked for it what is still needed. Only a notice: no org, membership or
    installation row is created here (see the note in ``_dispatch_event``)."""
    installation = payload.get("installation") or {}
    installation_id = _as_int(installation.get("id"))
    account = installation.get("account") or {}
    login = _as_login(account.get("login"))
    # A personal installation always reaches the Setup URL in its owner's own browser; only organizations can be
    # approved by someone else and then never reach Clevis.
    if installation_id is None or login is None or account.get("type") != "Organization":
        return
    already_connected = db.execute(
        text("SELECT resolve_installation_tenant_id(:installation_id)"), {"installation_id": installation_id}
    ).scalar()
    if already_connected is not None:
        return
    sender, requester = payload.get("sender") or {}, payload.get("requester") or {}
    pending_installation_repo.record(
        db,
        installation_id=installation_id,
        account_login=login,
        account_id=_as_int(account.get("id")),
        sender_github_id=_as_int(sender.get("id")),
        sender_login=_as_login(sender.get("login")),
        requester_github_id=_as_int(requester.get("id")),
        requester_login=_as_login(requester.get("login")),
    )


def _handle_organization_renamed(db: Session, payload: dict) -> bool | None:
    """Apply a GitHub org rename now instead of at the next admin sign-in. Only an org Clevis already knows by
    its stable GitHub id is touched; an unknown id is ignored (never creates an org)."""
    organization = payload.get("organization") or {}
    org_id = _as_int(organization.get("id"))
    new_login = _as_login(organization.get("login"))
    if org_id is None or new_login is None:
        logger.warning("organization.renamed webhook has no usable organization id/login")
        return
    org = org_repo.get_by_org_id(db, org_id)
    if org is None:
        return
    holder = org_repo.get_by_login_ci(db, new_login)
    if holder is not None and holder.id != org.id:
        # The new login is already another connected org's row (whatever GitHub id it has, or none yet); renaming
        # onto it would either reuse that org's tenant or trip the unique GitHub-id constraint.
        logger.warning("organization.renamed to %r conflicts with another connected org; not applied", new_login)
        return False  # may clear when that org is renamed away: leave the delivery retryable
    org_repo.get_or_create(db, new_login, org_id)


def _handle_personal_account_renamed(db: Session, payload: dict) -> None:
    """A personal account was renamed: move its connection to the new login. Only the user whose installation this
    is and whose GitHub id is the renamed account's is touched."""
    installation_id = _resolve_event_installation_id(payload)
    account = payload.get("account") or {}
    account_id, new_login = _as_int(account.get("id")), _as_login(account.get("login"))
    if installation_id is None or account_id is None or new_login is None:
        logger.warning("installation_target.renamed webhook has no usable installation/account")
        return
    user = db.query(User).filter(User.github_user_id == account_id).first()
    if user is None:
        return
    user.github_login = new_login
    db.commit()
    installation_repo.rename_personal_account(db, user.id, new_login, installation_id=installation_id)


def _repository_full_name(repository: dict) -> str | None:
    """``owner/name`` from a repository object: its full_name, or the owner login and name when that is absent."""
    repo = repository.get("full_name")
    if not repo:
        owner = _as_login((repository.get("owner") or {}).get("login"))
        name = _as_login(repository.get("name"))
        repo = f"{owner}/{name}" if owner and name else None
    return repo if isinstance(repo, str) and repo.count("/") == 1 and all(repo.split("/")) else None


def _handle_repository_publicized(db: Session, payload: dict) -> bool:
    installation_id = _resolve_event_installation_id(payload)
    repo = _repository_full_name(payload.get("repository") or {})
    if installation_id is None or repo is None:
        return False
    tenant_id = db.execute(
        text("SELECT resolve_installation_tenant_id(:installation_id)"), {"installation_id": installation_id}
    ).scalar()
    if tenant_id is None:
        return False
    sender = _as_login((payload.get("sender") or {}).get("login"))
    lock_repository_alert_writer(db, tenant_id)
    audit_repo.write(
        db, tenant_id=tenant_id, actor=sender or "unknown", action="repository.made_public",
        target=repo, payload={"installation_id": installation_id},
    )
    return True


def _handle_repository_deleted(db: Session, payload: dict) -> bool:
    """A repository was deleted: turn off its automation opt-ins, close its open alerts (inferred, marked
    ``closed_by_sync``) and expire its alert sync records, so a later repository reusing the name neither inherits
    the opt-ins nor reads as already synced. Waivers scoped to the name are left alone: whether a waiver should
    survive a repo name is a policy question (issue #2513 leaves it to the maintainers)."""
    installation_id = _resolve_event_installation_id(payload)
    repo = _repository_full_name(payload.get("repository") or {})
    if installation_id is None or repo is None:
        logger.warning("repository.deleted webhook has no usable installation/repository")
        return False
    tenant_id = db.execute(
        text("SELECT resolve_installation_tenant_id(:installation_id)"), {"installation_id": installation_id}
    ).scalar()
    if tenant_id is None:
        return False
    lock_repository_alert_writer(db, tenant_id)
    db.execute(text(f"SET LOCAL app.tenant_id = {int(tenant_id)}"))
    disabled = automation_settings_repo.disable_all(db, tenant_id, repo)
    closed = security_alert_repo.close_for_deleted_repo(db, tenant_id, repo)
    sender = _as_login((payload.get("sender") or {}).get("login"))
    audit_repo.write(
        db, tenant_id=tenant_id, actor=sender or "unknown", action="repository.deleted",
        target=repo, payload={"installation_id": installation_id, "opt_ins_disabled": disabled, "alerts_closed": closed},
    )
    db.commit()
    if disabled or closed:
        logger.info("repository %s deleted: %d automation opt-ins disabled, %d open alerts closed", repo, disabled, closed)
    return True


def _handle_repository_moved(db: Session, payload: dict) -> None:
    """A repository was renamed or transferred: waivers (by repo name) and automation opt-ins (by ``owner/name``)
    are keyed by strings, so move them to the new name or they silently stop applying. Not queued: nothing
    downstream consumes ``repository`` events."""
    installation_id = _resolve_event_installation_id(payload)
    repository = payload.get("repository") or {}
    new_name = _as_login(repository.get("name"))
    new_owner = _as_login((repository.get("owner") or {}).get("login"))
    if installation_id is None or new_name is None or new_owner is None:
        logger.warning("repository.%s webhook has no usable installation/repository", payload.get("action"))
        return
    tenant_id = db.execute(
        text("SELECT resolve_installation_tenant_id(:installation_id)"), {"installation_id": installation_id}
    ).scalar()
    if tenant_id is None:
        return
    # SET LOCAL: RLS context for these writes ends with this commit.
    db.execute(text(f"SET LOCAL app.tenant_id = {int(tenant_id)}"))
    repo_id = _as_int(repository.get("id"))
    changes = payload.get("changes") or {}
    old_name = _as_login(((changes.get("repository") or {}).get("name") or {}).get("from"))
    if old_name is None and repo_id is not None and payload.get("action") == "transferred":
        # A transfer that also renames carries no changes.repository: take the name the repo last moved to.
        known = repo_move_repo.last_known_name(db, tenant_id, repo_id)
        old_name = known.split("/", 1)[1] if known else None
    old_name = old_name or new_name
    old_owner_obj = ((changes.get("owner") or {}).get("from") or {})
    old_owner = _as_login((old_owner_obj.get("user") or old_owner_obj.get("organization") or {}).get("login")) or new_owner
    if (old_owner, old_name) == (new_owner, new_name):
        return
    final_full = f"{new_owner}/{new_name}"
    if repo_id is not None:
        # Follows moves already recorded, so an event delivered after a later one still lands on the final name.
        recorded = repo_move_repo.record(db, tenant_id, repo_id, f"{old_owner}/{old_name}".lower(), final_full.lower())
        if recorded != final_full.lower():
            final_full = recorded
    final_name = final_full.split("/", 1)[1]
    waivers = waiver_repo.rename_repo(db, tenant_id, old_name, final_name) if old_name.lower() != final_name.lower() else 0
    old_full = f"{old_owner}/{old_name}"
    opt_ins = automation_settings_repo.rename_repo(db, tenant_id, old_full, final_full)
    notification_snooze_repo.rename_repo(db, tenant_id, old_full, final_full)
    security_alert_repo.rename_repo(db, tenant_id, old_full, final_full)
    # A filter entry is a bare name or "owner/name"; follow whichever of the two changed.
    lowered = {
        old.lower(): new for old, new in ((old_name, final_name), (old_full, final_full)) if old.lower() != new.lower()
    }
    notification_repo.rewrite_repo_globs(db, tenant_id, lowered.get)
    db.commit()
    if waivers or opt_ins:
        logger.info(
            "repository %s/%s moved to %s: %d waivers, %d automation opt-ins updated",
            old_owner, old_name, final_full, waivers, opt_ins,
        )


def _sender(payload: dict) -> str:
    return _as_login((payload.get("sender") or {}).get("login")) or "someone on GitHub"


def _current_suspension(installation_id: int, payload: dict) -> tuple[datetime | None, bool, bool, str]:
    """(suspended since, is that GitHub's own timestamp, was GitHub asked, who suspended it). GitHub's current answer is used so a late
    or redelivered suspend/unsuspend cannot leave the wrong state; the signed event when GitHub cannot be asked."""
    try:
        installation = github_app.get_installation(installation_id)
        since = installation["suspended_at"]
        by = (installation.get("suspended_by") or {}).get("login") or "someone on GitHub"
        return (datetime.fromisoformat(since) if since else None), True, True, by
    except Exception:
        logger.warning("could not read installation %s; trusting the event", installation_id, exc_info=True)
    if payload.get("action") != "suspend":
        return None, True, False, _sender(payload)
    since = (payload.get("installation") or {}).get("suspended_at")
    if isinstance(since, str):
        return datetime.fromisoformat(since), True, False, _sender(payload)
    return datetime.now(timezone.utc), False, False, _sender(payload)


def _handle_installation_suspension(db: Session, payload: dict, announce: list[tuple]) -> bool:
    """Returns False when GitHub could not be asked, so a redelivery checks again instead of being ignored."""
    installation_id = _resolve_event_installation_id(payload)
    if installation_id is None:
        logger.warning("installation.%s webhook has a missing/non-integer installation.id", payload.get("action"))
        return True
    installation_repo.lock_installation(db, installation_id)
    since, exact, confirmed, suspended_by = _current_suspension(installation_id, payload)
    tenant_id = installation_repo.set_suspended(db, installation_id, since, actor="github-webhook", exact=exact)
    if tenant_id is None:
        return confirmed
    github_app.forget_installation_tokens(installation_id)
    if since is not None:
        announce.append((tenant_id, "suspended", suspended_by))
    return confirmed


def _announce_access(tenant_id: int, what: str, sender: str) -> None:
    """Message the org's ``app_access_lost`` destinations, on an own session since this runs after the response."""
    try:
        with SessionLocal() as db:
            set_session_tenant(db, tenant_id)
            org_login = db.query(Org.github_login).filter(Org.tenant_id == tenant_id).scalar()
            if org_login is not None:  # a personal installation has no org to tell
                notifications.notify_app_access_lost(db, tenant_id, org_login, what, sender)
    except Exception:
        logger.exception("could not announce that tenant %s's installation was %s", tenant_id, what)


def disconnecting_key(installation_id: int) -> str:
    """Set while an admin's Disconnect in Clevis is uninstalling the App: not news to announce."""
    return f"installation:disconnecting:{installation_id}"


def _disconnecting_from_clevis(installation_id: int) -> bool:
    try:
        return bool(get_redis_client().exists(disconnecting_key(installation_id)))
    except Exception:
        logger.warning("could not check for a disconnect in progress", exc_info=True)
        return False


def _handle_installation_deleted(db: Session, payload: dict, announce: list[tuple]) -> None:
    installation_id = (payload.get("installation") or {}).get("id")
    if not isinstance(installation_id, int) or isinstance(installation_id, bool):
        logger.warning("installation.deleted webhook has a missing/non-integer installation.id: %r", installation_id)
        return
    pending_installation_repo.delete_by_installation_id(db, installation_id)
    removed, tenant_id = installation_repo.delete_by_installation_id(db, installation_id)
    if removed:
        audit_repo.write(
            db,
            actor="github-webhook",
            action="installation.deleted",
            target=str(installation_id),
            payload={"installation_id": installation_id, "rows_removed": removed},
            tenant_id=tenant_id,
        )
        if not _disconnecting_from_clevis(installation_id):
            announce.append((tenant_id, "uninstalled", _sender(payload)))
