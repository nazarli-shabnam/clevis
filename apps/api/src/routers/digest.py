"""An org's own leadership-digest controls: follow or override the instance cadence, choose recipients,
preview the content, and send a test to yourself. The scheduled send is services/digest_sweep.py."""

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from src.core.auth import UserOut, require_auth
from src.core.db import get_db
from src.core.rate_limit import rate_limit
from src.core.rbac import OrgContext, require_org_role
from src.repositories import audit_repo
from src.schemas.digest import (
    DigestPreview,
    DigestSendResult,
    DigestSettings,
    DigestSettingsUpdate,
    DigestTestResult,
    SkippedRecipient,
)
from src.services import digest_service, digest_sweep, email, notifications

logger = logging.getLogger(__name__)

router = APIRouter()


def _instance_cadence() -> str:
    return digest_sweep._read_cadence() or "off"


def _settings(db: Session, org) -> DigestSettings:
    instance = _instance_cadence()
    cadence = digest_sweep.effective_cadence(org.digest_enabled, None if instance == "off" else instance)
    now = datetime.now(timezone.utc)
    last_sent, last_count = digest_sweep.last_sent_info(db, org.tenant_id)
    last_failed = digest_sweep.last_failed_at(db, org.tenant_id, last_sent)
    resolved = sorted({r.lower() for r in digest_sweep.recipients_for(db, org.tenant_id, org.digest_recipients)})
    # A first digest that is part-way out is retried on the next tick, not on the next chosen day.
    retrying = last_sent is None and digest_sweep._started(db, org.tenant_id)
    next_due = (
        digest_sweep.next_due_at(
            last_sent, digest_sweep._CADENCE_DAYS[cadence], now, digest_sweep.read_schedule(),
            digest_sweep.last_slot(db, org.tenant_id),
        )
        if cadence and not retrying else None
    )
    return DigestSettings(
        enabled=org.digest_enabled,
        effective=cadence is not None,
        cadence=cadence,
        instance_cadence=instance,
        recipients=org.digest_recipients,
        resolved_recipients=resolved,
        available_recipients=sorted(notifications.verified_member_emails(db, org.tenant_id)),
        smtp_configured=email.is_configured(),
        last_sent_at=last_sent,
        last_sent_recipients=last_count,
        last_failed_at=last_failed,
        next_due_at=next_due,
        due_now=cadence is not None and next_due is None,
        skipped_recipients=[
            SkippedRecipient(email=e, reason="No longer a verified member of this organization")
            for e in sorted({str(r).lower() for r in (org.digest_recipients or [])} - set(resolved))
        ],
    )


@router.get("/orgs/{org_login}/digest", response_model=DigestSettings)
def get_digest_settings(
    ctx: OrgContext = Depends(require_org_role(min_role="admin")), db: Session = Depends(get_db)
):
    return _settings(db, ctx.org)


@router.put("/orgs/{org_login}/digest", response_model=DigestSettings)
def set_digest_settings(
    body: DigestSettingsUpdate,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    org = ctx.org
    changes: dict = {}
    if "enabled" in body.model_fields_set and org.digest_enabled != body.enabled:
        changes["enabled"] = {"from": org.digest_enabled, "to": body.enabled}
        org.digest_enabled = body.enabled
    if "recipients" in body.model_fields_set:
        chosen = None if body.recipients is None else sorted({str(r).lower() for r in body.recipients})
        if chosen is not None:
            # Recipients must be people who can already see this org's data, like email alert destinations.
            allowed = notifications.verified_member_emails(db, org.tenant_id)
            outside = [r for r in chosen if r not in allowed]
            if outside:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Recipients must be verified members of this organization: " + ", ".join(outside),
                )
        if org.digest_recipients != chosen:
            changes["recipients"] = {"from": org.digest_recipients, "to": chosen}
            org.digest_recipients = chosen
    if changes:
        audit_repo.write(
            db, actor=user.email, action="digest.settings_updated", target=org.github_login,
            payload=changes, tenant_id=org.tenant_id, commit=False,
        )
        db.commit()
    return _settings(db, org)


def _build(db: Session, org) -> digest_service.DigestContent:
    settings = _settings(db, org)
    label = settings.cadence or ("weekly" if settings.instance_cadence == "off" else settings.instance_cadence)
    return digest_service.build_digest(
        db, tenant_id=org.tenant_id, org_login=org.github_login, period_label=label,
        last_sent=settings.last_sent_at, interval_days=digest_sweep._CADENCE_DAYS[label],
    )


@router.get("/orgs/{org_login}/digest/preview", response_model=DigestPreview)
def preview_digest(
    ctx: OrgContext = Depends(require_org_role(min_role="admin")), db: Session = Depends(get_db)
):
    """What the digest would say right now, built from stored data; nothing is sent."""
    content = _build(db, ctx.org)
    return DigestPreview(
        subject=digest_service.render_subject(content), body=digest_service.render_text(content), empty=content.is_empty
    )


@router.post("/orgs/{org_login}/digest/test", response_model=DigestTestResult, dependencies=[Depends(rate_limit())])
def send_test_digest(
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """Email the current digest to the caller only. Needs SMTP and a verified address."""
    if not email.is_configured():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email (SMTP) is not configured on this server")
    if user.email.lower() not in notifications.verified_member_emails(db, ctx.org.tenant_id):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Verify your email address to receive a test digest")
    content = _build(db, ctx.org)
    try:
        email.send_email(user.email, "[Test] " + digest_service.render_subject(content), digest_service.render_text(content))
    except Exception as exc:
        logger.exception("test digest to %s failed", user.email)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="The test email could not be sent") from exc
    audit_repo.write(
        db, actor=user.email, action="digest.test_sent", target=ctx.org.github_login,
        payload={"to": user.email}, tenant_id=ctx.org.tenant_id,
    )
    return DigestTestResult(sent_to=user.email)


@router.post("/orgs/{org_login}/digest/send", response_model=DigestSendResult, dependencies=[Depends(rate_limit())])
def send_digest_now(
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """Email the current digest to every resolved recipient right now (the same addresses a scheduled send would
    reach, each re-checked as a verified member). It does not count as the scheduled digest: the next scheduled
    send keeps its date. Audited as ``digest.manual_sent`` with who it reached and who failed."""
    if not email.is_configured():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email (SMTP) is not configured on this server")
    org = ctx.org
    recipients = digest_sweep.recipients_for(db, org.tenant_id, org.digest_recipients)
    if not recipients:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="There is nobody to send it to: no verified recipient is selected")
    content = _build(db, org)
    if content.is_empty:  # the scheduled sweep skips this state too
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="No scan has run yet, so there is no digest to send")
    subject, body = digest_service.render_subject(content), digest_service.render_text(content)
    sent: list[str] = []
    failed: list[str] = []
    for address in recipients:
        try:
            email.send_email(address, subject, body)
            sent.append(address)
        except Exception:
            logger.exception("manual digest to %s failed", address)
            failed.append(address)
    audit_repo.write(
        db, actor=user.email, action="digest.manual_sent", target=org.github_login,
        payload={"sent": sent, "failed": failed}, tenant_id=org.tenant_id,
    )
    if not sent:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="The digest could not be sent to anyone")
    return DigestSendResult(sent_to=sent, failed=failed)
