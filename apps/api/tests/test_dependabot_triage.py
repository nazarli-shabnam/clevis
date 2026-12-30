"""Tests for Dependabot auto-triage (org-admin only, per-repo opt-in).

Only patch-level dependabot[bot] bumps with green checks and no blocking review are acted on;
every decision is audited.
"""

import json
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.core.auth import UserOut, require_auth
from src.core.db import AuditLog, User, get_db
from src.repositories import audit_repo, automation_settings_repo, org_membership_repo, org_repo
from src.routers.dependabot_triage import router
from src.services import dependabot_triage
from src.services.dependabot_triage import Policy, triage


def _pr(number=1, *, login="dependabot[bot]", body="Bumps foo from 1.2.3 to 1.2.4.", draft=False,
        sha="headsha", requested_reviewers=None):
    return {
        "number": number,
        "title": f"Bump foo to 1.2.{number}",
        "user": {"login": login},
        "body": body,
        "draft": draft,
        "head": {"sha": sha},
        "requested_reviewers": requested_reviewers or [],
        "requested_teams": [],
    }


def _wire(mock, *, prs, check_runs=None, status_state="success", statuses=None, reviews=None):
    inst = mock.return_value
    calls = {"reviews_posted": [], "merges": []}
    check_runs = check_runs if check_runs is not None else [{"status": "completed", "conclusion": "success"}]

    def request(method, path, params=None, json=None):
        if path.endswith("/check-runs"):
            return {"check_runs": check_runs, "total_count": len(check_runs)}
        if path.endswith("/status"):
            return {"state": status_state, "statuses": statuses if statuses is not None else []}
        if path.endswith("/reviews") and method == "POST":
            calls["reviews_posted"].append(path)
            return {"id": 1}
        if path.endswith("/merge") and method == "PUT":
            calls["merges"].append((path, json))
            return {"merged": True}
        return {}

    def request_paginated(path, params=None):
        if path.endswith("/pulls"):
            return prs
        if path.endswith("/commits"):
            return _commits_of(prs, path)
        if path.endswith("/reviews"):
            return reviews or []
        return []

    inst.request.side_effect = request
    inst.request_paginated.side_effect = request_paginated
    return inst, calls


def _commit(message, *, sha="headsha", login="dependabot[bot]", verified=True, committer="web-flow"):
    return {
        "sha": sha, "author": {"login": login}, "committer": {"login": committer},
        "commit": {"message": message, "verification": {"verified": verified}},
    }


def _commits_of(prs, path):
    """By default a PR carries one verified Dependabot commit whose message is its body."""
    number = int(path.split("/")[-2])
    pr = next(p for p in prs if p["number"] == number)
    return pr["commits"] if "commits" in pr else [_commit(pr["body"], sha=pr["head"]["sha"])]


# --- service: eligibility ------------------------------------------------


_GREEN_RUNS = {"check_runs": [{"status": "completed", "conclusion": "success"}], "total_count": 1}
_GREEN_STATUS = {"state": "success", "statuses": []}


class _FakeClient:
    """Endpoint-aware fake. Order of the checks below matters — the more specific
    suffixes are tested before ``/pulls``."""

    def __init__(self, *, prs, check_runs=_GREEN_RUNS, status=_GREEN_STATUS, reviews=None,
                 merge_status=None, merge_exc=None):
        self.prs = prs
        self.check_runs = check_runs
        self.status = status
        self.reviews = reviews or []
        self.merge_status = merge_status
        self.merge_exc = merge_exc
        self.calls = []

    def request(self, method, path, params=None, json=None):
        self.calls.append((method, path, json))
        if path.endswith("/check-runs"):
            return self.check_runs
        if path.endswith("/status"):
            return self.status
        if path.endswith("/reviews"):
            return {"id": 1} if method == "POST" else self.reviews
        if path.endswith("/merge"):
            if self.merge_exc is not None:
                raise self.merge_exc
            if self.merge_status is not None:
                raise httpx.HTTPStatusError(
                    str(self.merge_status),
                    request=httpx.Request("PUT", "https://api.github.com"),
                    response=httpx.Response(self.merge_status),
                )
            return {"merged": True}
        if path.endswith("/pulls"):
            return self.prs
        return {}

    def request_paginated(self, path, params=None):
        self.calls.append(("GET", path, None))
        if path.endswith("/commits"):
            return _commits_of(self.prs, path)
        if path.endswith("/reviews"):
            return self.reviews
        if path.endswith("/pulls"):
            return self.prs
        return []


def _run(prs, *, mode="approve_only", dry_run=False, check_runs=_GREEN_RUNS, status=_GREEN_STATUS, reviews=None):
    client = _FakeClient(prs=prs, check_runs=check_runs, status=status, reviews=reviews)
    return client, triage(client, "acme", "api", enabled=True, mode=mode, dry_run=dry_run)


def test_disabled_repo_does_nothing():
    client = _FakeClient(prs=[_pr()])
    assert triage(client, "acme", "api", enabled=False, mode="approve_only") == []
    assert client.calls == []


def test_non_dependabot_pr_is_skipped():
    _c, decisions = _run([_pr(login="alice")])
    assert decisions[0].action == "skipped" and "Dependabot" in decisions[0].reason


def test_non_patch_bump_is_skipped():
    _c, decisions = _run([_pr(body="Bumps foo from 1.2.3 to 1.3.0.")])
    assert decisions[0].reason == "not a patch-level bump"


def test_unparseable_bump_body_is_skipped():
    _c, decisions = _run([_pr(body="Update foo, see changelog")])
    assert "could not determine" in decisions[0].reason


def test_grouped_pr_with_a_non_patch_entry_is_skipped():
    body = (
        "Bumps the npm group with 2 updates:\n"
        "Updates `braces` from 3.0.2 to 3.0.3\n"
        "Updates `micromatch` from 4.0.5 to 5.0.0\n"
    )
    _c, decisions = _run([_pr(body=body)])
    assert decisions[0].reason == "not a patch-level bump"


def test_grouped_pr_where_every_entry_is_patch_is_eligible():
    body = "Updates `braces` from 3.0.2 to 3.0.3\nUpdates `fill-range` from 7.0.1 to 7.0.2\n"
    _c, decisions = _run([_pr(body=body)])
    assert decisions[0].action == "approved"


def test_prerelease_target_version_is_skipped():
    _c, decisions = _run([_pr(body="Bumps foo from 1.2.9 to 1.2.10-rc1.")])
    assert "could not determine" in decisions[0].reason


def test_four_part_target_version_is_skipped():
    _c, decisions = _run([_pr(body="Bumps foo from 1.2.3 to 1.2.3.4")])
    assert "could not determine" in decisions[0].reason


def test_patch_line_bundled_with_an_unparseable_line_is_rejected():
    # one clean patch bump + one pre-release target that _BUMP_RE can't classify:
    # the PR must not ride along on the patch line.
    body = "Updates `braces` from 3.0.2 to 3.0.3\nUpdates `foo` from 1.0.0-rc1 to 1.0.0-rc2\n"
    _c, decisions = _run([_pr(body=body)])
    assert decisions[0].reason == "not a patch-level bump"


def test_bare_action_version_bump_bundled_with_a_patch_line_is_rejected():
    body = "Bumps foo from 1.2.3 to 1.2.4.\nUpdates `actions/checkout` from 3 to 4\n"
    _c, decisions = _run([_pr(body=body)])
    assert decisions[0].reason == "not a patch-level bump"


def test_draft_pr_is_skipped():
    _c, decisions = _run([_pr(draft=True)])
    assert decisions[0].reason == "draft PR"


def test_failing_check_run_is_skipped():
    _c, decisions = _run([_pr()], check_runs={"check_runs": [{"status": "completed", "conclusion": "failure"}]})
    assert decisions[0].reason == "checks are not all green"


def test_pending_check_run_is_skipped():
    _c, decisions = _run(
        [_pr()],
        check_runs={"check_runs": [{"status": "in_progress", "conclusion": None}]},
        status={"state": "pending", "statuses": [{"context": "ci"}]},
    )
    assert decisions[0].reason == "checks are not all green"


def test_failing_classic_status_is_skipped():
    _c, decisions = _run(
        [_pr()],
        check_runs={"check_runs": []},
        status={"state": "failure", "statuses": [{"context": "ci/jenkins"}]},
    )
    assert decisions[0].reason == "checks are not all green"


def test_head_sha_with_no_ci_at_all_is_skipped():
    _c, decisions = _run(
        [_pr()],
        check_runs={"check_runs": [], "total_count": 0},
        status={"state": "pending", "statuses": []},
    )
    assert decisions[0].reason == "checks are not all green"


def test_more_check_runs_than_one_page_is_treated_as_not_green():
    # total_count says 120 but we only see 100 -> a failing run could be hiding
    _c, decisions = _run(
        [_pr()],
        check_runs={"check_runs": [{"status": "completed", "conclusion": "success"}] * 100, "total_count": 120},
    )
    assert decisions[0].reason == "checks are not all green"


def test_green_via_classic_status_only_is_eligible():
    _c, decisions = _run(
        [_pr()],
        check_runs={"check_runs": []},
        status={"state": "success", "statuses": [{"context": "ci/jenkins", "state": "success"}]},
    )
    assert decisions[0].action == "approved"


def test_changes_requested_review_is_skipped():
    _c, decisions = _run([_pr()], reviews=[{"state": "CHANGES_REQUESTED"}])
    assert "human review" in decisions[0].reason


def _review(login, state):
    return {"user": {"login": login} if login else None, "state": state}


@pytest.mark.parametrize("later", ["APPROVED", "DISMISSED"])
def test_a_later_verdict_from_the_same_reviewer_lifts_their_change_request(later):
    _c, decisions = _run(
        [_pr()], dry_run=True, reviews=[_review("carol", "CHANGES_REQUESTED"), _review("carol", later)]
    )
    assert decisions[0].action == "would_approve"


@pytest.mark.parametrize(
    "reviews",
    [
        [_review("carol", "CHANGES_REQUESTED"), _review("dave", "APPROVED")],
        [_review("carol", "CHANGES_REQUESTED"), _review("carol", "COMMENTED")],
        [_review("carol", "APPROVED"), _review("carol", "CHANGES_REQUESTED")],
        [_review(None, "CHANGES_REQUESTED"), _review(None, "APPROVED")],  # two deleted accounts
    ],
)
def test_a_standing_change_request_is_skipped(reviews):
    _c, decisions = _run([_pr()], reviews=reviews)
    assert decisions[0].action == "skipped" and "human review" in decisions[0].reason


def test_requested_reviewer_still_pending_is_skipped():
    _c, decisions = _run([_pr(requested_reviewers=[{"login": "carol"}])])
    assert "human review" in decisions[0].reason


# --- service: actions --------------------------------------------------


def test_approve_only_approves_and_never_merges():
    client, decisions = _run([_pr()], mode="approve_only")
    assert decisions[0].action == "approved"
    assert any("/reviews" in c[1] and c[0] == "POST" for c in client.calls)
    assert not any("/merge" in c[1] for c in client.calls)


def test_approve_and_merge_approves_then_merges():
    client, decisions = _run([_pr()], mode="approve_and_merge")
    assert decisions[0].action == "merged"
    review_i = next(i for i, c in enumerate(client.calls) if "/reviews" in c[1] and c[0] == "POST")
    merge_i = next(i for i, c in enumerate(client.calls) if "/merge" in c[1])
    assert review_i < merge_i


def test_merge_failure_keeps_the_approval_as_its_own_decision():
    client = _FakeClient(prs=[_pr(1)], merge_status=500)
    decisions = triage(client, "acme", "api", enabled=True, mode="approve_and_merge")
    actions = [d.action for d in decisions]
    assert "approved" in actions and "merge_failed" in actions
    assert not any(d.action == "merged" for d in decisions)
    assert any("/reviews" in c[1] and c[0] == "POST" for c in client.calls)


def test_merge_network_error_keeps_the_approval_and_flags_unknown_outcome():
    client = _FakeClient(prs=[_pr(1)], merge_exc=httpx.ConnectError("boom"))
    decisions = triage(client, "acme", "api", enabled=True, mode="approve_and_merge")
    by_action = {d.action: d for d in decisions}
    assert "approved" in by_action and "merge_failed" in by_action
    assert not any(d.action == "merged" for d in decisions)
    assert "unknown" in by_action["merge_failed"].reason


def test_dry_run_makes_no_write_calls():
    client, decisions = _run([_pr()], mode="approve_and_merge", dry_run=True)
    assert decisions[0].action == "would_merge"
    assert not any(c[0] in ("POST", "PUT") for c in client.calls)


def test_per_run_cap_is_respected():
    client = _FakeClient(prs=[_pr(n) for n in range(1, 8)])
    decisions = triage(client, "acme", "api", enabled=True, mode="approve_only", cap=5)
    assert len([d for d in decisions if d.action == "approved"]) == 5
    assert len([d for d in decisions if d.reason == "per-run cap reached"]) == 2


def test_approve_only_does_not_re_approve_a_pr_clevis_already_approved():
    from src.services.dependabot_triage import _APPROVAL_BODY

    client, decisions = _run([_pr()], reviews=[{"state": "APPROVED", "body": _APPROVAL_BODY}])
    assert decisions[0].action == "skipped" and "already approved" in decisions[0].reason
    assert not any(c[0] == "POST" for c in client.calls)


def test_approve_and_merge_merges_without_a_second_approval():
    from src.services.dependabot_triage import _APPROVAL_BODY

    client, decisions = _run([_pr()], mode="approve_and_merge", reviews=[{"state": "APPROVED", "body": _APPROVAL_BODY}])
    assert decisions[0].action == "merged"
    assert not any(c[0] == "POST" for c in client.calls)


def test_error_after_an_approval_keeps_the_approval_and_stops_the_repo():
    client = _FakeClient(prs=[_pr(1), _pr(2), _pr(3)])
    real_request = client.request

    def request(method, path, params=None, json=None):
        if method == "POST" and "/pulls/2/" in path:
            raise httpx.HTTPStatusError("403", request=httpx.Request("POST", "https://x"), response=httpx.Response(403))
        return real_request(method, path, params=params, json=json)

    client.request = request
    decisions = triage(client, "acme", "api", enabled=True, mode="approve_only")
    assert [(d.number, d.action) for d in decisions] == [(1, "approved"), (2, "error")]


def test_error_before_any_write_still_propagates():
    client = _FakeClient(prs=[_pr(1)])
    client.request = lambda *a, **k: (_ for _ in ()).throw(
        httpx.HTTPStatusError("403", request=httpx.Request("GET", "https://x"), response=httpx.Response(403))
    )
    with pytest.raises(httpx.HTTPStatusError):
        triage(client, "acme", "api", enabled=True, mode="approve_only")


def test_merge_method_from_the_setting_is_used():
    client, _decisions = _run([_pr()], mode="approve_and_merge")
    # default squash here; the router-level test covers a custom method
    merge_call = next(c for c in client.calls if "/merge" in c[1])
    assert merge_call[2]["merge_method"] == "squash"
    # Pinned to the head SHA whose checks were verified.
    assert merge_call[2]["sha"] == _pr()["head"]["sha"]


def test_merge_failure_after_an_earlier_approval_is_not_reported_as_a_new_approval():
    from src.services.dependabot_triage import _APPROVAL_BODY

    client = _FakeClient(prs=[_pr(1)], merge_status=409, reviews=[{"state": "APPROVED", "body": _APPROVAL_BODY}])
    decisions = triage(client, "acme", "api", enabled=True, mode="approve_and_merge")
    assert [d.action for d in decisions] == ["merge_failed"]


# --- router ----------------------------------------------------------


@pytest.fixture()
def acme(db):
    admin = User(email="a@e.com", name=None, password_hash=None, is_workspace_admin=False)
    member = User(email="m@e.com", name=None, password_hash=None, is_workspace_admin=False)
    db.add_all([admin, member])
    db.commit()
    db.refresh(admin)
    db.refresh(member)
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=admin.id, role="admin")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=member.id, role="member")
    return {"org": org, "admin": admin, "member": member}


def _client(db, user_id, email="a@e.com"):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_auth] = lambda: UserOut(
        id=user_id, email=email, name=None, is_workspace_admin=False
    )
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def test_setting_endpoint_upserts_and_validates(db, acme):
    client = _client(db, acme["admin"].id)
    bad = client.put(
        "/orgs/acme/repos/acme/api/automation/dependabot-triage",
        json={"enabled": True, "mode": "yolo"},
    )
    assert bad.status_code == 422

    ok = client.put(
        "/orgs/acme/repos/acme/api/automation/dependabot-triage",
        json={"enabled": True, "mode": "approve_and_merge", "merge_method": "rebase"},
    )
    assert ok.status_code == 200
    row = automation_settings_repo.get(db, acme["org"].tenant_id, "acme/api", "dependabot_triage")
    assert row.enabled is True and row.mode == "approve_and_merge"
    assert row.extra["merge_method"] == "rebase"


def test_get_setting_returns_defaults_then_the_saved_row(db, acme):
    client = _client(db, acme["admin"].id)
    before = client.get("/orgs/acme/repos/acme/api/automation/dependabot-triage")
    assert before.json() == {"enabled": False, "mode": "approve_only", "merge_method": "squash", "blocked_packages": [], "allow_dev_minor": False}

    client.put(
        "/orgs/acme/repos/acme/api/automation/dependabot-triage",
        json={"enabled": True, "mode": "approve_and_merge", "merge_method": "rebase"},
    )
    after = client.get("/orgs/acme/repos/acme/api/automation/dependabot-triage")
    assert after.json() == {"enabled": True, "mode": "approve_and_merge", "merge_method": "rebase", "blocked_packages": [], "allow_dev_minor": False}


def test_switching_only_enabled_keeps_the_saved_mode_and_merge_method(db, acme):
    client = _client(db, acme["admin"].id)
    url = "/orgs/acme/repos/acme/api/automation/dependabot-triage"
    assert client.put(url, json={"enabled": True}).json() == {
        "enabled": True, "mode": "approve_only", "merge_method": "squash",
        "blocked_packages": [], "allow_dev_minor": False,
    }
    client.put(url, json={"enabled": True, "mode": "approve_and_merge", "merge_method": "rebase"})
    assert client.put(url, json={"enabled": False}).json() == {
        "enabled": False, "mode": "approve_and_merge", "merge_method": "rebase", "blocked_packages": [], "allow_dev_minor": False,
    }
    assert client.put(url, json={"enabled": True, "mode": "bogus"}).status_code == 422


def test_setting_keys_ignore_the_casing_of_the_repo_in_the_url(db, acme):
    """Enable via /Acme/Api, disable via /acme/api: one row, disabled; GET agrees under either casing (#898)."""
    client = _client(db, acme["admin"].id)
    client.put(
        "/orgs/acme/repos/acme/Api/automation/dependabot-triage",
        json={"enabled": True, "mode": "approve_and_merge", "merge_method": "squash"},
    )
    client.put(
        "/orgs/acme/repos/acme/api/automation/dependabot-triage",
        json={"enabled": False, "mode": "approve_only", "merge_method": "squash"},
    )

    rows = automation_settings_repo.list_for_feature(db, acme["org"].tenant_id, "dependabot_triage")
    assert [(r.repo, r.enabled) for r in rows] == [("acme/api", False)]
    for url in ("acme/Api", "acme/api"):
        assert client.get(f"/orgs/acme/repos/{url}/automation/dependabot-triage").json()["enabled"] is False


def test_a_non_403_error_on_one_repo_does_not_abort_the_sweep(db, acme):
    client = _client(db, acme["admin"].id)
    for r in ("good", "bad"):
        automation_settings_repo.upsert(
            db, acme["org"].tenant_id, f"acme/{r}", "dependabot_triage", enabled=True, mode="approve_only"
        )
    db.commit()

    def request_paginated(path, params=None):
        if "/bad/" in path:
            raise httpx.HTTPStatusError(
                "500", request=httpx.Request("GET", "https://api.github.com"), response=httpx.Response(500)
            )
        if path.endswith("/commits"):
            return _commits_of([_pr(1)], path)
        return [_pr(1)] if path.endswith("/pulls") else []

    with patch("src.routers.dependabot_triage.GitHubClient") as mock:
        inst = mock.return_value
        inst.request_paginated.side_effect = request_paginated
        inst.request.side_effect = lambda m, p, params=None, json=None: (
            {"check_runs": [{"status": "completed", "conclusion": "success"}], "total_count": 1}
            if p.endswith("/check-runs")
            else {"state": "success", "statuses": []} if p.endswith("/status")
            else {"id": 1}
        )
        resp = client.post(
            "/orgs/acme/dependabot-triage", json={"token": "ghp_admin", "repos": ["acme/good", "acme/bad"]}
        )
    assert resp.status_code == 200
    by_repo = {d["repo"]: d["action"] for d in resp.json()["decisions"]}
    assert by_repo == {"acme/good": "approved", "acme/bad": "error"}
    # both were audited before the response
    assert db.query(AuditLog).filter(AuditLog.action == "dependabot_triage.approved").count() == 1
    assert db.query(AuditLog).filter(AuditLog.action == "dependabot_triage.error").count() == 1


def test_setting_endpoint_requires_admin(db, acme):
    client = _client(db, acme["member"].id, email="m@e.com")
    resp = client.put(
        "/orgs/acme/repos/acme/api/automation/dependabot-triage",
        json={"enabled": True, "mode": "approve_only"},
    )
    assert resp.status_code == 403


def test_run_skips_repos_that_are_not_enabled(db, acme):
    client = _client(db, acme["admin"].id)
    automation_settings_repo.upsert(
        db, acme["org"].tenant_id, "acme/api", "dependabot_triage", enabled=False, mode="approve_only"
    )
    db.commit()
    with patch("src.routers.dependabot_triage.GitHubClient") as mock:
        _wire(mock, prs=[_pr()])
        resp = client.post("/orgs/acme/dependabot-triage", json={"token": "ghp_admin", "repos": ["acme/api"]})
    assert resp.status_code == 200
    assert resp.json()["decisions"][0]["reason"] == "not enabled for this repo"


def test_run_audits_the_run_and_every_decision(db, acme):
    client = _client(db, acme["admin"].id)
    automation_settings_repo.upsert(
        db, acme["org"].tenant_id, "acme/api", "dependabot_triage", enabled=True, mode="approve_only",
        extra={"merge_method": "squash"},
    )
    db.commit()
    with patch("src.routers.dependabot_triage.GitHubClient") as mock:
        _wire(mock, prs=[_pr(1), _pr(2, login="alice")])
        resp = client.post("/orgs/acme/dependabot-triage", json={"token": "ghp_admin", "repos": ["acme/api"]})
    assert resp.status_code == 200
    actions = {d["number"]: d["action"] for d in resp.json()["decisions"]}
    assert actions == {1: "approved", 2: "skipped"}
    assert db.query(AuditLog).filter(AuditLog.action == "dependabot_triage.run").count() == 1
    assert db.query(AuditLog).filter(AuditLog.action == "dependabot_triage.approved").count() == 1
    assert db.query(AuditLog).filter(AuditLog.action == "dependabot_triage.skipped").count() == 1


def test_a_dry_run_is_not_recorded_as_a_run(db, acme):
    client = _client(db, acme["admin"].id)
    automation_settings_repo.upsert(
        db, acme["org"].tenant_id, "acme/api", "dependabot_triage", enabled=True, mode="approve_only"
    )
    db.commit()
    with patch("src.routers.dependabot_triage.GitHubClient") as mock:
        _wire(mock, prs=[_pr()])
        resp = client.post(
            "/orgs/acme/dependabot-triage", json={"token": "ghp_admin", "repos": ["acme/api"], "dry_run": True}
        )
    assert resp.status_code == 200
    assert db.query(AuditLog).filter(AuditLog.action == "dependabot_triage.run").count() == 0
    assert db.query(AuditLog).filter(AuditLog.action == "dependabot_triage.dryrun").count() == 1
    assert not audit_repo.has_any_action(db, acme["org"].tenant_id, audit_repo.AUTOMATION_RUN_ACTIONS)


def test_a_bulk_remediation_apply_counts_as_running_an_automation(db, acme):
    tenant_id = acme["org"].tenant_id
    audit_repo.write(db, "admin@e.com", "security.remediate.bulk_apply", "acme", {}, tenant_id=tenant_id)
    assert audit_repo.has_any_action(db, tenant_id, audit_repo.AUTOMATION_RUN_ACTIONS)


def test_run_uses_the_repos_configured_merge_method(db, acme):
    client = _client(db, acme["admin"].id)
    automation_settings_repo.upsert(
        db, acme["org"].tenant_id, "acme/api", "dependabot_triage", enabled=True,
        mode="approve_and_merge", extra={"merge_method": "rebase"},
    )
    db.commit()
    with patch("src.routers.dependabot_triage.GitHubClient") as mock:
        _inst, calls = _wire(mock, prs=[_pr(1)])
        client.post("/orgs/acme/dependabot-triage", json={"token": "ghp_admin", "repos": ["acme/api"]})
    assert calls["merges"] and calls["merges"][0][1]["merge_method"] == "rebase"


def test_run_requires_admin(db, acme):
    client = _client(db, acme["member"].id, email="m@e.com")
    resp = client.post("/orgs/acme/dependabot-triage", json={"token": "ghp_x"})
    assert resp.status_code == 403


def test_run_no_token_returns_400(db, acme):
    client = _client(db, acme["admin"].id)
    resp = client.post("/orgs/acme/dependabot-triage", json={})
    assert resp.status_code == 400


def test_run_github_403_becomes_400_with_hint(db, acme):
    client = _client(db, acme["admin"].id)
    automation_settings_repo.upsert(
        db, acme["org"].tenant_id, "acme/api", "dependabot_triage", enabled=True, mode="approve_only"
    )
    db.commit()
    err = httpx.HTTPStatusError(
        "403", request=httpx.Request("GET", "https://api.github.com"), response=httpx.Response(403)
    )
    with patch("src.routers.dependabot_triage.GitHubClient") as mock:
        mock.return_value.request_paginated.side_effect = err
        resp = client.post("/orgs/acme/dependabot-triage", json={"token": "ghp_x", "repos": ["acme/api"]})
    # 403 is a scope problem — the whole sweep aborts with the hint
    assert resp.status_code == 400 and "Pull requests" in resp.json()["detail"]


def test_setting_endpoint_rejects_a_bad_merge_method(db, acme):
    client = _client(db, acme["admin"].id)
    resp = client.put(
        "/orgs/acme/repos/acme/api/automation/dependabot-triage",
        json={"enabled": True, "mode": "approve_only", "merge_method": "fast-forward"},
    )
    assert resp.status_code == 422


def test_run_accepts_a_bare_repo_name(db, acme):
    client = _client(db, acme["admin"].id)
    automation_settings_repo.upsert(
        db, acme["org"].tenant_id, "acme/api", "dependabot_triage", enabled=True, mode="approve_only"
    )
    db.commit()
    with patch("src.routers.dependabot_triage.GitHubClient") as mock:
        _wire(mock, prs=[_pr(1)])
        resp = client.post("/orgs/acme/dependabot-triage", json={"token": "ghp_admin", "repos": ["api"]})
    assert resp.status_code == 200
    assert resp.json()["decisions"][0]["action"] == "approved"


def test_run_non_403_github_error_becomes_a_per_repo_error_decision(db, acme):
    client = _client(db, acme["admin"].id)
    automation_settings_repo.upsert(
        db, acme["org"].tenant_id, "acme/api", "dependabot_triage", enabled=True, mode="approve_only"
    )
    db.commit()
    err = httpx.HTTPStatusError(
        "500", request=httpx.Request("GET", "https://api.github.com"), response=httpx.Response(500)
    )
    with patch("src.routers.dependabot_triage.GitHubClient") as mock:
        mock.return_value.request_paginated.side_effect = err
        resp = client.post("/orgs/acme/dependabot-triage", json={"token": "ghp_x", "repos": ["acme/api"]})
    assert resp.status_code == 200
    assert resp.json()["decisions"][0]["action"] == "error"
    assert db.query(AuditLog).filter(AuditLog.action == "dependabot_triage.error").count() == 1


def test_run_network_error_becomes_a_per_repo_error_decision(db, acme):
    client = _client(db, acme["admin"].id)
    automation_settings_repo.upsert(
        db, acme["org"].tenant_id, "acme/api", "dependabot_triage", enabled=True, mode="approve_only"
    )
    db.commit()
    with patch("src.routers.dependabot_triage.GitHubClient") as mock:
        mock.return_value.request_paginated.side_effect = httpx.ConnectError("boom")
        resp = client.post("/orgs/acme/dependabot-triage", json={"token": "ghp_x", "repos": ["acme/api"]})
    assert resp.status_code == 200
    assert resp.json()["decisions"][0]["reason"] == "GitHub API unreachable"


def test_run_with_an_explicit_empty_repos_list_triages_nothing(db, acme):
    client = _client(db, acme["admin"].id)
    automation_settings_repo.upsert(
        db, acme["org"].tenant_id, "acme/api", "dependabot_triage", enabled=True, mode="approve_only"
    )
    db.commit()
    with patch("src.routers.dependabot_triage.GitHubClient") as mock:
        _inst, calls = _wire(mock, prs=[_pr(1)])
        resp = client.post(
            "/orgs/acme/dependabot-triage", json={"token": "ghp_admin", "repos": []}
        )
    assert resp.status_code == 200
    assert resp.json()["decisions"] == []
    assert not calls["reviews_posted"]


def test_run_merge_failure_audits_both_the_approval_and_the_failure(db, acme):
    client = _client(db, acme["admin"].id)
    automation_settings_repo.upsert(
        db, acme["org"].tenant_id, "acme/api", "dependabot_triage", enabled=True,
        mode="approve_and_merge", extra={"merge_method": "squash"},
    )
    db.commit()

    def request(method, path, params=None, json=None):
        if path.endswith("/check-runs"):
            return {"check_runs": [{"status": "completed", "conclusion": "success"}], "total_count": 1}
        if path.endswith("/status"):
            return {"state": "success", "statuses": []}
        if path.endswith("/merge") and method == "PUT":
            raise httpx.HTTPStatusError(
                "405", request=httpx.Request("PUT", "https://api.github.com"), response=httpx.Response(405)
            )
        return {"id": 1}

    with patch("src.routers.dependabot_triage.GitHubClient") as mock:
        inst = mock.return_value
        inst.request.side_effect = request
        inst.request_paginated.side_effect = lambda p, params=None: (
            _commits_of([_pr(1)], p) if p.endswith("/commits") else [_pr(1)] if p.endswith("/pulls") else []
        )
        resp = client.post(
            "/orgs/acme/dependabot-triage", json={"token": "ghp_admin", "repos": ["acme/api"]}
        )
    assert resp.status_code == 200
    actions = [d["action"] for d in resp.json()["decisions"]]
    assert "approved" in actions and "merge_failed" in actions
    assert db.query(AuditLog).filter(AuditLog.action == "dependabot_triage.approved").count() == 1
    assert db.query(AuditLog).filter(AuditLog.action == "dependabot_triage.merge_failed").count() == 1


def test_run_dry_run_writes_no_reviews(db, acme):
    client = _client(db, acme["admin"].id)
    automation_settings_repo.upsert(
        db, acme["org"].tenant_id, "acme/api", "dependabot_triage", enabled=True, mode="approve_and_merge"
    )
    db.commit()
    with patch("src.routers.dependabot_triage.GitHubClient") as mock:
        _inst, calls = _wire(mock, prs=[_pr(1)])
        resp = client.post(
            "/orgs/acme/dependabot-triage",
            json={"token": "ghp_admin", "repos": ["acme/api"], "dry_run": True},
        )
    assert resp.json()["decisions"][0]["action"] == "would_merge"
    assert not calls["reviews_posted"] and not calls["merges"]


def test_run_matches_saved_setting_case_insensitively_and_dedupes(db, acme):
    client = _client(db, acme["admin"].id)
    automation_settings_repo.upsert(
        db, acme["org"].tenant_id, "acme/api", "dependabot_triage", enabled=True, mode="approve_only"
    )
    db.commit()
    with patch("src.routers.dependabot_triage.dependabot_triage.triage", return_value=[]) as mock:
        resp = client.post("/orgs/acme/dependabot-triage", json={"token": "ghp_x", "repos": ["Acme/API", "acme/api"]})
    assert resp.status_code == 200
    assert mock.call_count == 1
    assert mock.call_args.kwargs["enabled"] is True


def test_run_403_on_one_repo_still_returns_other_repos(db, acme):
    client = _client(db, acme["admin"].id)
    err = httpx.HTTPStatusError("403", request=httpx.Request("GET", "https://x"), response=httpx.Response(403))

    def fake_triage(_client, owner, name, **kw):
        if name == "web":
            raise err
        return [dependabot_triage.Decision(7, "bump", "approved")]

    with patch("src.routers.dependabot_triage.dependabot_triage.triage", side_effect=fake_triage):
        resp = client.post("/orgs/acme/dependabot-triage", json={"token": "ghp_x", "repos": ["acme/api", "acme/web"]})
    assert resp.status_code == 200
    actions = {(d["repo"], d["action"]) for d in resp.json()["decisions"]}
    assert ("acme/api", "approved") in actions and ("acme/web", "error") in actions


@pytest.mark.parametrize(
    "repos",
    [
        ["other-org/api"],
        ["acme/api", "evil/api"],
    ],
)
def test_run_refuses_repos_outside_the_org(db, acme, repos):
    client = _client(db, acme["admin"].id)
    with patch("src.routers.dependabot_triage.GitHubClient") as mock:
        resp = client.post("/orgs/acme/dependabot-triage", json={"token": "ghp_admin", "repos": repos})
    assert resp.status_code == 422
    mock.assert_not_called()
    assert db.query(AuditLog).filter(AuditLog.action.like("dependabot_triage.%")).count() == 0


@pytest.mark.parametrize("entry", ["acme/api?x=1", "../api", "acme/a/b", "", "acme/" + "a" * 101])
def test_run_refuses_entries_that_are_not_repository_names(db, acme, entry):
    client = _client(db, acme["admin"].id)
    resp = client.post("/orgs/acme/dependabot-triage", json={"token": "ghp_admin", "repos": [entry]})
    assert resp.status_code == 422


def test_run_refuses_an_oversized_repos_list(db, acme):
    client = _client(db, acme["admin"].id)
    repos = [f"acme/r{i}" for i in range(201)]
    resp = client.post("/orgs/acme/dependabot-triage", json={"token": "ghp_admin", "repos": repos})
    assert resp.status_code == 422


def test_skips_are_audited_as_one_summary_row_per_repo(db, acme):
    decisions = [
        dependabot_triage.Decision(1, "a", "skipped", "draft PR"),
        dependabot_triage.Decision(2, "b", "skipped", "draft PR"),
        dependabot_triage.Decision(3, "c", "skipped", dependabot_triage.NOT_DEPENDABOT_REASON),
        dependabot_triage.Decision(4, "d", "approved"),
    ]
    dependabot_triage.audit_decisions(db, "a@e.com", "acme/api", decisions, acme["org"].tenant_id)
    rows = {(r.action, r.target): r.payload for r in db.query(AuditLog).filter(AuditLog.action.like("dependabot_triage.%")).all()}
    assert set(rows) == {("dependabot_triage.approved", "acme/api#4"), ("dependabot_triage.skipped", "acme/api")}
    summary = rows[("dependabot_triage.skipped", "acme/api")]
    summary = json.loads(summary) if isinstance(summary, str) else summary
    assert summary == {"count": 3, "reasons": {"draft PR": 2, dependabot_triage.NOT_DEPENDABOT_REASON: 1}}


@pytest.mark.parametrize("extra", [
    {"login": "mallory"},
    {"verified": False},
    {"committer": "mallory"},  # signed with their own key, naming dependabot[bot] as author
])
@pytest.mark.parametrize("dry_run", [False, True])
def test_a_commit_that_is_not_dependabots_blocks_the_pr(extra, dry_run):
    pr = _pr(sha="tip")
    pr["commits"] = [_commit(pr["body"], sha="first"), _commit("sneaky", sha="tip", **extra)]
    client, decisions = _run([pr], mode="approve_and_merge", dry_run=dry_run)
    assert decisions[0].action == "skipped" and "Dependabot commits" in decisions[0].reason
    assert not [c for c in client.calls if c[0] in ("POST", "PUT")]


@pytest.mark.parametrize("commits", [[], [_commit("Bumps foo from 1.2.3 to 1.2.4.", sha="older")]])
def test_an_empty_or_stale_commit_list_blocks_the_pr(commits):
    pr = _pr()
    pr["commits"] = commits
    client, decisions = _run([pr])
    assert decisions[0].action == "skipped"
    assert not [c for c in client.calls if c[0] == "POST"]


def test_a_rewritten_body_does_not_turn_a_major_bump_into_a_patch():
    pr = _pr(body="Bumps foo from 1.2.3 to 1.2.4.")
    pr["commits"] = [_commit("Bumps foo from 1.2.3 to 2.0.0.")]
    _c, decisions = _run([pr])
    assert decisions[0].reason == "not a patch-level bump"


def test_checks_that_were_all_skipped_are_not_green():
    skipped = {"check_runs": [{"status": "completed", "conclusion": "skipped"}], "total_count": 1}
    _c, decisions = _run([_pr()], check_runs=skipped, status={"state": "pending", "statuses": []})
    assert decisions[0].reason == "checks are not all green"


def _message(name="foo", old="1.2.0", new="1.3.0", kind="direct:development", level="minor"):
    return (
        f"Bumps {name} from {old} to {new}.\n\n---\nupdated-dependencies:\n- dependency-name: {name}\n"
        f"  dependency-type: {kind}\n  update-type: version-update:semver-{level}\n...\n"
    )


def _decide(body, **policy):
    client = _FakeClient(prs=[_pr(body=body)])
    (decision,) = triage(
        client, "acme", "api", enabled=True, mode="approve_only", dry_run=True, policy=Policy(**policy)
    )
    return decision.action, decision.reason


def test_minor_dev_dependency_bumps_need_the_option_and_a_readable_direct_development_entry():
    assert _decide(_message()) == ("skipped", "not a patch-level bump")  # off by default
    assert _decide(_message(), allow_dev_minor=True) == ("would_approve", "")
    for body in (
        _message(kind="direct:production"),
        _message(kind="indirect"),
        _message(level="major", new="2.0.0"),
        _message(old="0.2.0", new="0.3.0"),
        _message(new="2.0.0"),  # the line says major even though the block claims minor
        "Bumps foo from 1.2.0 to 1.3.0.",  # nothing says what kind of dependency it is
        _message().replace("version-update:semver-minor", "[unclosed"),
        _message().replace("- dependency-name: foo", "- name: foo"),  # an entry without a package name
        _message().replace("Bumps foo from 1.2.0 to 1.3.0.", "Updates the lockfile."),  # no version line
        _message() + "\nUpdates `bar` from abc to def.",  # an update line that cannot be read
    ):
        assert _decide(body, allow_dev_minor=True)[0] == "skipped", body


def test_a_blocked_package_is_skipped_and_an_unknown_package_list_fails_closed():
    patch_bump = _message(name="Left-Pad", new="1.2.1", level="patch")
    assert _decide(patch_bump, blocked_packages=("left-*",)) == ("skipped", "blocked package: left-pad")
    assert _decide(patch_bump, blocked_packages=("other",)) == ("would_approve", "")
    assert _decide("Bumps foo from 1.2.3 to 1.2.4.", blocked_packages=("other",)) == (
        "skipped",
        "could not determine which packages are updated",
    )


def test_the_policy_is_saved_and_kept_when_a_save_omits_it(db, acme):
    client = _client(db, acme["admin"].id)
    url = "/orgs/acme/repos/acme/api/automation/dependabot-triage"
    saved = client.put(url, json={"enabled": True, "blocked_packages": ["Foo", "@scope/*"], "allow_dev_minor": True})
    assert saved.status_code == 200
    assert client.put(url, json={"enabled": False}).status_code == 200
    got = client.get(url).json()
    assert (got["blocked_packages"], got["allow_dev_minor"]) == (["@scope/*", "foo"], True)
    assert client.put(url, json={"enabled": True, "blocked_packages": ["a b"]}).status_code == 422


@pytest.mark.parametrize(
    ("name", "blocked"),
    [("uvicorn[standard]", "uvicorn"), ("typing-extensions", "typing_extensions"), ("ruamel-yaml", "ruamel.yaml")],
)
def test_a_block_matches_the_ways_a_package_name_is_written(name, blocked):
    body = _message(name=name, new="1.2.1", level="patch")
    assert _decide(body, blocked_packages=(blocked,))[0] == "skipped"


def test_every_commit_needs_its_own_block_and_a_downgrade_is_not_a_minor_bump():
    second = _commit("Bumps react from 18.1.0 to 18.2.0.", sha="headsha")
    pr = {**_pr(), "commits": [_commit(_message(), sha="first"), second]}
    client = _FakeClient(prs=[pr])
    for policy in (Policy(allow_dev_minor=True), Policy(blocked_packages=("zzz",))):
        (decision,) = triage(client, "acme", "api", enabled=True, mode="approve_only", dry_run=True, policy=policy)
        assert decision.action == "skipped"
    assert _decide(_message(old="1.5.0", new="1.3.0"), allow_dev_minor=True)[0] == "skipped"


def test_an_update_line_with_no_starting_version_is_not_taken_for_a_patch():
    body = "Bumps foo from 1.2.3 to 1.2.4.\n\nUpdates `setuptools` to 84.2.1"
    assert _decide(body) == ("skipped", "not a patch-level bump")


def test_every_entry_needs_its_own_version_line_and_the_metadata_outranks_it():
    unlisted = _message().replace("...\n", "- dependency-name: bar\n  dependency-type: direct:development\n"
                                  "  update-type: version-update:semver-minor\n...\n")
    assert _decide(unlisted, allow_dev_minor=True)[0] == "skipped"
    both = _message(new="1.2.1") + "\nUpdates `foo` from 1.2.0 to 1.2.1, and `foo-extra` from 1.0.0 to 2.0.0."
    assert _decide(both, allow_dev_minor=True)[0] == "skipped"
    assert _decide(_message(new="1.2.1", level="minor", kind="direct:production")) == ("skipped", "not a patch-level bump")



def test_a_minor_line_must_name_only_minor_development_dependencies():
    """A production package's patch trailer must not ride in on a minor text line."""
    assert _decide(_message(level="patch", kind="direct:production"), allow_dev_minor=True)[0] == "skipped"
    assert _decide(_message(level="patch"), allow_dev_minor=True)[0] == "skipped"
    unnamed = _message() + "\nUpdates `other` from 2.0.0 to 2.1.0."
    assert _decide(unnamed, allow_dev_minor=True)[0] == "skipped"


def test_a_package_is_not_named_by_a_line_about_a_dotted_one_that_starts_with_it():
    block = "- dependency-name: foo\n  dependency-type: direct:production\n  update-type: version-update:semver-patch\n"
    group = _message(name="foo.bar").replace("...\n", block + "...\n")
    assert _decide(group, allow_dev_minor=True)[0] == "skipped"  # `foo` has no line of its own
    with_line = group + "\nUpdates `foo` from 1.2.0 to 1.2.1."
    assert _decide(with_line, allow_dev_minor=True)[0] == "would_approve"
# --- token lifetime for a long sweep (#2516) -------------------------------


def test_the_sweep_mints_its_token_with_the_job_margin(db, acme):
    calls: list[dict] = []

    def fake_resolve(_db, **kwargs):
        calls.append(kwargs)
        return "ghp_minted"

    client = _client(db, acme["admin"].id)
    with patch("src.routers.dependabot_triage.resolve_org_token", side_effect=fake_resolve), patch(
        "src.routers.dependabot_triage.GitHubClient"
    ) as mock:
        _wire(mock, prs=[_pr()])
        assert client.post(
            "/orgs/acme/dependabot-triage", json={"token": "ghp_admin", "repos": ["acme/api"]}
        ).status_code == 200

    assert calls and all(c["for_job"] is True for c in calls)


def test_an_async_triage_that_finds_no_token_fails_the_job_with_400(db, acme):
    from fastapi.responses import JSONResponse

    from src.services.token_resolution import NoGitHubTokenAvailable

    captured: dict = {}

    def fake_submit(_db, _job_type, *, tenant_id, user_id, actor, work):
        captured["work"] = work
        return 7

    client = _client(db, acme["admin"].id)
    with patch(
        "src.routers.dependabot_triage.resolve_org_token", side_effect=NoGitHubTokenAvailable("no token")
    ), patch(
        "src.routers.dependabot_triage.api_job_runner.submit", side_effect=fake_submit
    ), patch(
        "src.routers.dependabot_triage.api_job_runner.accepted",
        return_value=JSONResponse(status_code=202, content={"job_id": 7}),
    ):
        resp = client.post(
            "/orgs/acme/dependabot-triage?async=1",
            json={"token": "ghp_x", "repos": ["acme/api"]},
        )
        assert resp.status_code == 202
        with pytest.raises(HTTPException) as raised:
            captured["work"](db)
    assert raised.value.status_code == 400
