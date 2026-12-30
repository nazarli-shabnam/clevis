"""Read/write helpers for ``automation_repo_settings`` (per-(tenant, repo, feature) opt-in + options).

Callers must set the tenant session context first; RLS scopes every row by ``tenant_id``.

The ``repo`` key (``owner/name``) is stored lower-cased: GitHub names are case-insensitive, and a
case-sensitive primary key let one repository hold two rows with different settings (migration 0081
merged the existing ones). ``get`` and ``upsert`` normalise it, so callers may pass any casing.
"""

from __future__ import annotations

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from src.core.db import AutomationRepoSetting


def is_pattern(repo: str) -> bool:
    """A row keyed ``owner/<glob>`` opts repositories in by name (GitHub names never contain ``*`` or ``?``)."""
    return "*" in repo or "?" in repo


def get(db: Session, tenant_id: int, repo: str, feature: str) -> AutomationRepoSetting | None:
    repo = repo.lower()  # GitHub repo names are case-insensitive; see the module note
    return db.execute(
        select(AutomationRepoSetting).where(
            AutomationRepoSetting.tenant_id == tenant_id,
            AutomationRepoSetting.repo == repo,
            AutomationRepoSetting.feature == feature,
        )
    ).scalar_one_or_none()


def list_for_feature(db: Session, tenant_id: int, feature: str) -> list[AutomationRepoSetting]:
    return list(
        db.execute(
            select(AutomationRepoSetting)
            .where(
                AutomationRepoSetting.tenant_id == tenant_id,
                AutomationRepoSetting.feature == feature,
            )
            .order_by(AutomationRepoSetting.repo)
        ).scalars()
    )


def upsert(
    db: Session,
    tenant_id: int,
    repo: str,
    feature: str,
    *,
    enabled: bool,
    mode: str | None = None,
    extra: dict | None = None,
) -> AutomationRepoSetting:
    # Single-statement upsert avoids the get-then-add race on the composite PK. `extra` is only
    # overwritten when supplied, so `extra=None` keeps the stored value.
    repo = repo.lower()
    values = {
        "tenant_id": tenant_id,
        "repo": repo,
        "feature": feature,
        "enabled": enabled,
        "mode": mode,
    }
    # Core upsert bypasses the ORM, so `updated_at`'s `onupdate` won't fire; bump it explicitly.
    set_ = {"enabled": enabled, "mode": mode, "updated_at": func.now()}
    if extra is not None:
        values["extra"] = extra
        set_["extra"] = extra
    stmt = (
        pg_insert(AutomationRepoSetting)
        .values(**values)
        .on_conflict_do_update(
            index_elements=["tenant_id", "repo", "feature"], set_=set_
        )
    )
    db.execute(stmt)
    row = get(db, tenant_id, repo, feature)
    assert row is not None
    db.refresh(row)  # core upsert bypasses the identity map — pull fresh column values
    return row


def delete_exclusion(db: Session, tenant_id: int, repo: str, feature: str) -> bool:
    """Drop a repository's opt-out row, so name patterns apply to it again. Opt-in rows are left alone."""
    row = get(db, tenant_id, repo, feature)
    if row is None or row.enabled:
        return False
    db.delete(row)
    db.flush()
    return True


def rename_repo(db: Session, tenant_id: int, old_repo: str, new_repo: str) -> int:
    """Move a renamed/transferred repository's opt-ins to its new ``owner/name`` key. A feature that already
    has a row under the new key keeps it (the old row stays, stale). Returns rows moved. Does not commit."""
    result = db.execute(
        text(
            """
            UPDATE automation_repo_settings AS a SET repo = :new
            WHERE a.tenant_id = :tenant_id AND a.repo = :old
              AND NOT EXISTS (
                SELECT 1 FROM automation_repo_settings b
                WHERE b.tenant_id = a.tenant_id AND b.repo = :new AND b.feature = a.feature
              )
            """
        ),
        {"tenant_id": tenant_id, "old": old_repo.lower(), "new": new_repo.lower()},
    )
    return result.rowcount


def disable_all(db: Session, tenant_id: int, repo: str) -> int:
    """Turn off every automation opt-in saved for one repository. A deleted repo's rows must not opt a later,
    unrelated repository that reuses the name into scheduled writes. Does not commit."""
    result = db.execute(
        update(AutomationRepoSetting)
        .where(AutomationRepoSetting.tenant_id == tenant_id, AutomationRepoSetting.repo == repo.lower())
        .values(enabled=False)
    )
    return result.rowcount


def rename_owner(db: Session, tenant_id: int, old_owner: str, new_owner: str) -> int:
    """Move every opt-in keyed ``old_owner/<name>`` to ``new_owner/<name>`` after the org was renamed. A feature
    that already has a row under the new key keeps it (the old row stays, stale). Returns rows moved. Does not
    commit."""
    result = db.execute(
        text(
            """
            UPDATE automation_repo_settings AS a SET repo = :new || substring(a.repo from position('/' in a.repo))
            WHERE a.tenant_id = :tenant_id AND a.repo LIKE :old_prefix
              AND NOT EXISTS (
                SELECT 1 FROM automation_repo_settings b
                WHERE b.tenant_id = a.tenant_id AND b.feature = a.feature
                  AND b.repo = :new || substring(a.repo from position('/' in a.repo))
              )
            """
        ),
        # Repo keys are stored lowercased; escape LIKE wildcards ("_" is legal in a login).
        {"tenant_id": tenant_id, "new": new_owner.lower(), "old_prefix": old_owner.lower().replace("_", r"\_") + "/%"},
    )
    return result.rowcount
