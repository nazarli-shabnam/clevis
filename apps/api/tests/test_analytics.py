"""Tests for the analytics router."""
import json
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.core.auth import UserOut, require_auth
from src.core.db import ScanResult, User, get_db
from src.repositories import scan_results_repo, installation_repo, org_membership_repo, org_repo
from src.routers.analytics import router


def _make_user(db, email: str) -> UserOut:
    user = User(email=email, name=None, password_hash=None, is_workspace_admin=False)
    db.add(user)
    db.commit()
    db.refresh(user)
    return UserOut(id=user.id, email=user.email, name=user.name, is_workspace_admin=False)

MOCK_OVERVIEW = {
    "owner": "acme",
    "score": 80,
    "total_checks": 1,
    "failed_checks": 0,
    "repo_count": 4,
    "checks": [
        {
            "id": "organization_members_mfa_required",
            "title": "Organization requires 2FA/MFA",
            "severity": "high",
            "remediation": "Enable 2FA.",
            "status": "pass",
            "value": True,
        }
    ],
}


@pytest.fixture()
def mock_user(db):
    return _make_user(db, "test@example.com")


@pytest.fixture()
def app(db, mock_user):
    a = FastAPI()
    a.dependency_overrides[require_auth] = lambda: mock_user
    a.dependency_overrides[get_db] = lambda: db
    a.include_router(router)
    return a


@pytest.fixture()
def http(app):
    return TestClient(app)


def test_personal_overview_requires_auth(db):
    a = FastAPI()
    a.dependency_overrides[get_db] = lambda: db
    a.include_router(router)
    resp = TestClient(a).post("/me/analytics/overview", json={"owner": "acme", "token": "ghp_test"})
    assert resp.status_code == 401


@pytest.mark.parametrize("bad_owner", ["x?foo=1", "a/../b", "a#b", "a%2Fb", "", "x" * 40])
def test_personal_overview_rejects_an_owner_that_is_not_a_github_login(http, bad_owner):
    with patch("src.routers.analytics.get_account_type") as account_type:
        resp = http.post("/me/analytics/overview", json={"owner": bad_owner, "token": "ghp_test"})
    assert resp.status_code == 422
    account_type.assert_not_called()


def test_overview_returns_expected_shape(http):
    # Mock get_overview directly; anyio.to_thread.run_sync runs the lambda for real
    with (
        patch("src.routers.analytics.get_account_type", return_value="Organization"),
        patch("src.routers.analytics.get_overview", return_value=MOCK_OVERVIEW),
    ):
        resp = http.post(
            "/me/analytics/overview",
            json={"owner": "acme", "token": "ghp_test"},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["score"] == 80
    assert body["repo_count"] == 4
    assert len(body["checks"]) == 1


_OVERVIEW_WITH_REPOS = {
    **MOCK_OVERVIEW,
    "checks": [
        {
            **MOCK_OVERVIEW["checks"][0],
            "id": "branch_protection_enabled",
            "status": "fail",
            "value": {"checked": 3, "protected": 1, "repos": ["a", "b"]},
        }
    ],
}


def test_personal_overview_serialises_a_failing_check_that_names_affected_repos(http):
    with (
        patch("src.routers.analytics.get_account_type", return_value="Organization"),
        patch("src.routers.analytics.get_overview", return_value=_OVERVIEW_WITH_REPOS),
    ):
        resp = http.post("/me/analytics/overview", json={"owner": "acme", "token": "ghp_test"})
    assert resp.status_code == 200
    assert resp.json()["checks"][0]["value"]["repos"] == ["a", "b"]


def test_org_overview_serialises_a_failing_check_that_names_affected_repos(http, db, mock_user):
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=mock_user.id, role="admin")
    with patch("src.routers.analytics.get_overview", return_value=_OVERVIEW_WITH_REPOS):
        resp = http.post("/orgs/acme/analytics/overview", json={"owner": "acme", "token": "ghp_test"})
    assert resp.status_code == 200
    assert resp.json()["checks"][0]["value"]["repos"] == ["a", "b"]


def _overview_with_workflow_token_value(permissions):
    return {
        **MOCK_OVERVIEW,
        "checks": [
            {
                **MOCK_OVERVIEW["checks"][0],
                "id": "org_workflow_token_permissions",
                "status": "pass" if permissions == "read" else "fail",
                "value": {
                    "default_workflow_permissions": permissions,
                    "can_approve_pull_request_reviews": False,
                },
            }
        ],
    }


@pytest.mark.parametrize("permissions", ["read", "write", None])
def test_check_result_accepts_the_workflow_token_value_shapes(permissions):
    from src.schemas.analytics import CheckResult

    result = CheckResult(**_overview_with_workflow_token_value(permissions)["checks"][0])
    assert result.value == {
        "default_workflow_permissions": permissions,
        "can_approve_pull_request_reviews": False,
    }


def test_check_result_counter_values_stay_integers():
    from src.schemas.analytics import CheckResult

    result = CheckResult(**_OVERVIEW_WITH_REPOS["checks"][0])
    assert result.value["checked"] == 3
    assert type(result.value["checked"]) is int
    assert result.value["repos"] == ["a", "b"]


def test_personal_overview_serialises_the_workflow_token_check_value(http):
    with (
        patch("src.routers.analytics.get_account_type", return_value="Organization"),
        patch(
            "src.routers.analytics.get_overview",
            return_value=_overview_with_workflow_token_value("read"),
        ),
    ):
        resp = http.post("/me/analytics/overview", json={"owner": "acme", "token": "ghp_test"})
    assert resp.status_code == 200
    assert resp.json()["checks"][0]["value"] == {
        "default_workflow_permissions": "read",
        "can_approve_pull_request_reviews": False,
    }


def test_org_overview_serialises_the_workflow_token_check_value(http, db, mock_user):
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=mock_user.id, role="admin")
    with patch(
        "src.routers.analytics.get_overview",
        return_value=_overview_with_workflow_token_value("read"),
    ):
        resp = http.post("/orgs/acme/analytics/overview", json={"owner": "acme", "token": "ghp_test"})
    assert resp.status_code == 200
    assert resp.json()["checks"][0]["value"] == {
        "default_workflow_permissions": "read",
        "can_approve_pull_request_reviews": False,
    }


def test_overview_github_http_error_returns_400(http):
    import httpx

    with (
        patch("src.routers.analytics.get_account_type", return_value="Organization"),
        patch(
            "src.routers.analytics.get_overview",
            side_effect=httpx.HTTPStatusError(
                "not found",
                request=MagicMock(),
                response=MagicMock(status_code=404),
            ),
        ),
    ):
        resp = http.post(
            "/me/analytics/overview",
            json={"owner": "acme", "token": "ghp_test"},
        )
    assert resp.status_code == 400
    assert "GitHub API error" in resp.json()["detail"]


def test_overview_request_error_returns_503(http):
    import httpx

    with (
        patch("src.routers.analytics.get_account_type", return_value="Organization"),
        patch(
            "src.routers.analytics.get_overview",
            side_effect=httpx.RequestError("timeout"),
        ),
    ):
        resp = http.post(
            "/me/analytics/overview",
            json={"owner": "acme", "token": "ghp_test"},
        )
    assert resp.status_code == 503


def test_overview_unexpected_exception_logs_and_returns_500(http):
    with (
        patch("src.routers.analytics.get_account_type", return_value="Organization"),
        patch(
            "src.routers.analytics.get_overview",
            side_effect=RuntimeError("unexpected"),
        ),
        patch("src.routers.analytics.logger") as mock_logger,
    ):
        resp = http.post(
            "/me/analytics/overview",
            json={"owner": "acme", "token": "ghp_test"},
        )
    assert resp.status_code == 500
    # exception must be logged, not silently swallowed
    mock_logger.exception.assert_called_once_with("analytics_overview failed")


# ── personal-account parity ─────────────────────────────────────────────────────

def test_personal_overview_runs_checks_for_user_account(http):
    """A personal (User-type) account gets a real scan, with account_type threaded into
    get_overview so org-only checks come back not_applicable."""
    with (
        patch("src.routers.analytics.get_account_type", return_value="User") as mock_account_type,
        patch("src.routers.analytics.get_token_login", return_value="octocat"),
        patch("src.routers.analytics.get_overview", return_value=MOCK_OVERVIEW) as mock_overview,
    ):
        resp = http.post(
            "/me/analytics/overview",
            json={"owner": "octocat", "token": "ghp_test"},
        )
    assert resp.status_code == 200
    mock_account_type.assert_called_once()
    mock_overview.assert_called_once_with(owner="octocat", token="ghp_test", account_type="User", score_hygiene=None, stored_identity=None, exclude_repos=[])


def test_personal_overview_account_type_http_error_returns_400(http):
    import httpx

    with patch(
        "src.routers.analytics.get_account_type",
        side_effect=httpx.HTTPStatusError(
            "not found",
            request=MagicMock(),
            response=MagicMock(status_code=404),
        ),
    ):
        resp = http.post(
            "/me/analytics/overview",
            json={"owner": "octocat", "token": "ghp_test"},
        )
    assert resp.status_code == 400
    assert "GitHub API error" in resp.json()["detail"]


def test_personal_overview_account_type_request_error_returns_503(http):
    import httpx

    with patch(
        "src.routers.analytics.get_account_type",
        side_effect=httpx.RequestError("timeout"),
    ):
        resp = http.post(
            "/me/analytics/overview",
            json={"owner": "octocat", "token": "ghp_test"},
        )
    assert resp.status_code == 503


# ── org-scoped ────────────────────────────────────────────────────────────────

def test_org_overview_outsider_forbidden(http, db):
    org_repo.get_or_create(db, github_login="acme")
    resp = http.post("/orgs/acme/analytics/overview", json={"owner": "acme", "token": "ghp_test"})
    assert resp.status_code == 404


def test_org_overview_admin_can_scan_with_their_own_token(http, db, mock_user):
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=mock_user.id, role="admin")
    with patch("src.routers.analytics.get_overview", return_value=MOCK_OVERVIEW):
        resp = http.post("/orgs/acme/analytics/overview", json={"owner": "acme", "token": "ghp_test"})
    assert resp.status_code == 200


def test_org_overview_member_cannot_scan_with_their_own_token_on_a_pat_only_org(http, db, mock_user):
    """A member-supplied PAT could be deliberately low-privilege, turning every check into an error and
    dragging down the stored score that feeds the badge, score API and alerts (#582)."""
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=mock_user.id, role="member")
    with patch("src.routers.analytics.get_overview", return_value=MOCK_OVERVIEW) as overview:
        resp = http.post("/orgs/acme/analytics/overview", json={"owner": "acme", "token": "ghp_lowpriv"})
    assert resp.status_code == 403
    overview.assert_not_called()
    assert scan_results_repo.latest_with_checks(db, "acme", org.tenant_id) is None  # nothing stored


def test_org_overview_member_can_scan_through_the_installation_and_their_token_is_ignored(
    http, db, mock_user, monkeypatch
):
    from pydantic import SecretStr

    from src.core.config import settings

    monkeypatch.setattr(settings, "github_app_id", "123")
    monkeypatch.setattr(settings, "github_app_private_key", SecretStr("dummy-pem"))
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=mock_user.id, role="member")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=org.id
    )
    with (
        patch("src.routers.analytics.get_overview", return_value=MOCK_OVERVIEW) as overview,
        patch("src.services.token_resolution.github_app.get_installation_token", return_value="minted-token"),
    ):
        resp = http.post("/orgs/acme/analytics/overview", json={"owner": "acme", "token": "ghp_lowpriv"})
    assert resp.status_code == 200
    assert overview.call_args.kwargs["token"] == "minted-token"


def test_personal_overview_member_cannot_scan_their_org_with_their_own_token(http, db, mock_user):
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=mock_user.id, role="member")
    with (
        patch("src.routers.analytics.get_account_type", return_value="Organization"),
        patch("src.routers.analytics.get_overview", return_value=MOCK_OVERVIEW) as overview,
    ):
        resp = http.post("/me/analytics/overview", json={"owner": "acme", "token": "ghp_lowpriv"})
    assert resp.status_code == 403
    overview.assert_not_called()


def test_personal_overview_byo_token_scan_of_a_non_org_login_is_unaffected(http, db):
    with (
        patch("src.routers.analytics.get_account_type", return_value="User"),
        patch("src.routers.analytics.get_token_login", return_value="octocat"),
        patch("src.routers.analytics.get_overview", return_value=MOCK_OVERVIEW),
    ):
        resp = http.post("/me/analytics/overview", json={"owner": "octocat", "token": "ghp_mine"})
    assert resp.status_code == 200


def test_personal_overview_refuses_a_user_token_scanning_another_login(http, db):
    with (
        patch("src.routers.analytics.get_account_type", return_value="User"),
        patch("src.routers.analytics.get_token_login", return_value="alice"),
        patch("src.routers.analytics.get_overview") as overview,
    ):
        resp = http.post("/me/analytics/overview", json={"owner": "bob", "token": "ghp_alice"})
    assert resp.status_code == 403
    assert "belongs to 'alice'" in resp.json()["detail"]
    overview.assert_not_called()
    assert db.query(ScanResult).filter(ScanResult.owner == "bob").count() == 0


def test_personal_overview_login_match_is_case_insensitive_and_unverifiable_tokens_are_refused(http, db):
    with (
        patch("src.routers.analytics.get_account_type", return_value="User"),
        patch("src.routers.analytics.get_token_login", return_value="OctoCat"),
        patch("src.routers.analytics.get_overview", return_value=MOCK_OVERVIEW),
    ):
        assert http.post("/me/analytics/overview", json={"owner": "octocat", "token": "ghp_mine"}).status_code == 200
    # A pasted token /user refuses (e.g. an installation token) can't be tied to the owner: refused, and
    # nothing is scanned or stored.
    with (
        patch("src.routers.analytics.get_account_type", return_value="User"),
        patch("src.routers.analytics.get_token_login", return_value=None),
        patch("src.routers.analytics.get_overview") as overview,
    ):
        resp = http.post("/me/analytics/overview", json={"owner": "octocat", "token": "ghp_mine"})
    assert resp.status_code == 403 and "verify which account" in resp.json()["detail"]
    overview.assert_not_called()


def test_org_overview_owner_mismatch_forbidden(http, db, mock_user):
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=mock_user.id, role="member")
    resp = http.post("/orgs/acme/analytics/overview", json={"owner": "someone-else", "token": "ghp_test"})
    assert resp.status_code == 403


# ── GitHub App installation-token fallback ─────────────────────────────────────

def test_org_overview_uses_installation_token_when_no_client_token(http, db, mock_user, monkeypatch):
    from pydantic import SecretStr

    from src.core.config import settings

    monkeypatch.setattr(settings, "github_app_id", "123")
    monkeypatch.setattr(settings, "github_app_private_key", SecretStr("dummy-pem"))
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=mock_user.id, role="member")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=org.id
    )
    with (
        patch("src.routers.analytics.get_overview", return_value=MOCK_OVERVIEW) as mock_overview,
        patch("src.services.token_resolution.github_app.get_installation_token", return_value="minted-token"),
    ):
        resp = http.post("/orgs/acme/analytics/overview", json={"owner": "acme"})
    assert resp.status_code == 200
    assert mock_overview.call_args.kwargs["token"] == "minted-token"


def test_org_overview_no_installation_and_no_token_returns_400(http, db, mock_user):
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=mock_user.id, role="member")
    resp = http.post("/orgs/acme/analytics/overview", json={"owner": "acme"})
    assert resp.status_code == 400


def test_personal_overview_no_installation_and_no_token_returns_400(http):
    resp = http.post("/me/analytics/overview", json={"owner": "acme"})
    assert resp.status_code == 400


def test_org_overview_fires_score_drop_notification_against_the_previous_scan(http, db, mock_user):
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=mock_user.id, role="admin")
    scans = [{**MOCK_OVERVIEW, "score": 90}, {**MOCK_OVERVIEW, "score": 60}]
    with (
        patch("src.routers.analytics.get_overview", side_effect=scans),
        patch("src.routers.analytics.notifications.notify_score_drop") as notify,
    ):
        http.post("/orgs/acme/analytics/overview", json={"owner": "acme", "token": "ghp_test"})
        notify.assert_not_called()  # first scan: nothing to compare against
        http.post("/orgs/acme/analytics/overview", json={"owner": "acme", "token": "ghp_test"})

    notify.assert_called_once_with(db, org.tenant_id, "acme", 90, 60, actor="system")


def test_a_members_ui_scan_through_the_personal_route_alerts_on_a_drop_and_takes_the_org_slot(http, db, mock_user):
    from contextlib import contextmanager

    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=mock_user.id, role="admin")
    scans = [{**MOCK_OVERVIEW, "score": 90}, {**MOCK_OVERVIEW, "score": 60}]
    slots = []

    @contextmanager
    def fake_slot(key):
        slots.append(key)
        yield

    with (
        patch("src.routers.analytics.get_overview", side_effect=scans),
        patch("src.routers.analytics.notifications.notify_score_drop") as notify,
        patch("src.routers.analytics.scan_limiter.scan_slot", fake_slot),
        patch("src.routers.analytics.get_account_type", return_value="Organization"),
    ):
        http.post("/me/analytics/overview", json={"owner": "acme", "token": "ghp_test"})
        notify.assert_not_called()  # first scan: nothing to compare against
        http.post("/me/analytics/overview", json={"owner": "acme", "token": "ghp_test"})

    notify.assert_called_once_with(db, org.tenant_id, "acme", 90, 60, actor="system")
    assert slots == [f"org:{org.tenant_id}"] * 2


def test_a_non_members_personal_scan_neither_alerts_nor_takes_an_org_slot(http, db, mock_user):
    from contextlib import contextmanager

    org_repo.get_or_create(db, github_login="acme")  # the user is not a member
    slots = []

    @contextmanager
    def fake_slot(key):
        slots.append(key)
        yield

    with (
        patch("src.routers.analytics.get_overview", side_effect=[{**MOCK_OVERVIEW, "score": 90}, {**MOCK_OVERVIEW, "score": 20}]),
        patch("src.routers.analytics.notifications.notify_score_drop") as notify,
        patch("src.routers.analytics.scan_limiter.scan_slot", fake_slot),
        patch("src.routers.analytics.get_account_type", return_value="Organization"),
    ):
        http.post("/me/analytics/overview", json={"owner": "acme", "token": "ghp_test"})
        http.post("/me/analytics/overview", json={"owner": "acme", "token": "ghp_test"})

    notify.assert_not_called()
    assert slots == [f"user:{mock_user.id}"] * 2


def test_score_drop_ignores_another_tenants_scan_of_the_same_owner(http, db, mock_user):
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=mock_user.id, role="admin")
    other_org = org_repo.get_or_create(db, github_login="other")
    scan_results_repo.insert(
        db, owner="acme", score=99, total_checks=6, failed_checks=0, checks=[], tenant_id=other_org.tenant_id
    )
    with (
        patch("src.routers.analytics.get_overview", return_value={**MOCK_OVERVIEW, "score": 50}),
        patch("src.routers.analytics.notifications.notify_score_drop") as notify,
    ):
        http.post("/orgs/acme/analytics/overview", json={"owner": "acme", "token": "ghp_test"})

    notify.assert_not_called()


# ── per-org hygiene scoring (#561) ────────────────────────────────────────────

def _org_with_role(db, user, role):
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=user.id, role=role)
    return org


def test_hygiene_scoring_defaults_to_following_the_instance(http, db, mock_user):
    _org_with_role(db, mock_user, "admin")
    with patch("src.services.analytics_service.get_config", return_value="false"):
        body = http.get("/orgs/acme/hygiene-scoring").json()
    assert body == {"enabled": None, "effective": False, "instance_default": False}


def test_admin_sets_and_clears_the_org_override_and_it_is_audited(http, db, mock_user):
    from src.core.db import AuditLog

    org = _org_with_role(db, mock_user, "admin")
    with patch("src.services.analytics_service.get_config", return_value="false"):
        on = http.put("/orgs/acme/hygiene-scoring", json={"enabled": True}).json()
        assert on == {"enabled": True, "effective": True, "instance_default": False}
        db.refresh(org)
        assert org.score_hygiene_checks is True
        cleared = http.put("/orgs/acme/hygiene-scoring", json={"enabled": None}).json()
        assert cleared == {"enabled": None, "effective": False, "instance_default": False}
    assert db.query(AuditLog).filter(AuditLog.action == "hygiene_scoring.updated").count() == 2

    # Re-saving the same value is a no-op: no new audit row.
    with patch("src.services.analytics_service.get_config", return_value="false"):
        http.put("/orgs/acme/hygiene-scoring", json={"enabled": None})
    assert db.query(AuditLog).filter(AuditLog.action == "hygiene_scoring.updated").count() == 2


def test_member_cannot_read_or_change_hygiene_scoring(http, db, mock_user):
    _org_with_role(db, mock_user, "member")
    assert http.get("/orgs/acme/hygiene-scoring").status_code == 403
    assert http.put("/orgs/acme/hygiene-scoring", json={"enabled": True}).status_code == 403


def test_org_scan_uses_the_orgs_hygiene_setting_not_the_instances(http, db, mock_user):
    org = _org_with_role(db, mock_user, "admin")
    org.score_hygiene_checks = True
    db.flush()
    with (
        patch("src.services.analytics_service.get_config", return_value="false"),
        patch("src.routers.analytics.get_overview", return_value=MOCK_OVERVIEW) as overview,
    ):
        http.post("/orgs/acme/analytics/overview", json={"owner": "acme", "token": "ghp_test"})
    assert overview.call_args.kwargs["score_hygiene"] is True


def test_personal_scan_of_a_members_org_uses_the_orgs_setting_and_other_owners_use_the_instance(http, db, mock_user):
    org = _org_with_role(db, mock_user, "admin")
    org.score_hygiene_checks = True
    db.flush()
    with (
        patch("src.routers.analytics.get_account_type", return_value="Organization"),
        patch("src.routers.analytics.get_overview", return_value=MOCK_OVERVIEW) as overview,
    ):
        http.post("/me/analytics/overview", json={"owner": "acme", "token": "ghp_test"})
        assert overview.call_args.kwargs["score_hygiene"] is True
        http.post("/me/analytics/overview", json={"owner": "octocat", "token": "ghp_test"})
        assert overview.call_args.kwargs["score_hygiene"] is None


# ── scoring exclusions (#1276) ───────────────────────────────────────────────

def test_admin_sets_exclusions_normalised_and_audited_and_a_member_can_read_them(http, db, mock_user):
    from src.core.db import AuditLog

    org = _org_with_role(db, mock_user, "admin")
    assert http.get("/orgs/acme/scoring-exclusions").json() == {"patterns": []}

    resp = http.put("/orgs/acme/scoring-exclusions", json={"patterns": [" Sandbox-* ", "legacy", "legacy"]})

    assert resp.status_code == 200 and resp.json() == {"patterns": ["sandbox-*", "legacy"]}
    db.refresh(org)
    assert org.scoring_excluded_repos == ["sandbox-*", "legacy"]
    audit = db.query(AuditLog).filter(AuditLog.action == "scoring_exclusions.updated").one()
    assert json.loads(audit.payload) == {"patterns": ["sandbox-*", "legacy"], "previous": []}
    # Saving the same list again writes nothing; an empty list clears the column.
    http.put("/orgs/acme/scoring-exclusions", json={"patterns": ["sandbox-*", "legacy"]})
    assert db.query(AuditLog).filter(AuditLog.action == "scoring_exclusions.updated").count() == 1
    http.put("/orgs/acme/scoring-exclusions", json={"patterns": []})
    db.refresh(org)
    assert org.scoring_excluded_repos is None


def test_a_put_without_patterns_keeps_the_stored_exclusions(http, db, mock_user):
    # A body that lost the field -- {} or a misspelt key -- must not read as the default empty list and
    # wipe what the org excluded; only an explicit [] clears it (#2534).
    org = _org_with_role(db, mock_user, "admin")
    http.put("/orgs/acme/scoring-exclusions", json={"patterns": ["legacy-*"]})

    for body in ({}, {"excluded_repos": ["typo"]}):
        assert http.put("/orgs/acme/scoring-exclusions", json=body).status_code == 422

    db.refresh(org)
    assert org.scoring_excluded_repos == ["legacy-*"]
    assert http.get("/orgs/acme/scoring-exclusions").json() == {"patterns": ["legacy-*"]}


@pytest.mark.parametrize(
    "patterns", [["owner/repo"], ["has space"], [""], ["x" * 101], [f"r{i}" for i in range(51)], ["*"], ["?*"], ["ok", "**"]]
)
def test_invalid_exclusion_patterns_are_rejected(http, db, mock_user, patterns):
    _org_with_role(db, mock_user, "admin")
    assert http.put("/orgs/acme/scoring-exclusions", json={"patterns": patterns}).status_code == 422


def test_a_member_reads_but_cannot_change_exclusions(http, db, mock_user):
    _org_with_role(db, mock_user, "member")
    assert http.get("/orgs/acme/scoring-exclusions").status_code == 200
    assert http.put("/orgs/acme/scoring-exclusions", json={"patterns": ["x"]}).status_code == 403


def test_a_members_ui_scan_through_the_personal_route_uses_the_orgs_exclusions(http, db, mock_user):
    org = _org_with_role(db, mock_user, "admin")  # a pasted token in a PAT-only org needs admin; members use the App
    org.scoring_excluded_repos = ["sandbox-*"]
    db.flush()
    with (
        patch("src.routers.analytics.get_account_type", return_value="Organization"),
        patch("src.routers.analytics.get_overview", return_value=MOCK_OVERVIEW) as overview,
    ):
        http.post("/me/analytics/overview", json={"owner": "acme", "token": "ghp_test"})
        assert overview.call_args.kwargs["exclude_repos"] == ["sandbox-*"]
        # Another login, or an org the caller is not in, is scored with none of this org's settings.
        http.post("/me/analytics/overview", json={"owner": "octocat", "token": "ghp_test"})
        assert overview.call_args.kwargs["exclude_repos"] == []


def test_org_scan_passes_the_orgs_exclusions_to_the_scan(http, db, mock_user):
    org = _org_with_role(db, mock_user, "admin")
    org.scoring_excluded_repos = ["sandbox-*"]
    db.flush()
    with patch("src.routers.analytics.get_overview", return_value=MOCK_OVERVIEW) as overview:
        http.post("/orgs/acme/analytics/overview", json={"owner": "acme", "token": "ghp_test"})
    assert overview.call_args.kwargs["exclude_repos"] == ["sandbox-*"]
