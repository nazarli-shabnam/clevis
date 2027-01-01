"""Read-only workspace inventory, including organizations without any memberships."""

from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from src.core.auth import UserOut, require_workspace_admin
from src.core.db import Org, Tenant, get_db, tenant_write

router = APIRouter(prefix="/admin", tags=["admin"])


class AdminOrganization(BaseModel):
    login: str
    admin_count: int = 0
    member_count: int = 0
    has_enabled_admin: bool = False
    has_installation: bool = False
    last_scan_at: datetime | None = None
    last_webhook_at: datetime | None = None


# One aggregate row even for an empty organization. Joining scans or deliveries into
# the membership count would multiply it. Deliveries have no RLS, so scope them too.
_SUMMARY = text("""
    SELECT count(*) FILTER (WHERE m.role = 'admin') AS admin_count,
           count(*) FILTER (WHERE m.role = 'member') AS member_count,
           count(*) FILTER (WHERE m.role = 'admin' AND u.disabled_at IS NULL) > 0 AS has_enabled_admin,
           EXISTS (SELECT 1 FROM github_installations
                   WHERE tenant_id = :tenant AND installation_id IS NOT NULL) AS has_installation,
           (SELECT max(created_at) FROM scan_results WHERE tenant_id = :tenant) AS last_scan_at,
           (SELECT max(received_at) FROM webhook_deliveries WHERE tenant_id = :tenant) AS last_webhook_at
      FROM memberships m JOIN users u ON u.id = m.user_id
     WHERE m.tenant_id = :tenant
""")


@router.get("/organizations", response_model=list[AdminOrganization])
def list_organizations(_admin: UserOut = Depends(require_workspace_admin), db: Session = Depends(get_db)):
    # Start with organizations, not users. An org may not have a tenant yet.
    orgs = (
        db.query(Org.github_login, Tenant.id)
        .outerjoin(Tenant, Tenant.org_id == Org.id)
        .order_by(func.lower(Org.github_login), Org.id)
        .all()
    )
    result = []
    for login, tenant_id in orgs:
        if tenant_id is None:
            result.append(AdminOrganization(login=login))
            continue
        # Reuse the scoped RLS context so both the connection and Session are restored.
        with tenant_write(db, tenant_id):
            summary = db.execute(_SUMMARY, {"tenant": tenant_id}).mappings().one()
        result.append(AdminOrganization(login=login, **summary))
    return result
