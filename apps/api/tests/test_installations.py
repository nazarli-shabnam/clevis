"""Tests for org-scoped and personal installation endpoints."""

import json
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.core.auth import UserOut, require_auth
from src.core.db import AuditLog, Job, User, get_db
from src.core.rate_limit import _account_buckets
from src.repositories import installation_repo, org_membership_repo, org_repo
from src.routers.installations import router as inst_router
from src.services import app_permissions, github_app

_OUTSIDER = UserOut(id=99999, email="outsider@e.com", name=None, is_workspace_admin=False)


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    _account_buckets.clear()
    yield
    _account_buckets.clear()


def _mock_installation(account_login: str, account_type: str, account_id: int | None = 4242):
    account = {"login": account_login, "type": account_type}
    if account_id is not None:
        account["id"] = account_id
    return patch("src.routers.installations.github_app.get_installation", return_value={"account": account})


def _make_user(db, email: str, github_login: str | None = None, github_user_id: int | None = None) -> UserOut:
    user = User(
        email=email, name=None, password_hash=None, is_workspace_admin=False,
        github_login=github_login, github_user_id=github_user_id,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return UserOut(id=user.id, email=user.email, name=user.name, is_workspace_admin=False)


def _client(db, user):
    app = FastAPI()
    app.include_router(inst_router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[require_auth] = lambda: user
    # Overriding require_auth skips its SET app.user_id side effect that RLS depends on; set it directly.
    db.execute(text(f"SET app.user_id = {user.id}"))
    return TestClient(app)


@pytest.fixture()
def acme_org(db):
    admin = _make_user(db, "admin@e.com")
    member = _make_user(db, "member@e.com")
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=admin.id, role="admin")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=member.id, role="member")
    return {"org": org, "admin": admin, "member": member}


def test_list_org_installations_empty(db, acme_org):
    resp = _client(db, acme_org["admin"]).get("/orgs/acme/installations")
    assert resp.status_code == 200
    assert resp.json() == []


def test_list_org_installations_returns_rows(db, acme_org):
    installation_repo.create(
        db,
        account_login="acme",
        account_type="Organization",
        auth_mode="app",
        installation_id=42,
        org_id=acme_org["org"].id,
    )
    resp = _client(db, acme_org["member"]).get("/orgs/acme/installations")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 1
    assert data[0]["account_login"] == "acme"


def test_list_reports_the_repository_selection_only_when_asked(db, acme_org):
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42,
        org_id=acme_org["org"].id,
    )
    client = _client(db, acme_org["member"])
    with patch(
        "src.routers.installations.github_app.get_installation",
        return_value={"account": {"login": "acme", "type": "Organization"}, "repository_selection": "selected"},
    ) as get_installation:
        plain = client.get("/orgs/acme/installations").json()
        asked = client.get("/orgs/acme/installations?selection=true").json()

    assert plain[0]["repository_selection"] is None and get_installation.call_count == 1  # only the asked call
    assert asked[0]["repository_selection"] == "selected"


def test_an_unreadable_selection_leaves_the_field_unknown_not_all(db, acme_org):
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42,
        org_id=acme_org["org"].id,
    )
    failure = httpx.HTTPStatusError(
        "boom", request=httpx.Request("GET", "https://api.github.com/x"),
        response=httpx.Response(500, request=httpx.Request("GET", "https://api.github.com/x")),
    )
    with patch("src.routers.installations.github_app.get_installation", side_effect=failure):
        resp = _client(db, acme_org["member"]).get("/orgs/acme/installations?selection=true")

    assert resp.status_code == 200
    assert resp.json()[0]["repository_selection"] is None


def test_list_org_installations_outsider_forbidden(db, acme_org):
    resp = _client(db, _OUTSIDER).get("/orgs/acme/installations")
    assert resp.status_code == 404


def test_list_org_installations_requires_auth(db, acme_org):
    app = FastAPI()
    app.include_router(inst_router)
    app.dependency_overrides[get_db] = lambda: db
    resp = TestClient(app).get("/orgs/acme/installations")
    assert resp.status_code == 401


def test_sync_org_installation_requires_admin(db, acme_org):
    resp = _client(db, acme_org["member"]).post(
        "/orgs/acme/installations/sync",
        json={"account_login": "acme", "account_type": "Organization", "installation_id": 7},
    )
    assert resp.status_code == 403


def test_sync_org_installation_admin_ok(db, acme_org):
    with _mock_installation("acme", "Organization"):
        resp = _client(db, acme_org["admin"]).post(
            "/orgs/acme/installations/sync",
            json={"account_login": "acme", "account_type": "Organization", "installation_id": 7},
        )
    assert resp.status_code == 200
    assert resp.json()["synced"] is True


def test_sync_org_installation_writes_audit_log(db, acme_org):
    # Connecting an installation must write an audit entry.
    with _mock_installation("acme", "Organization"):
        _client(db, acme_org["admin"]).post(
            "/orgs/acme/installations/sync",
            json={"account_login": "acme", "account_type": "Organization", "installation_id": 7},
        )
    logs = db.query(AuditLog).filter(AuditLog.action == "installation.connected").all()
    assert len(logs) == 1
    assert logs[0].target == "acme"
    assert logs[0].actor == acme_org["admin"].email
    payload = json.loads(logs[0].payload)
    assert payload == {"account_type": "Organization", "installation_id": 7}


def test_sync_org_installation_enqueues_a_backfill_job_when_a_token_is_available(db, acme_org):
    # A successful sync enqueues a one-shot activity backfill. No App is configured in tests,
    # so resolve_org_token is mocked where installations.py imported it.
    with _mock_installation("acme", "Organization"), patch(
        "src.routers.installations.resolve_org_token", return_value="tok_acme"
    ):
        resp = _client(db, acme_org["admin"]).post(
            "/orgs/acme/installations/sync",
            json={"account_login": "acme", "account_type": "Organization", "installation_id": 7},
        )
    assert resp.status_code == 200
    jobs = db.query(Job).filter(Job.job_type == "github.backfill_repo_events").all()
    assert len(jobs) == 1
    payload = json.loads(jobs[0].payload)
    assert payload["account_login"] == "acme"
    assert payload["account_type"] == "Organization"
    assert payload["tenant_id"] == acme_org["org"].tenant_id
    assert payload["token"] != "tok_acme"  # Fernet-encrypted, not the raw token


def test_sync_org_installation_still_succeeds_when_no_backfill_token_is_available(db, acme_org):
    # No App configured -> NoGitHubTokenAvailable; the install must still succeed since backfill is best-effort.
    with _mock_installation("acme", "Organization"):
        resp = _client(db, acme_org["admin"]).post(
            "/orgs/acme/installations/sync",
            json={"account_login": "acme", "account_type": "Organization", "installation_id": 7},
        )
    assert resp.status_code == 200
    assert db.query(Job).filter(Job.job_type == "github.backfill_repo_events").count() == 0


def test_sync_org_installation_survives_a_db_error_during_backfill_enqueue(db, acme_org):
    # A DB error in resolve_token()/enqueue() must not leave the Session aborted, or the
    # response's post-commit lazy reload of row.token_ref turns a successful install into a 500.
    def _boom(*args, **kwargs):
        db.execute(text("SELECT 1/0"))  # forces a real, session-aborting Postgres error

    with _mock_installation("acme", "Organization"), patch(
        "src.routers.installations.resolve_org_token", return_value="tok_acme"
    ), patch("src.routers.installations.backfill_service.enqueue", side_effect=_boom):
        resp = _client(db, acme_org["admin"]).post(
            "/orgs/acme/installations/sync",
            json={"account_login": "acme", "account_type": "Organization", "installation_id": 7},
        )
    assert resp.status_code == 200
    assert resp.json()["synced"] is True


def test_personal_installations_scoped_to_self(db):
    me = _make_user(db, "shabnam@e.com")
    someone_else = _make_user(db, "someoneelse@e.com")
    installation_repo.create(
        db, account_login="shabnam", account_type="User", auth_mode="app", installation_id=1, owner_user_id=me.id
    )
    installation_repo.create(
        db,
        account_login="someoneelse",
        account_type="User",
        auth_mode="app",
        installation_id=2,
        owner_user_id=someone_else.id,
    )
    resp = _client(db, me).get("/me/installations")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 1
    assert data[0]["account_login"] == "shabnam"


def test_sync_personal_installation(db):
    me = _make_user(db, "shabnam@e.com", github_login="shabnam", github_user_id=4242)
    with _mock_installation("shabnam", "User"):
        resp = _client(db, me).post(
            "/me/installations/sync",
            json={"account_login": "shabnam", "account_type": "User", "installation_id": 3},
        )
    assert resp.status_code == 200
    assert resp.json()["synced"] is True


def test_a_differently_cased_org_sync_updates_the_existing_row_instead_of_adding_one(db, acme_org):
    from src.core.db import GitHubInstallation

    for login, installation_id in (("acme", 1), ("Acme", 2)):
        with _mock_installation("acme", "Organization"):
            resp = _client(db, acme_org["admin"]).post(
                "/orgs/acme/installations/sync",
                json={"account_login": login, "account_type": "Organization", "installation_id": installation_id},
            )
        assert resp.status_code == 200

    rows = db.query(GitHubInstallation).filter(GitHubInstallation.org_id == acme_org["org"].id).all()
    assert [(r.account_login, r.installation_id, r.token_ref) for r in rows] == [("acme", 2, "tok_acme")]


def test_a_differently_cased_personal_sync_without_an_id_is_accepted_and_stores_the_canonical_login(db):
    from src.core.db import GitHubInstallation

    me = _make_user(db, "octo@e.com", github_login="octocat", github_user_id=4242)
    resp = _client(db, me).post(
        "/me/installations/sync",
        json={"account_login": "Octocat", "account_type": "User"},
    )
    assert resp.status_code == 200
    rows = db.query(GitHubInstallation).filter(GitHubInstallation.owner_user_id == me.id).all()
    assert [r.account_login for r in rows] == ["octocat"]


def test_a_password_account_is_pointed_at_the_link_github_action(db):
    me = _make_user(db, "pw@e.com")  # no github_login: a password account
    with _mock_installation("pw", "User"):
        resp = _client(db, me).post(
            "/me/installations/sync",
            json={"account_login": "pw", "account_type": "User", "installation_id": 3},
        )
    assert resp.status_code == 403
    detail = resp.json()["detail"]
    assert "Settings > Profile" in detail and "Link GitHub account" in detail and "can't be linked" not in detail


def test_sync_personal_installation_writes_audit_log(db):
    me = _make_user(db, "shabnam@e.com", github_login="shabnam", github_user_id=4242)
    with _mock_installation("shabnam", "User"):
        _client(db, me).post(
            "/me/installations/sync",
            json={"account_login": "shabnam", "account_type": "User", "installation_id": 3},
        )
    logs = db.query(AuditLog).filter(AuditLog.action == "installation.connected.personal").all()
    assert len(logs) == 1
    assert logs[0].target == "shabnam"
    assert logs[0].actor == me.email
    payload = json.loads(logs[0].payload)
    assert payload == {"account_type": "User", "installation_id": 3}


def test_sync_personal_installation_enqueues_a_backfill_job_when_a_token_is_available(db):
    me = _make_user(db, "shabnam@e.com", github_login="shabnam", github_user_id=4242)
    with _mock_installation("shabnam", "User"), patch(
        "src.routers.installations.resolve_personal_token", return_value="tok_shabnam"
    ):
        resp = _client(db, me).post(
            "/me/installations/sync",
            json={"account_login": "shabnam", "account_type": "User", "installation_id": 3},
        )
    assert resp.status_code == 200
    jobs = db.query(Job).filter(Job.job_type == "github.backfill_repo_events").all()
    assert len(jobs) == 1
    payload = json.loads(jobs[0].payload)
    assert payload["account_login"] == "shabnam"
    assert payload["account_type"] == "User"


def test_sync_personal_installation_requires_linked_github_account(db):
    me = _make_user(db, "unlinked@e.com")
    resp = _client(db, me).post(
        "/me/installations/sync",
        json={"account_login": "someone-else", "account_type": "User", "installation_id": 3},
    )
    assert resp.status_code == 403


def test_sync_personal_installation_login_mismatch_forbidden(db):
    me = _make_user(db, "shabnam@e.com", github_login="shabnam", github_user_id=4242)
    with _mock_installation("someone-else", "User", account_id=9999):
        resp = _client(db, me).post(
            "/me/installations/sync",
            json={"account_login": "someone-else", "account_type": "User", "installation_id": 3},
        )
    assert resp.status_code == 403


def test_sync_personal_installation_rejects_a_reclaimed_login_with_a_different_github_id(db):
    """alice renamed her GitHub account; a stranger now owns 'alice' and installed the App. The stored
    login and the claimed login both say 'alice', but the installation's account id is not hers (#829)."""
    me = _make_user(db, "alice@e.com", github_login="alice", github_user_id=111)
    with _mock_installation("alice", "User", account_id=222):
        resp = _client(db, me).post(
            "/me/installations/sync",
            json={"account_login": "alice", "account_type": "User", "installation_id": 3},
        )
    assert resp.status_code == 403
    assert installation_repo.list_for_user(db, owner_user_id=me.id) == []


def test_sync_personal_installation_accepts_a_renamed_account_by_id(db):
    me = _make_user(db, "alice@e.com", github_login="alice-old", github_user_id=111)
    with _mock_installation("alice-new", "User", account_id=111):
        resp = _client(db, me).post(
            "/me/installations/sync",
            json={"account_login": "alice-new", "account_type": "User", "installation_id": 3},
        )
    assert resp.status_code == 200


def test_sync_personal_installation_requires_a_recorded_github_id(db):
    me = _make_user(db, "legacy@e.com", github_login="legacy")  # linked login, but no immutable id
    with _mock_installation("legacy", "User"):
        resp = _client(db, me).post(
            "/me/installations/sync",
            json={"account_login": "legacy", "account_type": "User", "installation_id": 3},
        )
    assert resp.status_code == 403


def test_sync_org_installation_upserts_existing_row(db, acme_org):
    client = _client(db, acme_org["admin"])
    payload = {"account_login": "acme", "account_type": "Organization", "installation_id": 7}
    with _mock_installation("acme", "Organization"):
        assert client.post("/orgs/acme/installations/sync", json=payload).status_code == 200
        payload["installation_id"] = 8
        assert client.post("/orgs/acme/installations/sync", json=payload).status_code == 200
    rows = client.get("/orgs/acme/installations").json()
    assert len(rows) == 1
    assert rows[0]["installation_id"] == 8


def test_sync_org_installation_rejects_installation_id_owned_by_a_different_account(db, acme_org):
    with _mock_installation("someone-else", "Organization"):
        resp = _client(db, acme_org["admin"]).post(
            "/orgs/acme/installations/sync",
            json={"account_login": "acme", "account_type": "Organization", "installation_id": 7},
        )
    assert resp.status_code == 422
    assert installation_repo.list_for_org(db, org_id=acme_org["org"].id) == []


def test_sync_org_installation_rejects_nonexistent_installation_id(db, acme_org):
    response = httpx.Response(404, request=httpx.Request("GET", "https://api.github.com/app/installations/7"))
    with patch(
        "src.routers.installations.github_app.get_installation",
        side_effect=httpx.HTTPStatusError("not found", request=response.request, response=response),
    ):
        resp = _client(db, acme_org["admin"]).post(
            "/orgs/acme/installations/sync",
            json={"account_login": "acme", "account_type": "Organization", "installation_id": 7},
        )
    assert resp.status_code == 422
    assert installation_repo.list_for_org(db, org_id=acme_org["org"].id) == []


def test_sync_org_installation_returns_503_when_app_not_configured(db, acme_org):
    with patch(
        "src.routers.installations.github_app.get_installation",
        side_effect=github_app.GitHubAppNotConfigured("not configured"),
    ):
        resp = _client(db, acme_org["admin"]).post(
            "/orgs/acme/installations/sync",
            json={"account_login": "acme", "account_type": "Organization", "installation_id": 7},
        )
    assert resp.status_code == 503
    assert installation_repo.list_for_org(db, org_id=acme_org["org"].id) == []


def test_sync_org_installation_returns_400_on_other_github_api_error(db, acme_org):
    response = httpx.Response(500, request=httpx.Request("GET", "https://api.github.com/app/installations/7"))
    with patch(
        "src.routers.installations.github_app.get_installation",
        side_effect=httpx.HTTPStatusError("server error", request=response.request, response=response),
    ):
        resp = _client(db, acme_org["admin"]).post(
            "/orgs/acme/installations/sync",
            json={"account_login": "acme", "account_type": "Organization", "installation_id": 7},
        )
    assert resp.status_code == 400
    assert installation_repo.list_for_org(db, org_id=acme_org["org"].id) == []


def test_sync_org_installation_returns_503_on_github_network_error(db, acme_org):
    with patch(
        "src.routers.installations.github_app.get_installation",
        side_effect=httpx.ConnectError("connection refused"),
    ):
        resp = _client(db, acme_org["admin"]).post(
            "/orgs/acme/installations/sync",
            json={"account_login": "acme", "account_type": "Organization", "installation_id": 7},
        )
    assert resp.status_code == 503
    assert installation_repo.list_for_org(db, org_id=acme_org["org"].id) == []


def test_sync_org_installation_bootstraps_new_org_for_live_github_admin(db):
    """First-ever connection by a live-verified GitHub org admin creates the Org + admin membership instead of 404ing."""
    me = _make_user(db, "founder@e.com", github_login="founder")
    with (
        _mock_installation("acme", "Organization"),
        patch("src.routers.installations.github_app.get_installation_token", return_value="itok"),
        patch("src.routers.installations.github_app.get_org_membership_role", return_value="admin") as mock_role,
    ):
        resp = _client(db, me).post(
            "/orgs/acme/installations/sync",
            json={"account_login": "acme", "account_type": "Organization", "installation_id": 7},
        )
    assert resp.status_code == 200
    assert resp.json()["synced"] is True
    mock_role.assert_called_once_with("itok", "acme", "founder")
    org = org_repo.get_by_login(db, "acme")
    assert org is not None and org.github_org_id == 4242
    membership = org_membership_repo.get(db, org.id, me.id)
    assert membership is not None
    assert membership.role == "admin"


def test_sync_org_bootstrap_asks_github_about_the_name_the_caller_id_has_now(db):
    """The stored login is stale (renamed account); the role lookup must use the login GitHub gives the id (#829)."""
    me = _make_user(db, "founder@e.com", github_login="founder-old", github_user_id=111)
    with (
        _mock_installation("acme", "Organization"),
        patch("src.routers.installations.github_app.get_installation_token", return_value="itok"),
        patch("src.routers.installations.github_app.get_user_login_by_id", return_value="founder-new") as mock_login,
        patch("src.routers.installations.github_app.get_org_membership_role", return_value="admin") as mock_role,
    ):
        resp = _client(db, me).post(
            "/orgs/acme/installations/sync",
            json={"account_login": "acme", "account_type": "Organization", "installation_id": 7},
        )
    assert resp.status_code == 200
    mock_login.assert_called_once_with("itok", 111)
    mock_role.assert_called_once_with("itok", "acme", "founder-new")


def test_sync_org_bootstrap_is_refused_when_the_callers_github_id_no_longer_resolves(db):
    me = _make_user(db, "ghost@e.com", github_login="ghost", github_user_id=111)
    with (
        _mock_installation("acme", "Organization"),
        patch("src.routers.installations.github_app.get_installation_token", return_value="itok"),
        patch("src.routers.installations.github_app.get_user_login_by_id", return_value=None),
        patch("src.routers.installations.github_app.get_org_membership_role") as mock_role,
    ):
        resp = _client(db, me).post(
            "/orgs/acme/installations/sync",
            json={"account_login": "acme", "account_type": "Organization", "installation_id": 7},
        )
    assert resp.status_code == 403
    mock_role.assert_not_called()


def test_sync_org_installation_bootstrap_reuses_org_for_a_casing_variant(db):
    """A new GitHub admin syncing "acme" must join the existing "Acme" org, not create a second Org + Tenant."""
    existing = org_repo.get_or_create(db, github_login="Acme", github_org_id=4242)
    me = _make_user(db, "newadmin@e.com", github_login="newadmin")
    with (
        _mock_installation("acme", "Organization"),
        patch("src.routers.installations.github_app.get_installation_token", return_value="itok"),
        patch("src.routers.installations.github_app.get_org_membership_role", return_value="admin"),
    ):
        resp = _client(db, me).post(
            "/orgs/acme/installations/sync",
            json={"account_login": "acme", "account_type": "Organization", "installation_id": 7},
        )
    assert resp.status_code == 200
    from src.core.db import Org
    from sqlalchemy import func

    rows = db.query(Org).filter(func.lower(Org.github_login) == "acme").all()
    assert [r.id for r in rows] == [existing.id]
    assert org_membership_repo.get(db, existing.id, me.id).role == "admin"


def test_bootstrap_org_admin_advisory_lock_serializes_concurrent_holders(_engine):
    # Two concurrent syncs for the same org_login could both bootstrap Org/membership rows;
    # a second connection must not acquire the hashtext(org_login) lock until the first releases it.
    from sqlalchemy import text

    with _engine.connect() as conn1, _engine.connect() as conn2:
        conn1.begin()
        conn2.begin()
        try:
            got1 = conn1.execute(
                text("SELECT pg_try_advisory_xact_lock(hashtext(:org_login))"), {"org_login": "acme"}
            ).scalar()
            got2 = conn2.execute(
                text("SELECT pg_try_advisory_xact_lock(hashtext(:org_login))"), {"org_login": "acme"}
            ).scalar()
            assert got1 is True
            assert got2 is False

            conn1.commit()  # releases conn1's advisory lock

            got2_retry = conn2.execute(
                text("SELECT pg_try_advisory_xact_lock(hashtext(:org_login))"), {"org_login": "acme"}
            ).scalar()
            assert got2_retry is True
        finally:
            conn2.rollback()


def test_sync_org_installation_rejects_live_non_admin(db):
    """An existing org must not bootstrap admin membership for a caller GitHub reports as only a "member"."""
    org_repo.get_or_create(db, github_login="acme")
    me = _make_user(db, "regular@e.com", github_login="regular")
    with (
        _mock_installation("acme", "Organization"),
        patch("src.routers.installations.github_app.get_installation_token", return_value="itok"),
        patch("src.routers.installations.github_app.get_org_membership_role", return_value="member"),
    ):
        resp = _client(db, me).post(
            "/orgs/acme/installations/sync",
            json={"account_login": "acme", "account_type": "Organization", "installation_id": 7},
        )
    assert resp.status_code == 403
    org = org_repo.get_by_login(db, "acme")
    assert org_membership_repo.get(db, org.id, me.id) is None


def test_sync_org_installation_requires_installation_id_to_bootstrap(db):
    me = _make_user(db, "founder@e.com", github_login="founder")
    resp = _client(db, me).post(
        "/orgs/acme/installations/sync",
        json={"account_login": "acme", "account_type": "Organization"},
    )
    assert resp.status_code == 404
    assert org_repo.get_by_login(db, "acme") is None


def test_sync_org_installation_rejects_account_login_org_login_mismatch(db, acme_org):
    resp = _client(db, acme_org["admin"]).post(
        "/orgs/acme/installations/sync",
        json={"account_login": "widgets-inc", "account_type": "Organization", "installation_id": 7},
    )
    assert resp.status_code == 403


def test_sync_org_installation_bootstrap_returns_503_when_app_not_configured(db):
    me = _make_user(db, "founder@e.com", github_login="founder")
    with (
        _mock_installation("acme", "Organization"),
        patch(
            "src.routers.installations.github_app.get_installation_token",
            side_effect=github_app.GitHubAppNotConfigured("not configured"),
        ),
    ):
        resp = _client(db, me).post(
            "/orgs/acme/installations/sync",
            json={"account_login": "acme", "account_type": "Organization", "installation_id": 7},
        )
    assert resp.status_code == 503
    assert org_repo.get_by_login(db, "acme") is None


def test_sync_org_installation_bootstrap_returns_400_on_other_github_api_error(db):
    me = _make_user(db, "founder@e.com", github_login="founder")
    response = httpx.Response(500, request=httpx.Request("GET", "https://api.github.com/orgs/acme/memberships/founder"))
    with (
        _mock_installation("acme", "Organization"),
        patch(
            "src.routers.installations.github_app.get_installation_token",
            side_effect=httpx.HTTPStatusError("server error", request=response.request, response=response),
        ),
    ):
        resp = _client(db, me).post(
            "/orgs/acme/installations/sync",
            json={"account_login": "acme", "account_type": "Organization", "installation_id": 7},
        )
    assert resp.status_code == 400
    assert org_repo.get_by_login(db, "acme") is None


def test_sync_org_installation_bootstrap_returns_503_on_github_network_error(db):
    me = _make_user(db, "founder@e.com", github_login="founder")
    with (
        _mock_installation("acme", "Organization"),
        patch(
            "src.routers.installations.github_app.get_installation_token",
            side_effect=httpx.ConnectError("connection refused"),
        ),
    ):
        resp = _client(db, me).post(
            "/orgs/acme/installations/sync",
            json={"account_login": "acme", "account_type": "Organization", "installation_id": 7},
        )
    assert resp.status_code == 503
    assert org_repo.get_by_login(db, "acme") is None


def test_sync_org_installation_requires_admin_unlinked_github_account_no_network_call(db, acme_org):
    """A non-admin with no linked GitHub account gets 403 without any GitHub call."""
    with patch("src.routers.installations.github_app.get_installation_token") as mock_token:
        resp = _client(db, acme_org["member"]).post(
            "/orgs/acme/installations/sync",
            json={"account_login": "acme", "account_type": "Organization", "installation_id": 7},
        )
    assert resp.status_code == 403
    mock_token.assert_not_called()


def test_sync_org_installation_skips_verification_when_installation_id_omitted(db, acme_org):
    with patch("src.routers.installations.github_app.get_installation") as mock_get:
        resp = _client(db, acme_org["admin"]).post(
            "/orgs/acme/installations/sync",
            json={"account_login": "acme", "account_type": "Organization"},
        )
    assert resp.status_code == 200
    mock_get.assert_not_called()


def test_sync_personal_installation_rejects_installation_id_owned_by_a_different_account(db):
    me = _make_user(db, "shabnam@e.com", github_login="shabnam")
    with _mock_installation("someone-else", "User"):
        resp = _client(db, me).post(
            "/me/installations/sync",
            json={"account_login": "shabnam", "account_type": "User", "installation_id": 3},
        )
    assert resp.status_code == 422
    assert installation_repo.list_for_user(db, owner_user_id=me.id) == []


def test_sync_personal_installation_rejects_nonexistent_installation_id(db):
    me = _make_user(db, "shabnam@e.com", github_login="shabnam")
    response = httpx.Response(404, request=httpx.Request("GET", "https://api.github.com/app/installations/3"))
    with patch(
        "src.routers.installations.github_app.get_installation",
        side_effect=httpx.HTTPStatusError("not found", request=response.request, response=response),
    ):
        resp = _client(db, me).post(
            "/me/installations/sync",
            json={"account_login": "shabnam", "account_type": "User", "installation_id": 3},
        )
    assert resp.status_code == 422
    assert installation_repo.list_for_user(db, owner_user_id=me.id) == []


def test_sync_personal_installation_returns_503_when_app_not_configured(db):
    me = _make_user(db, "shabnam@e.com", github_login="shabnam")
    with patch(
        "src.routers.installations.github_app.get_installation",
        side_effect=github_app.GitHubAppNotConfigured("not configured"),
    ):
        resp = _client(db, me).post(
            "/me/installations/sync",
            json={"account_login": "shabnam", "account_type": "User", "installation_id": 3},
        )
    assert resp.status_code == 503
    assert installation_repo.list_for_user(db, owner_user_id=me.id) == []


def test_sync_personal_installation_skips_verification_when_installation_id_omitted(db):
    me = _make_user(db, "shabnam@e.com", github_login="shabnam")
    with patch("src.routers.installations.github_app.get_installation") as mock_get:
        resp = _client(db, me).post(
            "/me/installations/sync",
            json={"account_login": "shabnam", "account_type": "User"},
        )
    assert resp.status_code == 200
    mock_get.assert_not_called()


def _member_of_org(role: str | None = "member"):
    """Patches the live GitHub membership check the lookup makes for an org installation."""
    return (
        patch("src.routers.installations.github_app.get_installation_token", return_value="itok"),
        patch("src.routers.installations.github_app.get_user_login_by_id", side_effect=lambda _t, _id: "shabnam"),
        patch("src.routers.installations.github_app.get_org_membership_role", return_value=role),
    )


def test_lookup_installation_returns_account(db):
    me = _make_user(db, "shabnam@e.com", github_login="shabnam", github_user_id=4242)
    with _mock_installation("shabnam", "User"):
        resp = _client(db, me).get("/me/installations/lookup/3")
    assert resp.status_code == 200
    assert resp.json() == {"account_login": "shabnam", "account_type": "User"}


def test_lookup_installation_org_account(db):
    me = _make_user(db, "shabnam@e.com", github_login="shabnam", github_user_id=111)
    token, login, role = _member_of_org("admin")
    with _mock_installation("acme", "Organization"), token, login, role as mock_role:
        resp = _client(db, me).get("/me/installations/lookup/7")
    assert resp.status_code == 200
    assert resp.json() == {"account_login": "acme", "account_type": "Organization"}
    mock_role.assert_called_once_with("itok", "acme", "shabnam")


def test_lookup_installation_hides_another_users_personal_installation(db):
    me = _make_user(db, "shabnam@e.com", github_login="shabnam", github_user_id=111)
    with _mock_installation("someone-else", "User", account_id=999):
        resp = _client(db, me).get("/me/installations/lookup/3")
    # The same answer as an id GitHub doesn't know: the account behind the id is not revealed.
    assert resp.status_code == 422
    assert "someone-else" not in resp.text


def test_lookup_installation_hides_an_org_installation_from_a_non_member(db):
    me = _make_user(db, "shabnam@e.com", github_login="shabnam", github_user_id=111)
    token, login, role = _member_of_org(None)
    with _mock_installation("acme", "Organization"), token, login, role:
        resp = _client(db, me).get("/me/installations/lookup/7")
    assert resp.status_code == 422
    assert "acme" not in resp.text


def test_lookup_installation_hides_an_installation_on_an_unknown_account_type(db):
    me = _make_user(db, "shabnam@e.com", github_login="shabnam", github_user_id=111)
    with _mock_installation("ent", "Enterprise"):
        resp = _client(db, me).get("/me/installations/lookup/7")
    assert resp.status_code == 422


def test_lookup_installation_needs_a_linked_github_account(db):
    me = _make_user(db, "nogh@e.com")
    with _mock_installation("acme", "Organization") as mock_get:
        resp = _client(db, me).get("/me/installations/lookup/7")
    assert resp.status_code == 403
    mock_get.assert_not_called()


def test_lookup_installation_is_rate_limited_per_user_across_ids(db):
    me = _make_user(db, "shabnam@e.com", github_login="shabnam", github_user_id=4242)
    client = _client(db, me)
    with _mock_installation("shabnam", "User") as mock_get:
        codes = [client.get(f"/me/installations/lookup/{i}").status_code for i in range(1, 23)]
    assert codes[:20] == [200] * 20
    assert codes[20:] == [429, 429]
    # The throttled requests never reached GitHub.
    assert mock_get.call_count == 20


def test_lookup_installation_is_rate_limited_per_ip_across_users(db):
    users = [_make_user(db, f"u{i}@e.com", github_login=f"u{i}", github_user_id=5000 + i) for i in range(3)]
    with _mock_installation("shabnam", "User"):
        codes = [_client(db, users[i % 3]).get(f"/me/installations/lookup/{i}").status_code for i in range(1, 23)]
    assert codes[20:] == [429, 429]


def test_lookup_installation_requires_auth(db):
    app = FastAPI()
    app.include_router(inst_router)
    app.dependency_overrides[get_db] = lambda: db
    resp = TestClient(app).get("/me/installations/lookup/3")
    assert resp.status_code == 401


def test_lookup_installation_rejects_nonexistent_installation_id(db):
    me = _make_user(db, "shabnam@e.com", github_login="shabnam", github_user_id=4242)
    response = httpx.Response(404, request=httpx.Request("GET", "https://api.github.com/app/installations/3"))
    with patch(
        "src.routers.installations.github_app.get_installation",
        side_effect=httpx.HTTPStatusError("not found", request=response.request, response=response),
    ):
        resp = _client(db, me).get("/me/installations/lookup/3")
    assert resp.status_code == 422


def test_lookup_installation_returns_503_when_app_not_configured(db):
    me = _make_user(db, "shabnam@e.com", github_login="shabnam")
    with patch(
        "src.routers.installations.github_app.get_installation",
        side_effect=github_app.GitHubAppNotConfigured("not configured"),
    ):
        resp = _client(db, me).get("/me/installations/lookup/3")
    assert resp.status_code == 503


def test_delete_org_installation_admin_disconnects(db, acme_org):
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=acme_org["org"].id
    )
    with patch("src.routers.installations.github_app.delete_installation") as mock_delete:
        resp = _client(db, acme_org["admin"]).delete("/orgs/acme/installations/42")

    assert resp.status_code == 204
    mock_delete.assert_called_once_with(42)
    assert installation_repo.get_by_installation_id_for_org(db, org_id=acme_org["org"].id, installation_id=42) is None
    logs = db.query(AuditLog).filter(AuditLog.action == "installation.disconnected").all()
    assert len(logs) == 1
    assert logs[0].actor == acme_org["admin"].email


def test_delete_org_installation_member_forbidden(db, acme_org):
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=acme_org["org"].id
    )
    resp = _client(db, acme_org["member"]).delete("/orgs/acme/installations/42")
    assert resp.status_code == 403
    assert installation_repo.get_by_installation_id_for_org(db, org_id=acme_org["org"].id, installation_id=42) is not None


def test_delete_org_installation_outsider_forbidden(db, acme_org):
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=acme_org["org"].id
    )
    resp = _client(db, _OUTSIDER).delete("/orgs/acme/installations/42")
    assert resp.status_code == 404


def test_delete_org_installation_nonexistent_installation_id_404s(db, acme_org):
    resp = _client(db, acme_org["admin"]).delete("/orgs/acme/installations/999")
    assert resp.status_code == 404


def test_delete_org_installation_cannot_delete_another_orgs_installation(db, acme_org):
    """An acme admin can't disconnect another org's installation by naming its installation_id."""
    other_admin = _make_user(db, "other-admin@e.com")
    other_org = org_repo.get_or_create(db, github_login="other-org")
    org_membership_repo.get_or_create(db, org_id=other_org.id, user_id=other_admin.id, role="admin")
    installation_repo.create(
        db, account_login="other-org", account_type="Organization", auth_mode="app", installation_id=42, org_id=other_org.id
    )
    resp = _client(db, acme_org["admin"]).delete("/orgs/acme/installations/42")
    assert resp.status_code == 404

    # Verify via a request as other-org's admin: acme's RLS context would hide the row in a
    # same-session lookup and pass for the wrong reason.
    list_resp = _client(db, other_admin).get("/orgs/other-org/installations")
    assert list_resp.status_code == 200
    assert any(i["installation_id"] == 42 for i in list_resp.json())


def test_delete_org_installation_github_error_leaves_row_intact(db, acme_org):
    """If GitHub's uninstall fails (not 404), the local row must survive so a retry works."""
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=acme_org["org"].id
    )
    response = httpx.Response(500, request=httpx.Request("DELETE", "https://api.github.com/app/installations/42"))
    with patch(
        "src.routers.installations.github_app.delete_installation",
        side_effect=httpx.HTTPStatusError("server error", request=response.request, response=response),
    ):
        resp = _client(db, acme_org["admin"]).delete("/orgs/acme/installations/42")

    assert resp.status_code == 400
    assert installation_repo.get_by_installation_id_for_org(db, org_id=acme_org["org"].id, installation_id=42) is not None


def test_delete_org_installation_returns_503_when_app_not_configured(db, acme_org):
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=acme_org["org"].id
    )
    with patch(
        "src.routers.installations.github_app.delete_installation",
        side_effect=github_app.GitHubAppNotConfigured("not configured"),
    ):
        resp = _client(db, acme_org["admin"]).delete("/orgs/acme/installations/42")
    assert resp.status_code == 503
    assert installation_repo.get_by_installation_id_for_org(db, org_id=acme_org["org"].id, installation_id=42) is not None


def test_delete_personal_installation_owner_disconnects(db):
    me = _make_user(db, "shabnam@e.com", github_login="shabnam")
    installation_repo.create(
        db, account_login="shabnam", account_type="User", auth_mode="app", installation_id=7, owner_user_id=me.id
    )
    with patch("src.routers.installations.github_app.delete_installation") as mock_delete:
        resp = _client(db, me).delete("/me/installations/7")

    assert resp.status_code == 204
    mock_delete.assert_called_once_with(7)
    assert installation_repo.get_by_installation_id_for_user(db, owner_user_id=me.id, installation_id=7) is None
    logs = db.query(AuditLog).filter(AuditLog.action == "installation.disconnected.personal").all()
    assert len(logs) == 1


def test_delete_personal_installation_cannot_delete_another_users_installation(db):
    me = _make_user(db, "shabnam@e.com", github_login="shabnam")
    other = _make_user(db, "other@e.com", github_login="other")
    installation_repo.create(
        db, account_login="other", account_type="User", auth_mode="app", installation_id=7, owner_user_id=other.id
    )
    resp = _client(db, me).delete("/me/installations/7")
    assert resp.status_code == 404

    # Verify via a request as `other`: `me`'s RLS context would hide the row in a same-session
    # lookup and pass for the wrong reason.
    list_resp = _client(db, other).get("/me/installations")
    assert list_resp.status_code == 200
    assert any(i["installation_id"] == 7 for i in list_resp.json())


def test_delete_personal_installation_requires_auth(db):
    app = FastAPI()
    app.include_router(inst_router)
    app.dependency_overrides[get_db] = lambda: db
    resp = TestClient(app).delete("/me/installations/7")
    assert resp.status_code == 401


def test_delete_org_installation_returns_503_when_github_unreachable(db, acme_org):
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=acme_org["org"].id
    )
    with patch(
        "src.routers.installations.github_app.delete_installation",
        side_effect=httpx.RequestError("connection failed"),
    ):
        resp = _client(db, acme_org["admin"]).delete("/orgs/acme/installations/42")
    assert resp.status_code == 503
    assert installation_repo.get_by_installation_id_for_org(db, org_id=acme_org["org"].id, installation_id=42) is not None


def test_sync_org_installation_captures_granted_permissions(db, acme_org):
    with patch(
        "src.routers.installations.github_app.get_installation",
        return_value={
            "account": {"login": "acme", "type": "Organization", "id": 4242},
            "permissions": {"issues": "write", "contents": "read", "metadata": "read"},
        },
    ):
        resp = _client(db, acme_org["admin"]).post(
            "/orgs/acme/installations/sync",
            json={"account_login": "acme", "account_type": "Organization", "installation_id": 7},
        )
    assert resp.status_code == 200
    row = installation_repo.list_for_org(db, org_id=acme_org["org"].id)[0]
    assert row.granted_permissions == {"issues": "write", "contents": "read", "metadata": "read"}
    assert row.permissions_synced_at is not None


def test_list_org_installations_reports_blocked_features(db, acme_org):
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app",
        installation_id=42, org_id=acme_org["org"].id,
    )
    installation_repo.update_permissions(
        db, installation_id=42, permissions={"pull_requests": "write", "metadata": "read"}
    )

    resp = _client(db, acme_org["admin"]).get("/orgs/acme/installations")
    assert resp.status_code == 200
    data = resp.json()[0]
    assert data["permissions_synced_at"] is not None
    blocked = {b["feature"] for b in data["blocked_features"]}
    # pull_requests: write is granted -> stale_pr_nudges not blocked; others still are.
    assert "stale_pr_nudges" not in blocked
    assert "bulk_branch_protection" in blocked


def test_list_installations_never_permission_checked_has_empty_blocked_features(db, acme_org):
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app",
        installation_id=42, org_id=acme_org["org"].id,
    )
    resp = _client(db, acme_org["admin"]).get("/orgs/acme/installations")
    data = resp.json()[0]
    assert data["permissions_synced_at"] is None
    assert data["blocked_features"] == []


def test_list_org_installations_includes_every_automation_with_requirements(db, acme_org):
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app",
        installation_id=42, org_id=acme_org["org"].id,
    )
    installation_repo.update_permissions(db, installation_id=42, permissions={"actions": "write", "metadata": "read"})

    data = _client(db, acme_org["admin"]).get("/orgs/acme/installations").json()[0]
    by_feature = {a["feature"]: a for a in data["automations"]}
    assert set(by_feature) == set(app_permissions.FEATURE_PERMISSIONS)
    assert by_feature["workflow_dispatch"]["required"] == {"actions": "write"}
    assert by_feature["workflow_dispatch"]["missing"] == {}
    assert by_feature["fix_this"]["missing"] == {"administration": "write"}


def test_list_installations_never_checked_reports_requirements_but_nothing_missing(db, acme_org):
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app",
        installation_id=42, org_id=acme_org["org"].id,
    )
    data = _client(db, acme_org["admin"]).get("/orgs/acme/installations").json()[0]
    assert data["permissions_synced_at"] is None
    assert data["automations"] and all(a["missing"] == {} and a["required"] for a in data["automations"])


def test_refresh_org_installation_permissions_updates_and_audits(db, acme_org):
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app",
        installation_id=42, org_id=acme_org["org"].id,
    )
    with patch(
        "src.routers.installations.github_app.get_installation",
        return_value={"permissions": {"issues": "write", "metadata": "read"}},
    ):
        resp = _client(db, acme_org["admin"]).post("/orgs/acme/installations/42/refresh-permissions")

    assert resp.status_code == 200
    body = resp.json()
    assert body["permissions_synced_at"] is not None
    assert "file_as_issue" not in {b["feature"] for b in body["blocked_features"]}
    row = installation_repo.get_by_installation_id_for_org(db, org_id=acme_org["org"].id, installation_id=42)
    assert row.granted_permissions == {"issues": "write", "metadata": "read"}
    assert db.query(AuditLog).filter(AuditLog.action == "installation.permissions_refreshed").count() == 1


def test_refresh_org_installation_permissions_requires_admin(db, acme_org):
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app",
        installation_id=42, org_id=acme_org["org"].id,
    )
    with patch("src.routers.installations.github_app.get_installation") as mock_get:
        resp = _client(db, acme_org["member"]).post("/orgs/acme/installations/42/refresh-permissions")
    assert resp.status_code == 403
    mock_get.assert_not_called()


def test_refresh_org_installation_permissions_404_for_unknown_installation(db, acme_org):
    resp = _client(db, acme_org["admin"]).post("/orgs/acme/installations/999/refresh-permissions")
    assert resp.status_code == 404


def test_refresh_org_installation_permissions_502_when_github_returns_no_permissions(db, acme_org):
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app",
        installation_id=42, org_id=acme_org["org"].id,
    )
    with patch("src.routers.installations.github_app.get_installation", return_value={"account": {}}):
        resp = _client(db, acme_org["admin"]).post("/orgs/acme/installations/42/refresh-permissions")
    assert resp.status_code == 502


def test_refresh_personal_installation_permissions_only_for_owner(db):
    owner = _make_user(db, "owner@e.com", github_login="owner", github_user_id=4242)
    other = _make_user(db, "other@e.com", github_login="other", github_user_id=5151)
    with _mock_installation("owner", "User"):
        _client(db, owner).post(
            "/me/installations/sync",
            json={"account_login": "owner", "account_type": "User", "installation_id": 77},
        )
    with patch(
        "src.routers.installations.github_app.get_installation",
        return_value={"permissions": {"administration": "write"}},
    ):
        ok = _client(db, owner).post("/me/installations/77/refresh-permissions")
        denied = _client(db, other).post("/me/installations/77/refresh-permissions")

    assert ok.status_code == 200
    assert "fix_this" not in {b["feature"] for b in ok.json()["blocked_features"]}
    assert denied.status_code == 404


def test_sync_org_installation_bootstrap_refuses_a_login_now_owned_by_a_different_github_org(db):
    old = org_repo.get_or_create(db, github_login="acme", github_org_id=1)
    me = _make_user(db, "newowner@e.com", github_login="newowner")
    with (
        _mock_installation("acme", "Organization", account_id=2),
        patch("src.routers.installations.github_app.get_installation_token", return_value="itok"),
        patch("src.routers.installations.github_app.get_org_membership_role", return_value="admin"),
    ):
        resp = _client(db, me).post(
            "/orgs/acme/installations/sync",
            json={"account_login": "acme", "account_type": "Organization", "installation_id": 7},
        )
    assert resp.status_code == 409
    assert org_membership_repo.get(db, old.id, me.id) is None


def test_sync_org_installation_bootstrap_requires_the_installation_to_report_an_org_id(db):
    me = _make_user(db, "founder2@e.com", github_login="founder2")
    with (
        _mock_installation("acme", "Organization", account_id=None),
        patch("src.routers.installations.github_app.get_installation_token", return_value="itok"),
        patch("src.routers.installations.github_app.get_org_membership_role", return_value="admin"),
    ):
        resp = _client(db, me).post(
            "/orgs/acme/installations/sync",
            json={"account_login": "acme", "account_type": "Organization", "installation_id": 7},
        )
    assert resp.status_code == 502
    assert org_repo.get_by_login(db, "acme") is None


def test_sync_org_installation_known_admin_cannot_attach_an_installation_of_a_different_github_org(db, acme_org):
    acme_org["org"].github_org_id = 1
    db.commit()
    with _mock_installation("acme", "Organization", account_id=2):
        resp = _client(db, acme_org["admin"]).post(
            "/orgs/acme/installations/sync",
            json={"account_login": "acme", "account_type": "Organization", "installation_id": 7},
        )
    assert resp.status_code == 409
    with _mock_installation("acme", "Organization", account_id=1):
        resp = _client(db, acme_org["admin"]).post(
            "/orgs/acme/installations/sync",
            json={"account_login": "acme", "account_type": "Organization", "installation_id": 7},
        )
    assert resp.status_code == 200


def _sync_as_known_admin(db, acme_org, *, role, github_login="admin-gh", account_id=77):
    if github_login is not None:
        db.query(User).filter(User.id == acme_org["admin"].id).update({"github_login": github_login})
        db.commit()
    with (
        _mock_installation("acme", "Organization", account_id=account_id),
        patch("src.routers.installations.github_app.get_installation_token", return_value="itok"),
        patch("src.routers.installations.github_app.get_org_membership_role", return_value=role),
    ):
        return _client(db, acme_org["admin"]).post(
            "/orgs/acme/installations/sync",
            json={"account_login": "acme", "account_type": "Organization", "installation_id": 7},
        )


def test_sync_org_installation_binds_the_verified_org_id_to_a_legacy_row_for_a_live_admin(db, acme_org):
    assert acme_org["org"].github_org_id is None

    assert _sync_as_known_admin(db, acme_org, role="admin").status_code == 200

    db.refresh(acme_org["org"])
    assert acme_org["org"].github_org_id == 77


@pytest.mark.parametrize("role, github_login", [("member", "admin-gh"), (None, "admin-gh"), ("admin", None)])
def test_sync_org_installation_leaves_a_legacy_row_unbound_without_a_live_admin_check(db, acme_org, role, github_login):
    assert _sync_as_known_admin(db, acme_org, role=role, github_login=github_login).status_code == 200

    db.refresh(acme_org["org"])
    assert acme_org["org"].github_org_id is None


@pytest.mark.parametrize("role, github_login", [("admin", "admin-gh"), ("member", "admin-gh"), (None, "admin-gh"), ("admin", None)])
def test_sync_org_installation_refuses_an_id_already_held_by_another_org_whatever_the_live_check_says(
    db, acme_org, role, github_login
):
    org_repo.get_or_create(db, github_login="globex", github_org_id=77)

    assert _sync_as_known_admin(db, acme_org, role=role, github_login=github_login).status_code == 409


def test_sync_org_installation_known_admin_is_rejected_when_the_installation_reports_no_org_id(db, acme_org):
    with _mock_installation("acme", "Organization", account_id=None):
        resp = _client(db, acme_org["admin"]).post(
            "/orgs/acme/installations/sync",
            json={"account_login": "acme", "account_type": "Organization", "installation_id": 7},
        )
    assert resp.status_code == 502


@pytest.mark.parametrize("field,value", [("auth_mode", "token"), ("account_type", "Enterprise"), ("account_type", "user")])
def test_sync_rejects_values_outside_the_known_auth_modes_and_account_types(db, acme_org, field, value):
    # #1123: with no installation_id nothing checks these against GitHub, so a free string used to be stored as-is.
    body = {"account_login": "acme", "account_type": "Organization", "installation_id": 7, field: value}
    resp = _client(db, acme_org["admin"]).post("/orgs/acme/installations/sync", json=body)
    assert resp.status_code == 422


def test_personal_sync_without_an_installation_id_matches_the_login_case_insensitively(db):
    user = _make_user(db, "alice@e.com", github_login="alice", github_user_id=11)
    resp = _client(db, user).post(
        "/me/installations/sync", json={"account_login": "Alice", "account_type": "User", "auth_mode": "pat"}
    )
    assert resp.status_code == 200


def test_resyncing_after_a_personal_rename_leaves_one_row(db):
    user = _make_user(db, "me@e.com", github_login="oldname", github_user_id=4242)
    client = _client(db, user)
    body = {"account_type": "User", "auth_mode": "app", "installation_id": 93}
    with _mock_installation("oldname", "User"):
        assert client.post("/me/installations/sync", json={**body, "account_login": "oldname"}).status_code == 200
    with _mock_installation("newname", "User"):
        assert client.post("/me/installations/sync", json={**body, "account_login": "newname"}).status_code == 200

    assert [r["account_login"] for r in client.get("/me/installations").json()] == ["newname"]
