"""Tests for src.services.org_provisioning's GitHub-admin auto-grant logic."""

from unittest.mock import patch

import pytest

from src.core.db import User
from src.repositories import org_membership_repo, org_repo
from src.services import github_oauth, org_provisioning


def _make_user(db, email: str) -> User:
    user = User(email=email, name=None, password_hash=None, is_workspace_admin=False)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def test_first_connector_becomes_admin(db):
    user = _make_user(db, "alice@example.com")

    with patch.object(
        github_oauth,
        "list_user_org_memberships",
        return_value=[github_oauth.GitHubOrgMembership(github_org_id=1, login="acme", role="admin")],
    ):
        org_provisioning.sync_org_admin_memberships(db, user, "fake-token")

    org = org_repo.get_by_login(db, "acme")
    assert org is not None
    membership = org_membership_repo.get(db, org_id=org.id, user_id=user.id)
    assert membership is not None
    assert membership.role == "admin"


def test_second_verified_admin_auto_joins_existing_org(db):
    org = org_repo.get_or_create(db, github_login="acme")
    existing_admin = _make_user(db, "alice@example.com")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=existing_admin.id, role="admin")

    carol = _make_user(db, "carol@example.com")
    with patch.object(
        github_oauth,
        "list_user_org_memberships",
        return_value=[github_oauth.GitHubOrgMembership(github_org_id=1, login="acme", role="admin")],
    ):
        org_provisioning.sync_org_admin_memberships(db, carol, "fake-token")

    membership = org_membership_repo.get(db, org_id=org.id, user_id=carol.id)
    assert membership is not None
    assert membership.role == "admin"


def test_non_admin_github_member_not_auto_added(db):
    dave = _make_user(db, "dave@example.com")

    with patch.object(
        github_oauth,
        "list_user_org_memberships",
        return_value=[github_oauth.GitHubOrgMembership(github_org_id=1, login="acme", role="member")],
    ):
        org_provisioning.sync_org_admin_memberships(db, dave, "fake-token")

    org = org_repo.get_by_login(db, "acme")
    assert org is None  # never created — no admin ever connected it


def test_github_api_failure_is_swallowed(db):
    import httpx

    erin = _make_user(db, "erin@example.com")
    with patch.object(github_oauth, "list_user_org_memberships", side_effect=httpx.ConnectError("boom")):
        org_provisioning.sync_org_admin_memberships(db, erin, "fake-token")  # must not raise


def _add_other_admin(db, org_id: int, email: str) -> None:
    """An org's last admin is never revoked or demoted, so tests of those paths need a second admin."""
    org_membership_repo.get_or_create(db, org_id=org_id, user_id=_make_user(db, email).id, role="admin", source="invite")


def test_demoted_github_admin_loses_clevis_admin_role(db):
    org = org_repo.get_or_create(db, github_login="acme", github_org_id=1)
    frank = _make_user(db, "frank@example.com")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=frank.id, role="admin")
    _add_other_admin(db, org.id, "frank-co-admin@example.com")

    with patch.object(
        github_oauth,
        "list_user_org_memberships",
        return_value=[github_oauth.GitHubOrgMembership(github_org_id=1, login="acme", role="member")],
    ):
        org_provisioning.sync_org_admin_memberships(db, frank, "fake-token")

    membership = org_membership_repo.get(db, org_id=org.id, user_id=frank.id)
    assert membership is not None
    assert membership.role == "member"


def test_removed_github_member_loses_clevis_membership_entirely(db):
    org = org_repo.get_or_create(db, github_login="acme", github_org_id=1)
    grace = _make_user(db, "grace@example.com")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=grace.id, role="admin")
    _add_other_admin(db, org.id, "grace-co-admin@example.com")

    with patch.object(github_oauth, "list_user_org_memberships", return_value=[]):
        org_provisioning.sync_org_admin_memberships(db, grace, "fake-token")

    membership = org_membership_repo.get(db, org_id=org.id, user_id=grace.id)
    assert membership is None


def test_invite_sourced_membership_survives_login_for_non_github_member(db):
    org = org_repo.get_or_create(db, github_login="acme", github_org_id=1)
    contractor = _make_user(db, "contractor@example.com")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=contractor.id, role="member", source="invite")

    with patch.object(github_oauth, "list_user_org_memberships", return_value=[]):
        org_provisioning.sync_org_admin_memberships(db, contractor, "fake-token")

    membership = org_membership_repo.get(db, org_id=org.id, user_id=contractor.id)
    assert membership is not None and membership.role == "member"


def test_github_revocation_is_audited(db):
    from src.core.db import AuditLog

    org = org_repo.get_or_create(db, github_login="acme", github_org_id=1)
    grace = _make_user(db, "grace2@example.com")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=grace.id, role="admin")
    _add_other_admin(db, org.id, "other-admin2@example.com")

    with patch.object(github_oauth, "list_user_org_memberships", return_value=[]):
        org_provisioning.sync_org_admin_memberships(db, grace, "fake-token")

    assert db.query(AuditLog).filter(AuditLog.action == "membership.github_revoked", AuditLog.actor == "grace2@example.com").count() == 1


def test_github_revocation_and_demotion_never_remove_the_last_admin(db):
    from src.core.db import AuditLog

    org = org_repo.get_or_create(db, github_login="acme", github_org_id=1)
    grace = _make_user(db, "grace-last@example.com")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=grace.id, role="admin")

    # GitHub no longer lists her at all: revoked normally, but she is the only admin.
    with patch.object(github_oauth, "list_user_org_memberships", return_value=[]):
        org_provisioning.sync_org_admin_memberships(db, grace, "fake-token")
    assert org_membership_repo.get(db, org_id=org.id, user_id=grace.id).role == "admin"

    # GitHub lists her as a plain member: demoted normally, but she is the only admin.
    member_listing = [github_oauth.GitHubOrgMembership(github_org_id=1, login="acme", role="member")]
    with patch.object(github_oauth, "list_user_org_memberships", return_value=member_listing):
        org_provisioning.sync_org_admin_memberships(db, grace, "fake-token")
    assert org_membership_repo.get(db, org_id=org.id, user_id=grace.id).role == "admin"

    refused = {
        a.action for a in db.query(AuditLog).filter(AuditLog.actor == "grace-last@example.com").all()
    }
    assert {"membership.github_revoke_refused", "membership.github_demote_refused"} <= refused
    assert not refused & {"membership.github_revoked", "membership.github_demoted"}


def test_unrelated_org_membership_untouched_when_other_org_reconciled(db):
    # Capture ids now: a later org's commit expires earlier objects, and lazy-reloading them
    # under another tenant's RLS context raises ObjectDeletedError.
    acme = org_repo.get_or_create(db, github_login="acme", github_org_id=1)
    acme_id = acme.id
    globex = org_repo.get_or_create(db, github_login="globex", github_org_id=2)
    globex_id = globex.id
    heidi = _make_user(db, "heidi@example.com")
    org_membership_repo.get_or_create(db, org_id=acme_id, user_id=heidi.id, role="admin")
    org_membership_repo.get_or_create(db, org_id=globex_id, user_id=heidi.id, role="admin")
    _add_other_admin(db, globex_id, "heidi-co-admin@example.com")

    with patch.object(
        github_oauth,
        "list_user_org_memberships",
        return_value=[
            github_oauth.GitHubOrgMembership(github_org_id=1, login="acme", role="admin"),
            github_oauth.GitHubOrgMembership(github_org_id=2, login="globex", role="member"),
        ],
    ):
        org_provisioning.sync_org_admin_memberships(db, heidi, "fake-token")

    acme_membership = org_membership_repo.get(db, org_id=acme_id, user_id=heidi.id)
    globex_membership = org_membership_repo.get(db, org_id=globex_id, user_id=heidi.id)
    assert acme_membership.role == "admin"
    assert globex_membership.role == "member"


def test_stale_clevis_membership_untouched_on_github_api_failure(db):
    import httpx

    org = org_repo.get_or_create(db, github_login="acme", github_org_id=1)
    ivan = _make_user(db, "ivan@example.com")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=ivan.id, role="admin")

    with patch.object(github_oauth, "list_user_org_memberships", side_effect=httpx.ConnectError("boom")):
        org_provisioning.sync_org_admin_memberships(db, ivan, "fake-token")

    membership = org_membership_repo.get(db, org_id=org.id, user_id=ivan.id)
    assert membership is not None
    assert membership.role == "admin"


def test_github_admin_promotion_of_an_invited_member_is_revocable_by_github(db):
    org = org_repo.get_or_create(db, github_login="acme", github_org_id=1)
    user = _make_user(db, "promoted@example.com")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=user.id, role="member", source="invite")

    admin = [github_oauth.GitHubOrgMembership(github_org_id=1, login="acme", role="admin")]
    with patch.object(github_oauth, "list_user_org_memberships", return_value=admin):
        org_provisioning.sync_org_admin_memberships(db, user, "fake-token")
    membership = org_membership_repo.get(db, org_id=org.id, user_id=user.id)
    assert membership.role == "admin" and membership.source == "github"
    _add_other_admin(db, org.id, "promoted-co-admin@example.com")

    with patch.object(github_oauth, "list_user_org_memberships", return_value=[]):
        org_provisioning.sync_org_admin_memberships(db, user, "fake-token")
    assert org_membership_repo.get(db, org_id=org.id, user_id=user.id) is None


def test_login_reused_by_a_different_github_org_grants_no_access_and_does_not_block_other_orgs(db):
    old = org_repo.get_or_create(db, github_login="acme", github_org_id=1)
    carol = _make_user(db, "carol@example.com")

    with patch.object(
        github_oauth,
        "list_user_org_memberships",
        return_value=[
            github_oauth.GitHubOrgMembership(github_org_id=2, login="acme", role="admin"),
            github_oauth.GitHubOrgMembership(github_org_id=3, login="other", role="admin"),
        ],
    ):
        org_provisioning.sync_org_admin_memberships(db, carol, "fake-token")

    assert org_membership_repo.get(db, org_id=old.id, user_id=carol.id) is None
    other = org_repo.get_by_login(db, "other")
    assert org_membership_repo.get(db, org_id=other.id, user_id=carol.id).role == "admin"


def test_pat_connect_refuses_a_login_reused_by_a_different_github_org(db):
    old = org_repo.get_or_create(db, github_login="acme", github_org_id=1)
    carol = _make_user(db, "carol@example.com")

    with patch.object(
        github_oauth,
        "list_user_org_memberships",
        return_value=[github_oauth.GitHubOrgMembership(github_org_id=2, login="acme", role="admin")],
    ):
        with pytest.raises(org_repo.OrgIdentityMismatch):
            org_provisioning.connect_admin_org_from_token(db, carol, "acme", "pat")

    assert org_membership_repo.get(db, org_id=old.id, user_id=carol.id) is None


# --- memberships linked with a pasted token (source "pat") ---------------------------------------------


def _pat_admin(db, email="pat@example.com", login="pat-user"):
    org = org_repo.get_or_create(db, github_login="acme", github_org_id=1)
    user = _make_user(db, email)
    user.github_login = login
    db.commit()
    with patch.object(
        github_oauth,
        "list_user_org_memberships",
        return_value=[github_oauth.GitHubOrgMembership(github_org_id=1, login="acme", role="admin")],
    ):
        org_provisioning.connect_admin_org_from_token(db, user, "acme", "pat")
    return org, user


def test_a_pat_connection_creates_a_pat_sourced_admin_membership(db):
    org, user = _pat_admin(db)
    membership = org_membership_repo.get(db, org_id=org.id, user_id=user.id)
    assert membership.role == "admin" and membership.source == "pat"


def _sign_in(db, user, orgs, *, saved="ghp_saved", gh_role="admin", gh_error=None, state=None, org_id=1):
    """Sign in with `orgs` from the user token; the saved PAT's membership lookup answers `gh_role` (None = GitHub
    says not a member), or `state` ("unknown" = a 404 that proves nothing), or raises `gh_error`."""
    from src.services.github_app import OrgMembershipLookup

    if state is None:
        state = "active" if gh_role else "absent"
    answer = OrgMembershipLookup(state, gh_role if state == "active" else None, org_id)
    lookup = patch.object(
        org_provisioning.github_app, "lookup_org_membership", side_effect=gh_error, return_value=answer
    )
    with patch.object(github_oauth, "list_user_org_memberships", return_value=orgs), patch.object(
        org_provisioning, "saved_token", return_value=saved
    ), lookup as asked:
        org_provisioning.sync_org_admin_memberships(db, user, "user-token")
    return asked


def test_a_pat_membership_is_not_revoked_just_because_the_user_token_does_not_list_the_org(db):
    """It was verified with the PAT, so the user token's list is not the authority on it."""
    org, user = _pat_admin(db)
    _sign_in(db, user, [], gh_role="admin")
    assert org_membership_repo.get(db, org_id=org.id, user_id=user.id).role == "admin"


def test_a_pat_membership_whose_github_grant_is_gone_is_revoked(db):
    org, user = _pat_admin(db)
    _add_other_admin(db, org.id, "co-admin@example.com")
    asked = _sign_in(db, user, [], gh_role=None)
    asked.assert_called_once_with("ghp_saved", "acme", "pat-user", absent_needs_scope_proof=True)
    assert org_membership_repo.get(db, org_id=org.id, user_id=user.id) is None


def test_a_pat_admin_who_is_now_a_plain_github_member_is_demoted(db):
    org, user = _pat_admin(db)
    _add_other_admin(db, org.id, "co-admin2@example.com")
    _sign_in(db, user, [], gh_role="member")
    assert org_membership_repo.get(db, org_id=org.id, user_id=user.id).role == "member"


def test_the_last_admin_of_an_org_is_never_removed_by_the_reverification(db):
    org, user = _pat_admin(db)
    _sign_in(db, user, [], gh_role=None)
    assert org_membership_repo.get(db, org_id=org.id, user_id=user.id).role == "admin"


def test_a_pat_membership_is_kept_when_it_cannot_be_reverified(db):
    import httpx

    org, user = _pat_admin(db)
    _add_other_admin(db, org.id, "co-admin3@example.com")
    _sign_in(db, user, [], gh_error=httpx.ConnectError("boom"))  # GitHub unreachable
    assert org_membership_repo.get(db, org_id=org.id, user_id=user.id) is not None
    asked = _sign_in(db, user, [], saved=None)  # no saved PAT to ask with
    asked.assert_not_called()
    assert org_membership_repo.get(db, org_id=org.id, user_id=user.id) is not None


def test_a_github_sourced_membership_is_still_revoked_by_the_user_tokens_list_without_asking_the_pat(db):
    org = org_repo.get_or_create(db, github_login="acme", github_org_id=1)
    user = _make_user(db, "gh@example.com")
    user.github_login = "gh-user"
    db.commit()
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=user.id, role="admin", source="github")
    _add_other_admin(db, org.id, "co-admin4@example.com")
    asked = _sign_in(db, user, [], gh_role="admin")
    asked.assert_not_called()
    assert org_membership_repo.get(db, org_id=org.id, user_id=user.id) is None


def test_when_the_pat_cannot_verify_an_org_the_user_token_lists_as_member_still_demotes_an_admin(db):
    org, user = _pat_admin(db)
    _add_other_admin(db, org.id, "co-admin5@example.com")
    member = [github_oauth.GitHubOrgMembership(github_org_id=1, login="acme", role="member")]
    _sign_in(db, user, member, saved=None)  # no saved PAT to ask with
    assert org_membership_repo.get(db, org_id=org.id, user_id=user.id).role == "member"


def test_a_404_that_proves_nothing_does_not_revoke_the_membership(db):
    """A PAT without org-read scope gets 404 for a member too: that is "unknown", not "not a member"."""
    org, user = _pat_admin(db)
    _add_other_admin(db, org.id, "co-admin6@example.com")
    _sign_in(db, user, [], state="unknown")
    assert org_membership_repo.get(db, org_id=org.id, user_id=user.id).role == "admin"


def test_a_role_in_a_different_org_that_now_holds_the_login_is_not_a_grant_for_this_one(db):
    org, user = _pat_admin(db)  # connected as GitHub org 1
    _add_other_admin(db, org.id, "co-admin7@example.com")
    _sign_in(db, user, [], gh_role="admin", org_id=2)  # 'acme' now belongs to GitHub org 2
    assert org_membership_repo.get(db, org_id=org.id, user_id=user.id) is None


def test_a_matching_org_id_keeps_the_admin_role(db):
    org, user = _pat_admin(db)
    _sign_in(db, user, [], gh_role="admin", org_id=1)
    assert org_membership_repo.get(db, org_id=org.id, user_id=user.id).role == "admin"


def test_a_membership_that_cannot_be_verified_is_kept_but_leaves_an_audit_trace(db):
    from src.core.db import AuditLog
    from sqlalchemy import text

    org, user = _pat_admin(db)
    _add_other_admin(db, org.id, "co-admin8@example.com")
    _sign_in(db, user, [], state="unknown")  # a PAT that cannot see memberships (404 with no org-read scope)
    _sign_in(db, user, [], saved=None)       # and no saved PAT at all

    assert org_membership_repo.get(db, org_id=org.id, user_id=user.id).role == "admin"
    db.execute(text(f"SET app.tenant_id = {int(org.tenant_id)}"))
    reasons = sorted(
        __import__("json").loads(r.payload)["reason"]
        for r in db.query(AuditLog).filter(AuditLog.action == "membership.pat_unverified", AuditLog.tenant_id == org.tenant_id)
    )
    assert reasons == ["membership_not_visible_to_the_saved_pat", "no_saved_pat"]


def test_an_org_with_a_known_id_does_not_accept_a_lookup_that_reports_no_id(db):
    """Fail closed: when we know which GitHub org this is, a role in an org GitHub did not identify is no grant."""
    org, user = _pat_admin(db)  # connected as GitHub org 1
    _add_other_admin(db, org.id, "co-admin9@example.com")
    _sign_in(db, user, [], gh_role="admin", org_id=None)
    assert org_membership_repo.get(db, org_id=org.id, user_id=user.id) is None


def test_an_org_with_no_recorded_id_accepts_the_role_it_cannot_compare(db):
    org = org_repo.get_or_create(db, github_login="legacy-co")  # an older row: no github_org_id
    user = _make_user(db, "legacy@example.com")
    user.github_login = "legacy-user"
    db.commit()
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=user.id, role="admin", source="pat")
    _sign_in(db, user, [], gh_role="admin", org_id=99)
    assert org_membership_repo.get(db, org_id=org.id, user_id=user.id).role == "admin"


def test_a_pat_admin_who_is_now_a_plain_member_is_not_demoted_while_they_are_the_last_admin(db):
    from src.core.db import AuditLog
    from sqlalchemy import text

    org, user = _pat_admin(db)
    _sign_in(db, user, [], gh_role="member", org_id=1)
    assert org_membership_repo.get(db, org_id=org.id, user_id=user.id).role == "admin"
    db.execute(text(f"SET app.tenant_id = {int(org.tenant_id)}"))
    assert db.query(AuditLog).filter(AuditLog.action == "membership.github_demote_refused").count() == 1


def test_the_saved_token_helper_is_the_workspace_admin_only_lookup(db):
    from src.services import token_resolution

    user = _make_user(db, "nobody@example.com")
    from src.core.db import set_session_user

    set_session_user(db, user.id)
    assert token_resolution.saved_token(db, "acme") is None
