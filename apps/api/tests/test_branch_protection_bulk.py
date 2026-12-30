"""Tests for POST /orgs/{org_login}/branch-protection/bulk (org-admin only).

dry_run returns a per-repo diff; apply PUTs a body preserving rules the preset doesn't touch.
Branches with push restrictions are reported as errors and left alone.
"""

import json
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.core.auth import UserOut, require_auth
from src.core.db import AuditLog, User, get_db
from src.repositories import automation_settings_repo, org_membership_repo, org_repo
from src.routers.branch_protection import router

# GitHub GET .../protection shape: booleans as {"enabled": bool}, nested review/check
# objects, restrictions null unless a push allowlist is configured.
def _protection(**overrides):
    base = {
        "required_status_checks": None,
        "enforce_admins": {"enabled": False},
        "required_pull_request_reviews": {
            "required_approving_review_count": 1,
            "dismiss_stale_reviews": False,
            "require_code_owner_reviews": False,
        },
        "restrictions": None,
        "allow_force_pushes": {"enabled": False},
        "allow_deletions": {"enabled": False},
        "required_linear_history": {"enabled": False},
        "block_creations": {"enabled": False},
        "required_conversation_resolution": {"enabled": False},
    }
    base.update(overrides)
    return base


@pytest.fixture()
def acme(db):
    admin = User(email="admin@e.com", name=None, password_hash=None, is_workspace_admin=False)
    member = User(email="member@e.com", name=None, password_hash=None, is_workspace_admin=False)
    db.add_all([admin, member])
    db.commit()
    db.refresh(admin)
    db.refresh(member)
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=admin.id, role="admin")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=member.id, role="member")
    return {"org": org, "admin": admin, "member": member}


def _client(db, user_id, email="admin@e.com"):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_auth] = lambda: UserOut(
        id=user_id, email=email, name=None, is_workspace_admin=False
    )
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def _fake_github(mock, *, protection=None, protection_404=False, put_status=None):
    """protection: the GET .../protection body per repo (default: 404 -> unprotected)."""
    inst = mock.return_value

    def request(method, path, params=None, json=None):
        if method == "GET" and path.count("/") == 3:  # /repos/{o}/{r}
            return {"default_branch": "main"}
        if path.endswith("/protection"):
            if method == "PUT":
                if put_status is not None:
                    raise httpx.HTTPStatusError(
                        str(put_status),
                        request=httpx.Request("PUT", "https://api.github.com"),
                        response=httpx.Response(put_status),
                    )
                return {}
            if protection_404 or protection is None:
                raise httpx.HTTPStatusError(
                    "404",
                    request=httpx.Request("GET", "https://api.github.com"),
                    response=httpx.Response(404),
                )
            return protection
        return {}

    inst.request.side_effect = request
    return inst


def _post(client, body):
    return client.post("/orgs/acme/branch-protection/bulk", json={"token": "ghp_admin", **body})


# --- preset validation ---------------------------------------------------


def test_out_of_range_approval_count_is_a_422(db, acme):
    client = _client(db, acme["admin"].id)
    resp = _post(
        client,
        {
            "repos": ["api"],
            "dry_run": True,
            "preset": {"required_pull_request_reviews": {"required_approving_review_count": 99}},
        },
    )
    assert resp.status_code == 422


def test_string_boolean_knob_is_a_422(db, acme):
    client = _client(db, acme["admin"].id)
    resp = _post(client, {"repos": ["api"], "dry_run": True, "preset": {"enforce_admins": "true"}})
    assert resp.status_code == 422


# --- dry run --------------------------------------------------------------


def test_unprotected_repo_shows_the_conservative_default_as_a_change(db, acme):
    client = _client(db, acme["admin"].id)
    with patch("src.routers.branch_protection.GitHubClient") as mock:
        _fake_github(mock, protection_404=True)
        resp = _post(client, {"repos": ["api"], "dry_run": True})
    diff = resp.json()["diffs"][0]
    assert diff["currently_protected"] is False and diff["would_change"] is True
    assert set(diff["changes"]) == {
        "enforce_admins",
        "required_pull_request_reviews",
        "allow_force_pushes",
        "allow_deletions",
    }


def test_already_matching_repo_reports_no_change(db, acme):
    client = _client(db, acme["admin"].id)
    with patch("src.routers.branch_protection.GitHubClient") as mock:
        _fake_github(mock, protection=_protection())
        resp = _post(client, {"repos": ["api"], "dry_run": True})
    diff = resp.json()["diffs"][0]
    assert diff["currently_protected"] is True and diff["would_change"] is False
    assert diff["changes"] == {}


def test_preset_touching_only_approvals_preserves_other_review_rules(db, acme):
    # The repo requires code-owner review + stale-dismissal. The admin bumps the approval
    # count to 2. The diff must show *only* the count change, and the apply must keep the
    # other two rules — not reset them the way a bare PUT would.
    client = _client(db, acme["admin"].id)
    protection = _protection(
        required_pull_request_reviews={
            "required_approving_review_count": 1,
            "dismiss_stale_reviews": True,
            "require_code_owner_reviews": True,
        },
        required_status_checks={"strict": True, "contexts": ["ci"]},
    )
    with patch("src.routers.branch_protection.GitHubClient") as mock:
        inst = _fake_github(mock, protection=protection)
        resp = _post(
            client,
            {
                "repos": ["api"],
                "dry_run": False,
                "preset": {"required_pull_request_reviews": {"required_approving_review_count": 2}},
            },
        )
    assert resp.json()["results"][0]["applied"] is True
    put = next(c for c in inst.request.call_args_list if c[0][0] == "PUT").kwargs["json"]
    assert put["required_pull_request_reviews"] == {
        "required_approving_review_count": 2,
        "dismiss_stale_reviews": True,
        "require_code_owner_reviews": True,
        "require_last_push_approval": False,
    }
    assert put["required_status_checks"] == {"strict": True, "contexts": ["ci"]}


@pytest.mark.parametrize("dry_run", [True, False])
def test_a_branch_with_push_restrictions_is_reported_and_left_alone(db, acme, dry_run):
    client = _client(db, acme["admin"].id)
    protection = _protection(restrictions={"users": [{"login": "release-bot"}], "teams": [], "apps": []})
    with patch("src.routers.branch_protection.GitHubClient") as mock:
        inst = _fake_github(mock, protection=protection)
        resp = _post(client, {"repos": ["api"], "dry_run": dry_run})
    row = (resp.json().get("diffs") or resp.json().get("results"))[0]
    assert "push" in row["error"].lower()
    assert not [c for c in inst.request.call_args_list if c[0][0] == "PUT"]


@pytest.mark.parametrize("dry_run", [True, False])
def test_an_invalid_repo_name_is_rejected_per_repo(db, acme, dry_run):
    client = _client(db, acme["admin"].id)
    with patch("src.routers.branch_protection.GitHubClient") as mock:
        inst = _fake_github(mock, protection_404=True)
        resp = _post(client, {"repos": ["../../other-org/secret", "api"], "dry_run": dry_run})
    rows = {r["repo"]: r for r in (resp.json().get("diffs") or resp.json().get("results"))}
    assert rows["../../other-org/secret"]["error"] == "invalid repository name"
    assert not any("other-org" in str(c) for c in inst.request.call_args_list)


def test_enforce_admins_knob_change_shows_in_the_diff(db, acme):
    client = _client(db, acme["admin"].id)
    with patch("src.routers.branch_protection.GitHubClient") as mock:
        _fake_github(mock, protection=_protection())
        resp = _post(
            client, {"repos": ["api"], "dry_run": True, "preset": {"enforce_admins": True}}
        )
    assert resp.json()["diffs"][0]["changes"]["enforce_admins"] == {"from": False, "to": True}


def test_dry_run_diff_keeps_configured_status_checks_and_null_reviews(db, acme):
    client = _client(db, acme["admin"].id)
    protection = _protection(
        required_status_checks={"strict": True, "contexts": ["build"]},
        required_pull_request_reviews=None,
    )
    with patch("src.routers.branch_protection.GitHubClient") as mock:
        _fake_github(mock, protection=protection)
        resp = _post(
            client,
            {
                "repos": ["api"],
                "dry_run": True,
                "preset": {"required_pull_request_reviews": {"required_approving_review_count": 2}},
            },
        )
    changes = resp.json()["diffs"][0]["changes"]
    # status checks preserved -> not a change; reviews go from none -> the new count
    assert "required_status_checks" not in changes
    assert changes["required_pull_request_reviews"]["from"] is None
    assert changes["required_pull_request_reviews"]["to"]["required_approving_review_count"] == 2


# --- apply ---------------------------------------------------------------


def test_apply_puts_the_merged_body_per_repo(db, acme):
    client = _client(db, acme["admin"].id)
    with patch("src.routers.branch_protection.GitHubClient") as mock:
        inst = _fake_github(mock, protection_404=True)
        resp = _post(client, {"repos": ["api", "web"], "dry_run": False})
    assert [r["applied"] for r in resp.json()["results"]] == [True, True]
    puts = [c for c in inst.request.call_args_list if c[0][0] == "PUT"]
    assert len(puts) == 2 and puts[0].kwargs["json"]["allow_force_pushes"] is False


def test_apply_skips_a_repo_whose_dry_run_diff_is_empty_but_still_saves_the_preset(db, acme):
    client = _client(db, acme["admin"].id)
    with patch("src.routers.branch_protection.GitHubClient") as mock:
        inst = _fake_github(mock, protection=_protection())
        resp = _post(client, {"repos": ["api"], "dry_run": False, "save_preset": True})
    result = resp.json()["results"][0]
    assert result["applied"] is False and result["unchanged"] is True and result["error"] is None
    assert not [c for c in inst.request.call_args_list if c[0][0] == "PUT"]
    # Already compliant is still in scope: "Save preset" keeps the preset for it (#1587).
    saved = automation_settings_repo.list_for_feature(db, acme["org"].tenant_id, "branch_protection")
    assert [r.repo for r in saved] == ["acme/api"]


def test_apply_reports_one_repo_403_while_the_others_succeed(db, acme):
    client = _client(db, acme["admin"].id)

    def request(method, path, params=None, json=None):
        if method == "GET" and path.count("/") == 3:
            return {"default_branch": "main"}
        if method == "PUT" and "/bad/" in path:
            raise httpx.HTTPStatusError(
                "403", request=httpx.Request("PUT", "https://api.github.com"), response=httpx.Response(403)
            )
        if method == "GET" and path.endswith("/protection"):
            raise httpx.HTTPStatusError(
                "404", request=httpx.Request("GET", "https://api.github.com"), response=httpx.Response(404)
            )
        return {}

    with patch("src.routers.branch_protection.GitHubClient") as mock:
        mock.return_value.request.side_effect = request
        resp = _post(client, {"repos": ["good", "bad"], "dry_run": False})
    results = {r["repo"]: r for r in resp.json()["results"]}
    assert results["good"]["applied"] is True
    assert results["bad"]["applied"] is False and "403" in results["bad"]["error"]


def test_apply_audits_which_repos_were_changed_and_which_failed(db, acme):
    client = _client(db, acme["admin"].id)

    def request(method, path, params=None, json=None):
        if method == "GET" and path.count("/") == 3:
            return {"default_branch": "main"}
        if method == "PUT" and "/b/" in path:
            raise httpx.HTTPStatusError(
                "403", request=httpx.Request("PUT", "https://api.github.com"), response=httpx.Response(403)
            )
        if method == "PUT" and "/c/" in path:
            raise httpx.HTTPStatusError(
                "500", request=httpx.Request("PUT", "https://api.github.com"), response=httpx.Response(500)
            )
        if method == "GET" and path.endswith("/protection"):
            raise httpx.HTTPStatusError(
                "404", request=httpx.Request("GET", "https://api.github.com"), response=httpx.Response(404)
            )
        return {}

    with patch("src.routers.branch_protection.GitHubClient") as mock:
        mock.return_value.request.side_effect = request
        _post(client, {"repos": ["a", "b", "c"], "dry_run": False})
    row = db.query(AuditLog).filter(AuditLog.action == "branch_protection.bulk_result").one()
    assert json.loads(row.payload) == {
        "applied": ["a"],
        "failed": {"b": "GitHub API error: 403", "c": "GitHub API error: 500"},
        "preset": {},
        "save_preset": False,
    }


def test_bulk_audit_rows_record_the_normalized_preset_and_save_preset(db, acme):
    client = _client(db, acme["admin"].id)
    with patch("src.routers.branch_protection.GitHubClient") as mock:
        _fake_github(mock, protection_404=True)
        resp = _post(
            client,
            {
                "repos": ["api"],
                "dry_run": False,
                "save_preset": True,
                "preset": {
                    "required_pull_request_reviews": {"required_approving_review_count": 2},
                    "enforce_admins": False,
                    "allow_force_pushes": True,
                    "not_a_preset_knob": "ignored",
                },
            },
        )
    assert resp.status_code == 200
    expected_preset = {
        "required_approving_review_count": 2,
        "enforce_admins": False,
        "allow_force_pushes": True,
    }
    rows = {
        r.action: json.loads(r.payload)
        for r in db.query(AuditLog)
        .filter(AuditLog.action.in_(["branch_protection.bulk_apply", "branch_protection.bulk_result"]))
        .all()
    }
    assert rows["branch_protection.bulk_apply"]["preset"] == expected_preset
    assert rows["branch_protection.bulk_apply"]["save_preset"] is True
    assert rows["branch_protection.bulk_result"]["preset"] == expected_preset
    assert rows["branch_protection.bulk_result"]["save_preset"] is True


def test_every_repo_403_becomes_a_400_with_the_permission_hint(db, acme):
    client = _client(db, acme["admin"].id)
    with patch("src.routers.branch_protection.GitHubClient") as mock:
        _fake_github(mock, protection_404=True, put_status=403)
        resp = _post(client, {"repos": ["api", "web"], "dry_run": False})
    assert resp.status_code == 400 and "Administration" in resp.json()["detail"]


@pytest.mark.parametrize("dry_run", [True, False])
def test_a_single_repo_403_returns_its_own_result_not_the_permission_hint(db, acme, dry_run):
    client = _client(db, acme["admin"].id)
    def request(method, path, params=None, json=None):
        raise httpx.HTTPStatusError(
            "403", request=httpx.Request(method, "https://api.github.com"), response=httpx.Response(403)
        )

    with patch("src.routers.branch_protection.GitHubClient") as mock:
        mock.return_value.request.side_effect = request
        resp = _post(client, {"repos": ["archived"], "dry_run": dry_run})
    assert resp.status_code == 200
    body = resp.json()
    row = (body["diffs"] if dry_run else body["results"])[0]
    assert row["repo"] == "archived" and "403" in (row["error"] or "")


def test_dry_run_all_repos_403_becomes_a_400(db, acme):
    client = _client(db, acme["admin"].id)

    def request(method, path, params=None, json=None):
        raise httpx.HTTPStatusError(
            "403", request=httpx.Request("GET", "https://api.github.com"), response=httpx.Response(403)
        )

    with patch("src.routers.branch_protection.GitHubClient") as mock:
        mock.return_value.request.side_effect = request
        resp = _post(client, {"repos": ["api", "web"], "dry_run": True})
    assert resp.status_code == 400 and "Administration" in resp.json()["detail"]


@pytest.mark.parametrize("dry_run", [True, False])
def test_an_archived_repo_does_not_hide_the_permission_hint(db, acme, dry_run):
    def request(method, path, params=None, json=None):
        if method == "GET" and path.count("/") == 3:
            return {"default_branch": "main", "archived": path.endswith("/old")}
        raise httpx.HTTPStatusError(
            "403", request=httpx.Request(method, "https://api.github.com"), response=httpx.Response(403)
        )

    client = _client(db, acme["admin"].id)
    with patch("src.routers.branch_protection.GitHubClient") as mock:
        mock.return_value.request.side_effect = request
        resp = _post(client, {"repos": ["old", "a", "b"], "dry_run": dry_run, "preset": {"enforce_admins": True}})

    assert resp.status_code == 400
    assert "Administration" in resp.json()["detail"]


def test_member_is_forbidden(db, acme):
    client = _client(db, acme["member"].id, email="member@e.com")
    resp = _post(client, {"repos": ["api"], "dry_run": True})
    assert resp.status_code == 403


def test_no_token_available_returns_400(db, acme):
    client = _client(db, acme["admin"].id)
    resp = client.post("/orgs/acme/branch-protection/bulk", json={"repos": ["api"], "dry_run": True})
    assert resp.status_code == 400


def test_save_preset_persists_per_repo_under_the_org_tenant(db, acme):
    client = _client(db, acme["admin"].id)
    with patch("src.routers.branch_protection.GitHubClient") as mock:
        _fake_github(mock, protection_404=True)
        resp = _post(
            client,
            {
                "repos": ["api"],
                "dry_run": False,
                "save_preset": True,
                "preset": {"required_pull_request_reviews": {"required_approving_review_count": 2}},
            },
        )
    assert resp.status_code == 200
    tenant_id = acme["org"].tenant_id
    row = automation_settings_repo.get(db, tenant_id, "acme/api", "branch_protection")
    assert row is not None and row.enabled is True
    assert row.extra["required_approving_review_count"] == 2
    assert [r.repo for r in automation_settings_repo.list_for_feature(db, tenant_id, "branch_protection")] == [
        "acme/api"
    ]


# --- error surfacing ----------------------------------------------------


def test_dry_run_surfaces_a_network_error_per_repo(db, acme):
    client = _client(db, acme["admin"].id)

    def request(method, path, params=None, json=None):
        if method == "GET" and path.count("/") == 3:
            return {"default_branch": "main"}
        raise httpx.ConnectError("boom", request=httpx.Request("GET", "https://api.github.com"))

    with patch("src.routers.branch_protection.GitHubClient") as mock:
        mock.return_value.request.side_effect = request
        resp = _post(client, {"repos": ["api"], "dry_run": True})
    assert resp.json()["diffs"][0]["error"] == "GitHub API unreachable"


def test_dry_run_captures_a_non_404_protection_error(db, acme):
    client = _client(db, acme["admin"].id)

    def request(method, path, params=None, json=None):
        if method == "GET" and path.count("/") == 3:
            return {"default_branch": "main"}
        raise httpx.HTTPStatusError(
            "500", request=httpx.Request("GET", "https://api.github.com"), response=httpx.Response(500)
        )

    with patch("src.routers.branch_protection.GitHubClient") as mock:
        mock.return_value.request.side_effect = request
        resp = _post(client, {"repos": ["api"], "dry_run": True})
    assert resp.json()["diffs"][0]["error"] == "GitHub API error: 500"


def test_apply_surfaces_a_network_error_per_repo(db, acme):
    client = _client(db, acme["admin"].id)

    def request(method, path, params=None, json=None):
        if method == "GET" and path.count("/") == 3:
            return {"default_branch": "main"}
        if path.endswith("/protection") and method == "GET":
            raise httpx.HTTPStatusError(
                "404", request=httpx.Request("GET", "https://api.github.com"), response=httpx.Response(404)
            )
        raise httpx.ConnectError("boom", request=httpx.Request("PUT", "https://api.github.com"))

    with patch("src.routers.branch_protection.GitHubClient") as mock:
        mock.return_value.request.side_effect = request
        resp = _post(client, {"repos": ["api"], "dry_run": False})
    assert resp.json()["results"][0]["error"] == "GitHub API unreachable"


def test_apply_captures_a_non_403_github_error_per_repo(db, acme):
    client = _client(db, acme["admin"].id)
    with patch("src.routers.branch_protection.GitHubClient") as mock:
        _fake_github(mock, protection_404=True, put_status=500)
        resp = _post(client, {"repos": ["api"], "dry_run": False})
    assert resp.status_code == 200
    assert resp.json()["results"][0]["error"] == "GitHub API error: 500"


def test_dry_run_writes_an_audit_row(db, acme):
    client = _client(db, acme["admin"].id)
    with patch("src.routers.branch_protection.GitHubClient") as mock:
        _fake_github(mock, protection_404=True)
        _post(client, {"repos": ["api"], "dry_run": True})
    assert db.query(AuditLog).filter(AuditLog.action == "branch_protection.bulk_dryrun").count() == 1
    assert db.query(AuditLog).filter(AuditLog.action == "branch_protection.bulk_result").count() == 0


def test_repo_name_rule_allows_dot_github_but_not_dot_segments():
    from src.services.branch_protection_bulk import _REPO_NAME_RE

    assert _REPO_NAME_RE.match(".github")
    assert not _REPO_NAME_RE.match(".") and not _REPO_NAME_RE.match("..")
    assert not _REPO_NAME_RE.match("a/b")


def test_repo_list_is_bounded(db, acme):
    resp = _post(_client(db, acme["admin"].id), {"repos": [f"r{i}" for i in range(501)], "dry_run": True})
    assert resp.status_code == 422


def test_saved_preset_is_readable(db, acme):
    client = _client(db, acme["admin"].id)
    assert client.get("/orgs/acme/branch-protection/preset").json() == {"preset": None}
    automation_settings_repo.upsert(
        db, acme["org"].tenant_id, "acme/api", "branch_protection", enabled=True,
        extra={"required_approving_review_count": 2, "allow_deletions": False},
    )
    db.commit()
    assert client.get("/orgs/acme/branch-protection/preset").json()["preset"]["required_approving_review_count"] == 2
    assert _client(db, acme["member"].id, "member@e.com").get("/orgs/acme/branch-protection/preset").status_code == 403


# --- 0 approvals (#2207) --------------------------------------------------

_ZERO = {"required_pull_request_reviews": {"required_approving_review_count": 0}}


@pytest.mark.parametrize(
    "github",
    [{"protection_404": True}, {"protection": _protection(required_pull_request_reviews=None)}],
    ids=["unprotected", "protected-without-a-review-rule"],
)
def test_zero_approvals_adds_no_pull_request_requirement(db, acme, github):
    client = _client(db, acme["admin"].id)
    with patch("src.routers.branch_protection.GitHubClient") as mock:
        inst = _fake_github(mock, **github)
        preview = _post(client, {"repos": ["api"], "dry_run": True, "preset": {**_ZERO, "allow_deletions": True}})
        _post(client, {"repos": ["api"], "dry_run": False, "preset": {**_ZERO, "allow_deletions": True}})

    assert "required_pull_request_reviews" not in preview.json()["diffs"][0]["changes"]
    (put,) = [c.kwargs["json"] for c in inst.request.call_args_list if c[0][0] == "PUT"]
    assert put["required_pull_request_reviews"] is None


def test_zero_approvals_keeps_an_existing_review_rule_and_its_options(db, acme):
    client = _client(db, acme["admin"].id)
    protection = _protection(
        required_pull_request_reviews={
            "required_approving_review_count": 2,
            "dismiss_stale_reviews": True,
            "require_code_owner_reviews": True,
        }
    )
    with patch("src.routers.branch_protection.GitHubClient") as mock:
        inst = _fake_github(mock, protection=protection)
        _post(client, {"repos": ["api"], "dry_run": False, "preset": _ZERO})

    (put,) = [c.kwargs["json"] for c in inst.request.call_args_list if c[0][0] == "PUT"]
    assert put["required_pull_request_reviews"] == {
        "required_approving_review_count": 0,
        "dismiss_stale_reviews": True,
        "require_code_owner_reviews": True,
        "require_last_push_approval": False,
    }


# --- archived repos -------------------------------------------------------


@pytest.mark.parametrize("dry_run", [True, False])
def test_archived_repos_are_reported_without_a_write_or_permission_hint(db, acme, dry_run):
    def request(method, path, params=None, json=None):
        if method == "GET" and path.count("/") == 3:
            return {"default_branch": "main", "archived": True}
        # GitHub keeps archived repos readable but refuses writes to them.
        code = 404 if method == "GET" else 403
        raise httpx.HTTPStatusError(
            str(code), request=httpx.Request(method, "https://api.github.com"), response=httpx.Response(code)
        )

    client = _client(db, acme["admin"].id)
    with patch("src.routers.branch_protection.GitHubClient") as mock:
        mock.return_value.request.side_effect = request
        resp = _post(client, {"repos": ["old", "older"], "dry_run": dry_run, "preset": {"enforce_admins": True}})
        methods = [c.args[0] for c in mock.return_value.request.call_args_list]

    assert resp.status_code == 200
    rows = resp.json()["diffs" if dry_run else "results"]
    assert [r["repo"] for r in rows] == ["old", "older"]
    assert all(r["error"] == "repository is archived" for r in rows)
    assert not any(r["would_change" if dry_run else "applied"] for r in rows)
    if dry_run:
        assert not any(r["currently_protected"] for r in rows)
    assert set(methods) == {"GET"}


# --- token lifetime for a long batch (#2516) -------------------------------


def test_the_bulk_run_mints_its_token_with_the_job_margin(db, acme):
    calls: list[dict] = []

    def fake_resolve(_db, **kwargs):
        calls.append(kwargs)
        return "ghp_minted"

    client = _client(db, acme["admin"].id)
    with patch("src.routers.branch_protection.resolve_org_token", side_effect=fake_resolve), patch(
        "src.routers.branch_protection.GitHubClient"
    ) as mock:
        _fake_github(mock, protection_404=True)
        assert _post(client, {"repos": ["api"], "dry_run": True}).status_code == 200

    assert calls and all(c["for_job"] is True for c in calls)


def test_an_async_bulk_run_that_finds_no_token_fails_the_job_with_400(db, acme):
    from fastapi.responses import JSONResponse

    from src.services.token_resolution import NoGitHubTokenAvailable

    captured: dict = {}

    def fake_submit(_db, _job_type, *, tenant_id, user_id, actor, work):
        captured["work"] = work
        return 7

    client = _client(db, acme["admin"].id)
    with patch(
        "src.routers.branch_protection.resolve_org_token", side_effect=NoGitHubTokenAvailable("no token")
    ), patch(
        "src.routers.branch_protection.api_job_runner.submit", side_effect=fake_submit
    ), patch(
        "src.routers.branch_protection.api_job_runner.accepted",
        return_value=JSONResponse(status_code=202, content={"job_id": 7}),
    ):
        resp = client.post(
            "/orgs/acme/branch-protection/bulk?async=1",
            json={"token": "ghp_admin", "repos": ["api"]},
        )
        assert resp.status_code == 202
        with pytest.raises(HTTPException) as raised:
            captured["work"](db)
    assert raised.value.status_code == 400
