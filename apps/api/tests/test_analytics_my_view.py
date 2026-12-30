"""Tests for the My View endpoint."""

from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.core.auth import UserOut, require_auth
from src.core.db import User, get_db
from src.routers.analytics import router


def _make_user(db, email: str) -> UserOut:
    user = User(email=email, name=None, password_hash=None, is_workspace_admin=False)
    db.add(user)
    db.commit()
    db.refresh(user)
    return UserOut(id=user.id, email=user.email, name=user.name, is_workspace_admin=False)


@pytest.fixture()
def mock_user(db):
    return _make_user(db, "myview@example.com")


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


def test_my_view_requires_auth(db):
    a = FastAPI()
    a.dependency_overrides[get_db] = lambda: db
    a.include_router(router)
    resp = TestClient(a).get("/me/github/my-view?owner=acme")
    assert resp.status_code == 401


def test_my_view_no_token_available_returns_400(http):
    resp = http.get("/me/github/my-view?owner=acme")
    assert resp.status_code == 400


def test_my_view_degrades_to_empty_when_login_unresolvable(http):
    """An installation (App) token can't call GET /user, and this mock_user has no
    GitHub-OAuth-linked login to fall back on either -- this should degrade to an empty
    MyViewResponse flagged identity_unresolved, not 500 the page."""
    with (
        patch("src.routers.analytics.resolve_owner_token", return_value="ghp_test"),
        patch("src.routers.analytics.GitHubClient") as mock_client,
    ):
        mock_client.return_value.request.side_effect = httpx.HTTPStatusError(
            "boom",
            request=httpx.Request("GET", "https://api.github.com/user"),
            response=httpx.Response(403, request=httpx.Request("GET", "https://api.github.com/user")),
        )
        resp = http.get("/me/github/my-view?owner=acme")

    assert resp.status_code == 200
    body = resp.json()
    assert body == {
        "my_open_prs": [],
        "review_requests": [],
        "assigned_issues": [],
        "identity_unresolved": True,
        "my_open_prs_total": 0,
        "review_requests_total": 0,
        "assigned_issues_total": 0,
        "incomplete": False,
    }


def test_my_view_propagates_unexpected_user_endpoint_error(http):
    """A non-403 failure calling GET /user must propagate, not masquerade as
    identity_unresolved ("this user has zero PRs/issues")."""
    with (
        patch("src.routers.analytics.resolve_owner_token", return_value="ghp_test"),
        patch("src.routers.analytics.GitHubClient") as mock_client,
    ):
        mock_client.return_value.request.side_effect = httpx.HTTPStatusError(
            "boom",
            request=httpx.Request("GET", "https://api.github.com/user"),
            response=httpx.Response(500, request=httpx.Request("GET", "https://api.github.com/user")),
        )
        resp = http.get("/me/github/my-view?owner=acme")
    assert resp.status_code == 400


def test_my_view_propagates_network_error_from_user_endpoint(http):
    """A network-level failure (timeout, DNS, connection reset) calling GET /user must
    also propagate rather than being treated as the expected App-token case."""
    with (
        patch("src.routers.analytics.resolve_owner_token", return_value="ghp_test"),
        patch("src.routers.analytics.GitHubClient") as mock_client,
    ):
        mock_client.return_value.request.side_effect = httpx.RequestError(
            "boom", request=httpx.Request("GET", "https://api.github.com/user")
        )
        resp = http.get("/me/github/my-view?owner=acme")
    assert resp.status_code == 503


def test_my_view_resolves_the_linked_account_login_by_id_when_user_endpoint_unresolvable(db, mock_user, http):
    """A GitHub App installation token can't call GET /user, but if the signed-in Clevis
    user linked their own GitHub identity via OAuth, my-view should use that account's current
    login (looked up by id, #1245) rather than degrading to empty."""
    row = db.get(User, mock_user.id)
    row.github_user_id, row.github_login = 4242, "stale-name"
    db.commit()

    def _request_side_effect(method, path, params=None):
        if path == "/user":
            raise httpx.HTTPStatusError(
                "boom",
                request=httpx.Request("GET", "https://api.github.com/user"),
                response=httpx.Response(403, request=httpx.Request("GET", "https://api.github.com/user")),
            )
        if path == "/search/issues":
            q = params["q"]
            if "author:octocat" in q:
                return {"items": [{
                    "number": 12,
                    "title": "Fix bug",
                    "repository_url": "https://api.github.com/repos/acme/api",
                    "html_url": "https://github.com/acme/api/pull/12",
                    "updated_at": "2026-07-20T00:00:00Z",
                }]}
            return {"items": []}
        return {}

    with (
        patch("src.routers.analytics.resolve_owner_token", return_value="ghp_test"),
        patch("src.routers.analytics.get_account_type", return_value="Organization"),
        patch("src.routers.analytics.github_app.get_user_login_by_id", return_value="octocat"),
        patch("src.routers.analytics.GitHubClient") as mock_client,
    ):
        mock_client.return_value.request.side_effect = _request_side_effect
        mock_client.return_value.request_paginated.return_value = []
        resp = http.get("/me/github/my-view?owner=acme")

    assert resp.status_code == 200
    body = resp.json()
    assert body["identity_unresolved"] is False
    assert len(body["my_open_prs"]) == 1
    assert body["my_open_prs"][0]["repository"] == "acme/api"


def test_my_view_success(http):
    pr_item = {
        "number": 12,
        "title": "Fix bug",
        "repository_url": "https://api.github.com/repos/acme/api",
        "html_url": "https://github.com/acme/api/pull/12",
        "updated_at": "2026-07-20T00:00:00Z",
    }
    issue_item = {
        "number": 3,
        "title": "Investigate flake",
        "repository_url": "https://api.github.com/repos/acme/worker",
        "html_url": "https://github.com/acme/worker/issues/3",
        "updated_at": "2026-07-19T00:00:00Z",
    }

    searches = {}

    def _request_side_effect(method, path, params=None):
        if path == "/user":
            return {"login": "octocat"}
        if path == "/orgs/acme/repos":
            return {"total_count": 0}
        if path == "/search/issues":
            q = params["q"]
            searches[q] = (params.get("sort"), params.get("order"))
            if "author:octocat" in q:
                return {"items": [pr_item]}
            if "review-requested:octocat" in q:
                return {"items": []}
            if "assignee:octocat" in q:
                return {"items": [issue_item]}
        return {}

    with (
        patch("src.routers.analytics.resolve_owner_token", return_value="ghp_test"),
        patch("src.routers.analytics.get_account_type", return_value="Organization"),
        patch("src.routers.analytics.GitHubClient") as mock_client,
    ):
        mock_client.return_value.request.side_effect = _request_side_effect
        mock_client.return_value.request_paginated.return_value = []
        resp = http.get("/me/github/my-view?owner=acme")

    assert resp.status_code == 200
    assert searches == {
        "is:pr is:open author:octocat": ("updated", "desc"),
        "is:pr is:open review-requested:octocat": ("created", "asc"),
        "is:issue is:open assignee:octocat": ("updated", "desc"),
    }
    body = resp.json()
    assert len(body["my_open_prs"]) == 1
    assert body["my_open_prs"][0]["repository"] == "acme/api"
    assert body["review_requests"] == []
    assert len(body["assigned_issues"]) == 1
    assert body["assigned_issues"][0]["repository"] == "acme/worker"


def test_my_view_falls_back_to_client_supplied_token_header(http):
    with patch("src.routers.analytics.GitHubClient") as mock_client:
        # 403 = the expected degrade-to-empty /user case; this test targets the
        # X-GitHub-Token header path, not /user's error handling.
        mock_client.return_value.request.side_effect = httpx.HTTPStatusError(
            "boom",
            request=httpx.Request("GET", "https://api.github.com/user"),
            response=httpx.Response(403, request=httpx.Request("GET", "https://api.github.com/user")),
        )
        resp = http.get("/me/github/my-view?owner=acme", headers={"X-GitHub-Token": "ghp_client"})

    assert resp.status_code == 200
    assert resp.json()["my_open_prs"] == []


def test_my_view_search_failure_degrades_each_list_to_empty_and_flags_incomplete(http):
    def _request_side_effect(method, path, params=None):
        if path == "/user":
            return {"login": "octocat"}
        if path == "/search/issues":
            raise httpx.HTTPStatusError(
                "boom",
                request=httpx.Request("GET", "https://api.github.com/search/issues"),
                response=httpx.Response(403, request=httpx.Request("GET", "https://api.github.com/search/issues")),
            )
        return {}

    body = _run_view(http, _request_side_effect)

    assert body["my_open_prs"] == [] and body["review_requests"] == [] and body["assigned_issues"] == []
    assert body["incomplete"] is True


def _pr_item(n, repo="acme/api"):
    return {
        "number": n,
        "title": f"PR {n}",
        "repository_url": f"https://api.github.com/repos/{repo}",
        "html_url": f"https://github.com/{repo}/pull/{n}",
        "updated_at": "2026-07-20T00:00:00Z",
        "created_at": "2026-07-01T00:00:00Z",
    }


def _run_view(http, request_side_effect):
    with (
        patch("src.routers.analytics.resolve_owner_token", return_value="ghp_test"),
        patch("src.routers.analytics.get_account_type", return_value="Organization"),
        patch("src.routers.analytics.GitHubClient") as mock_client,
    ):
        mock_client.return_value.request.side_effect = request_side_effect
        mock_client.return_value.request_paginated.return_value = []
        return http.get("/me/github/my-view?owner=acme").json()


def test_my_view_reports_real_search_totals_not_the_capped_list_length(http):
    def req(method, path, params=None):
        if path == "/user":
            return {"login": "octocat"}
        if path == "/search/issues":
            q = params["q"]
            if "review-requested:octocat" in q:
                return {"total_count": 37, "items": [_pr_item(n) for n in range(10)]}
            if "assignee:octocat" in q:
                return {"total_count": 4, "items": []}
            return {"total_count": 0, "items": []}
        return {}

    body = _run_view(http, req)

    assert len(body["review_requests"]) == 10
    assert body["review_requests_total"] == 37
    assert body["assigned_issues_total"] == 4
    assert body["incomplete"] is False


def test_my_view_flags_incomplete_when_a_search_fails(http):
    def req(method, path, params=None):
        if path == "/user":
            return {"login": "octocat"}
        if path == "/search/issues":
            if "review-requested:octocat" in params["q"]:
                raise httpx.RequestError("rate limited")
            return {"total_count": 0, "items": []}
        return {}

    body = _run_view(http, req)

    assert body["incomplete"] is True and body["review_requests"] == []


@pytest.mark.parametrize(
    "check_runs, expected",
    [
        ([{"status": "completed", "conclusion": "success"}], "passing"),
        ([{"status": "completed", "conclusion": "success"}, {"status": "completed", "conclusion": "failure"}], "failing"),
        ([{"status": "completed", "conclusion": "success"}, {"status": "in_progress", "conclusion": None}], "pending"),
        ([{"status": "completed", "conclusion": "cancelled"}], "failing"),
        ([{"status": "completed", "conclusion": "skipped"}, {"status": "completed", "conclusion": "neutral"}], "passing"),
        ([], "unknown"),
    ],
)
def test_my_view_attaches_per_pr_ci_status_to_the_users_open_prs(http, check_runs, expected):
    def req(method, path, params=None):
        if path == "/user":
            return {"login": "octocat"}
        if path == "/search/issues":
            return {"total_count": 1, "items": [_pr_item(7)] if "author:octocat" in params["q"] else []}
        if path == "/repos/acme/api/pulls/7":
            return {"head": {"sha": "abc123"}}
        if path == "/repos/acme/api/commits/abc123/check-runs":
            return {"check_runs": check_runs}
        return {}

    body = _run_view(http, req)

    assert [p["ci_status"] for p in body["my_open_prs"]] == [expected]
    assert body["review_requests"] == [] and all("ci_status" not in p or p["ci_status"] is None for p in body["review_requests"])


def test_my_view_ci_lookup_failure_is_unknown_not_an_error(http):
    def req(method, path, params=None):
        if path == "/user":
            return {"login": "octocat"}
        if path == "/search/issues":
            return {"total_count": 1, "items": [_pr_item(7)] if "author:octocat" in params["q"] else []}
        if path.startswith("/repos/acme/api/"):
            raise httpx.RequestError("boom")
        return {}

    body = _run_view(http, req)

    assert [p["ci_status"] for p in body["my_open_prs"]] == ["unknown"]


def _ci_view(http, *, runs, total=None, status=None):
    def req(method, path, params=None):
        if path == "/user":
            return {"login": "octocat"}
        if path == "/search/issues":
            return {"total_count": 1, "items": [_pr_item(7)] if "author:octocat" in params["q"] else []}
        if path == "/repos/acme/api/pulls/7":
            return {"head": {"sha": "abc123"}}
        if path == "/repos/acme/api/commits/abc123/check-runs":
            return {"total_count": len(runs) if total is None else total, "check_runs": runs}
        if path == "/repos/acme/api/commits/abc123/status":
            return status or {"state": "pending", "statuses": []}
        return {}

    return _run_view(http, req)["my_open_prs"][0]["ci_status"]


def test_my_view_ci_reads_legacy_commit_statuses_too(http):
    assert _ci_view(http, runs=[], status={"state": "failure", "statuses": [{"state": "failure"}]}) == "failing"
    assert _ci_view(http, runs=[], status={"state": "success", "statuses": [{"state": "success"}]}) == "passing"
    assert _ci_view(http, runs=[], status={"state": "pending", "statuses": [{"state": "pending"}]}) == "pending"
    ok = [{"status": "completed", "conclusion": "success"}]
    assert _ci_view(http, runs=ok, status={"state": "failure", "statuses": [{"state": "failure"}]}) == "failing"


def test_my_view_ci_is_unknown_not_passing_when_check_runs_were_truncated(http):
    ok = [{"status": "completed", "conclusion": "success"}]
    assert _ci_view(http, runs=ok, total=250) == "unknown"
    failed = [{"status": "completed", "conclusion": "failure"}]
    assert _ci_view(http, runs=failed, total=250) == "failing"
