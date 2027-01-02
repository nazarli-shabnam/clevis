"""Stored security alerts follow a repository or org rename, so filters, snoozes and links moved with it keep
matching them. The API role has no DELETE here: an old row whose alert already exists under the new name stays.

The alert backfill's sync records always expire on a move: until the next backfill the Security matrix asks
GitHub, instead of reading "no stored alerts" under a reused old name as a clean repo."""

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

_RENAME_REPO_SQL = """
    UPDATE security_alerts a SET repo = :new
    WHERE a.tenant_id = :tenant_id AND lower(a.repo) = lower(:old)
      -- The same alert can be stored under two casings of the old name: move only one, or both hit one key.
      AND a.id = (
          SELECT c.id FROM security_alerts c
          WHERE c.tenant_id = a.tenant_id AND c.kind = a.kind AND c.number = a.number AND lower(c.repo) = lower(:old)
          ORDER BY (c.repo = :new) DESC, c.updated_at DESC, c.id DESC LIMIT 1
      )
      AND NOT EXISTS (
          SELECT 1 FROM security_alerts b
          WHERE b.tenant_id = a.tenant_id AND b.kind = a.kind AND b.number = a.number AND b.id <> a.id
            AND (b.repo = :new OR (lower(:old) <> lower(:new) AND lower(b.repo) = lower(:new)))
      )
"""

_EXPIRE_SYNC_SQL = """
    UPDATE security_alert_syncs SET synced_at = 'epoch'
    WHERE tenant_id = :tenant_id AND lower(repo) IN (lower(:old), lower(:new))
"""


def rename_repo(db: Session, tenant_id: int, old_repo: str, new_repo: str) -> None:
    """``owner/name`` to ``owner/name``. Does not commit."""
    params = {"tenant_id": tenant_id, "old": old_repo, "new": new_repo}
    db.execute(text(_RENAME_REPO_SQL), params)
    db.execute(text(_EXPIRE_SYNC_SQL), params)


def rename_owner(db: Session, tenant_id: int, old_owner: str, new_owner: str) -> None:
    """Every repo under a renamed org. Does not commit."""
    prefix = f"{old_owner.lower()}/"
    repos = db.execute(
        text(
            "SELECT repo FROM security_alerts WHERE tenant_id = :t AND left(lower(repo), :n) = :p "
            "UNION SELECT repo FROM security_alert_syncs WHERE tenant_id = :t AND left(lower(repo), :n) = :p"
        ),
        {"t": tenant_id, "n": len(prefix), "p": prefix},
    ).scalars().all()
    for repo in repos:
        rename_repo(db, tenant_id, repo, f"{new_owner}/{repo[len(prefix):]}")

    # Unlike a repository transfer, a verified org rename keeps the tenant. Re-key its
    # expired listings so the worker can refresh them without trusting the old result.
    # A destination collision is ambiguous. Leave both keys expired in that case.
    try:
        with db.begin_nested():
            db.execute(text("""
                UPDATE security_alert_syncs s
                SET repo = :owner || substr(s.repo, :n), synced_at = 'epoch'
                WHERE s.tenant_id = :t AND left(lower(s.repo), :n) = :prefix
                  AND NOT EXISTS (
                      SELECT 1 FROM security_alert_syncs d
                      WHERE d.tenant_id = s.tenant_id AND d.kind = s.kind
                        AND lower(d.repo) = lower(:owner || substr(s.repo, :n))
                  )
            """), {"owner": new_owner, "n": len(prefix), "prefix": prefix, "t": tenant_id})
    except IntegrityError as exc:
        # Two casings of the old owner or a concurrent listing can hit the same key.
        if getattr(exc.orig, "sqlstate", None) != "23505":
            raise

_CLOSE_DELETED_REPO_SQL = """
    UPDATE security_alerts
    SET state = CASE WHEN kind = 'secret_scanning' THEN 'resolved' ELSE 'fixed' END,
        updated_at = now(),
        details = details || '{"closed_by_sync": true}'::jsonb
    WHERE tenant_id = :tenant_id AND lower(repo) = lower(:repo) AND state = 'open'
"""


def close_for_deleted_repo(db: Session, tenant_id: int, repo: str) -> int:
    """A repository was deleted: close its open alerts now instead of counting them until the next backfill
    (~a month). The close is inferred, so it carries the same ``closed_by_sync`` mark the backfill uses and stays
    out of fix times. Its sync records are expired rather than left fresh, so a later repository reusing the name
    is asked about live instead of inheriting "read in full". Does not commit."""
    params = {"tenant_id": tenant_id, "repo": repo}
    closed = db.execute(text(_CLOSE_DELETED_REPO_SQL), params).rowcount
    db.execute(
        text("UPDATE security_alert_syncs SET synced_at = 'epoch' WHERE tenant_id = :tenant_id AND lower(repo) = lower(:repo)"),
        params,
    )
    return closed
