"""Tests for the org-wide failed-runs and release-timeline routes."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.core.auth import UserOut, require_auth
from src.core.db import User, get_db
from src.repositories import org_membership_repo, org_repo
from src.routers.github import router as github_router

_MEMBER = UserOut(id=1, email="member@example.com", name=None, is_workspace_admin=False)


@pytest.fixture()
def acme_org(db):
    user = User(id=_MEMBER.id, email=_MEMBER.email, name=None, password_hash=None, is_workspace_admin=False)
    db.add(user)
    db.commit()
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=user.id, role="member")
    return org


@pytest.fixture()
def client(db, acme_org):
    app = FastAPI()
    app.include_router(github_router)
    app.dependency_overrides[require_auth] = lambda: _MEMBER
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def _run(id_, workflow_id, status, conclusion, created_at):
    return {
        "id": id_,
        "workflow_id": workflow_id,
        "name": "CI",
        "status": status,
        "conclusion": conclusion,
        "head_branch": "main",
        "created_at": created_at,
        "run_started_at": created_at,
        "updated_at": created_at,
        "html_url": f"https://github.com/acme/api/actions/runs/{id_}",
        "actor": {"login": "alice"},
    }


def test_failed_runs_requires_three_consecutive_failures(client):
    with patch("src.routers.github.GitHubClient") as mock_client:
        mock_client.return_value.request_paginated.return_value = [{"name": "api"}]
        mock_client.return_value.request.return_value = {
            "workflow_runs": [
                _run(3, 1, "completed", "failure", "2026-07-20T00:00:00Z"),
                _run(2, 1, "completed", "failure", "2026-07-19T00:00:00Z"),
                _run(1, 1, "completed", "success", "2026-07-18T00:00:00Z"),
            ]
        }
        resp = client.post("/github/orgs/acme/failed-runs", json={"token": "ghp_testtoken123456789012345678901234"})

    assert resp.status_code == 200
    assert resp.json()["runs"] == []  # only 2 consecutive failures, below the threshold of 3


def test_failed_runs_dedups_to_one_entry_per_streak(client):
    with patch("src.routers.github.GitHubClient") as mock_client:
        mock_client.return_value.request_paginated.return_value = [{"name": "api"}]
        mock_client.return_value.request.return_value = {
            "workflow_runs": [
                _run(4, 1, "completed", "failure", "2026-07-21T00:00:00Z"),
                _run(3, 1, "completed", "failure", "2026-07-20T00:00:00Z"),
                _run(2, 1, "completed", "failure", "2026-07-19T00:00:00Z"),
                _run(1, 1, "completed", "success", "2026-07-18T00:00:00Z"),
            ]
        }
        resp = client.post("/github/orgs/acme/failed-runs", json={"token": "ghp_testtoken123456789012345678901234"})

    assert resp.status_code == 200
    runs = resp.json()["runs"]
    assert len(runs) == 1
    assert runs[0]["run_id"] == 4
    assert runs[0]["consecutive_failures"] == 3


@pytest.mark.parametrize(
    ("status", "conclusion"),
    [("queued", None), ("in_progress", None), ("completed", "cancelled"), ("completed", "skipped")],
)
def test_failed_runs_streak_ignores_runs_without_a_result(client, status, conclusion):
    with patch("src.routers.github.GitHubClient") as mock_client:
        mock_client.return_value.request_paginated.return_value = [{"name": "api"}]
        mock_client.return_value.request.return_value = {
            "workflow_runs": [
                _run(6, 1, status, conclusion, "2026-07-23T00:00:00Z"),
                _run(5, 1, "completed", "failure", "2026-07-22T00:00:00Z"),
                _run(4, 1, status, conclusion, "2026-07-21T00:00:00Z"),
                _run(3, 1, "completed", "failure", "2026-07-20T00:00:00Z"),
                _run(2, 1, "completed", "failure", "2026-07-19T00:00:00Z"),
                _run(1, 1, "completed", "success", "2026-07-18T00:00:00Z"),
            ]
        }
        resp = client.post("/github/orgs/acme/failed-runs", json={"token": "ghp_testtoken123456789012345678901234"})

    assert resp.status_code == 200
    runs = resp.json()["runs"]
    assert len(runs) == 1
    assert runs[0]["run_id"] == 5
    assert runs[0]["url"].endswith("/runs/5")
    assert runs[0]["duration_seconds"] == 0
    assert runs[0]["consecutive_failures"] == 3


def test_failed_runs_newer_success_ends_the_streak(client):
    with patch("src.routers.github.GitHubClient") as mock_client:
        mock_client.return_value.request_paginated.return_value = [{"name": "api"}]
        mock_client.return_value.request.return_value = {
            "workflow_runs": [
                _run(5, 1, "in_progress", None, "2026-07-22T00:00:00Z"),
                _run(4, 1, "completed", "success", "2026-07-21T00:00:00Z"),
                _run(3, 1, "completed", "failure", "2026-07-20T00:00:00Z"),
                _run(2, 1, "completed", "failure", "2026-07-19T00:00:00Z"),
                _run(1, 1, "completed", "failure", "2026-07-18T00:00:00Z"),
            ]
        }
        resp = client.post("/github/orgs/acme/failed-runs", json={"token": "ghp_testtoken123456789012345678901234"})

    assert resp.status_code == 200
    assert resp.json()["runs"] == []


def test_failed_runs_one_bad_repo_does_not_blank_others(client):
    def _paginated_side_effect(path, params=None, **_kwargs):
        return [{"name": "repo-bad"}, {"name": "repo-good"}]

    def _request_side_effect(method, path, params=None):
        if "repo-bad" in path:
            raise httpx.RequestError("boom")
        return {
            "workflow_runs": [
                _run(3, 1, "completed", "failure", "2026-07-20T00:00:00Z"),
                _run(2, 1, "completed", "failure", "2026-07-19T00:00:00Z"),
                _run(1, 1, "completed", "failure", "2026-07-18T00:00:00Z"),
            ]
        }

    with patch("src.routers.github.GitHubClient") as mock_client:
        mock_client.return_value.request_paginated.side_effect = _paginated_side_effect
        mock_client.return_value.request.side_effect = _request_side_effect
        resp = client.post("/github/orgs/acme/failed-runs", json={"token": "ghp_testtoken123456789012345678901234"})

    assert resp.status_code == 200
    runs = resp.json()["runs"]
    assert len(runs) == 1
    assert runs[0]["repo"] == "acme/repo-good"
    # The unreadable repo is counted, so an empty list beside it is not an all-clear (#2519).
    assert resp.json()["repos_failed"] == 1 and resp.json()["repos_truncated"] is False


def test_failed_runs_no_token_returns_400(client):
    resp = client.post("/github/orgs/acme/failed-runs", json={})
    assert resp.status_code == 400


def test_failed_runs_non_member_forbidden(db):
    org_repo.get_or_create(db, github_login="acme")
    app = FastAPI()
    app.include_router(github_router)
    app.dependency_overrides[require_auth] = lambda: UserOut(id=999, email="outsider@example.com", name=None, is_workspace_admin=False)
    app.dependency_overrides[get_db] = lambda: db
    resp = TestClient(app).post("/github/orgs/acme/failed-runs", json={})
    assert resp.status_code == 404


def test_release_timeline_filters_by_days_and_excludes_missing_published_at(client):
    with patch("src.routers.github.GitHubClient") as mock_client:
        mock_client.return_value.request_paginated.return_value = [{"name": "api"}]
        mock_client.return_value.request.return_value = [
            {
                "tag_name": "v1.0.0",
                "name": "v1.0.0",
                "published_at": (datetime.now(timezone.utc) - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),  # inside the 90-day window
                "prerelease": False,
                "body": "x" * 200,
                "html_url": "https://github.com/acme/api/releases/v1.0.0",
            },
            {
                "tag_name": "v0.9.0",
                "name": "v0.9.0",
                "published_at": "2020-01-01T00:00:00Z",  # far older than the 90-day window
                "prerelease": False,
                "body": "old",
                "html_url": "https://github.com/acme/api/releases/v0.9.0",
            },
            {
                "tag_name": "draft",
                "published_at": None,  # unpublished draft, no real date
            },
        ]
        resp = client.post("/github/orgs/acme/release-timeline", json={"token": "ghp_testtoken123456789012345678901234", "days": 90})

    assert resp.status_code == 200
    releases = resp.json()["releases"]
    assert len(releases) == 1
    assert releases[0]["tag_name"] == "v1.0.0"
    assert len(releases[0]["body_preview"]) == 120


def test_release_timeline_no_token_returns_400(client):
    resp = client.post("/github/orgs/acme/release-timeline", json={})
    assert resp.status_code == 400


@pytest.mark.parametrize("route", ["failed-runs", "release-timeline"])
def test_org_feeds_read_one_repo_past_the_limit_and_say_there_are_more(client, route):
    with patch("src.routers.github.GitHubClient") as mock_client:
        mock_client.return_value.request_paginated.return_value = [{"name": f"r{i}"} for i in range(21)]
        mock_client.return_value.request.return_value = {"workflow_runs": []}
        mock_client.return_value.request.side_effect = None
        resp = client.post(f"/github/orgs/acme/{route}", json={"token": "ghp_testtoken123456789012345678901234"})

    assert resp.status_code == 200
    assert resp.json()["repos_truncated"] is True
    repo_calls = [
        c for c in mock_client.return_value.request_paginated.call_args_list if c.args[0] == "/orgs/acme/repos"
    ]
    # 21 asked for: one more than read, so "there are more" is exact rather than guessed at exactly 20.
    assert repo_calls and all(c.kwargs.get("max_items") == 21 for c in repo_calls)
    # Only the 20 most recently pushed are read.
    assert len(mock_client.return_value.request.call_args_list) == 20


def test_failed_runs_reports_the_repositories_it_could_not_read(client):
    def _paginated_side_effect(path, params=None, **_kwargs):
        return [{"name": "a"}, {"name": "b"}]

    def _request(_method, _path, params=None):
        raise httpx.HTTPStatusError(
            "403", request=httpx.Request("GET", "https://api.github.com"), response=httpx.Response(403)
        )

    with patch("src.routers.github.GitHubClient") as mock_client:
        mock_client.return_value.request_paginated.side_effect = _paginated_side_effect
        mock_client.return_value.request.side_effect = _request
        resp = client.post("/github/orgs/acme/failed-runs", json={"token": "ghp_testtoken123456789012345678901234"})

    assert resp.status_code == 200
    assert resp.json()["runs"] == []
    assert resp.json()["repos_failed"] == 2


def test_release_timeline_reports_the_repositories_it_could_not_read(client):
    def _paginated_side_effect(path, params=None, **_kwargs):
        return [{"name": "bad"}, {"name": "good"}]

    def _request(_method, path, params=None):
        if "bad" in path:
            raise httpx.HTTPStatusError(
                "403", request=httpx.Request("GET", "https://api.github.com"), response=httpx.Response(403)
            )
        return [{
            "tag_name": "v1.0.0",
            "name": "v1.0.0",
            "published_at": (datetime.now(timezone.utc) - timedelta(days=2)).isoformat().replace("+00:00", "Z"),
            "html_url": "https://github.com/acme/good/releases/v1.0.0",
            "body": "",
            "prerelease": False,
        }]

    with patch("src.routers.github.GitHubClient") as mock_client:
        mock_client.return_value.request_paginated.side_effect = _paginated_side_effect
        mock_client.return_value.request.side_effect = _request
        resp = client.post("/github/orgs/acme/release-timeline", json={"token": "ghp_testtoken123456789012345678901234"})

    assert resp.status_code == 200
    assert [r["repo"] for r in resp.json()["releases"]] == ["acme/good"]
    assert resp.json()["repos_failed"] == 1
