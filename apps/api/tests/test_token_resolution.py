"""Tests for src.services.token_resolution — installation-token-first, PAT-fallback."""

from unittest.mock import patch

import httpx
import pytest
from pydantic import SecretStr

from src.core.config import settings
from src.core.db import User, set_session_user
from src.repositories import installation_repo, org_membership_repo, org_repo
from src.services import github_app
from src.services.token_resolution import (
    InsufficientOrgRole,
    NoGitHubTokenAvailable,
    resolve_org_token,
    resolve_owner_token,
    resolve_personal_token,
)


def _make_user(db, email: str, *, admin: bool = False) -> User:
    user = User(email=email, name=None, password_hash=None, is_workspace_admin=admin)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


@pytest.fixture()
def app_configured(monkeypatch):
    """Installation-token lookup only kicks in when the GitHub App is configured."""
    monkeypatch.setattr(settings, "github_app_id", "123")
    monkeypatch.setattr(settings, "github_app_private_key", SecretStr("dummy-pem"))


def test_resolve_org_token_uses_installation_when_connected(db, app_configured):
    org = org_repo.get_or_create(db, github_login="acme")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=org.id
    )
    with patch("src.services.token_resolution.github_app.get_installation_token", return_value="minted-token") as mint:
        token = resolve_org_token(db, org_id=org.id, account_login="acme", client_token="ghp_client")
    mint.assert_called_once_with(42)
    assert token == "minted-token"


def test_a_scan_token_is_minted_with_a_scan_sized_minimum_lifetime(db, app_configured):
    org = org_repo.get_or_create(db, github_login="acme")
    user = _make_user(db, "scan@example.com")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=user.id, role="admin")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=org.id
    )
    with patch("src.services.token_resolution.github_app.get_installation_token", return_value="minted-token") as mint:
        resolve_org_token(db, org_id=org.id, account_login="acme", client_token=None, for_scan=True)
        resolve_owner_token(db, user_id=user.id, owner="acme", client_token=None, for_scan=True)
    assert [c.args for c in mint.call_args_list] == [(42, github_app.SCAN_TOKEN_MIN_TTL_SECONDS)] * 2


def test_a_personal_scan_token_is_minted_with_a_scan_sized_minimum_lifetime(db, app_configured):
    user = _make_user(db, "personal-scan@example.com")
    installation_repo.create(
        db, account_login="octo", account_type="User", auth_mode="app", installation_id=7, owner_user_id=user.id
    )
    with patch("src.services.token_resolution.github_app.get_installation_token", return_value="minted-token") as mint:
        resolve_owner_token(db, user_id=user.id, owner="octo", client_token=None, for_scan=True)
    mint.assert_called_once_with(7, github_app.SCAN_TOKEN_MIN_TTL_SECONDS)


def test_resolve_org_token_falls_back_to_client_token_when_no_installation(db, app_configured):
    org = org_repo.get_or_create(db, github_login="acme")
    token = resolve_org_token(db, org_id=org.id, account_login="acme", client_token="ghp_client")
    assert token == "ghp_client"


def test_resolve_org_token_falls_back_when_app_not_configured(db):
    org = org_repo.get_or_create(db, github_login="acme")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=org.id
    )
    token = resolve_org_token(db, org_id=org.id, account_login="acme", client_token="ghp_client")
    assert token == "ghp_client"


def test_resolve_org_token_falls_back_when_get_installation_token_raises_not_configured(db, app_configured):
    org = org_repo.get_or_create(db, github_login="acme")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=org.id
    )
    with patch(
        "src.services.token_resolution.github_app.get_installation_token",
        side_effect=github_app.GitHubAppNotConfigured("nope"),
    ):
        token = resolve_org_token(db, org_id=org.id, account_login="acme", client_token="ghp_client")
    assert token == "ghp_client"


def test_resolve_org_token_falls_back_when_installation_token_mint_fails(db, app_configured):
    org = org_repo.get_or_create(db, github_login="acme")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=org.id
    )
    request = httpx.Request("POST", "https://api.github.com/app/installations/42/access_tokens")
    response = httpx.Response(404, request=request)
    with patch(
        "src.services.token_resolution.github_app.get_installation_token",
        side_effect=httpx.HTTPStatusError("not found", request=request, response=response),
    ):
        token = resolve_org_token(db, org_id=org.id, account_login="acme", client_token="ghp_client")
    assert token == "ghp_client"


def test_resolve_org_token_raises_when_nothing_available(db, app_configured):
    org = org_repo.get_or_create(db, github_login="acme")
    with pytest.raises(NoGitHubTokenAvailable, match="Install the GitHub App"):
        resolve_org_token(db, org_id=org.id, account_login="acme", client_token=None)


def test_installation_mint_failure_logs_at_error_not_warning(db, app_configured, caplog):
    # A mint failure silently degrades to PAT fallback, so it must log at `error`, not `warning`.
    org = org_repo.get_or_create(db, github_login="acme")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=org.id
    )
    request = httpx.Request("POST", "https://api.github.com/app/installations/42/access_tokens")
    response = httpx.Response(401, request=request)
    with (
        patch(
            "src.services.token_resolution.github_app.get_installation_token",
            side_effect=httpx.HTTPStatusError("unauthorized", request=request, response=response),
        ),
        caplog.at_level("ERROR", logger="src.services.token_resolution"),
    ):
        resolve_org_token(db, org_id=org.id, account_login="acme", client_token="ghp_client")
    assert any(r.levelname == "ERROR" and "Failed to mint" in r.message for r in caplog.records)


def test_resolve_org_token_error_distinguishes_mint_failure_from_no_installation(db, app_configured):
    # The installation exists but minting failed: the error must say so, not ask to "install".
    org = org_repo.get_or_create(db, github_login="acme")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=org.id
    )
    request = httpx.Request("POST", "https://api.github.com/app/installations/42/access_tokens")
    response = httpx.Response(404, request=request)
    with patch(
        "src.services.token_resolution.github_app.get_installation_token",
        side_effect=httpx.HTTPStatusError("not found", request=request, response=response),
    ):
        with pytest.raises(NoGitHubTokenAvailable) as exc_info:
            resolve_org_token(db, org_id=org.id, account_login="acme", client_token=None)
    message = str(exc_info.value)
    assert "installation exists" in message
    assert "minting a token" in message
    assert "Install the GitHub App" not in message


def test_resolve_personal_token_uses_installation_when_connected(db, app_configured):
    user = _make_user(db, "shabnam@e.com")
    installation_repo.create(
        db, account_login="shabnam", account_type="User", auth_mode="app", installation_id=7, owner_user_id=user.id
    )
    with patch("src.services.token_resolution.github_app.get_installation_token", return_value="minted-token") as mint:
        token = resolve_personal_token(db, owner_user_id=user.id, account_login="shabnam", client_token=None)
    mint.assert_called_once_with(7)
    assert token == "minted-token"


def test_resolve_personal_token_raises_when_nothing_available(db, app_configured):
    user = _make_user(db, "shabnam@e.com")
    with pytest.raises(NoGitHubTokenAvailable, match="Install the GitHub App"):
        resolve_personal_token(db, owner_user_id=user.id, account_login="shabnam", client_token=None)


def test_resolve_personal_token_error_distinguishes_mint_failure_from_no_installation(db, app_configured):
    user = _make_user(db, "shabnam@e.com")
    installation_repo.create(
        db, account_login="shabnam", account_type="User", auth_mode="app", installation_id=7, owner_user_id=user.id
    )
    request = httpx.Request("POST", "https://api.github.com/app/installations/7/access_tokens")
    response = httpx.Response(404, request=request)
    with patch(
        "src.services.token_resolution.github_app.get_installation_token",
        side_effect=httpx.HTTPStatusError("not found", request=request, response=response),
    ):
        with pytest.raises(NoGitHubTokenAvailable) as exc_info:
            resolve_personal_token(db, owner_user_id=user.id, account_login="shabnam", client_token=None)
    message = str(exc_info.value)
    assert "installation exists" in message
    assert "minting a token" in message
    assert "Install the GitHub App" not in message


def test_resolve_owner_token_prefers_org_installation_for_a_member(db, app_configured):
    # /me/* endpoints must also find an org-scoped installation, not only owner_user_id rows.
    user = _make_user(db, "shabnam@e.com")
    org = org_repo.get_or_create(db, github_login="OpenHikmah")
    org_membership_repo.get_or_create(db, org.id, user.id, role="member")
    installation_repo.create(
        db, account_login="OpenHikmah", account_type="Organization", auth_mode="app", installation_id=99, org_id=org.id
    )
    with patch("src.services.token_resolution.github_app.get_installation_token", return_value="org-token") as mint:
        token = resolve_owner_token(db, user_id=user.id, owner="OpenHikmah", client_token=None)
    mint.assert_called_once_with(99)
    assert token == "org-token"


def test_resolve_owner_token_falls_back_to_personal_when_owner_is_not_a_connected_org(db, app_configured):
    user = _make_user(db, "shabnam@e.com")
    installation_repo.create(
        db, account_login="shabnam", account_type="User", auth_mode="app", installation_id=7, owner_user_id=user.id
    )
    with patch("src.services.token_resolution.github_app.get_installation_token", return_value="personal-token"):
        token = resolve_owner_token(db, user_id=user.id, owner="shabnam", client_token=None)
    assert token == "personal-token"


def test_resolve_owner_token_ignores_org_installation_when_caller_is_not_a_member(db, app_configured):
    # A random authenticated user shouldn't be able to pull another org's GitHub data
    # through a /me/* endpoint just by typing its login.
    user = _make_user(db, "outsider@e.com")
    org = org_repo.get_or_create(db, github_login="acme")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=org.id
    )
    with pytest.raises(NoGitHubTokenAvailable, match="Install the GitHub App"):
        resolve_owner_token(db, user_id=user.id, owner="acme", client_token=None)


def test_resolve_owner_token_requires_admin_role_when_min_role_is_admin(db, app_configured):
    # Cache clear / workflow dispatch are privileged actions -- a plain "member" of the
    # org must not get an org-scoped token through the personal endpoint for those.
    user = _make_user(db, "shabnam@e.com")
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org.id, user.id, role="member")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=org.id
    )
    with pytest.raises(InsufficientOrgRole):
        resolve_owner_token(db, user_id=user.id, owner="acme", client_token=None, min_role="admin")


def test_resolve_owner_token_rejects_insufficient_role_even_with_a_client_token(db, app_configured):
    # A "member" must not bypass the admin-only gate by supplying their own PAT.
    user = _make_user(db, "shabnam@e.com")
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org.id, user.id, role="member")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=org.id
    )
    with pytest.raises(InsufficientOrgRole):
        resolve_owner_token(db, user_id=user.id, owner="acme", client_token="ghp_client", min_role="admin")


def test_resolve_owner_token_matches_org_login_case_insensitively(db, app_configured):
    # A casing variant of a connected org's login must still resolve to its installation.
    user = _make_user(db, "shabnam@e.com")
    org = org_repo.get_or_create(db, github_login="OpenHikmah")
    org_membership_repo.get_or_create(db, org.id, user.id, role="member")
    installation_repo.create(
        db, account_login="OpenHikmah", account_type="Organization", auth_mode="app", installation_id=99, org_id=org.id
    )
    with patch("src.services.token_resolution.github_app.get_installation_token", return_value="org-token") as mint:
        token = resolve_owner_token(db, user_id=user.id, owner="openhikmah", client_token=None)
    mint.assert_called_once_with(99)
    assert token == "org-token"


def test_resolve_owner_token_allows_admin_role_when_min_role_is_admin(db, app_configured):
    user = _make_user(db, "shabnam@e.com")
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org.id, user.id, role="admin")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=org.id
    )
    with patch("src.services.token_resolution.github_app.get_installation_token", return_value="org-token"):
        token = resolve_owner_token(db, user_id=user.id, owner="acme", client_token=None, min_role="admin")
    assert token == "org-token"


def _installed_org(db, *, granted):
    org = org_repo.get_or_create(db, github_login="acme")
    row = installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=org.id
    )
    row.granted_permissions = granted
    db.commit()
    return org


@pytest.mark.parametrize("kwargs", [{"for_scan": True}, {"for_job": True, "read_only": True}, {"read_only": True}])
def test_work_that_only_reads_gets_a_read_only_installation_token(db, app_configured, kwargs):
    org = _installed_org(db, granted={"contents": "write", "metadata": "read", "actions": "write"})
    with patch("src.services.token_resolution.github_app.get_installation_token", return_value="ghs_ro") as mint:
        token = resolve_org_token(db, org_id=org.id, account_login="acme", client_token=None, **kwargs)
    assert token == "ghs_ro"
    assert mint.call_args.kwargs["read_only_permissions"] == {"contents": "read", "metadata": "read", "actions": "read"}


@pytest.mark.parametrize("kwargs", [{}, {"for_job": True}])
def test_other_work_keeps_the_full_installation_token(db, app_configured, kwargs):
    org = _installed_org(db, granted={"contents": "write"})
    with patch("src.services.token_resolution.github_app.get_installation_token", return_value="ghs_full") as mint:
        resolve_org_token(db, org_id=org.id, account_login="acme", client_token=None, **kwargs)
    assert "read_only_permissions" not in mint.call_args.kwargs


def test_unknown_granted_permissions_never_narrow_the_token(db, app_configured):
    org = _installed_org(db, granted=None)
    with patch("src.services.token_resolution.github_app.get_installation_token", return_value="ghs_full") as mint:
        resolve_org_token(db, org_id=org.id, account_login="acme", client_token=None, for_scan=True)
    assert "read_only_permissions" not in mint.call_args.kwargs


def test_non_admin_member_error_does_not_point_at_settings(db, app_configured):
    # A saved token is only used for a workspace-admin caller, so a member is told to get the App
    # installed -- not to add a token (their own, or one an admin saves), which would not unblock them.
    member = _make_user(db, "member@example.com", admin=False)
    set_session_user(db, member.id)
    org = org_repo.get_or_create(db, github_login="acme")
    with pytest.raises(NoGitHubTokenAvailable) as exc_info:
        resolve_org_token(db, org_id=org.id, account_login="acme", client_token=None)
    message = str(exc_info.value)
    assert "Settings" not in message
    assert "personal access token" not in message
    assert "Ask an organization owner to install the GitHub App" in message


def test_workspace_admin_error_still_points_at_settings(db, app_configured):
    # A workspace admin does have the Settings form, so the original wording is unchanged for them.
    admin = _make_user(db, "admin@example.com", admin=True)
    set_session_user(db, admin.id)
    org = org_repo.get_or_create(db, github_login="acme")
    with pytest.raises(NoGitHubTokenAvailable, match="add a personal access token in Settings"):
        resolve_org_token(db, org_id=org.id, account_login="acme", client_token=None)


def test_personal_account_error_for_non_admin_does_not_point_at_settings(db, app_configured):
    # The personal-account path must follow the same rule: a non-admin is not told to add a token in Settings.
    member = _make_user(db, "member2@example.com", admin=False)
    set_session_user(db, member.id)
    with pytest.raises(NoGitHubTokenAvailable) as exc_info:
        resolve_personal_token(db, owner_user_id=member.id, account_login="octo", client_token=None)
    message = str(exc_info.value)
    assert "Settings" not in message
    assert "personal access token" not in message
    # Whoever owns a personal account installs the App themselves; there is no admin to ask.
    assert "Install the GitHub App for this personal account." in message
    assert "admin" not in message and "organization" not in message
