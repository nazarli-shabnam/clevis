"""The repo-owner sweep and its read endpoint (#1351)."""

import base64
import itertools
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.core.auth import UserOut, require_auth
from src.core.db import RepoOwner, User, get_db, set_session_tenant
from src.repositories import installation_repo, org_membership_repo, org_repo
from src.routers.repos import router
from src.services import repo_owner_sweep

_ids = itertools.count(9500)


def _org(db, login, installed=True):
    org = org_repo.get_or_create(db, github_login=login)
    if installed:
        db.execute(text(f"SET app.tenant_id = {int(org.tenant_id)}"))
        installation_repo.create(
            db, account_login=login, account_type="Organization", auth_mode="app", installation_id=next(_ids), org_id=org.id
        )
    return org


def _file(body: str) -> dict:
    return {"type": "file", "encoding": "base64", "content": base64.b64encode(body.encode()).decode()}


def _http_error(status: int) -> httpx.HTTPStatusError:
    return httpx.HTTPStatusError("x", request=httpx.Request("GET", "https://x"), response=httpx.Response(status))


def _rows(db, org):
    db.execute(text(f"SET app.tenant_id = {int(org.tenant_id)}"))
    return {r.repo: r.owners for r in db.query(RepoOwner).filter(RepoOwner.tenant_id == org.tenant_id)}


def _sweep(db, repos, files):
    """Run the sweep with GitHub faked: `repos` is the org's repo list, `files` maps a path to its content, a status
    int (an error) or nothing (404)."""
    def request(self, method, path, **kw):
        key = path.split("/contents/", 1)[1]
        outcome = files.get(path.split("/")[3] + ":" + key)
        if outcome is None:
            raise _http_error(404)
        if isinstance(outcome, int):
            raise _http_error(outcome)
        return _file(outcome)

    with (
        patch.object(repo_owner_sweep, "resolve_org_token", return_value="tok"),
        patch.object(repo_owner_sweep, "list_owner_repos", return_value=repos),
        patch.object(repo_owner_sweep.GitHubClient, "request", request),
    ):
        repo_owner_sweep.run_repo_owner_sweep(db)


def test_sweep_records_owners_and_an_empty_list_for_a_repo_without_codeowners(db):
    org = _org(db, "owners-a")
    _sweep(db, [{"name": "api"}, {"name": "web"}], {"api:.github/CODEOWNERS": "* @owners-a/platform\n"})
    assert _rows(db, org) == {"api": ["@owners-a/platform"], "web": []}


def test_sweep_skips_archived_repos_drops_vanished_ones_and_ignores_orgs_without_the_app(db):
    org = _org(db, "owners-b")
    bare = _org(db, "owners-bare", installed=False)
    set_session_tenant(db, org.tenant_id)  # _org() above left the session on the other org's tenant
    db.add(RepoOwner(tenant_id=org.tenant_id, repo="gone", owners=["@x"]))
    db.commit()
    _sweep(db, [{"name": "live"}, {"name": "old", "archived": True}], {"live:CODEOWNERS": "* @bob\n"})
    assert _rows(db, org) == {"live": ["@bob"]}
    assert _rows(db, bare) == {}


def test_a_repo_that_could_not_be_read_is_not_recorded_so_it_is_retried(db):
    org = _org(db, "owners-c")
    _sweep(db, [{"name": "flaky"}, {"name": "fine"}], {"flaky:.github/CODEOWNERS": 500, "fine:CODEOWNERS": "* @bob\n"})
    assert _rows(db, org) == {"fine": ["@bob"]}


def test_fresh_rows_are_not_read_again_but_stale_ones_are(db):
    org = _org(db, "owners-d")
    now = datetime.now(timezone.utc)
    db.add_all([
        RepoOwner(tenant_id=org.tenant_id, repo="fresh", owners=["@old"], synced_at=now - timedelta(hours=1)),
        RepoOwner(tenant_id=org.tenant_id, repo="stale", owners=["@old"], synced_at=now - timedelta(days=3)),
    ])
    db.commit()
    files = {"fresh:CODEOWNERS": "* @new\n", "stale:CODEOWNERS": "* @new\n"}
    _sweep(db, [{"name": "fresh"}, {"name": "stale"}], files)
    assert _rows(db, org) == {"fresh": ["@old"], "stale": ["@new"]}


def test_owners_endpoint_returns_the_orgs_map_to_members_only(db):
    org = _org(db, "owners-e", installed=False)
    member = User(email="m@owners.com", name=None, password_hash=None, is_workspace_admin=False)
    outsider = User(email="o@owners.com", name=None, password_hash=None, is_workspace_admin=False)
    db.add_all([member, outsider])
    db.commit()
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=member.id, role="member")
    db.add(RepoOwner(tenant_id=org.tenant_id, repo="api", owners=["@bob"]))
    db.commit()

    def client(user):
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[require_auth] = lambda: UserOut(id=user.id, email=user.email, name=None, is_workspace_admin=False)
        app.dependency_overrides[get_db] = lambda: db
        db.execute(text(f"SET app.user_id = {user.id}"))
        return TestClient(app)

    assert client(member).get("/orgs/owners-e/repo-owners").json() == {"api": ["@bob"]}
    assert client(outsider).get("/orgs/owners-e/repo-owners").status_code == 404


def test_owned_by_me_lists_repos_naming_my_login_with_open_critical_and_high_alerts(db):
    org = _org(db, "owners-f", installed=False)
    me = User(email="me@owners.com", name=None, password_hash=None, is_workspace_admin=False, github_login="Alice")
    db.add(me)
    db.commit()
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=me.id, role="member")
    t = org.tenant_id
    db.add_all([
        RepoOwner(tenant_id=t, repo="api", owners=["@alice", "@acme/platform"]),
        RepoOwner(tenant_id=t, repo="web", owners=["@bob"]),
        RepoOwner(tenant_id=t, repo="docs", owners=["@ALICE"]),
        RepoOwner(tenant_id=t, repo="teamonly", owners=["@acme/platform"]),
    ])
    db.commit()
    db.execute(text(f"SET app.tenant_id = {int(t)}"))
    for n, (repo, sev, state) in enumerate([
        ("owners-f/api", "critical", "open"), ("owners-f/api", "high", "open"), ("owners-f/api", "critical", "fixed"),
        ("owners-f/docs", "high", "open"), ("owners-f/web", "critical", "open"),
    ]):
        db.execute(
            text("INSERT INTO security_alerts (tenant_id, repo, kind, number, state, severity, details, created_at, updated_at) VALUES (:t, :r, 'dependabot', :n, :s, :v, '{}', now(), now())"),
            {"t": t, "r": repo, "n": n, "s": state, "v": sev},
        )
    db.commit()

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_auth] = lambda: UserOut(id=me.id, email=me.email, name=None, is_workspace_admin=False, github_login="Alice")
    app.dependency_overrides[get_db] = lambda: db
    db.execute(text(f"SET app.user_id = {me.id}"))
    body = TestClient(app).get("/orgs/owners-f/repos/owned-by-me").json()

    assert body == {"github_login": "Alice", "repos": [
        {"repo": "api", "critical": 1, "high": 1},
        {"repo": "docs", "critical": 0, "high": 1},
    ]}

    app.dependency_overrides[require_auth] = lambda: UserOut(id=me.id, email=me.email, name=None, is_workspace_admin=False)
    assert TestClient(app).get("/orgs/owners-f/repos/owned-by-me").json() == {"github_login": None, "repos": []}
