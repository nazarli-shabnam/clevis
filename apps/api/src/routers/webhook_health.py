"""Are GitHub's webhook deliveries being accepted? Workspace-admin view for the Ingestion health card (#1602).

The webhook secret is instance-wide and a rejected delivery is unauthenticated, so this is not per org: it says how
many deliveries failed signature verification in the last 24 hours (the usual sign of a wrong or rotated secret) and
when one last got through."""

from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session

from src.core.auth import UserOut, require_workspace_admin
from src.core.db import WebhookDelivery, get_db
from src.services import webhook_rejections

router = APIRouter()


class RejectedHour(BaseModel):
    hour: datetime
    count: int


class WebhookRejections(BaseModel):
    window_hours: int
    # None when the counters could not be read (Redis down): unknown, not zero.
    rejected: int | None
    by_hour: list[RejectedHour] | None
    # received_at of the newest stored delivery from any org (deliveries are purged by retention, so None can also
    # mean a quiet instance).
    last_accepted_at: datetime | None


@router.get("/admin/webhook-rejections", response_model=WebhookRejections)
def webhook_rejections_view(_admin: UserOut = Depends(require_workspace_admin), db: Session = Depends(get_db)):
    hours = webhook_rejections.last_24_hours()
    return WebhookRejections(
        window_hours=webhook_rejections.WINDOW_HOURS,
        rejected=None if hours is None else sum(c for _, c in hours),
        by_hour=None if hours is None else [RejectedHour(hour=h, count=c) for h, c in hours],
        last_accepted_at=db.query(func.max(WebhookDelivery.received_at)).scalar(),
    )
