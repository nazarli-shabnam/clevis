"""Tests for src.repositories.org_repo.get_or_create."""

from contextlib import nullcontext
from unittest.mock import patch

import pytest
from sqlalchemy.orm import Query

from sqlalchemy import text
from src.cli import release_org_login
from src.core.db import AuditLog, Invitation, ScanResult, Tenant, User, set_session_tenant, tenant_write
from src.repositories import audit_repo, invitation_repo, org_repo


def test_creates_new_org(db):
    org = org_repo.get_or_create(db, github_login="acme", github_org_id=1)
    assert org.github_login == "acme"
    assert org.github_org_id == 1


def test_creates_new_org_links_a_tenant(db):
    org = org_repo.get_or_create(db, github_login="acme", github_org_id=1)
    assert org.tenant_id is not None
    tenant = db.query(Tenant).filter(Tenant.id == org.tenant_id).first()
    assert tenant is not None
    assert tenant.kind == "org"
    assert tenant.org_id == org.id


def test_existing_org_gets_lazily_backfilled_with_a_tenant(db):
    # An org row with tenant_id NULL must self-heal through get_or_create.
    from src.core.db import Org

    org = Org(github_login="acme", github_org_id=1)
    db.add(org)
    db.commit()
    db.refresh(org)
    assert org.tenant_id is None

    resolved = org_repo.get_or_create(db, github_login="acme", github_org_id=1)

    assert resolved.tenant_id is not None


def test_idempotent_by_login(db):
    first = org_repo.get_or_create(db, github_login="acme", github_org_id=1)
    second = org_repo.get_or_create(db, github_login="acme", github_org_id=1)
    assert second.id == first.id


def test_backfills_github_org_id_on_existing_login_only_row(db):
    existing = org_repo.get_or_create(db, github_login="acme")
    assert existing.github_org_id is None
    updated = org_repo.get_or_create(db, github_login="acme", github_org_id=42)
    assert updated.id == existing.id
    assert updated.github_org_id == 42


def test_org_rename_resolves_by_github_org_id_instead_of_crashing(db):
    # A renamed org keeps its github_org_id: find it by id and update the login, not re-insert.
    original = org_repo.get_or_create(db, github_login="old-name", github_org_id=99)

    renamed = org_repo.get_or_create(db, github_login="new-name", github_org_id=99)

    assert renamed.id == original.id
    assert renamed.github_login == "new-name"
    assert org_repo.get_by_login(db, "old-name") is None
    assert org_repo.get_by_login(db, "new-name").id == original.id


def test_org_rename_moves_installation_and_scan_history_to_the_new_login(db):
    from src.core.db import ScanResult, set_session_tenant
    from src.repositories import installation_repo

    org = org_repo.get_or_create(db, github_login="old-name", github_org_id=98)
    installation_repo.upsert(
        db, account_login="old-name", account_type="Organization", auth_mode="app", installation_id=5, org_id=org.id
    )
    set_session_tenant(db, org.tenant_id)
    db.add(ScanResult(owner="old-name", score=80, total_checks=5, failed_checks=1, checks_json="[]", tenant_id=org.tenant_id))
    from src.core.db import User
    from src.repositories import tenant_repo

    user = User(email="renamer@e.com", name=None, password_hash=None, is_workspace_admin=False)
    db.add(user)
    db.commit()
    personal = tenant_repo.ensure_personal_tenant(db, user.id)
    personal_tenant_id = personal.id
    # Through the repo so the tenant context is set for the row-level-security insert check.
    from src.repositories import scan_results_repo

    scan_results_repo.insert(
        db, owner="old-name", score=70, total_checks=5, failed_checks=2, checks=[], tenant_id=personal_tenant_id
    )

    org_repo.get_or_create(db, github_login="new-name", github_org_id=98)

    set_session_tenant(db, org.tenant_id)
    installation = installation_repo.get_for_org(db, org.id, "new-name")
    assert installation is not None and installation.token_ref == "tok_new-name"
    assert installation_repo.get_for_org(db, org.id, "old-name") is None
    assert db.query(ScanResult).filter(ScanResult.tenant_id == org.tenant_id).one().owner == "new-name"
    # A scan an org member ran from their personal tenant is deliberately left alone (documented).
    set_session_tenant(db, personal_tenant_id)
    assert db.query(ScanResult).filter(ScanResult.tenant_id == personal_tenant_id).one().owner == "old-name"


def test_org_rename_moves_the_sync_cursors_to_the_new_login(db):
    # The gap-heal and membership-reconcile sweeps resolve a token from the login cached on the cursor,
    # so a stale one finds no installation and never backfills.
    from src.core.db import ActivitySyncCursor, OrgMembershipSyncCursor

    org = org_repo.get_or_create(db, github_login="old-cursor", github_org_id=97)
    db.add(ActivitySyncCursor(tenant_id=org.tenant_id, account_login="old-cursor", account_type="Organization"))
    db.add(OrgMembershipSyncCursor(tenant_id=org.tenant_id, org_login="old-cursor"))
    db.commit()

    org_repo.get_or_create(db, github_login="new-cursor", github_org_id=97)

    assert db.get(ActivitySyncCursor, org.tenant_id).account_login == "new-cursor"
    assert db.get(OrgMembershipSyncCursor, org.tenant_id).org_login == "new-cursor"


def test_get_or_create_falls_back_to_org_id_lookup_on_concurrent_insert_race(db):
    # Simulates a concurrent get_or_create: the insert collides on github_org_id, get_by_login
    # misses (different login), so recovery must fall back to get_by_org_id.
    existing = org_repo.get_or_create(db, github_login="old-name", github_org_id=7)

    original_first = Query.first
    calls = {"n": 0}

    def racy_first(self):
        calls["n"] += 1
        # Call 1 (get_by_login) passes through; call 2 (pre-insert get_by_org_id) fakes a miss.
        if calls["n"] == 2:
            return None
        return original_first(self)

    with patch.object(Query, "first", racy_first):
        result = org_repo.get_or_create(db, github_login="new-name-2", github_org_id=7)

    assert result.id == existing.id


def test_different_orgs_stay_separate(db):
    # Capture acme.id now: globex's commit expires acme, and a lazy reload under globex's
    # tenant context would be hidden by RLS.
    acme = org_repo.get_or_create(db, github_login="acme", github_org_id=1)
    acme_id = acme.id
    globex = org_repo.get_or_create(db, github_login="globex", github_org_id=2)
    assert acme_id != globex.id


def test_login_claimed_by_a_different_github_org_is_refused_not_reused(db):
    # The old org was deleted/renamed on GitHub and a different org now holds its login: reusing the
    # row would hand the old tenant's data to the new owner.
    original = org_repo.get_or_create(db, github_login="acme", github_org_id=1)

    with pytest.raises(org_repo.OrgIdentityMismatch):
        org_repo.get_or_create(db, github_login="acme", github_org_id=2)

    db.refresh(original)
    assert original.github_org_id == 1
    assert org_repo.get_by_org_id(db, 2) is None


def test_a_casing_variant_of_a_connected_login_resolves_to_it_instead_of_inserting_a_duplicate(db):
    original = org_repo.get_or_create(db, github_login="Acme", github_org_id=1)

    assert org_repo.get_or_create(db, github_login="acme", github_org_id=1).id == original.id
    assert org_repo.get_or_create(db, github_login="ACME").id == original.id


def test_a_casing_variant_claimed_by_a_different_github_org_is_refused(db):
    org_repo.get_or_create(db, github_login="Acme", github_org_id=1)

    with pytest.raises(org_repo.OrgIdentityMismatch):
        org_repo.get_or_create(db, github_login="acme", github_org_id=2)


def test_insert_race_recovery_refuses_a_login_row_owned_by_a_different_github_org(db):
    # The pre-insert lookup misses (a concurrent insert had not landed yet); the insert then collides
    # on github_login, and the recovered row belongs to another GitHub org.
    org_repo.get_or_create(db, github_login="acme", github_org_id=1)

    original_first = Query.first
    calls = {"n": 0}

    def racy_first(self):
        calls["n"] += 1
        if calls["n"] == 1:  # get_by_login_ci
            return None
        return original_first(self)

    with patch.object(Query, "first", racy_first), pytest.raises(org_repo.OrgIdentityMismatch):
        org_repo.get_or_create(db, github_login="acme", github_org_id=2)


def test_org_rename_moves_the_saved_token_to_the_new_login(db):
    from src.core.db import SavedToken

    org = org_repo.get_or_create(db, github_login="old-name", github_org_id=97)
    db.add(SavedToken(org="old-name", encrypted_token="x", tenant_id=org.tenant_id))
    db.commit()

    org_repo.get_or_create(db, github_login="new-name", github_org_id=97)

    assert db.query(SavedToken).one().org == "new-name"


def test_org_rename_keeps_a_token_already_saved_under_the_new_login(db):
    from src.core.db import SavedToken, set_session_tenant

    org = org_repo.get_or_create(db, github_login="old-name", github_org_id=96)
    db.execute(text("SELECT set_config('app.tenant_id', '', true)"))  # the row with no tenant goes in first
    db.add(SavedToken(org="new-name", encrypted_token="new"))
    db.flush()
    set_session_tenant(db, org.tenant_id)
    db.add(SavedToken(org="old-name", encrypted_token="old", tenant_id=org.tenant_id))
    db.commit()

    org_repo.get_or_create(db, github_login="new-name", github_org_id=96)

    set_session_tenant(db, org.tenant_id)
    tokens = {t.org: t.encrypted_token for t in db.query(SavedToken)}
    db.execute(text("SELECT set_config('app.tenant_id', '', true)"))  # the row with no tenant
    tokens |= {t.org: t.encrypted_token for t in db.query(SavedToken)}
    assert tokens == {"old-name": "old", "new-name": "new"}


def test_org_rename_moves_automation_opt_ins_to_the_new_login(db):
    from src.repositories import automation_settings_repo as settings_repo

    org = org_repo.get_or_create(db, github_login="old_name", github_org_id=95)
    settings_repo.upsert(db, org.tenant_id, "old_name/api", "pr_nudge", enabled=True)
    settings_repo.upsert(db, org.tenant_id, "old_name/api", "dependabot_triage", enabled=True)
    settings_repo.upsert(db, org.tenant_id, "oldXname/api", "pr_nudge", enabled=True)  # "_" is not a LIKE wildcard here
    db.commit()

    org_repo.get_or_create(db, github_login="new-name", github_org_id=95)

    assert {r.repo for r in settings_repo.list_for_feature(db, org.tenant_id, "pr_nudge")} == {"new-name/api", "oldxname/api"}
    assert {r.repo for r in settings_repo.list_for_feature(db, org.tenant_id, "dependabot_triage")} == {"new-name/api"}


def test_org_rename_keeps_an_opt_in_already_stored_under_the_new_login(db):
    from src.repositories import automation_settings_repo as settings_repo

    org = org_repo.get_or_create(db, github_login="old-name", github_org_id=94)
    settings_repo.upsert(db, org.tenant_id, "old-name/api", "pr_nudge", enabled=False)
    settings_repo.upsert(db, org.tenant_id, "new-name/api", "pr_nudge", enabled=True)
    db.commit()

    org_repo.get_or_create(db, github_login="new-name", github_org_id=94)

    rows = {r.repo: r.enabled for r in settings_repo.list_for_feature(db, org.tenant_id, "pr_nudge")}
    assert rows == {"old-name/api": False, "new-name/api": True}


def test_a_linked_org_saved_without_a_github_id_gets_one(db):
    org = org_repo.get_or_create(db, github_login="legacy-co")
    assert org.github_org_id is None and org.tenant_id is not None
    db.execute(text("SELECT set_config('app.tenant_id', '', true)"))  # a sign-in request has no tenant set
    db.info.pop("tenant_id", None)

    assert org_repo.get_or_create(db, github_login="legacy-co", github_org_id=4321).github_org_id == 4321


@pytest.mark.parametrize("role", [None, "clevis_api"])
def test_releasing_a_login_lets_the_new_github_org_connect_without_the_old_data(db, role):
    if role and not db.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": role}).scalar():
        pytest.skip("the clevis_api role is not provisioned in this database")
    old = org_repo.get_or_create(db, github_login="recreated", github_org_id=111)
    old_id, old_tenant = old.id, old.tenant_id
    with tenant_write(db, old_tenant):
        old.badge_enabled = True
        db.add(ScanResult(tenant_id=old_tenant, owner="recreated", score=50, total_checks=2, failed_checks=1,
                          checks_json="[]"))
        audit_repo.write(db, "a@e.com", "org.old_action", "recreated", {}, tenant_id=old_tenant, commit=False)
        db.commit()
    with pytest.raises(org_repo.OrgIdentityMismatch):
        org_repo.get_or_create(db, github_login="recreated", github_org_id=222)

    # A fresh CLI session has no tenant context.
    db.info.pop("tenant_id", None)
    db.execute(text("RESET app.tenant_id"))
    if role:
        db.execute(text(f"SET ROLE {role}"))
    try:
        released = org_repo.release_login(db, org_repo.get_by_id(db, old_id))
        new = org_repo.get_or_create(db, github_login="recreated", github_org_id=222)
        new_tenant = new.tenant_id
    finally:
        db.execute(text("RESET ROLE"))

    assert released == f"recreated_released_{old_id}"
    assert new.id != old_id and new_tenant != old_tenant
    set_session_tenant(db, old_tenant)
    stale = org_repo.get_by_id(db, old_id)
    db.refresh(stale)
    assert (stale.github_login, stale.badge_enabled, stale.digest_enabled) == (released, False, False)
    assert [s.owner for s in db.query(ScanResult).filter(ScanResult.tenant_id == old_tenant)] == [released]
    assert db.query(ScanResult).filter(ScanResult.tenant_id == new_tenant).count() == 0
    actions = {a.action for a in db.query(AuditLog).filter(AuditLog.tenant_id == old_tenant)}
    assert {"org.old_action", "org.login_released"} <= actions


@pytest.mark.parametrize(("typed", "code"), [("nope", 1), ("Typed-Org", 0)])
def test_the_cli_releases_only_after_the_login_is_typed_again(db, monkeypatch, typed, code):
    org = org_repo.get_or_create(db, github_login="typed-org", github_org_id=5)
    monkeypatch.setattr("src.cli.release_org_login._prepare_env", lambda: None)
    monkeypatch.setattr("src.core.db.SessionLocal", lambda: nullcontext(db))
    monkeypatch.setattr("builtins.input", lambda _prompt: typed)
    assert release_org_login.main(["x", "Typed-org"]) == code
    db.refresh(org)
    assert org.github_login == ("typed-org" if code else f"typed-org_released_{org.id}")


def test_the_cli_reports_a_missing_org_and_bad_usage(db, monkeypatch):
    monkeypatch.setattr("src.cli.release_org_login._prepare_env", lambda: None)
    monkeypatch.setattr("src.core.db.SessionLocal", lambda: nullcontext(db))
    assert release_org_login.main(["x", "absent"]) == 1
    assert release_org_login.main(["x"]) == 2


def test_releasing_a_long_login_stays_routable_and_closes_invitations(db):
    admin = User(email="rel-admin@e.com", password_hash="x")
    db.add(admin)
    db.commit()
    org = org_repo.get_or_create(db, github_login="a" * 39, github_org_id=900)
    invitation_repo.create(db, org_id=org.id, email="late@e.com", invited_by_user_id=admin.id)

    released = org_repo.release_login(db, org)

    assert len(released) == 39 and released.endswith(f"_released_{org.id}")
    db.refresh(org)
    assert (org.pr_nudge_schedule, org.dependabot_triage_schedule, org.stale_cache_clear_schedule) == (False,) * 3
    set_session_tenant(db, org.tenant_id)
    assert [i.status for i in db.query(Invitation).filter(Invitation.org_id == org.id)] == ["revoked"]


def test_a_rename_during_the_confirmation_prompt_stops_the_release(db):
    org = org_repo.get_or_create(db, github_login="moving-org", github_org_id=901)
    db.execute(text("UPDATE orgs SET github_login = 'moved-org' WHERE id = :i"), {"i": org.id})

    assert org_repo.release_login(db, org) is None



def test_a_rename_that_overlaps_a_release_moves_the_scans_with_the_org(db):
    org = org_repo.get_or_create(db, github_login="overlap-org", github_org_id=902)
    with tenant_write(db, org.tenant_id):
        db.add(ScanResult(tenant_id=org.tenant_id, owner="overlap_released", score=1, total_checks=1,
                          failed_checks=0, checks_json="[]"))
        db.commit()
    db.refresh(org)
    # What a release committed after the rename request had loaded the row.
    db.execute(text("UPDATE orgs SET github_login = 'overlap_released' WHERE id = :i"), {"i": org.id})

    org_repo._apply_rename(db, org, "new-name")

    set_session_tenant(db, org.tenant_id)
    assert [s.owner for s in db.query(ScanResult).filter(ScanResult.tenant_id == org.tenant_id)] == ["new-name"]
