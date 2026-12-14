"""Per-tick work for the repo-owner loop (#1351): keep ``repo_owners`` current from each repository's CODEOWNERS.

Spends GitHub quota nobody is watching, so: installation tokens only (an org without the App is skipped, a pasted PAT is
never used), a read-only token, at most MAX_REPOS_PER_TICK repositories per org per tick (repos never looked at first,
then the longest-waiting), and a repository is re-read only once its row is STALE_AFTER old. Two replicas may
occasionally read the same repository; the upsert is idempotent, so that costs a few calls, not correctness."""

import base64
import logging
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import delete, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from src.core.db import RepoOwner, set_session_tenant
from src.services.codeowners import parse_owners
from src.services.github_client import GitHubClient, list_owner_repos
from src.services.token_resolution import resolve_org_token

logger = logging.getLogger(__name__)

MAX_REPOS_PER_TICK = 40
STALE_AFTER = timedelta(hours=24)
CODEOWNERS_PATHS = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")  # GitHub's lookup order


def _codeowners_text(client: GitHubClient, org: str, repo: str) -> str:
    """The repo's CODEOWNERS file, or "" when it has none. Any other GitHub error propagates, so a repo that
    could not be read is retried next tick instead of being recorded as having no owners."""
    for path in CODEOWNERS_PATHS:
        try:
            body = client.request("GET", f"/repos/{org}/{repo}/contents/{path}")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                continue
            raise
        if isinstance(body, dict) and body.get("type") == "file":
            if body.get("encoding") != "base64":  # a 1-100 MB file comes back empty with encoding "none": unreadable, not ownerless
                raise ValueError(f"{path} is not returned inline")
            return base64.b64decode(body.get("content") or "").decode("utf-8", errors="replace")
    return ""


def _sync_org(db: Session, tenant_id: int, org_id: int, org_login: str, now: datetime) -> None:
    set_session_tenant(db, tenant_id)
    if db.execute(text("SELECT 1 FROM github_installations WHERE org_id = :o AND installation_id IS NOT NULL LIMIT 1"), {"o": org_id}).first() is None:
        return
    token = resolve_org_token(db, org_id=org_id, account_login=org_login, client_token=None, for_scan=True)
    synced = dict(db.execute(text("SELECT repo, synced_at FROM repo_owners WHERE tenant_id = :t"), {"t": tenant_id}).all())
    db.commit()  # no transaction stays open during the GitHub calls below

    client = GitHubClient(token)
    names = [r["name"] for r in list_owner_repos(client, org_login, "Organization") if not r.get("archived")]
    stale_before = now - STALE_AFTER
    due = sorted(
        (n for n in names if n not in synced or synced[n] < stale_before),
        key=lambda n: synced.get(n, datetime.fromtimestamp(0, tz=timezone.utc)),
    )[:MAX_REPOS_PER_TICK]

    rows = []
    for repo in due:
        try:
            owners = parse_owners(_codeowners_text(client, org_login, repo))
        except (httpx.HTTPError, ValueError):
            logger.warning("repo owners: could not read CODEOWNERS of %s/%s", org_login, repo)
            continue
        rows.append({"tenant_id": tenant_id, "repo": repo, "owners": owners, "source": "codeowners", "synced_at": now})

    set_session_tenant(db, tenant_id)
    if rows:
        stmt = insert(RepoOwner).values(rows)
        db.execute(stmt.on_conflict_do_update(
            index_elements=["tenant_id", "repo"],
            set_={"owners": stmt.excluded.owners, "source": stmt.excluded.source, "synced_at": stmt.excluded.synced_at},
        ))
    # Rows of repositories that were deleted, renamed or archived since.
    db.execute(delete(RepoOwner).where(RepoOwner.tenant_id == tenant_id, RepoOwner.repo.notin_(names)))
    db.commit()


def run_repo_owner_sweep(db: Session) -> None:
    now = datetime.now(timezone.utc)
    # tenants has no RLS (identity table) -- read freely, then scope per tenant below.
    rows = db.execute(
        text("SELECT t.id, o.id, o.github_login FROM tenants t JOIN orgs o ON o.id = t.org_id WHERE t.kind = 'org'")
    ).fetchall()
    for tenant_id, org_id, org_login in rows:
        try:
            _sync_org(db, tenant_id, org_id, org_login, now)
        except Exception:
            db.rollback()
            logger.exception("repo owner sweep: iteration failed for tenant %d", tenant_id)
