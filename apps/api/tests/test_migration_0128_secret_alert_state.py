"""0128 gives empty-state secret-scanning rows a state without replaying old ones."""

import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.core.db import SecurityAlert, set_session_tenant
from src.repositories import org_repo

_PATH = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0128_repair_secret_scanning_state.py"


def test_repair_opens_unresolved_rows_and_stamps_only_old_ones(db, monkeypatch):
    spec = importlib.util.spec_from_file_location("migration_0128", _PATH)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    monkeypatch.setattr(migration.op, "execute", db.execute)
    tenant_id = org_repo.get_or_create(db, github_login="acme").tenant_id
    set_session_tenant(db, tenant_id)
    now = datetime.now(timezone.utc)

    def add(number, *, age_days=0, resolution=None, kind="secret_scanning"):
        row = SecurityAlert(
            tenant_id=tenant_id,
            repo="acme/widgets",
            kind=kind,
            number=number,
            state="",
            details={"resolution": resolution},
            created_at=now,
            updated_at=now,
            ingested_at=now - timedelta(days=age_days),
        )
        db.add(row)
        return row

    recent, old = add(1), add(2, age_days=30)
    resolved, other = add(3, resolution="revoked"), add(4, kind="code_scanning")
    db.flush()

    migration._repair()
    for row in (recent, old, resolved, other):
        db.refresh(row)

    assert (recent.state, recent.alert_notified_at) == ("open", None)
    assert old.state == "open" and old.alert_notified_at is not None
    assert resolved.state == "resolved"
    assert other.state == ""
