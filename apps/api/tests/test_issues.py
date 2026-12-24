"""Tests for the file-as-GitHub-issue route.

Admin-gated when `owner` is a connected Clevis org; needs `Issues: write` (GitHub 403 -> 400).
"""

from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.core.auth import UserOut, require_auth
from src.core.db import AuditLog, User, get_db
from src.repositories import org_membership_repo, org_repo
from src.routers.issues import router


def _make_user(db, email: str) -> UserOut:
    user = User(email=email, name=None, password_hash=None, is_workspace_admin=False)
    db.add(user)
    db.commit()
    db.refresh(user)
    return UserOut(id=user.id, email=user.email, name=user.name, is_workspace_admin=False)


@pytest.fixture()
def user(db) -> UserOut:
    return _make_user(db, "file-issue@example.com")


@pytest.fixture()
def client(db, user) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_auth] = lambda: user
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def test_requires_auth(db):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    resp = TestClient(app).post("/me/repos/acme/api/issues", json={"title": "x"})
    assert resp.status_code == 401


def test_no_token_available_returns_400(client):
    # No membership for "acme", no personal install, no client token -> nothing to use.
    resp = client.post("/me/repos/acme/api/issues", json={"title": "MFA not enforced"})
    assert resp.status_code == 400


def test_member_of_connected_org_is_forbidden(client, db, user):
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=user.id, role="member")
    db.commit()

    resp = client.post(
        "/me/repos/acme/api/issues", json={"title": "Fix it", "token": "ghp_member"}
    )
    assert resp.status_code == 403


def test_admin_creates_issue_and_writes_audit(client, db, user):
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=user.id, role="admin")
    db.commit()

    with patch("src.routers.issues.GitHubClient") as mock_client:
        mock_client.return_value.request.return_value = {
            "number": 42,
            "html_url": "https://github.com/acme/api/issues/42",
        }
        resp = client.post(
            "/me/repos/acme/api/issues",
            json={"title": "Enforce org MFA", "body": "remediation steps", "token": "ghp_admin"},
        )

    assert resp.status_code == 201
    assert resp.json() == {"number": 42, "html_url": "https://github.com/acme/api/issues/42", "existing": False}

    _method, path = mock_client.return_value.request.call_args[0][:2]
    assert path == "/repos/acme/api/issues"

    log = db.query(AuditLog).filter(AuditLog.action == "issues.create").one()
    assert log.target == "acme/api" and log.actor == user.email


def test_bring_your_own_pat_against_an_unconnected_owner_audits_under_the_personal_tenant(client, db, user):
    # No Clevis org -> personal path; the audit row must land on the personal tenant, since
    # audit_logs' RLS rejects a NULL tenant_id.
    from src.repositories import tenant_repo

    with patch("src.routers.issues.GitHubClient") as mock_client:
        mock_client.return_value.request.return_value = {"number": 1, "html_url": "u"}
        resp = client.post(
            "/me/repos/someone/api/issues", json={"title": "x", "token": "ghp_byo"}
        )
    assert resp.status_code == 201
    log = db.query(AuditLog).filter(AuditLog.action == "issues.create").one()
    assert log.tenant_id == tenant_repo.ensure_personal_tenant(db, user.id).id


def test_github_permission_error_maps_to_400(client, db, user):
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=user.id, role="admin")
    db.commit()

    err = httpx.HTTPStatusError(
        "403", request=httpx.Request("POST", "https://api.github.com"),
        response=httpx.Response(403),
    )
    with patch("src.routers.issues.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = err
        resp = client.post(
            "/me/repos/acme/api/issues", json={"title": "x", "token": "ghp_noscope"}
        )
    assert resp.status_code == 400
    assert "403" in resp.json()["detail"]

    # The attempt is still audited even though GitHub rejected it.
    assert db.query(AuditLog).filter(AuditLog.action == "issues.create").count() == 1


def _admin_of_acme(db, user):
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=user.id, role="admin")
    db.commit()


MARKER = "<!-- clevis:finding=mfa_required:api -->"


def test_a_finding_issue_carries_the_hidden_marker_when_none_exists(client, db, user):
    _admin_of_acme(db, user)

    with patch("src.routers.issues.GitHubClient") as mock_client:
        mock_client.return_value.request_paginated.return_value = [{"number": 3, "body": "unrelated", "html_url": "u"}]
        mock_client.return_value.request.return_value = {"number": 42, "html_url": "https://github.com/acme/api/issues/42"}
        resp = client.post(
            "/me/repos/acme/api/issues",
            json={"title": "Enforce org MFA", "body": "steps", "token": "ghp_admin", "check_id": "mfa_required"},
        )

    assert resp.status_code == 201
    assert resp.json()["existing"] is False
    sent = mock_client.return_value.request.call_args.kwargs["json"]
    assert sent["body"] == f"steps\n\n{MARKER}"


def test_an_open_issue_for_the_same_finding_is_returned_instead_of_a_duplicate(client, db, user):
    _admin_of_acme(db, user)
    existing = {"number": 9, "html_url": "https://github.com/acme/api/issues/9", "body": f"steps\n\n{MARKER}", "user": {"type": "Bot"}}

    with patch("src.routers.issues.GitHubClient") as mock_client:
        mock_client.return_value.request_paginated.return_value = [existing]
        resp = client.post(
            "/me/repos/acme/api/issues",
            json={"title": "Enforce org MFA", "token": "ghp_admin", "check_id": "mfa_required"},
        )

    assert resp.status_code == 200
    assert resp.json() == {"number": 9, "html_url": "https://github.com/acme/api/issues/9", "existing": True}
    mock_client.return_value.request.assert_not_called()  # nothing was created
    assert db.query(AuditLog).filter(AuditLog.action == "issues.reused").count() == 1


def test_a_pull_request_carrying_the_marker_does_not_count_as_the_issue(client, db, user):
    _admin_of_acme(db, user)
    pr = {"number": 5, "html_url": "u", "body": MARKER, "pull_request": {"url": "x"}}

    with patch("src.routers.issues.GitHubClient") as mock_client:
        mock_client.return_value.request_paginated.return_value = [pr]
        mock_client.return_value.request.return_value = {"number": 6, "html_url": "u6"}
        resp = client.post(
            "/me/repos/acme/api/issues", json={"title": "x", "token": "ghp_admin", "check_id": "mfa_required"}
        )

    assert resp.status_code == 201 and resp.json()["number"] == 6


def test_the_marker_is_per_repository(client, db, user):
    _admin_of_acme(db, user)
    other_repo = {"number": 9, "html_url": "u9", "body": "<!-- clevis:finding=mfa_required:web -->"}

    with patch("src.routers.issues.GitHubClient") as mock_client:
        mock_client.return_value.request_paginated.return_value = [other_repo]
        mock_client.return_value.request.return_value = {"number": 10, "html_url": "u10"}
        resp = client.post(
            "/me/repos/acme/api/issues", json={"title": "x", "token": "ghp_admin", "check_id": "mfa_required"}
        )

    assert resp.status_code == 201


def test_without_a_check_id_nothing_is_looked_up_and_no_marker_is_added(client, db, user):
    _admin_of_acme(db, user)

    with patch("src.routers.issues.GitHubClient") as mock_client:
        mock_client.return_value.request.return_value = {"number": 1, "html_url": "u"}
        resp = client.post("/me/repos/acme/api/issues", json={"title": "x", "body": "b", "token": "ghp_admin"})

    assert resp.status_code == 201
    mock_client.return_value.request_paginated.assert_not_called()
    assert mock_client.return_value.request.call_args.kwargs["json"]["body"] == "b"


def test_the_lookup_walks_newest_first_and_stops_at_the_marker(client, db, user):
    _admin_of_acme(db, user)

    with patch("src.routers.issues.GitHubClient") as mock_client:
        mock_client.return_value.request_paginated.return_value = []
        mock_client.return_value.request.return_value = {"number": 1, "html_url": "u"}
        client.post("/me/repos/acme/api/issues", json={"title": "x", "token": "ghp_admin", "check_id": "mfa_required"})

    call = mock_client.return_value.request_paginated.call_args
    assert call.args[0] == "/repos/acme/api/issues"
    assert call.kwargs["params"] == {"state": "open", "sort": "created", "direction": "desc"}
    stop = call.kwargs["stop_when"]
    assert stop([{"body": MARKER, "user": {"type": "Bot"}}]) is True
    assert stop([{"body": "other"}, {"body": None}]) is False


def test_a_check_id_that_could_break_out_of_the_comment_is_refused(client, db, user):
    _admin_of_acme(db, user)
    resp = client.post(
        "/me/repos/acme/api/issues", json={"title": "x", "token": "ghp_admin", "check_id": "a --> <script>"}
    )
    assert resp.status_code == 422


def test_the_finding_marker_ignores_the_repository_name_case():
    from src.routers.issues import finding_marker

    assert finding_marker("check", "API") == finding_marker("check", "api")


def test_a_marker_planted_by_an_outsider_is_not_reused(client, db, user):
    _admin_of_acme(db, user)
    planted = {"number": 7, "html_url": "u7", "body": MARKER, "user": {"type": "User"}, "author_association": "NONE"}

    with patch("src.routers.issues.GitHubClient") as mock_client:
        mock_client.return_value.request_paginated.return_value = [planted]
        mock_client.return_value.request.return_value = {"number": 8, "html_url": "u8"}
        resp = client.post("/me/repos/acme/api/issues", json={"title": "t", "check_id": "mfa_required", "token": "ghp_x"})

    assert resp.status_code == 201 and resp.json()["number"] == 8
