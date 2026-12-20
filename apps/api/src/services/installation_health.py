"""Compare the App's installations on GitHub with the ones Clevis has stored (#1512).

Clevis learns about installation changes from webhooks only, so a missed ``installation.deleted`` or a
suspension (only logged) leaves nothing that tells an operator why tokens stopped minting. This lists both sides
and flags the differences."""

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.orm import Session

from src.core.db import GitHubInstallation, set_session_tenant


@dataclass
class InstallationHealth:
    installation_id: int
    account_login: str
    account_type: str | None
    # "ok" | "suspended" | "not_connected" (on GitHub, no Clevis row) | "gone_on_github" (Clevis row, not on GitHub)
    state: str
    suspended_at: str | None = None


def stored_installations(db: Session) -> dict[int, GitHubInstallation]:
    """Every stored installation that has a GitHub id, across tenants. The rows are tenant-isolated, so each
    tenant is read in its own session context (``tenants`` itself has no RLS)."""
    found: dict[int, GitHubInstallation] = {}
    for (tenant_id,) in db.execute(text("SELECT id FROM tenants ORDER BY id")).all():
        set_session_tenant(db, tenant_id)
        for row in db.query(GitHubInstallation).filter(GitHubInstallation.installation_id.is_not(None)):
            found.setdefault(row.installation_id, row)
    return found


def compare(github: list[dict], stored: dict[int, GitHubInstallation]) -> list[InstallationHealth]:
    out: list[InstallationHealth] = []
    seen: set[int] = set()
    for item in github:
        iid = item["id"]
        seen.add(iid)
        account = item.get("account") or {}
        suspended = item.get("suspended_at")
        if suspended:
            state = "suspended"
        else:
            state = "ok" if iid in stored else "not_connected"
        out.append(
            InstallationHealth(iid, account.get("login") or "", account.get("type"), state, suspended)
        )
    for iid, row in stored.items():
        if iid not in seen:
            out.append(InstallationHealth(iid, row.account_login, row.account_type, "gone_on_github"))
    return sorted(out, key=lambda h: (h.state == "ok", h.account_login.lower()))
