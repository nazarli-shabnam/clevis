"""Stored security alerts follow a repository or org rename, so filters, snoozes and links moved with it keep
matching them. The API role has no DELETE here: an old row whose alert already exists under the new name stays."""

from sqlalchemy import text
from sqlalchemy.orm import Session

_RENAME_REPO_SQL = """
    UPDATE security_alerts a SET repo = :new
    WHERE a.tenant_id = :tenant_id AND lower(a.repo) = lower(:old)
      AND NOT EXISTS (
          SELECT 1 FROM security_alerts b
          WHERE b.tenant_id = a.tenant_id AND b.repo = :new AND b.kind = a.kind AND b.number = a.number
      )
"""


def rename_repo(db: Session, tenant_id: int, old_repo: str, new_repo: str) -> None:
    """``owner/name`` to ``owner/name``. Does not commit."""
    db.execute(text(_RENAME_REPO_SQL), {"tenant_id": tenant_id, "old": old_repo, "new": new_repo})


def rename_owner(db: Session, tenant_id: int, old_owner: str, new_owner: str) -> None:
    """Every repo under a renamed org. Does not commit."""
    prefix = f"{old_owner.lower()}/"
    repos = db.execute(
        text("SELECT DISTINCT repo FROM security_alerts WHERE tenant_id = :t AND left(lower(repo), :n) = :p"),
        {"t": tenant_id, "n": len(prefix), "p": prefix},
    ).scalars().all()
    for repo in repos:
        rename_repo(db, tenant_id, repo, f"{new_owner}/{repo[len(prefix):]}")
