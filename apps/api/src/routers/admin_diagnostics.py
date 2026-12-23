"""``GET /admin/diagnostics``: instance health for a workspace admin (see services/diagnostics.py)."""

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from src.core.auth import UserOut, require_workspace_admin
from src.core.db import get_db
from src.services import diagnostics

router = APIRouter(prefix="/admin", tags=["admin"])


class DiagnosticCheck(BaseModel):
    id: str
    title: str
    status: str  # ok | warn | fail | unknown
    summary: str
    hint: str = ""
    details: list[str] | None = None


@router.get("/diagnostics", response_model=list[DiagnosticCheck])
def get_diagnostics(_admin: UserOut = Depends(require_workspace_admin), db: Session = Depends(get_db)):
    return diagnostics.run(db)
