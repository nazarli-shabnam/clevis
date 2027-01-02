"""Tests for the Automation router."""

import json
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.core.auth import UserOut, require_auth
from src.core.db import User, get_db
from src.core.db import AuditLog
from src.repositories import installation_repo, org_membership_repo, org_repo
from src.routers.automation import router as automation_router

_USER = UserOut(id=1, email="u@example.com", name=None, is_workspace_admin=False)


@pytest.fixture()
def automation_client(db):
    app = FastAPI()
    app.include_router(automation_router)
    app.dependency_overrides[require_auth] = lambda: _USER
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def test_personal_list_workflows_no_token_returns_400(automation_client):
    resp = automation_client.get("/me/repos/acme/demo/workflows")
    assert resp.status_code == 400


def test_personal_list_workflows_ok(automation_client):
    with patch("src.routers.automation.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = [
            {"total_count": 1, "workflows": [{"id": 1, "name": "CI", "path": ".github/workflows/ci.yml", "state": "active"}]},
            {"workflow_runs": [{"workflow_id": 1, "status": "completed", "conclusion": "success", "created_at": "2026-01-01T00:00:00Z"}]},
        ]
        resp = automation_client.get(
            "/me/repos/acme/demo/workflows", headers={"X-GitHub-Token": "ghp_testtoken123456789012345678901234"}
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["workflows"][0]["name"] == "CI"
    assert body["workflows"][0]["last_run_status"] == "completed"


def test_personal_list_workflows_overlay_failure_degrades_gracefully(automation_client):
    error = httpx.HTTPStatusError(
        "boom", request=httpx.Request("GET", "https://api.github.com/x"),
        response=httpx.Response(403, request=httpx.Request("GET", "https://api.github.com/x")),
    )
    with patch("src.routers.automation.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = [
            {"total_count": 1, "workflows": [{"id": 1, "name": "CI", "path": ".github/workflows/ci.yml", "state": "active"}]},
            error,
        ]
        resp = automation_client.get(
            "/me/repos/acme/demo/workflows", headers={"X-GitHub-Token": "ghp_testtoken123456789012345678901234"}
        )
    assert resp.status_code == 200
    assert resp.json()["workflows"][0]["last_run_status"] is None


def test_personal_list_runs_computes_duration(automation_client):
    with patch("src.routers.automation.GitHubClient") as mock_client:
        mock_client.return_value.request.return_value = {
            "workflow_runs": [
                {
                    "id": 10,
                    "name": "CI",
                    "status": "completed",
                    "conclusion": "success",
                    "head_branch": "main",
                    "created_at": "2026-01-01T00:00:00Z",
                    "run_started_at": "2026-01-01T00:00:00Z",
                    "updated_at": "2026-01-01T00:02:00Z",
                }
            ]
        }
        resp = automation_client.get(
            "/me/repos/acme/demo/actions/runs", headers={"X-GitHub-Token": "ghp_testtoken123456789012345678901234"}
        )
    assert resp.status_code == 200
    assert resp.json()["runs"][0]["duration_ms"] == 120_000


def test_personal_list_runs_includes_the_runs_github_url(automation_client):
    url = "https://github.com/acme/demo/actions/runs/10"
    with patch("src.routers.automation.GitHubClient") as mock_client:
        mock_client.return_value.request.return_value = {
            "workflow_runs": [
                {"id": 10, "name": "CI", "status": "queued", "head_branch": "main",
                 "created_at": "2026-01-01T00:00:00Z", "html_url": url},
                {"id": 11, "name": "Old", "status": "queued", "head_branch": "main", "created_at": "2026-01-01T00:00:00Z"},
            ]
        }
        resp = automation_client.get(
            "/me/repos/acme/demo/actions/runs", headers={"X-GitHub-Token": "ghp_testtoken123456789012345678901234"}
        )
    assert resp.status_code == 200
    assert [r["html_url"] for r in resp.json()["runs"]] == [url, None]


def test_personal_list_workflows_github_error_propagates(automation_client):
    error = httpx.HTTPStatusError(
        "boom", request=httpx.Request("GET", "https://api.github.com/x"),
        response=httpx.Response(404, request=httpx.Request("GET", "https://api.github.com/x")),
    )
    with patch("src.routers.automation.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = error
        resp = automation_client.get(
            "/me/repos/acme/demo/workflows", headers={"X-GitHub-Token": "ghp_testtoken123456789012345678901234"}
        )
    assert resp.status_code == 400


def test_personal_list_runs_github_error_propagates(automation_client):
    error = httpx.HTTPStatusError(
        "boom", request=httpx.Request("GET", "https://api.github.com/x"),
        response=httpx.Response(503, request=httpx.Request("GET", "https://api.github.com/x")),
    )
    with patch("src.routers.automation.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = error
        resp = automation_client.get(
            "/me/repos/acme/demo/actions/runs", headers={"X-GitHub-Token": "ghp_testtoken123456789012345678901234"}
        )
    assert resp.status_code == 400


_TOKEN_HEADER = {"X-GitHub-Token": "ghp_testtoken123456789012345678901234"}


def _yaml_blob(text: str) -> dict:
    import base64

    return {"content": base64.b64encode(text.encode()).decode(), "encoding": "base64"}


def _inputs(automation_client, *, workflow: dict, blob):
    with patch("src.routers.automation.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = [workflow, blob]
        return automation_client.get(
            "/me/repos/acme/demo/workflows/7/inputs?ref=main", headers=_TOKEN_HEADER
        )


def test_workflow_inputs_reads_a_required_choice_and_a_boolean_default(automation_client):
    doc = """
on:
  workflow_dispatch:
    inputs:
      environment:
        description: Where to deploy
        type: choice
        required: true
        options: [staging, production]
      dry_run:
        type: boolean
        default: false
"""
    resp = _inputs(automation_client, workflow={"id": 7, "path": ".github/workflows/deploy.yml"}, blob=_yaml_blob(doc))

    assert resp.status_code == 200
    body = resp.json()
    assert body["note"] is None and body["workflow_id"] == 7 and body["ref"] == "main"
    assert body["inputs"][0] == {
        "name": "environment",
        "description": "Where to deploy",
        "type": "choice",
        "required": True,
        "default": None,
        "options": ["staging", "production"],
    }
    # A dispatch sends strings, so the boolean default is the string GitHub will receive.
    assert body["inputs"][1]["type"] == "boolean" and body["inputs"][1]["default"] == "false"
    assert body["inputs"][1]["required"] is False


def test_workflow_inputs_empty_when_the_workflow_only_declares_dispatch(automation_client):
    resp = _inputs(automation_client, workflow={"id": 7, "path": ".github/workflows/ci.yml"}, blob=_yaml_blob("on: [push, workflow_dispatch]\n"))

    assert resp.status_code == 200
    assert resp.json()["inputs"] == [] and resp.json()["note"] is None


def test_workflow_inputs_note_a_file_that_is_not_readable(automation_client):
    resp = _inputs(
        automation_client,
        workflow={"id": 7, "path": ".github/workflows/broken.yml"},
        blob=_yaml_blob("on: [\n"),  # not valid YAML
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["inputs"] == [] and "could not be read" in body["note"]


def test_workflow_inputs_note_a_missing_file_at_this_ref(automation_client):
    missing = httpx.HTTPStatusError(
        "404",
        request=httpx.Request("GET", "https://api.github.com/x"),
        response=httpx.Response(404, request=httpx.Request("GET", "https://api.github.com/x")),
    )
    resp = _inputs(automation_client, workflow={"id": 7, "path": ".github/workflows/new.yml"}, blob=missing)

    assert resp.status_code == 200
    body = resp.json()
    assert body["inputs"] == [] and "at this ref" in body["note"]


def test_workflow_inputs_note_a_workflow_without_dispatch(automation_client):
    resp = _inputs(
        automation_client,
        workflow={"id": 7, "path": ".github/workflows/ci.yml"},
        blob=_yaml_blob("on:\n  push:\n"),
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["inputs"] == [] and "no workflow_dispatch trigger" in body["note"]


def test_workflow_inputs_note_a_contents_answer_that_is_a_directory(automation_client):
    resp = _inputs(automation_client, workflow={"id": 7, "path": ".github/workflows/ci.yml"}, blob=[])

    assert resp.status_code == 200
    body = resp.json()
    assert body["inputs"] == [] and "could not be read" in body["note"]


def test_workflow_inputs_note_a_file_whose_bytes_were_not_returned(automation_client):
    resp = _inputs(
        automation_client,
        workflow={"id": 7, "path": ".github/workflows/ci.yml"},
        blob={"encoding": "none", "content": ""},
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["inputs"] == [] and "could not be read" in body["note"]


def test_workflow_inputs_note_a_file_that_is_not_a_mapping(automation_client):
    resp = _inputs(
        automation_client,
        workflow={"id": 7, "path": ".github/workflows/ci.yml"},
        blob=_yaml_blob("- not a mapping\n"),
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["inputs"] == [] and "could not be read" in body["note"]


def test_workflow_inputs_note_a_workflow_without_a_path(automation_client):
    resp = _inputs(automation_client, workflow={"id": 7}, blob=_yaml_blob("on: [push]\n"))

    assert resp.status_code == 200
    body = resp.json()
    assert body["inputs"] == [] and "did not say where" in body["note"]


def test_workflow_inputs_400_when_the_workflow_lookup_fails(automation_client):
    error = httpx.HTTPStatusError(
        "boom", request=httpx.Request("GET", "https://api.github.com/x"),
        response=httpx.Response(500, request=httpx.Request("GET", "https://api.github.com/x")),
    )
    with patch("src.routers.automation.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = error
        resp = automation_client.get(
            "/me/repos/acme/demo/workflows/7/inputs?ref=main", headers=_TOKEN_HEADER
        )

    assert resp.status_code == 400


def test_workflow_inputs_503_when_the_file_call_is_unreachable(automation_client):
    with patch("src.routers.automation.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = [
            {"id": 7, "path": ".github/workflows/ci.yml"},
            httpx.RequestError("boom"),
        ]
        resp = automation_client.get(
            "/me/repos/acme/demo/workflows/7/inputs?ref=main", headers=_TOKEN_HEADER
        )

    assert resp.status_code == 503


def test_workflow_inputs_without_a_token_returns_400(automation_client):
    resp = automation_client.get("/me/repos/acme/demo/workflows/7/inputs?ref=main")

    assert resp.status_code == 400


def test_workflow_inputs_empty_when_dispatch_is_the_bare_mapping_key(automation_client):
    # A bare `workflow_dispatch:` trigger with no inputs is dispatchable; it must not get the "no trigger" note.
    resp = _inputs(
        automation_client,
        workflow={"id": 7, "path": ".github/workflows/ci.yml"},
        blob=_yaml_blob("on:\n  workflow_dispatch:\n"),
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["inputs"] == [] and body["note"] is None


def test_workflow_inputs_keep_github_scalar_words_as_strings(automation_client):
    # GitHub reads only true/false as booleans; `on` and `off` stay strings, as choice options and defaults.
    doc = """
on:
  workflow_dispatch:
    inputs:
      mode:
        type: choice
        default: on
        options: [on, off]
      verbose:
        type: boolean
        default: true
"""
    body = _inputs(automation_client, workflow={"id": 7, "path": ".github/workflows/deploy.yml"}, blob=_yaml_blob(doc)).json()

    fields = {f["name"]: f for f in body["inputs"]}
    assert fields["mode"]["default"] == "on" and fields["mode"]["options"] == ["on", "off"]
    assert fields["verbose"]["default"] == "true"


def test_workflow_inputs_survive_malformed_options(automation_client):
    # `options: 5` is not a list: the field just offers no choices instead of failing the endpoint.
    doc = """
on:
  workflow_dispatch:
    inputs:
      mode:
        type: choice
        options: 5
"""
    resp = _inputs(automation_client, workflow={"id": 7, "path": ".github/workflows/deploy.yml"}, blob=_yaml_blob(doc))

    assert resp.status_code == 200
    body = resp.json()
    assert body["note"] is None
    assert body["inputs"][0]["name"] == "mode" and body["inputs"][0]["options"] == []


def test_personal_list_runs_no_duration_when_not_completed_or_missing_timestamps(automation_client):
    with patch("src.routers.automation.GitHubClient") as mock_client:
        mock_client.return_value.request.return_value = {
            "workflow_runs": [
                {
                    "id": 11,
                    "name": "CI",
                    "status": "in_progress",
                    "conclusion": None,
                    "head_branch": "main",
                    "created_at": "2026-01-01T00:00:00Z",
                    "run_started_at": "2026-01-01T00:00:00Z",
                    "updated_at": "2026-01-01T00:02:00Z",
                },
                {
                    "id": 12,
                    "name": "CI",
                    "status": "completed",
                    "conclusion": "success",
                    "head_branch": "main",
                    "created_at": "2026-01-01T00:00:00Z",
                    "run_started_at": "not-a-real-timestamp",
                    "updated_at": "2026-01-01T00:02:00Z",
                },
            ]
        }
        resp = automation_client.get(
            "/me/repos/acme/demo/actions/runs", headers={"X-GitHub-Token": "ghp_testtoken123456789012345678901234"}
        )
    assert resp.status_code == 200
    runs = resp.json()["runs"]
    assert runs[0]["duration_ms"] is None
    assert runs[1]["duration_ms"] is None


def test_personal_list_runs_no_token_returns_400(automation_client):
    resp = automation_client.get("/me/repos/acme/demo/actions/runs")
    assert resp.status_code == 400


def test_personal_list_runs_rejects_out_of_range_per_page(automation_client):
    # per_page is bounded so bad values 422 at the boundary instead of an opaque GitHub 400.
    resp = automation_client.get(
        "/me/repos/acme/demo/actions/runs",
        params={"per_page": 1000},
        headers={"X-GitHub-Token": "ghp_testtoken123456789012345678901234"},
    )
    assert resp.status_code == 422

    resp = automation_client.get(
        "/me/repos/acme/demo/actions/runs",
        params={"per_page": 0},
        headers={"X-GitHub-Token": "ghp_testtoken123456789012345678901234"},
    )
    assert resp.status_code == 422


def test_personal_dispatch_rejects_oversized_ref(automation_client):
    # ref/inputs are length-capped so callers can't bloat the jobs/audit_logs payload columns.
    resp = automation_client.post(
        "/me/repos/acme/demo/workflows/1/dispatch",
        json={"token": "ghp_testtoken123456789012345678901234", "ref": "x" * 300},
    )
    assert resp.status_code == 422


def test_personal_dispatch_rejects_too_many_inputs(automation_client):
    resp = automation_client.post(
        "/me/repos/acme/demo/workflows/1/dispatch",
        json={
            "token": "ghp_testtoken123456789012345678901234",
            "ref": "main",
            "inputs": {f"key{i}": "v" for i in range(11)},
        },
    )
    assert resp.status_code == 422


def test_personal_dispatch_writes_audit_log_before_github_call(automation_client, db):
    db.add(User(id=_USER.id, email=_USER.email, name=None, password_hash=None, is_workspace_admin=False))
    db.commit()
    with patch("src.routers.automation.GitHubClient") as mock_client:
        mock_client.return_value.request.return_value = {}
        resp = automation_client.post(
            "/me/repos/acme/demo/workflows/1/dispatch",
            json={"token": "ghp_testtoken123456789012345678901234", "ref": "main"},
        )
    assert resp.status_code == 200
    assert resp.json()["dispatched"] is True
    logs = db.query(AuditLog).filter(AuditLog.action == "automation.workflow.dispatch").all()
    assert len(logs) == 1
    assert logs[0].actor == _USER.email
    assert logs[0].target == "acme/demo#1"


def test_dispatch_audits_input_names_but_not_their_values(automation_client, db):
    db.add(User(id=_USER.id, email=_USER.email, name=None, password_hash=None, is_workspace_admin=False))
    db.commit()
    with patch("src.routers.automation.GitHubClient") as mock_client:
        mock_client.return_value.request.return_value = {}
        resp = automation_client.post(
            "/me/repos/acme/demo/workflows/1/dispatch",
            json={
                "token": "ghp_testtoken123456789012345678901234",
                "ref": "main",
                "inputs": {"deploy_token": "s3cr3t-value", "env": "prod"},
            },
        )
    assert resp.status_code == 200
    # GitHub still gets the values; only the audit row drops them.
    assert mock_client.return_value.request.call_args.kwargs["json"]["inputs"] == {"deploy_token": "s3cr3t-value", "env": "prod"}
    log = db.query(AuditLog).filter(AuditLog.action == "automation.workflow.dispatch").one()
    assert json.loads(log.payload) == {"ref": "main", "input_keys": ["deploy_token", "env"]}
    assert "s3cr3t-value" not in log.payload and "prod" not in log.payload


def test_personal_dispatch_no_token_returns_400_and_still_no_github_call(automation_client):
    with patch("src.routers.automation.GitHubClient") as mock_client:
        resp = automation_client.post("/me/repos/acme/demo/workflows/1/dispatch", json={"ref": "main"})
    assert resp.status_code == 400
    mock_client.return_value.request.assert_not_called()


def test_personal_dispatch_rejects_org_member_supplying_own_token(automation_client, db):
    # A plain org member supplying their own PAT must not bypass the admin-only gate.
    db.add(User(id=_USER.id, email=_USER.email, name=None, password_hash=None, is_workspace_admin=False))
    db.commit()
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org.id, _USER.id, role="member")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=org.id
    )
    with patch("src.routers.automation.GitHubClient") as mock_client:
        resp = automation_client.post(
            "/me/repos/acme/demo/workflows/1/dispatch",
            json={"token": "ghp_testtoken123456789012345678901234", "ref": "main"},
        )
    assert resp.status_code == 403
    mock_client.return_value.request.assert_not_called()


def test_personal_dispatch_github_error_still_leaves_audit_log(automation_client, db):
    db.add(User(id=_USER.id, email=_USER.email, name=None, password_hash=None, is_workspace_admin=False))
    db.commit()
    error = httpx.HTTPStatusError(
        "boom", request=httpx.Request("POST", "https://api.github.com/x"),
        response=httpx.Response(422, request=httpx.Request("POST", "https://api.github.com/x")),
    )
    with patch("src.routers.automation.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = error
        resp = automation_client.post(
            "/me/repos/acme/demo/workflows/1/dispatch",
            json={"token": "ghp_testtoken123456789012345678901234", "ref": "main"},
        )
    assert resp.status_code == 400
    logs = db.query(AuditLog).filter(AuditLog.action == "automation.workflow.dispatch").all()
    assert len(logs) == 1


# ── org-scoped ────────────────────────────────────────────────────────────────

@pytest.fixture()
def acme_org(db):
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


def _org_client(db, user_id, email="u@example.com"):
    app = FastAPI()
    app.include_router(automation_router)
    app.dependency_overrides[require_auth] = lambda: UserOut(id=user_id, email=email, name=None, is_workspace_admin=False)
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def test_org_list_workflows_member_ok(db, acme_org):
    client = _org_client(db, acme_org["member"].id)
    with patch("src.routers.automation.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = [
            {"total_count": 0, "workflows": []},
            {"workflow_runs": []},
        ]
        resp = client.get(
            "/orgs/acme/repos/acme/demo/workflows", headers={"X-GitHub-Token": "ghp_testtoken123456789012345678901234"}
        )
    assert resp.status_code == 200


def test_org_dispatch_requires_admin(db, acme_org):
    client = _org_client(db, acme_org["member"].id, email=acme_org["member"].email)
    resp = client.post(
        "/orgs/acme/repos/acme/demo/workflows/1/dispatch",
        json={"token": "ghp_testtoken123456789012345678901234", "ref": "main"},
    )
    assert resp.status_code == 403


def test_org_dispatch_admin_ok(db, acme_org):
    client = _org_client(db, acme_org["admin"].id, email=acme_org["admin"].email)
    with patch("src.routers.automation.GitHubClient") as mock_client:
        mock_client.return_value.request.return_value = {}
        resp = client.post(
            "/orgs/acme/repos/acme/demo/workflows/1/dispatch",
            json={"token": "ghp_testtoken123456789012345678901234", "ref": "main"},
        )
    assert resp.status_code == 200
    logs = db.query(AuditLog).filter(AuditLog.action == "automation.workflow.dispatch").all()
    assert logs[0].actor == acme_org["admin"].email


def test_org_list_workflows_outsider_forbidden(db, acme_org):
    client = _org_client(db, 999999)
    resp = client.get(
        "/orgs/acme/repos/acme/demo/workflows", headers={"X-GitHub-Token": "ghp_testtoken123456789012345678901234"}
    )
    assert resp.status_code == 404


def test_org_dispatch_owner_mismatch_forbidden(db, acme_org):
    client = _org_client(db, acme_org["admin"].id, email=acme_org["admin"].email)
    resp = client.post(
        "/orgs/acme/repos/other-owner/demo/workflows/1/dispatch",
        json={"token": "ghp_testtoken123456789012345678901234", "ref": "main"},
    )
    assert resp.status_code == 403


def test_org_list_workflows_no_token_returns_400(db, acme_org):
    client = _org_client(db, acme_org["member"].id, email=acme_org["member"].email)
    resp = client.get("/orgs/acme/repos/acme/demo/workflows")
    assert resp.status_code == 400


def test_org_list_runs_member_ok(db, acme_org):
    client = _org_client(db, acme_org["member"].id, email=acme_org["member"].email)
    with patch("src.routers.automation.GitHubClient") as mock_client:
        mock_client.return_value.request.return_value = {"workflow_runs": []}
        resp = client.get(
            "/orgs/acme/repos/acme/demo/actions/runs", headers={"X-GitHub-Token": "ghp_testtoken123456789012345678901234"}
        )
    assert resp.status_code == 200
    assert resp.json()["runs"] == []


def test_org_list_runs_no_token_returns_400(db, acme_org):
    client = _org_client(db, acme_org["member"].id, email=acme_org["member"].email)
    resp = client.get("/orgs/acme/repos/acme/demo/actions/runs")
    assert resp.status_code == 400


def test_org_dispatch_no_token_returns_400(db, acme_org):
    client = _org_client(db, acme_org["admin"].id, email=acme_org["admin"].email)
    resp = client.post("/orgs/acme/repos/acme/demo/workflows/1/dispatch", json={"ref": "main"})
    assert resp.status_code == 400


# ── bulk dispatch-all ─────────────────────────────────────────────────────────

_WORKFLOWS_3 = {
    "workflows": [
        {"id": 1, "name": "CI", "path": ".github/workflows/ci.yml", "state": "active"},
        {"id": 2, "name": "Release", "path": ".github/workflows/release.yml", "state": "active"},
        {"id": 3, "name": "Old", "path": ".github/workflows/old.yml", "state": "disabled_manually"},
    ]
}


def _no_trigger_422():
    return httpx.HTTPStatusError(
        "boom",
        request=httpx.Request("POST", "https://api.github.com/x"),
        response=httpx.Response(422, json={"message": "Workflow does not have 'workflow_dispatch' trigger."}),
    )


def test_personal_dispatch_all_mixed_results(automation_client, db):
    db.add(User(id=_USER.id, email=_USER.email, name=None, password_hash=None, is_workspace_admin=False))
    db.commit()
    with patch("src.routers.automation.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = [
            _WORKFLOWS_3,      # GET workflows
            _file("on: workflow_dispatch"),
            {},               # workflow 1 dispatched
            _file("on: [workflow_dispatch]"),
            _no_trigger_422(),  # workflow 2 skipped
        ]
        resp = automation_client.post(
            "/me/repos/acme/demo/workflows/dispatch-all",
            json={"token": "ghp_testtoken123456789012345678901234", "ref": "main"},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert (body["dispatched_count"], body["skipped_count"], body["failed_count"]) == (1, 1, 0)
    # Only the two *active* workflows are attempted -> two audit rows.
    logs = db.query(AuditLog).filter(AuditLog.action == "automation.workflow.dispatch").all()
    assert {log.target for log in logs} == {"acme/demo#1", "acme/demo#2"}


def _file(text):
    import base64

    return {"content": base64.b64encode(text.encode()).decode(), "sha": "x"}


def test_personal_dispatch_all_dry_run_dispatches_nothing_and_audits_once(automation_client, db):
    db.add(User(id=_USER.id, email=_USER.email, name=None, password_hash=None, is_workspace_admin=False))
    db.commit()
    with patch("src.routers.automation.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = [
            _WORKFLOWS_3,
            _file("name: CI\non:\n  push:\n  workflow_dispatch:\n"),  # would run
            _file("name: Release\non: [push]\n"),  # no workflow_dispatch trigger
        ]
        resp = automation_client.post(
            "/me/repos/acme/demo/workflows/dispatch-all",
            json={"token": "ghp_testtoken123456789012345678901234", "ref": "main", "dry_run": True},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["dry_run"] is True
    assert [(r["workflow_id"], r["status"]) for r in body["results"]] == [(1, "would_dispatch"), (2, "skipped")]
    assert (body["would_dispatch_count"], body["dispatched_count"], body["skipped_count"]) == (1, 0, 1)
    methods = [c.args[0] for c in mock_client.return_value.request.call_args_list]
    assert "POST" not in methods
    assert db.query(AuditLog).filter(AuditLog.action == "automation.workflow.dispatch").count() == 0
    dry = db.query(AuditLog).filter(AuditLog.action == "automation.workflow.dispatch_dryrun").all()
    assert [d.target for d in dry] == ["acme/demo"]


def test_personal_dispatch_all_reports_failure_row(automation_client, db):
    db.add(User(id=_USER.id, email=_USER.email, name=None, password_hash=None, is_workspace_admin=False))
    db.commit()
    forbidden = httpx.HTTPStatusError(
        "boom",
        request=httpx.Request("POST", "https://api.github.com/x"),
        response=httpx.Response(403, json={"message": "Resource not accessible by integration"}),
    )
    with patch("src.routers.automation.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = [
            {"workflows": [{"id": 1, "name": "CI", "path": "p", "state": "active"}]},
            _file("on: workflow_dispatch"),
            forbidden,
        ]
        resp = automation_client.post(
            "/me/repos/acme/demo/workflows/dispatch-all",
            json={"token": "ghp_testtoken123456789012345678901234", "ref": "main"},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["failed_count"] == 1
    assert body["results"][0]["message"] == "Resource not accessible by integration"


def test_personal_dispatch_all_no_token_returns_400(automation_client):
    with patch("src.routers.automation.GitHubClient") as mock_client:
        resp = automation_client.post("/me/repos/acme/demo/workflows/dispatch-all", json={"ref": "main"})
    assert resp.status_code == 400
    mock_client.return_value.request.assert_not_called()


def test_personal_dispatch_all_over_cap_returns_422(automation_client, db):
    db.add(User(id=_USER.id, email=_USER.email, name=None, password_hash=None, is_workspace_admin=False))
    db.commit()
    many = {"workflows": [{"id": i, "name": f"w{i}", "path": "p", "state": "active"} for i in range(41)]}
    with patch("src.routers.automation.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = [many]
        resp = automation_client.post(
            "/me/repos/acme/demo/workflows/dispatch-all",
            json={"token": "ghp_testtoken123456789012345678901234", "ref": "main"},
        )
    assert resp.status_code == 422


def test_org_dispatch_all_requires_admin(db, acme_org):
    client = _org_client(db, acme_org["member"].id, email=acme_org["member"].email)
    resp = client.post(
        "/orgs/acme/repos/acme/demo/workflows/dispatch-all",
        json={"token": "ghp_testtoken123456789012345678901234", "ref": "main"},
    )
    assert resp.status_code == 403


def test_org_dispatch_all_admin_ok(db, acme_org):
    client = _org_client(db, acme_org["admin"].id, email=acme_org["admin"].email)
    with patch("src.routers.automation.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = [
            {"workflows": [{"id": 7, "name": "CI", "path": "p", "state": "active"}]},
            _file("on: workflow_dispatch"),
            {},
        ]
        resp = client.post(
            "/orgs/acme/repos/acme/demo/workflows/dispatch-all",
            json={"token": "ghp_testtoken123456789012345678901234", "ref": "main"},
        )
    assert resp.status_code == 200
    assert resp.json()["dispatched_count"] == 1
    logs = db.query(AuditLog).filter(AuditLog.action == "automation.workflow.dispatch").all()
    assert logs[0].target == "acme/demo#7"


def test_org_dispatch_all_owner_mismatch_forbidden(db, acme_org):
    client = _org_client(db, acme_org["admin"].id, email=acme_org["admin"].email)
    resp = client.post(
        "/orgs/acme/repos/other-owner/demo/workflows/dispatch-all",
        json={"token": "ghp_testtoken123456789012345678901234", "ref": "main"},
    )
    assert resp.status_code == 403


def test_personal_dispatch_all_workflow_list_error_returns_400(automation_client, db):
    db.add(User(id=_USER.id, email=_USER.email, name=None, password_hash=None, is_workspace_admin=False))
    db.commit()
    list_error = httpx.HTTPStatusError(
        "boom",
        request=httpx.Request("GET", "https://api.github.com/x"),
        response=httpx.Response(404, request=httpx.Request("GET", "https://api.github.com/x")),
    )
    with patch("src.routers.automation.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = list_error
        resp = automation_client.post(
            "/me/repos/acme/demo/workflows/dispatch-all",
            json={"token": "ghp_testtoken123456789012345678901234", "ref": "main"},
        )
    assert resp.status_code == 400


def test_personal_dispatch_all_non_json_error_body_and_connectivity_failure(automation_client, db):
    db.add(User(id=_USER.id, email=_USER.email, name=None, password_hash=None, is_workspace_admin=False))
    db.commit()
    html_500 = httpx.HTTPStatusError(
        "boom",
        request=httpx.Request("POST", "https://api.github.com/x"),
        response=httpx.Response(500, text="<html>nope</html>"),
    )
    with patch("src.routers.automation.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = [
            {"workflows": [
                {"id": 1, "name": "CI", "path": "p", "state": "active"},
                {"id": 2, "name": "Release", "path": "p", "state": "active"},
            ]},
            _file("on: workflow_dispatch"),
            html_500,                              # workflow 1 -> failed, no JSON message
            _file("on: workflow_dispatch"),
            httpx.RequestError("connection reset"),  # workflow 2 -> failed, unreachable
        ]
        resp = automation_client.post(
            "/me/repos/acme/demo/workflows/dispatch-all",
            json={"token": "ghp_testtoken123456789012345678901234", "ref": "main"},
        )
    assert resp.status_code == 200
    results = {r["name"]: r["message"] for r in resp.json()["results"]}
    assert results["CI"] == "GitHub API error: 500"
    assert results["Release"] == "GitHub API unreachable"


def test_personal_dispatch_all_paginates_past_first_page(automation_client, db):
    db.add(User(id=_USER.id, email=_USER.email, name=None, password_hash=None, is_workspace_admin=False))
    db.commit()
    page1 = {"workflows": [
        {"id": i, "name": f"w{i}", "path": "p", "state": "disabled_manually"} for i in range(100)
    ]}
    page2 = {"workflows": [
        {"id": 100, "name": "CI", "path": "p", "state": "active"},
        {"id": 101, "name": "Release", "path": "p", "state": "active"},
    ]}
    with patch("src.routers.automation.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = [
            page1, page2, _file("on: workflow_dispatch"), {}, _file("on: workflow_dispatch"), {},
        ]
        resp = automation_client.post(
            "/me/repos/acme/demo/workflows/dispatch-all",
            json={"token": "ghp_testtoken123456789012345678901234", "ref": "main"},
        )
    assert resp.status_code == 200
    assert resp.json()["dispatched_count"] == 2
    logs = db.query(AuditLog).filter(AuditLog.action == "automation.workflow.dispatch").all()
    assert {log.target for log in logs} == {"acme/demo#100", "acme/demo#101"}


def test_personal_dispatch_all_paginates_beyond_ten_pages(automation_client, db):
    # 11 pages of 100 inactive workflows, then a final short page holding the only
    # two active ones -- the loop must not stop early at an arbitrary page cap.
    db.add(User(id=_USER.id, email=_USER.email, name=None, password_hash=None, is_workspace_admin=False))
    db.commit()
    full_page = {
        "total_count": 1102,
        "workflows": [{"id": i, "name": f"w{i}", "path": "p", "state": "disabled_manually"} for i in range(100)],
    }
    last_page = {
        "total_count": 1102,
        "workflows": [
            {"id": 1100, "name": "CI", "path": "p", "state": "active"},
            {"id": 1101, "name": "Release", "path": "p", "state": "active"},
        ],
    }
    with patch("src.routers.automation.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = [full_page] * 11 + [
            last_page, _file("on: workflow_dispatch"), {}, _file("on: workflow_dispatch"), {},
        ]
        resp = automation_client.post(
            "/me/repos/acme/demo/workflows/dispatch-all",
            json={"token": "ghp_testtoken123456789012345678901234", "ref": "main"},
        )
    assert resp.status_code == 200
    assert resp.json()["dispatched_count"] == 2


def test_personal_dispatch_all_stops_at_total_count(automation_client, db):
    # A page that is exactly per_page long but total_count says it's the last:
    # the loop must not fetch another (non-existent) page.
    db.add(User(id=_USER.id, email=_USER.email, name=None, password_hash=None, is_workspace_admin=False))
    db.commit()
    only_page = {
        "total_count": 100,
        "workflows": [{"id": i, "name": f"w{i}", "path": "p", "state": "disabled_manually"} for i in range(100)],
    }
    with patch("src.routers.automation.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = [only_page]  # exactly one GET, no POSTs
        resp = automation_client.post(
            "/me/repos/acme/demo/workflows/dispatch-all",
            json={"token": "ghp_testtoken123456789012345678901234", "ref": "main"},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["results"] == []
    assert (body["dispatched_count"], body["skipped_count"], body["failed_count"]) == (0, 0, 0)
    assert mock_client.return_value.request.call_count == 1


def test_org_dispatch_all_no_token_returns_400(db, acme_org):
    client = _org_client(db, acme_org["admin"].id, email=acme_org["admin"].email)
    resp = client.post("/orgs/acme/repos/acme/demo/workflows/dispatch-all", json={"ref": "main"})
    assert resp.status_code == 400


def test_personal_dispatch_all_rejects_org_member(automation_client, db):
    # Same gate as single dispatch: a plain org "member" can't bulk-dispatch via the
    # personal endpoint by supplying their own PAT (resolve_owner_token min_role="admin").
    db.add(User(id=_USER.id, email=_USER.email, name=None, password_hash=None, is_workspace_admin=False))
    db.commit()
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org.id, _USER.id, role="member")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=43, org_id=org.id
    )
    with patch("src.routers.automation.GitHubClient") as mock_client:
        resp = automation_client.post(
            "/me/repos/acme/demo/workflows/dispatch-all",
            json={"token": "ghp_testtoken123456789012345678901234", "ref": "main"},
        )
    assert resp.status_code == 403
    mock_client.return_value.request.assert_not_called()


def test_bulk_dispatch_failures_are_reported_to_alert_destinations(automation_client, db):
    db.add(User(id=_USER.id, email=_USER.email, name=None, password_hash=None, is_workspace_admin=False))
    db.commit()
    forbidden = httpx.HTTPStatusError(
        "boom",
        request=httpx.Request("POST", "https://api.github.com/x"),
        response=httpx.Response(403, json={"message": "Resource not accessible by integration"}),
    )
    with (
        patch("src.routers.automation.GitHubClient") as mock_client,
        patch("src.routers.automation.notifications.notify_automation_failed") as notify,
    ):
        mock_client.return_value.request.side_effect = [
            _WORKFLOWS_3, _file("on: workflow_dispatch"), {}, _file("on: workflow_dispatch"), forbidden,
        ]
        resp = automation_client.post(
            "/me/repos/acme/demo/workflows/dispatch-all",
            json={"token": "ghp_testtoken123456789012345678901234", "ref": "main"},
        )
    assert resp.status_code == 200
    failures = notify.call_args.args[4]
    assert [f["workflow"] for f in failures] == ["Release"]


def test_a_failing_failure_alert_does_not_change_the_dispatch_response(automation_client, db):
    db.add(User(id=_USER.id, email=_USER.email, name=None, password_hash=None, is_workspace_admin=False))
    db.commit()
    forbidden = httpx.HTTPStatusError(
        "boom",
        request=httpx.Request("POST", "https://api.github.com/x"),
        response=httpx.Response(403, json={"message": "nope"}),
    )
    with (
        patch("src.routers.automation.GitHubClient") as mock_client,
        patch("src.routers.automation.notifications.notify_automation_failed", side_effect=RuntimeError("x")),
    ):
        mock_client.return_value.request.side_effect = [
            {"workflows": [{"id": 1, "name": "CI", "path": "p", "state": "active"}]}, _file("on: workflow_dispatch"), forbidden,
        ]
        resp = automation_client.post(
            "/me/repos/acme/demo/workflows/dispatch-all",
            json={"token": "ghp_testtoken123456789012345678901234", "ref": "main"},
        )
    assert resp.status_code == 200 and resp.json()["failed_count"] == 1


@pytest.mark.parametrize("dry_run", [True, False])
def test_bulk_dispatch_skips_only_required_inputs_without_defaults(db, acme_org, dry_run):
    client = _org_client(db, acme_org["admin"].id, email=acme_org["admin"].email)
    needs_inputs = _file("""
on:
  workflow_dispatch:
    inputs:
      environment: {required: true, type: string}
      region: {required: true, type: string}
      on: {required: true, type: string}
      yes: {required: true, type: string}
      off: {required: true, type: boolean, default: false}
      optional: {type: string}
""")
    has_defaults = _file("""
"on":
  workflow_dispatch:
    inputs:
      enabled: {required: true, type: boolean, default: false}
      count: {required: true, type: number, default: 0}
      note: {required: false, type: string}
""")
    with (
        patch("src.routers.automation.GitHubClient") as github,
        patch("src.routers.automation.notifications.notify_automation_failed") as alert,
    ):
        request = github.return_value.request
        request.side_effect = [_WORKFLOWS_3, needs_inputs, has_defaults, {}]
        resp = client.post(
            "/orgs/acme/repos/acme/demo/workflows/dispatch-all",
            json={"token": "ghp_testtoken123456789012345678901234", "ref": "release", "dry_run": dry_run},
        )
    assert resp.status_code == 200
    body = resp.json()
    skipped, ready = body["results"]
    assert skipped["status"] == "skipped" and skipped["message"] == "Needs inputs: environment, region, on, yes"
    assert ready["status"] == ("would_dispatch" if dry_run else "dispatched")
    assert body["failed_count"] == 0 and body["skipped_count"] == 1
    alert.assert_not_called()
    posts = [c.args[1] for c in request.call_args_list if c.args[0] == "POST"]
    assert posts == ([] if dry_run else ["/repos/acme/demo/actions/workflows/2/dispatches"])
    assert request.call_args_list[1].kwargs["params"] == {"ref": "release"}
    logs = db.query(AuditLog).filter(AuditLog.action == "automation.workflow.dispatch").all()
    assert [row.target for row in logs] == ([] if dry_run else ["acme/demo#2"])


def test_bulk_dispatch_still_attempts_actions_when_contents_read_is_denied(db, acme_org):
    client = _org_client(db, acme_org["admin"].id, email=acme_org["admin"].email)
    forbidden = httpx.HTTPStatusError(
        "no contents access",
        request=httpx.Request("GET", "https://api.github.com/x"),
        response=httpx.Response(403),
    )
    with patch("src.routers.automation.GitHubClient") as github:
        request = github.return_value.request
        request.side_effect = [_WORKFLOWS_3, forbidden, {}, _file("on: push")]
        resp = client.post(
            "/orgs/acme/repos/acme/demo/workflows/dispatch-all",
            json={"token": "ghp_testtoken123456789012345678901234", "ref": "main"},
        )
    assert resp.status_code == 200
    assert [r["status"] for r in resp.json()["results"]] == ["dispatched", "skipped"]
    assert [c.args[0] for c in request.call_args_list] == ["GET", "GET", "POST", "GET"]


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(
    "unavailable",
    [{"encoding": "none", "content": ""}, {"size": 42}, {"size": 42, "content": ""}, _file("on: ["), _file("on: !!bool foo")],
)
def test_bulk_dispatch_distinguishes_unavailable_contents_from_an_empty_file(db, acme_org, dry_run, unavailable):
    client = _org_client(db, acme_org["admin"].id, email=acme_org["admin"].email)
    empty = {"encoding": "base64", "size": 0, "content": ""}
    with patch("src.routers.automation.GitHubClient") as github:
        request = github.return_value.request
        request.side_effect = [_WORKFLOWS_3, unavailable, *([] if dry_run else [{}]), empty]
        resp = client.post(
            "/orgs/acme/repos/acme/demo/workflows/dispatch-all",
            json={"token": "ghp_testtoken123456789012345678901234", "ref": "main", "dry_run": dry_run},
        )
    assert resp.status_code == 200
    unreadable, blank = resp.json()["results"]
    if dry_run:
        assert unreadable["status"] == "failed" and unreadable["message"] == "workflow file could not be read"
    else:
        assert unreadable["status"] == "dispatched"
    assert blank["status"] == "skipped" and blank["message"] == "No workflow_dispatch trigger"
    posts = [c.args[1] for c in request.call_args_list if c.args[0] == "POST"]
    assert posts == ([] if dry_run else ["/repos/acme/demo/actions/workflows/1/dispatches"])
