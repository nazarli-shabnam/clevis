"""Tests for the repos router."""

from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.core.auth import UserOut, require_auth
from src.core.db import User, get_db
from src.repositories import installation_repo, org_membership_repo, org_repo
from src.routers.repos import router as repos_router
from src.routers.repos import _stats_cache

_ADMIN = UserOut(id=1, email="admin@example.com", name=None, is_workspace_admin=False)


@pytest.fixture(autouse=True)
def _clear_stats_cache():
    _stats_cache.clear()
    yield
    _stats_cache.clear()


@pytest.fixture()
def acme_org(db):
    user = User(id=_ADMIN.id, email=_ADMIN.email, name=None, password_hash=None, is_workspace_admin=False)
    db.add(user)
    db.commit()
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=user.id, role="member")
    return org


@pytest.fixture()
def repos_client(db, acme_org):
    app = FastAPI()
    app.include_router(repos_router)
    app.dependency_overrides[require_auth] = lambda: _ADMIN
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def test_list_repos_returns_paginated_results(repos_client):
    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request_paginated.return_value = [
            {
                "name": "demo",
                "full_name": "acme/demo",
                "private": False,
                "description": "A demo repository",
                "language": "Python",
                "stargazers_count": 3,
                "forks_count": 1,
                "watchers_count": 3,
                "open_issues_count": 1,
                "pushed_at": "2026-07-01T00:00:00Z",
                "default_branch": "main",
                "html_url": "https://github.com/acme/demo",
            }
        ]
        resp = repos_client.post("/orgs/acme/repos", json={"token": "ghp_testtoken123456789012345678901234"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 1
    assert body["repos"][0]["name"] == "demo"
    mock_client.return_value.request_paginated.assert_called_once_with(
        "/orgs/acme/repos", params={"type": "all", "sort": "pushed"}
    )


def test_list_repos_returns_the_full_org_list_spanning_multiple_github_pages(repos_client):
    # A 150-repo org (two GitHub pages) must come back as all 150 repos, not just the first page.
    repos = [
        {
            "name": f"repo-{i}",
            "full_name": f"acme/repo-{i}",
            "private": False,
            "description": None,
            "language": None,
            "stargazers_count": 0,
            "forks_count": 0,
            "watchers_count": 0,
            "open_issues_count": 0,
            "pushed_at": "2026-07-01T00:00:00Z",
            "default_branch": "main",
            "html_url": f"https://github.com/acme/repo-{i}",
        }
        for i in range(150)
    ]
    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request_paginated.return_value = repos
        resp = repos_client.post("/orgs/acme/repos", json={"token": "ghp_testtoken123456789012345678901234"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 150
    assert len(body["repos"]) == 150
    assert {r["name"] for r in body["repos"]} == {f"repo-{i}" for i in range(150)}


def test_list_repos_exposes_archived_and_defaults_it_to_false(repos_client):
    base = {
        "full_name": "acme/x",
        "private": False,
        "description": None,
        "language": None,
        "stargazers_count": 0,
        "forks_count": 0,
        "watchers_count": 0,
        "open_issues_count": 0,
        "pushed_at": None,
        "default_branch": "main",
        "html_url": "https://github.com/acme/x",
    }
    repos = [
        {**base, "name": "old", "archived": True},
        {**base, "name": "live", "archived": False},
        {**base, "name": "legacy-payload"},  # no `archived` key at all
    ]
    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request_paginated.return_value = repos
        resp = repos_client.post("/orgs/acme/repos", json={"token": "ghp_testtoken123456789012345678901234"})
    assert resp.status_code == 200
    assert {r["name"]: r["archived"] for r in resp.json()["repos"]} == {
        "old": True,
        "live": False,
        "legacy-payload": False,
    }


def test_list_repos_no_installation_and_no_token_returns_400(repos_client):
    resp = repos_client.post("/orgs/acme/repos", json={})
    assert resp.status_code == 400


def test_list_repos_maps_github_status_error_to_400(repos_client):
    response = httpx.Response(404, request=httpx.Request("GET", "https://api.github.com/x"))
    error = httpx.HTTPStatusError("missing", request=response.request, response=response)
    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request_paginated.side_effect = error
        resp = repos_client.post("/orgs/acme/repos", json={"token": "ghp_testtoken123456789012345678901234"})
    assert resp.status_code == 400
    assert "404" in resp.json()["detail"]


# --- personal-account listing: POST /me/repos/{owner} (#1024) ---

_PAT = "ghp_testtoken123456789012345678901234"


def _repo(name, owner):
    return {
        "name": name,
        "full_name": f"{owner}/{name}",
        "owner": {"login": owner},
        "private": False,
        "stargazers_count": 0,
        "forks_count": 0,
        "watchers_count": 0,
        "open_issues_count": 0,
        "default_branch": "main",
        "html_url": f"https://github.com/{owner}/{name}",
    }


def test_personal_list_repos_lists_a_user_account_without_an_org_row(repos_client):
    with patch("src.routers.repos.get_account_type", return_value="User"), patch(
        "src.routers.repos.GitHubClient"
    ) as mock_client:
        mock_client.return_value.request_paginated.return_value = [_repo("dotfiles", "octocat")]
        resp = repos_client.post("/me/repos/octocat", json={"token": _PAT})

    assert resp.status_code == 200
    body = resp.json()
    assert body["org"] == "octocat" and body["total"] == 1 and body["repos"][0]["full_name"] == "octocat/dotfiles"
    assert body["account_type"] == "User"
    # A user account is listed through /installation/repositories, not /orgs/{owner}/repos (which 404s for it).
    assert mock_client.return_value.request_paginated.call_args.args[0] == "/installation/repositories"


def test_personal_list_repos_drops_repos_the_owner_does_not_own(repos_client):
    # A pasted PAT falls back to /user/repos, which lists the token holder's repos whatever owner was typed.
    with patch("src.routers.repos.get_account_type", return_value="User"), patch(
        "src.routers.repos.GitHubClient"
    ) as mock_client:
        mock_client.return_value.request_paginated.return_value = [_repo("mine", "someone-else"), _repo("a", "Octocat")]
        resp = repos_client.post("/me/repos/octocat", json={"token": _PAT})

    assert [r["name"] for r in resp.json()["repos"]] == ["a"] and resp.json()["total"] == 1


def test_personal_list_repos_still_lists_an_org_the_caller_belongs_to(repos_client):
    with patch("src.routers.repos.get_account_type", return_value="Organization"), patch(
        "src.routers.repos.GitHubClient"
    ) as mock_client:
        mock_client.return_value.request_paginated.return_value = [_repo("api", "acme")]
        resp = repos_client.post("/me/repos/acme", json={"token": _PAT})

    assert resp.status_code == 200 and resp.json()["repos"][0]["name"] == "api"
    assert resp.json()["account_type"] == "Organization"
    assert mock_client.return_value.request_paginated.call_args.args[0] == "/orgs/acme/repos"


def test_personal_list_repos_refuses_a_member_below_the_role_the_pasted_token_needs(repos_client):
    from src.services.token_resolution import InsufficientOrgRole

    with patch("src.routers.repos.resolve_owner_token", side_effect=InsufficientOrgRole("admin role required")):
        resp = repos_client.post("/me/repos/acme", json={"token": _PAT})
    assert resp.status_code == 403 and "admin role required" in resp.json()["detail"]


def test_personal_list_repos_maps_a_github_failure_while_resolving_the_account_type(repos_client):
    import httpx

    with patch("src.routers.repos.get_account_type", side_effect=httpx.ConnectError("down")):
        resp = repos_client.post("/me/repos/octocat", json={"token": _PAT})
    assert resp.status_code == 503


def test_personal_list_repos_without_any_token_is_400(repos_client):
    assert repos_client.post("/me/repos/octocat", json={}).status_code == 400


def test_the_org_route_404_for_a_personal_account_says_so_instead_of_asking_for_an_install(db, repos_client):
    installation_repo.create(
        db, account_login="octocat", account_type="User", auth_mode="app", installation_id=55, owner_user_id=_ADMIN.id
    )

    resp = repos_client.post("/orgs/octocat/repos", json={})

    assert resp.status_code == 404
    assert "personal account" in resp.json()["detail"] and "install the GitHub App" not in resp.json()["detail"]


_REPO_META = {
    "stargazers_count": 24,
    "forks_count": 3,
    "watchers_count": 24,
    "open_issues_count": 12,
    "default_branch": "main",
}


def _not_found() -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://api.github.com/x")
    return httpx.HTTPStatusError("missing", request=request, response=httpx.Response(404, request=request))


def _stats_side_effect(
    *,
    repo_meta=None,
    commit_activity=None,
    participation=None,
    contributors=None,
    release=None,
    release_error=None,
    repo_meta_error=None,
):
    # The 5 stats calls run concurrently, so responses are matched by URL, not call order.
    def fn(method, path, **kwargs):
        if path == "/repos/acme/demo/releases/latest":
            if release_error is not None:
                raise release_error
            return release if release is not None else {}
        if path == "/repos/acme/demo":
            if repo_meta_error is not None:
                raise repo_meta_error
            return repo_meta if repo_meta is not None else {}
        if path == "/repos/acme/demo/stats/commit_activity":
            return commit_activity if commit_activity is not None else {}
        if path == "/repos/acme/demo/stats/participation":
            return participation if participation is not None else {}
        if path == "/repos/acme/demo/stats/contributors":
            return contributors if contributors is not None else {}
        raise AssertionError(f"unexpected path {path!r}")

    return fn


def test_repo_stats_treats_202_empty_body_as_not_ready(repos_client):
    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = _stats_side_effect(
            repo_meta=_REPO_META, release_error=_not_found()
        )
        resp = repos_client.post(
            "/orgs/acme/repos/acme/demo/stats", json={"token": "ghp_testtoken123456789012345678901234"}
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["commit_activity"] == []
    assert body["participation"] == {}
    assert body["contributors"] == []


def test_repo_stats_includes_repo_metadata_and_latest_release(repos_client):
    release = {
        "tag_name": "v0.4.1",
        "published_at": "2026-07-15T00:00:00Z",
        "html_url": "https://github.com/acme/demo/releases/tag/v0.4.1",
    }
    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = _stats_side_effect(repo_meta=_REPO_META, release=release)
        resp = repos_client.post(
            "/orgs/acme/repos/acme/demo/stats", json={"token": "ghp_testtoken123456789012345678901234"}
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["stargazers_count"] == 24
    assert body["forks_count"] == 3
    assert body["watchers_count"] == 24
    assert body["open_issues_count"] == 12
    assert body["default_branch"] == "main"
    assert body["latest_release"] == release


def test_repo_stats_latest_release_is_null_when_repo_has_no_releases(repos_client):
    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = _stats_side_effect(
            repo_meta=_REPO_META, release_error=_not_found()
        )
        resp = repos_client.post(
            "/orgs/acme/repos/acme/demo/stats", json={"token": "ghp_testtoken123456789012345678901234"}
        )
    assert resp.status_code == 200
    assert resp.json()["latest_release"] is None


def test_repo_stats_latest_release_is_null_on_non_404_error_without_failing_the_request(repos_client):
    # A transient latest_release failure must not discard the stats that succeeded.
    server_error = httpx.HTTPStatusError(
        "boom",
        request=httpx.Request("GET", "https://api.github.com/x"),
        response=httpx.Response(503, request=httpx.Request("GET", "https://api.github.com/x")),
    )
    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = _stats_side_effect(
            repo_meta=_REPO_META,
            commit_activity=[{"week": 1, "total": 5}],
            release_error=server_error,
        )
        resp = repos_client.post(
            "/orgs/acme/repos/acme/demo/stats", json={"token": "ghp_testtoken123456789012345678901234"}
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["commit_activity"] == [{"week": 1, "total": 5}]
    assert body["latest_release"] is None


def test_repo_stats_defaults_metadata_on_repo_meta_failure_without_failing_the_request(repos_client):
    # A transient repo_meta failure must not discard the stats that succeeded.
    server_error = httpx.HTTPStatusError(
        "boom",
        request=httpx.Request("GET", "https://api.github.com/x"),
        response=httpx.Response(503, request=httpx.Request("GET", "https://api.github.com/x")),
    )
    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = _stats_side_effect(
            repo_meta_error=server_error,
            commit_activity=[{"week": 1, "total": 5}],
            release_error=_not_found(),
        )
        resp = repos_client.post(
            "/orgs/acme/repos/acme/demo/stats", json={"token": "ghp_testtoken123456789012345678901234"}
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["commit_activity"] == [{"week": 1, "total": 5}]
    assert body["stargazers_count"] == 0
    assert body["default_branch"] == ""


def test_repo_stats_second_call_is_served_from_cache(repos_client):
    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = _stats_side_effect(
            repo_meta=_REPO_META,
            commit_activity=[{"week": 1, "total": 5}],
            participation={"all": [1], "owner": [1]},
            contributors=[{"login": "octocat", "total": 5}],
            release_error=_not_found(),
        )
        first = repos_client.post(
            "/orgs/acme/repos/acme/demo/stats", json={"token": "ghp_testtoken123456789012345678901234"}
        )
        second = repos_client.post(
            "/orgs/acme/repos/acme/demo/stats", json={"token": "ghp_testtoken123456789012345678901234"}
        )
    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json() == second.json()
    assert mock_client.return_value.request.call_count == 5


def test_repo_stats_does_not_cache_a_not_ready_202_response(repos_client):
    body = {"token": "ghp_testtoken123456789012345678901234"}
    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = _stats_side_effect(
            repo_meta=_REPO_META, release_error=_not_found()
        )
        first = repos_client.post("/orgs/acme/repos/acme/demo/stats", json=body)
        assert first.json()["commit_activity"] == []

        mock_client.return_value.request.side_effect = _stats_side_effect(
            repo_meta=_REPO_META,
            commit_activity=[{"week": 1, "total": 5}],
            participation={"all": [1], "owner": [1]},
            contributors=[],
            release_error=_not_found(),
        )
        second = repos_client.post("/orgs/acme/repos/acme/demo/stats", json=body)
    assert second.json()["commit_activity"] == [{"week": 1, "total": 5}]
    assert first.json()["stats_ready"] is False and second.json()["stats_ready"] is True


def test_repo_stats_pending_contributors_is_not_ready_and_not_cached_but_empty_list_is(repos_client):
    body = {"token": "ghp_testtoken123456789012345678901234"}
    ready = dict(
        repo_meta=_REPO_META,
        commit_activity=[{"week": 1, "total": 5}],
        participation={"all": [1], "owner": [1]},
        release_error=_not_found(),
    )
    with patch("src.routers.repos.GitHubClient") as mock_client:
        # 202 + empty body reaches the router as {}; the other stats being ready must not hide it.
        mock_client.return_value.request.side_effect = _stats_side_effect(**ready, contributors={})
        pending = repos_client.post("/orgs/acme/repos/acme/demo/stats", json=body)
        mock_client.return_value.request.side_effect = _stats_side_effect(**ready, contributors=[])
        done = repos_client.post("/orgs/acme/repos/acme/demo/stats", json=body)
        cached = repos_client.post("/orgs/acme/repos/acme/demo/stats", json=body)
    assert pending.json()["stats_ready"] is False
    assert done.json()["stats_ready"] is True and cached.json()["stats_ready"] is True


def test_repo_stats_evicts_expired_entries_from_the_cache(repos_client):
    # Installation tokens rotate hourly, so a cache miss must sweep expired entries or they accumulate forever.
    import time as time_module

    stale_key = ("other-owner", "other-repo", "deadbeef")
    _stats_cache[stale_key] = (time_module.monotonic() - 10_000, {"repository": "other-owner/other-repo"})

    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = _stats_side_effect(
            repo_meta=_REPO_META,
            commit_activity=[{"week": 1, "total": 5}],
            release_error=_not_found(),
        )
        resp = repos_client.post(
            "/orgs/acme/repos/acme/demo/stats", json={"token": "ghp_testtoken123456789012345678901234"}
        )

    assert resp.status_code == 200
    assert stale_key not in _stats_cache


def test_repo_stats_different_tokens_are_not_served_from_the_same_cache_entry(repos_client):
    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = _stats_side_effect(
            repo_meta=_REPO_META,
            commit_activity=[{"week": 1, "total": 5}],
            release_error=_not_found(),
        )
        first = repos_client.post(
            "/orgs/acme/repos/acme/demo/stats", json={"token": "ghp_token_one_1234567890123456789"}
        )
        second = repos_client.post(
            "/orgs/acme/repos/acme/demo/stats", json={"token": "ghp_token_two_1234567890123456789"}
        )
    assert first.status_code == 200
    assert second.status_code == 200
    # Each distinct token triggers its own fetch (5 calls) rather than reusing the
    # other token's cached response -- 10 total, not 5.
    assert mock_client.return_value.request.call_count == 10


# commit_activity comes from repo_event_daily_counts (push-event counts) for App-connected orgs;
# the rest of RepoStatsResponse stays live.


@pytest.fixture()
def acme_org_with_installation(db, acme_org):
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=7, org_id=acme_org.id
    )
    return acme_org


def _insert_daily_count(db, tenant_id, *, repo, event_type, day, count, bot_count=0):
    db.execute(text(f"SET app.tenant_id = {int(tenant_id)}"))
    db.execute(
        text(
            "INSERT INTO repo_event_daily_counts (tenant_id, repo, event_type, day, count, bot_count) "
            "VALUES (:tenant_id, :repo, :event_type, :day, :count, :bot_count)"
        ),
        {"tenant_id": tenant_id, "repo": repo, "event_type": event_type, "day": day, "count": count, "bot_count": bot_count},
    )
    db.commit()


def test_repo_stats_cache_is_isolated_by_tenant_id(db, acme_org_with_installation):
    # Defense in depth: the cache must be tenant-keyed even though github_login uniqueness
    # prevents shared (owner, repo) today, so _cached_stats is called directly for two tenants.
    from src.core.rbac import set_tenant_session_context
    from src.routers.repos import _cached_stats, _stats_cache

    _stats_cache.clear()
    other_user = User(id=2, email="other@example.com", name=None, password_hash=None, is_workspace_admin=False)
    db.add(other_user)
    db.commit()
    other_org = org_repo.get_or_create(db, github_login="other")
    org_membership_repo.get_or_create(db, org_id=other_org.id, user_id=other_user.id, role="member")

    today = datetime.now(timezone.utc).date()
    _insert_daily_count(db, acme_org_with_installation.tenant_id, repo="acme/demo", event_type="push", day=today, count=5)
    _insert_daily_count(db, other_org.tenant_id, repo="acme/demo", event_type="push", day=today, count=9)

    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = _stats_side_effect(repo_meta=_REPO_META, release_error=_not_found())

        set_tenant_session_context(db, acme_org_with_installation.tenant_id, _ADMIN.id)
        first = _cached_stats("acme", "demo", "shared-token", db, acme_org_with_installation.tenant_id, True)

        set_tenant_session_context(db, other_org.tenant_id, other_user.id)
        second = _cached_stats("acme", "demo", "shared-token", db, other_org.tenant_id, True)

    assert first["commit_activity"][-1]["total"] == 5
    assert second["commit_activity"][-1]["total"] == 9


def test_repo_stats_uses_aggregate_commit_activity_when_installation_connected(repos_client, db, acme_org_with_installation):
    today = datetime.now(timezone.utc).date()
    _insert_daily_count(db, acme_org_with_installation.tenant_id, repo="acme/demo", event_type="push", day=today, count=3)

    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = _stats_side_effect(
            repo_meta=_REPO_META,
            participation={"all": [1], "owner": [1]},
            contributors=[{"login": "octocat", "total": 5}],
            release_error=_not_found(),
        )
        resp = repos_client.post(
            "/orgs/acme/repos/acme/demo/stats", json={"token": "ghp_testtoken123456789012345678901234"}
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["commit_activity_source"] == "aggregate"
    assert len(body["commit_activity"]) == 52
    assert body["commit_activity"][-1]["total"] == 3
    # commit_activity is skipped entirely -- 4 live calls, not 5.
    assert mock_client.return_value.request.call_count == 4
    called_paths = {c.args[1] for c in mock_client.return_value.request.call_args_list}
    assert "/repos/acme/demo/stats/commit_activity" not in called_paths
    # Other fields still come from the live GitHub calls, unchanged.
    assert body["stargazers_count"] == 24
    assert body["contributors"] == [{"login": "octocat", "total": 5}]


def test_repo_stats_aggregate_matches_the_stored_repo_name_case_insensitively(repos_client, db, acme_org_with_installation):
    # Webhooks store GitHub's canonical full_name; the URL may use any casing for it.
    _insert_daily_count(db, acme_org_with_installation.tenant_id, repo="Acme/Demo", event_type="push", day=datetime.now(timezone.utc).date(), count=4)

    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = _stats_side_effect(repo_meta=_REPO_META, release_error=_not_found())
        resp = repos_client.post("/orgs/acme/repos/acme/demo/stats", json={"token": "ghp_testtoken123456789012345678901234"})

    assert resp.json()["commit_activity"][-1]["total"] == 4


def test_repo_stats_aggregate_commit_activity_buckets_by_week_and_excludes_outside_window(
    repos_client, db, acme_org_with_installation
):
    # A fixed Monday: on a real Sunday, `today - 1 day` would fall in the previous week.
    today = date(2000, 1, 3)
    _insert_daily_count(db, acme_org_with_installation.tenant_id, repo="acme/demo", event_type="push", day=today, count=2)
    _insert_daily_count(
        db, acme_org_with_installation.tenant_id, repo="acme/demo", event_type="push", day=today - timedelta(days=1), count=1
    )
    # Well outside the 52-week window -- must not be counted anywhere.
    _insert_daily_count(
        db, acme_org_with_installation.tenant_id, repo="acme/demo", event_type="push", day=today - timedelta(weeks=60), count=99
    )
    # A different event type on the same day -- must not be counted (commit_activity is push-only).
    _insert_daily_count(db, acme_org_with_installation.tenant_id, repo="acme/demo", event_type="issues", day=today, count=50)

    with patch("src.routers.repos.GitHubClient") as mock_client, patch("src.routers.repos.datetime") as mock_datetime:
        mock_client.return_value.request.side_effect = _stats_side_effect(repo_meta=_REPO_META, release_error=_not_found())
        mock_datetime.now.return_value = datetime(today.year, today.month, today.day, tzinfo=timezone.utc)
        mock_datetime.side_effect = lambda *a, **kw: datetime(*a, **kw)
        resp = repos_client.post(
            "/orgs/acme/repos/acme/demo/stats", json={"token": "ghp_testtoken123456789012345678901234"}
        )

    body = resp.json()
    weeks = body["commit_activity"]
    assert sum(w["total"] for w in weeks) == 3
    assert weeks[-1]["total"] == 3


def test_repo_stats_falls_back_to_github_when_the_installation_has_no_installation_id(repos_client, db, acme_org):
    # An installation row with installation_id NULL has no real App behind it, so no daily counts.
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=None, org_id=acme_org.id
    )

    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = _stats_side_effect(
            repo_meta=_REPO_META, commit_activity=[{"week": 1, "total": 5}], release_error=_not_found()
        )
        resp = repos_client.post(
            "/orgs/acme/repos/acme/demo/stats", json={"token": "ghp_testtoken123456789012345678901234"}
        )

    body = resp.json()
    assert body["commit_activity_source"] == "github"
    assert body["commit_activity"] == [{"week": 1, "total": 5}]
    assert mock_client.return_value.request.call_count == 5


def test_repo_stats_commit_activity_source_is_github_for_a_legacy_pat_org(repos_client):
    # PAT-only org (no installation) uses the live-GitHub path.
    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = _stats_side_effect(
            repo_meta=_REPO_META, commit_activity=[{"week": 1, "total": 5}], release_error=_not_found()
        )
        resp = repos_client.post(
            "/orgs/acme/repos/acme/demo/stats", json={"token": "ghp_testtoken123456789012345678901234"}
        )

    assert resp.json()["commit_activity_source"] == "github"


def test_list_repos_maps_github_request_error_to_503(repos_client):
    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request_paginated.side_effect = httpx.RequestError("boom")
        resp = repos_client.post("/orgs/acme/repos", json={"token": "ghp_testtoken123456789012345678901234"})
    assert resp.status_code == 503


def test_repo_stats_no_installation_and_no_token_returns_400(repos_client):
    resp = repos_client.post("/orgs/acme/repos/acme/demo/stats", json={})
    assert resp.status_code == 400


def test_repo_stats_maps_github_status_error_to_400(repos_client):
    response = httpx.Response(500, request=httpx.Request("GET", "https://api.github.com/x"))
    error = httpx.HTTPStatusError("boom", request=response.request, response=response)
    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = error
        resp = repos_client.post(
            "/orgs/acme/repos/acme/demo/stats", json={"token": "ghp_testtoken123456789012345678901234"}
        )
    assert resp.status_code == 400


def test_list_pulls_maps_github_status_error_to_400(repos_client):
    response = httpx.Response(404, request=httpx.Request("GET", "https://api.github.com/x"))
    error = httpx.HTTPStatusError("missing", request=response.request, response=response)
    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request_paginated.side_effect = error
        resp = repos_client.post(
            "/orgs/acme/repos/acme/demo/pulls", json={"token": "ghp_testtoken123456789012345678901234"}
        )
    assert resp.status_code == 400


def test_list_pulls_no_installation_and_no_token_returns_400(repos_client):
    resp = repos_client.post("/orgs/acme/repos/acme/demo/pulls", json={})
    assert resp.status_code == 400


def test_repo_stats_owner_mismatch_returns_403(repos_client):
    resp = repos_client.post(
        "/orgs/acme/repos/someone-else/demo/stats", json={"token": "ghp_testtoken123456789012345678901234"}
    )
    assert resp.status_code == 403


def test_list_pulls_returns_summaries(repos_client):
    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request_paginated.return_value = [
            {
                "number": 7,
                "title": "Add feature",
                "user": {"login": "octocat"},
                "created_at": "2026-07-01T00:00:00Z",
                "html_url": "https://github.com/acme/demo/pull/7",
            }
        ]
        resp = repos_client.post(
            "/orgs/acme/repos/acme/demo/pulls", json={"token": "ghp_testtoken123456789012345678901234"}
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 1
    assert body["pulls"][0]["user"] == "octocat"
    mock_client.return_value.request_paginated.assert_called_once_with(
        "/repos/acme/demo/pulls", params={"state": "open"}, max_items=1000
    )


def test_list_pulls_reports_draft_state_updated_at_and_the_stale_threshold(repos_client):
    with patch("src.routers.repos.GitHubClient") as mock_client, patch(
        "src.services.pr_nudge.get_config", return_value="9"
    ):
        mock_client.return_value.request_paginated.return_value = [
            {
                "number": 8, "title": "WIP", "user": {"login": "octocat"}, "draft": True,
                "created_at": "2026-07-01T00:00:00Z", "updated_at": "2026-07-03T00:00:00Z",
                "html_url": "https://github.com/acme/demo/pull/8",
            },
            {
                "number": 9, "title": "Ready", "user": None,
                "created_at": "2026-07-01T00:00:00Z", "html_url": "https://github.com/acme/demo/pull/9",
            },
        ]
        resp = repos_client.post(
            "/orgs/acme/repos/acme/demo/pulls", json={"token": "ghp_testtoken123456789012345678901234"}
        )
    body = resp.json()
    assert [(p["draft"], p["updated_at"]) for p in body["pulls"]] == [(True, "2026-07-03T00:00:00Z"), (False, None)]
    assert body["stale_days"] == 9


def test_configured_stale_days_falls_back_and_clamps():
    from src.services import pr_nudge

    for raw, expected in (("7", 7), ("0", 1), ("100000", 365), ("not a number", pr_nudge.DEFAULT_STALE_DAYS)):
        with patch("src.services.pr_nudge.get_config", return_value=raw):
            assert pr_nudge.configured_stale_days() == expected


def test_repo_security_returns_protected_and_enabled(repos_client):
    with (
        patch("src.routers.repos.GitHubClient") as mock_client,
        patch(
            "checks.github_checks.BranchProtectionEnabled.run",
            return_value={"status": "pass", "value": {"checked": 1, "protected": 1, "unknown": 0}},
        ),
        patch(
            "checks.github_checks.SecretScanningEnabled.run",
            return_value={"status": "pass", "value": {"enabled": 1, "total": 1}},
        ),
    ):
        mock_client.return_value.request.return_value = {
            "name": "demo",
            "default_branch": "main",
            "security_and_analysis": {"secret_scanning": {"status": "enabled"}},
        }
        resp = repos_client.post(
            "/orgs/acme/repos/acme/demo/security", json={"token": "ghp_testtoken123456789012345678901234"}
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["branch_protection"] == "protected"
    assert body["secret_scanning"] == "enabled"


def test_repo_security_returns_unprotected_and_disabled(repos_client):
    with (
        patch("src.routers.repos.GitHubClient") as mock_client,
        patch(
            "checks.github_checks.BranchProtectionEnabled.run",
            return_value={"status": "fail", "value": {"checked": 1, "protected": 0, "unknown": 0}},
        ),
        patch(
            "checks.github_checks.SecretScanningEnabled.run",
            return_value={"status": "fail", "value": {"enabled": 0, "total": 1}},
        ),
    ):
        mock_client.return_value.request.return_value = {
            "name": "demo",
            "default_branch": "main",
            "security_and_analysis": {"secret_scanning": {"status": "disabled"}},
        }
        resp = repos_client.post(
            "/orgs/acme/repos/acme/demo/security", json={"token": "ghp_testtoken123456789012345678901234"}
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["branch_protection"] == "unprotected"
    assert body["secret_scanning"] == "disabled"


def test_repo_security_returns_unknown_when_branch_check_inconclusive(repos_client):
    # e.g. the token lacks permission to read branch protection (403/429 inside the check).
    with (
        patch("src.routers.repos.GitHubClient") as mock_client,
        patch(
            "checks.github_checks.BranchProtectionEnabled.run",
            return_value={"status": "error", "value": {"checked": 1, "protected": 0, "unknown": 1}},
        ),
        patch(
            "checks.github_checks.SecretScanningEnabled.run",
            return_value={"status": "pass", "value": {"enabled": 1, "total": 1}},
        ),
    ):
        mock_client.return_value.request.return_value = {"name": "demo", "default_branch": "main"}
        resp = repos_client.post(
            "/orgs/acme/repos/acme/demo/security", json={"token": "ghp_testtoken123456789012345678901234"}
        )
    assert resp.status_code == 200
    assert resp.json()["branch_protection"] == "unknown"


def test_repo_security_returns_unknown_secret_scanning_when_field_is_absent(repos_client):
    # GitHub only includes `security_and_analysis` for admin-scoped tokens; its absence must
    # read as "unknown", not "disabled".
    with (
        patch("src.routers.repos.GitHubClient") as mock_client,
        patch(
            "checks.github_checks.BranchProtectionEnabled.run",
            return_value={"status": "pass", "value": {"checked": 1, "protected": 1, "unknown": 0}},
        ),
    ):
        mock_client.return_value.request.return_value = {"name": "demo", "default_branch": "main"}
        resp = repos_client.post(
            "/orgs/acme/repos/acme/demo/security", json={"token": "ghp_testtoken123456789012345678901234"}
        )
    assert resp.status_code == 200
    assert resp.json()["secret_scanning"] == "unknown"


def test_repo_security_no_installation_and_no_token_returns_400(repos_client):
    resp = repos_client.post("/orgs/acme/repos/acme/demo/security", json={})
    assert resp.status_code == 400


def test_repo_security_owner_mismatch_returns_403(repos_client):
    resp = repos_client.post(
        "/orgs/acme/repos/someone-else/demo/security", json={"token": "ghp_testtoken123456789012345678901234"}
    )
    assert resp.status_code == 403


def test_repo_security_maps_github_status_error_to_400(repos_client):
    response = httpx.Response(404, request=httpx.Request("GET", "https://api.github.com/x"))
    error = httpx.HTTPStatusError("missing", request=response.request, response=response)
    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = error
        resp = repos_client.post(
            "/orgs/acme/repos/acme/demo/security", json={"token": "ghp_testtoken123456789012345678901234"}
        )
    assert resp.status_code == 400


def test_non_member_forbidden(db):
    org_repo.get_or_create(db, github_login="acme")
    app = FastAPI()
    app.include_router(repos_router)
    app.dependency_overrides[require_auth] = lambda: UserOut(
        id=99, email="outsider@example.com", name=None, is_workspace_admin=False
    )
    app.dependency_overrides[get_db] = lambda: db
    client = TestClient(app)
    resp = client.post("/orgs/acme/repos", json={})
    assert resp.status_code == 404


def test_list_pulls_rejects_an_unknown_state_with_422(repos_client):
    resp = repos_client.post("/orgs/acme/repos/acme/demo/pulls", json={"state": "everything"})
    assert resp.status_code == 422


# --- /me/repos/{owner}/{repo}/stats|flow-metrics|pulls|security (#1239) ---
# The Repositories list works for a personal account (#1024), but its per-repo cells and the detail page used the
# org-scoped routes above, which answer 404 for an owner with no Clevis org row.

_FLOW_PAYLOAD = {
    "repository": "octocat/dotfiles",
    "window_days": 30,
    "prs": {
        "merged_count": 0, "median_cycle_hours": None, "median_first_review_hours": None,
        "review_sample_size": 0, "merged_without_review": 0,
    },
    "workflows": [],
}


def _personal_stats_side_effect(method, path, **kwargs):
    if path == "/repos/octocat/dotfiles":
        return _REPO_META
    if path == "/repos/octocat/dotfiles/releases/latest":
        raise _not_found()
    if path.endswith("/stats/commit_activity"):
        return [{"week": 1700000000, "total": 4, "days": [0, 1, 1, 1, 1, 0, 0]}]
    if path.endswith("/stats/participation"):
        return {"all": [1], "owner": [1]}
    if path.endswith("/stats/contributors"):
        return []
    raise AssertionError(f"unexpected path {path!r}")


def test_personal_repo_stats_works_for_an_account_with_no_org_row(repos_client):
    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = _personal_stats_side_effect
        resp = repos_client.post("/me/repos/octocat/dotfiles/stats", json={"token": _PAT})

    assert resp.status_code == 200
    body = resp.json()
    assert body["repository"] == "octocat/dotfiles" and body["commit_activity_source"] == "github"
    assert body["commit_activity"][0]["total"] == 4 and body["stargazers_count"] == 24


def test_personal_repo_stats_of_an_org_the_caller_belongs_to_uses_the_stored_aggregate(repos_client, db, acme_org_with_installation):
    _insert_daily_count(db, acme_org_with_installation.tenant_id, repo="acme/demo", event_type="push", day=datetime.now(timezone.utc).date(), count=3)

    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = _stats_side_effect(repo_meta=_REPO_META, release_error=_not_found())
        resp = repos_client.post("/me/repos/acme/demo/stats", json={"token": _PAT})

    assert resp.status_code == 200
    assert resp.json()["commit_activity_source"] == "aggregate"
    assert resp.json()["commit_activity"][-1]["total"] == 3


def test_personal_repo_stats_maps_a_github_failure(repos_client):
    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = httpx.ConnectError("down")
        resp = repos_client.post("/me/repos/octocat/dotfiles/stats", json={"token": _PAT})
    assert resp.status_code == 503


def test_personal_repo_flow_metrics_works_for_an_account_with_no_org_row(repos_client):
    from src.routers.repos import _flow_cache

    _flow_cache.clear()
    with patch("src.routers.repos.flow_metrics.compute", return_value=_FLOW_PAYLOAD) as compute:
        resp = repos_client.post("/me/repos/octocat/dotfiles/flow-metrics", json={"token": _PAT})
        again = repos_client.post("/me/repos/octocat/dotfiles/flow-metrics", json={"token": _PAT})

    assert resp.status_code == 200 and resp.json()["repository"] == "octocat/dotfiles"
    assert again.status_code == 200 and compute.call_count == 1  # cached per token
    _flow_cache.clear()


def test_personal_repo_pulls_works_for_an_account_with_no_org_row(repos_client):
    pull = {"number": 7, "title": "Fix", "user": {"login": "octocat"}, "created_at": "2026-07-01T00:00:00Z", "html_url": "https://github.com/octocat/dotfiles/pull/7"}
    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request_paginated.return_value = [pull]
        resp = repos_client.post("/me/repos/octocat/dotfiles/pulls", json={"token": _PAT, "state": "open"})

    assert resp.status_code == 200
    assert resp.json()["total"] == 1 and resp.json()["pulls"][0]["number"] == 7
    # Bounded: a repository's closed/all pull list can run to tens of thousands of pages' worth.
    mock_client.return_value.request_paginated.assert_called_once_with(
        "/repos/octocat/dotfiles/pulls", params={"state": "open"}, max_items=1000
    )


def test_personal_repo_security_works_for_an_account_with_no_org_row(repos_client):
    with (
        patch("src.routers.repos.GitHubClient") as mock_client,
        patch("checks.github_checks.BranchProtectionEnabled.run", return_value={"status": "pass", "value": {"protected": 1, "unknown": 0}}),
        patch("checks.github_checks.SecretScanningEnabled.run", return_value={"status": "pass", "value": {"enabled": 1, "total": 1}}),
    ):
        mock_client.return_value.request.return_value = {
            "name": "dotfiles", "default_branch": "main", "security_and_analysis": {"secret_scanning": {"status": "enabled"}},
        }
        resp = repos_client.post("/me/repos/octocat/dotfiles/security", json={"token": _PAT})

    assert resp.status_code == 200
    assert resp.json() == {"repository": "octocat/dotfiles", "branch_protection": "protected", "secret_scanning": "enabled"}


@pytest.mark.parametrize("route", ["stats", "flow-metrics", "pulls", "security"])
def test_personal_repo_routes_need_a_token_and_respect_the_org_role_gate(repos_client, route):
    from src.services.token_resolution import InsufficientOrgRole

    url = f"/me/repos/octocat/dotfiles/{route}"
    assert repos_client.post(url, json={}).status_code == 400  # no installation, no pasted token
    with patch("src.routers.repos.resolve_owner_token", side_effect=InsufficientOrgRole("admin role required")):
        resp = repos_client.post(url, json={"token": _PAT})
    assert resp.status_code == 403 and "admin role required" in resp.json()["detail"]


def test_repo_stats_aggregate_also_reports_the_week_without_bot_pushes(repos_client, db, acme_org_with_installation):
    today = datetime.now(timezone.utc).date()
    _insert_daily_count(db, acme_org_with_installation.tenant_id, repo="acme/demo", event_type="push", day=today, count=5, bot_count=4)

    with patch("src.routers.repos.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = _stats_side_effect(repo_meta=_REPO_META, release_error=_not_found())
        week = repos_client.post("/me/repos/acme/demo/stats", json={"token": _PAT}).json()["commit_activity"][-1]

    assert (week["total"], week["human_total"]) == (5, 1)
    assert sum(week["days"]) == 5 and sum(week["human_days"]) == 1 and len(week["human_days"]) == 7
