"""Is each API background loop still ticking? Workspace-admin view for the Ingestion health card (#1600).

The loops (gap-heal, membership reconcile, retention, alert sweeps...) all run through ``run_sweep_loop``, which
records every tick in ``background_loop_status``. "Nothing to do" and "failed every tick for two days" look the same
from the outside; this tells them apart."""

from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from src.core.auth import UserOut, require_workspace_admin
from src.core.db import get_db
from src.services.background_loop_health import loop_health

router = APIRouter()


class BackgroundLoopOut(BaseModel):
    label: str
    last_tick_at: datetime
    last_ok_at: datetime | None
    last_error: str | None
    interval_seconds: int
    stale: bool


@router.get("/admin/background-loops", response_model=list[BackgroundLoopOut])
def list_background_loops(_admin: UserOut = Depends(require_workspace_admin), db: Session = Depends(get_db)):
    return [
        BackgroundLoopOut(
            label=r.label,
            last_tick_at=r.last_tick_at,
            last_ok_at=r.last_ok_at,
            last_error=r.last_error,
            interval_seconds=r.interval_seconds,
            stale=stale,
        )
        for r, stale in loop_health(db)
    ]
