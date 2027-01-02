"""Scheduled clearing of idle Actions caches (#1290): the deletion rule, the sweep and the org controls."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.core.auth import UserOut, require_auth
from src.core.db import User, get_db
from src.repositories import automation_settings_repo, org_membership_repo, org_repo
from src.routers.automation_schedules import router as schedules_router
from src.services import automation_sweep, stale_cache_clear
from src.services.automation_sweep import run_automation_sweep

NOW = datetime(2026, 11, 23, tzinfo=timezone.utc)


def _cache(cache_id, days_idle, ref=None, key=None):
    entry = {"id": cache_id, "last_accessed_at": (NOW - timedelta(days=days_idle)).isoformat()}
    if ref is not None:
        entry["ref"] = ref
    if key is not None:
        entry["key"] = key
    return entry


class _FakeClient:
    """GitHub's cache list, oldest access first, with deletes that remove entries from it."""

    def __init__(self, caches, gone=(), default_branch=None):
        self.caches, self.gone, self.deleted, self.list_params = list(caches), set(gone), [], []
        self.default_branch = default_branch

    def request(self, method, path, params=None, json=None):
        if method == "GET" and path == "/repos/acme/api":
            return {"default_branch": self.default_branch} if self.default_branch else {}
        if method == "GET":
            self.list_params.append(params)
            page, size = (params or {}).get("page", 1), (params or {}).get("per_page", 100)
            return {"actions_caches": list(self.caches[(page - 1) * size : page * size])}
        cache_id = int(path.rsplit("/", 1)[1])
        if cache_id in self.gone:
            self.caches = [c for c in self.caches if c["id"] != cache_id]
            response = MagicMock(status_code=404)
            raise httpx.HTTPStatusError("gone", request=MagicMock(), response=response)
        self.deleted.append(cache_id)
        self.caches = [c for c in self.caches if c["id"] != cache_id]
        return {}


def test_only_caches_idle_longer_than_the_threshold_are_deleted_oldest_first():
    client = _FakeClient([_cache(1, 30), _cache(2, 9), _cache(3, 2)])

    outcome = stale_cache_clear.clear_idle_caches(client, "acme", "api", 7, NOW)
    assert (outcome.deleted, outcome.kept) == (2, 0)
    assert client.deleted == [1, 2]
    assert client.list_params[0]["sort"] == "last_accessed_at" and client.list_params[0]["direction"] == "asc"


def test_an_eligible_cache_behind_a_full_page_of_unknown_last_use_is_still_found(monkeypatch):
    monkeypatch.setattr(stale_cache_clear, "_PAGE", 2)
    client = _FakeClient([{"id": 1}, {"id": 2}, _cache(3, 30), _cache(4, 1)])

    assert stale_cache_clear.clear_idle_caches(client, "acme", "api", 7, NOW).deleted == 1
    assert client.deleted == [3]  # the unknown ones were skipped, the in-use one ended the read


def test_a_cache_already_gone_is_skipped_and_an_unknown_last_use_is_never_deleted():
    client = _FakeClient([_cache(1, 30), {"id": 2}, {"id": 3, "last_accessed_at": "not-a-date"}], gone={1})

    outcome = stale_cache_clear.clear_idle_caches(client, "acme", "api", 7, NOW)
    assert (outcome.deleted, outcome.kept) == (0, 0)
    assert client.deleted == []


def test_other_github_errors_propagate():
    client = MagicMock()
    client.request.side_effect = httpx.HTTPStatusError("boom", request=MagicMock(), response=MagicMock(status_code=500))
    with pytest.raises(httpx.HTTPStatusError):
        stale_cache_clear.clear_idle_caches(client, "acme", "api", 7, NOW)


def test_the_default_branchs_idle_caches_are_kept_and_do_not_end_the_read():
    client = _FakeClient(
        [_cache(1, 30, ref="refs/heads/main"), _cache(2, 20, ref="refs/heads/feature"), _cache(3, 2, ref="refs/heads/main")],
        default_branch="main",
    )

    outcome = stale_cache_clear.clear_idle_caches(
        client, "acme", "api", 7, NOW, keep=stale_cache_clear.KeepRules(default_branch=True)
    )

    assert (outcome.deleted, outcome.kept) == (1, 1)  # only the idle default-branch cache was spared
    assert client.deleted == [2]


def test_idle_caches_with_a_kept_key_prefix_are_spared_and_counted():
    client = _FakeClient(
        [
            _cache(1, 30, key="node-modules-abc"),
            _cache(2, 20, key="pip-cache"),
            _cache(3, 10, key="node-modules-def"),
            _cache(4, 15),  # no key: nothing to match, so it is deleted like any other idle cache
        ]
    )

    outcome = stale_cache_clear.clear_idle_caches(
        client, "acme", "api", 7, NOW, keep=stale_cache_clear.KeepRules(key_prefixes=("node-modules-",))
    )

    assert (outcome.deleted, outcome.kept) == (2, 2)
    assert client.deleted == [2, 4]


def test_an_unknown_default_branch_keeps_nothing():
    client = _FakeClient([_cache(1, 30, ref="refs/heads/main")])  # GitHub did not say which branch is the default

    outcome = stale_cache_clear.clear_idle_caches(
        client, "acme", "api", 7, NOW, keep=stale_cache_clear.KeepRules(default_branch=True)
    )

    assert outcome == stale_cache_clear.ClearResult(deleted=1, kept=0)


def test_keep_rules_are_read_from_the_saved_extra():
    rules = stale_cache_clear.KeepRules.from_extra(
        {"keep_default_branch": True, "keep_key_prefixes": [" node- ", "", 3, "build-"]}
    )

    assert rules == stale_cache_clear.KeepRules(default_branch=True, key_prefixes=("node-", "build-"))
    assert stale_cache_clear.KeepRules.from_extra(None) == stale_cache_clear.KeepRules()
    assert stale_cache_clear.KeepRules.from_extra({"keep_key_prefixes": "node-"}).key_prefixes == ()


@pytest.fixture()
def org(db):
    org = org_repo.get_or_create(db, github_login="acme")
    org.stale_cache_clear_schedule = True
    db.commit()
    automation_settings_repo.upsert(
        db, org.tenant_id, "acme/api", "stale_cache_clear", enabled=True,
        extra={"idle_days": 3, "keep_default_branch": True, "keep_key_prefixes": ["node-"]},
    )
    automation_settings_repo.upsert(db, org.tenant_id, "acme/off", "stale_cache_clear", enabled=False)
    return org


def test_the_sweep_clears_idle_caches_of_enabled_repos_with_their_threshold_and_audits_it(db, org):
    config = {"stale_cache_clear_cadence": "off"}
    outcome = stale_cache_clear.ClearResult(deleted=4, kept=2)
    with (
        patch("src.services.automation_sweep.get_config", side_effect=lambda k, d="": config.get(k, d)),
        patch("src.services.automation_sweep._has_installation", return_value=True),
        patch("src.services.automation_sweep.resolve_org_token", return_value="itok") as token,
        patch("src.services.automation_sweep.GitHubClient"),
        patch("src.services.automation_sweep.stale_cache_clear.clear_idle_caches", return_value=outcome) as clear,
    ):
        run_automation_sweep(db)

    assert [c.args[1:4] for c in clear.call_args_list] == [("acme", "api", 3)]  # only the enabled repo
    assert clear.call_args_list[0].kwargs["keep"] == stale_cache_clear.KeepRules(
        default_branch=True, key_prefixes=("node-",)
    )
    assert all(c.kwargs["client_token"] is None for c in token.call_args_list)
    db.execute(text(f"SET app.tenant_id = {int(org.tenant_id)}"))
    rows = db.execute(
        text("SELECT action, actor, payload FROM audit_logs WHERE tenant_id = :t ORDER BY id"), {"t": org.tenant_id}
    ).fetchall()
    assert ("stale_cache_clear.scheduled", "system:stale_cache_clear") in [(r[0], r[1]) for r in rows]
    sweep = next(r for r in rows if r[0] == "stale_cache_clear.sweep")
    assert '"deleted": 4' in str(sweep[2]) and '"kept": 2' in str(sweep[2])


def _user(db, email):
    user = User(email=email, name=None, password_hash=None, is_workspace_admin=False, email_verified=True)
    db.add(user)
    db.commit()
    db.refresh(user)
    return UserOut(id=user.id, email=user.email, name=None, is_workspace_admin=False)


def test_org_controls_save_the_schedule_and_each_repos_idle_days(db):
    org = org_repo.get_or_create(db, github_login="acme")
    admin = _user(db, "cache-admin@e.com")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=admin.id, role="admin")
    app = FastAPI()
    app.include_router(schedules_router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[require_auth] = lambda: admin
    db.execute(text(f"SET app.user_id = {admin.id}"))
    client = TestClient(app)

    with patch("src.services.automation_sweep.get_config", return_value="off"):
        on = client.put("/orgs/acme/automation-schedules", json={"stale_cache_clear": True}).json()
        saved = client.put(
            "/orgs/acme/repos/acme/Api/automation/stale-cache-clear", json={"enabled": True, "idle_days": 14}
        )
        too_long = client.put(
            "/orgs/acme/repos/acme/api/automation/stale-cache-clear", json={"enabled": True, "idle_days": 365}
        )
        listed = client.get("/orgs/acme/automation-schedules").json()

    assert (on["stale_cache_clear"]["effective"], on["stale_cache_clear"]["cadence"]) == (True, "weekly")
    assert on["pr_nudges"]["enabled"] is None  # only the sent field changed
    assert saved.status_code == 200 and too_long.status_code == 422
    assert listed["stale_cache_repos"] == {"acme/api": 14}


def test_a_repo_setting_saves_the_keep_rules_and_an_older_client_cannot_reset_them(db):
    org = org_repo.get_or_create(db, github_login="acme")
    admin = _user(db, "keep-admin@e.com")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=admin.id, role="admin")
    app = FastAPI()
    app.include_router(schedules_router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[require_auth] = lambda: admin
    db.execute(text(f"SET app.user_id = {admin.id}"))
    client = TestClient(app)
    url = "/orgs/acme/repos/acme/api/automation/stale-cache-clear"

    saved = client.put(
        url, json={"enabled": True, "idle_days": 7, "keep_default_branch": True, "keep_key_prefixes": [" node- ", "node-", "build-"]}
    )

    assert saved.status_code == 200
    assert saved.json()["keep_default_branch"] is True and saved.json()["keep_key_prefixes"] == ["node-", "build-"]
    # The card sends only enabled/idle_days: the saved keep rules survive that save.
    assert client.put(url, json={"enabled": True, "idle_days": 9}).status_code == 200
    row = automation_settings_repo.get(db, org.tenant_id, "acme/api", "stale_cache_clear")
    assert row.extra == {"idle_days": 9, "keep_default_branch": True, "keep_key_prefixes": ["node-", "build-"]}
    assert client.put(url, json={"enabled": True, "idle_days": 7, "keep_key_prefixes": [" "]}).status_code == 422


def test_the_preview_applies_the_repos_saved_keep_rules(db):
    org = org_repo.get_or_create(db, github_login="acme")
    admin = _user(db, "preview-keep@e.com")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=admin.id, role="admin")
    automation_settings_repo.upsert(
        db, org.tenant_id, "acme/api", "stale_cache_clear", enabled=True,
        extra={"idle_days": 7, "keep_default_branch": True, "keep_key_prefixes": ["node-"]},
    )
    app = FastAPI()
    app.include_router(schedules_router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[require_auth] = lambda: admin
    db.execute(text(f"SET app.user_id = {admin.id}"))
    github = _FakeClient(
        [
            {**_cache(1, 30, ref="refs/heads/main"), "size_in_bytes": 100},
            {**_cache(2, 20, key="node-modules-x"), "size_in_bytes": 50},
            {**_cache(3, 10, ref="refs/heads/feature"), "size_in_bytes": 10},
        ],
        default_branch="main",
    )

    with (
        patch("src.routers.automation_schedules.resolve_org_token", return_value="itok"),
        patch("src.routers.automation_schedules.GitHubClient", return_value=github),
    ):
        body = TestClient(app).get(
            "/orgs/acme/repos/acme/api/automation/stale-cache-clear/preview", params={"idle_days": 7}
        ).json()

    assert body == {"count": 1, "bytes": 10, "capped": False, "can_delete": True}


def test_the_preview_counts_what_would_be_deleted_and_writes_nothing(db):
    org = org_repo.get_or_create(db, github_login="acme")
    admin = _user(db, "preview-admin@e.com")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=admin.id, role="admin")
    app = FastAPI()
    app.include_router(schedules_router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[require_auth] = lambda: admin
    db.execute(text(f"SET app.user_id = {admin.id}"))
    github = _FakeClient([{**_cache(1, 3000), "size_in_bytes": 100}, {**_cache(2, 2000), "size_in_bytes": 50}])
    url = "/orgs/acme/repos/acme/api/automation/stale-cache-clear/preview"

    with (
        patch("src.routers.automation_schedules.resolve_org_token", return_value="itok") as token,
        patch("src.routers.automation_schedules.GitHubClient", return_value=github),
    ):
        body = TestClient(app).get(url, params={"idle_days": 7}).json()

    assert body == {"count": 2, "bytes": 150, "capped": False, "can_delete": True}
    assert github.deleted == []
    assert token.call_args.kwargs["client_token"] is None and token.call_args.kwargs["allow_client_token"] is False
    assert db.execute(text("SELECT COUNT(*) FROM audit_logs")).scalar() == 0


def test_the_preview_says_when_the_app_cannot_delete(db):
    org = org_repo.get_or_create(db, github_login="acme")
    admin = _user(db, "preview-perms@e.com")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=admin.id, role="admin")
    app = FastAPI()
    app.include_router(schedules_router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[require_auth] = lambda: admin
    db.execute(text(f"SET app.user_id = {admin.id}"))
    row = MagicMock(granted_permissions={"actions": "read"})

    with (
        patch("src.routers.automation_schedules.resolve_org_token", return_value="itok"),
        patch("src.routers.automation_schedules.GitHubClient", return_value=_FakeClient([])),
        patch("src.routers.automation_schedules.installation_repo.get_for_org", return_value=row),
    ):
        body = TestClient(app).get("/orgs/acme/repos/acme/api/automation/stale-cache-clear/preview").json()

    assert body["can_delete"] is False


def test_the_preview_reports_a_missing_installation_and_a_github_error(db):
    org = org_repo.get_or_create(db, github_login="acme")
    admin = _user(db, "preview-errors@e.com")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=admin.id, role="admin")
    app = FastAPI()
    app.include_router(schedules_router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[require_auth] = lambda: admin
    db.execute(text(f"SET app.user_id = {admin.id}"))
    client = TestClient(app)
    url = "/orgs/acme/repos/acme/api/automation/stale-cache-clear/preview"

    missing = client.get(url)
    assert missing.status_code == 400 and "personal access token" not in missing.json()["detail"]

    github = MagicMock()
    github.request.side_effect = httpx.RequestError("down", request=MagicMock())
    with (
        patch("src.routers.automation_schedules.resolve_org_token", return_value="itok"),
        patch("src.routers.automation_schedules.GitHubClient", return_value=github),
    ):
        assert client.get(url).status_code == 503


def test_a_name_pattern_covers_matching_repositories_and_an_explicit_opt_out_wins(db):
    org = org_repo.get_or_create(db, github_login="acme")
    admin = _user(db, "pattern-admin@e.com")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=admin.id, role="admin")
    app = FastAPI()
    app.include_router(schedules_router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[require_auth] = lambda: admin
    db.execute(text(f"SET app.user_id = {admin.id}"))
    client = TestClient(app)
    body = {"automation": "stale_cache_clear", "pattern": "svc-*", "enabled": True, "idle_days": 30}

    assert client.put("/orgs/acme/automation-patterns", json=body).status_code == 200
    assert client.put("/orgs/acme/automation-patterns", json={**body, "pattern": "svc"}).status_code == 422
    assert client.put("/orgs/acme/automation-patterns", json={**body, "pattern": "other/*"}).status_code == 422
    listed = client.put(
        "/orgs/acme/repos/acme/svc-legacy/automation/stale-cache-clear", json={"enabled": False}
    ) and client.get("/orgs/acme/automation-schedules").json()
    assert listed["patterns"]["stale_cache_clear"] == ["acme/svc-*"]
    assert listed["excluded_repos"]["stale_cache_clear"] == ["acme/svc-legacy"]
    assert listed["stale_cache_patterns"] == {"acme/svc-*": 30}
    assert listed["stale_cache_repos"] == {}

    github = MagicMock()
    github.request_paginated.return_value = [
        {"full_name": "Acme/svc-new"}, {"full_name": "acme/svc-legacy"}, {"full_name": "acme/web"},
        {"full_name": "acme/svc-old", "archived": True}, {"full_name": "elsewhere/svc-x"},
    ]
    rows = automation_sweep._enabled_rows(db, org.tenant_id, "stale_cache_clear")
    targets = automation_sweep._targets(rows, github, "Acme")
    assert [(t.repo, t.extra["idle_days"]) for t in targets] == [("acme/svc-new", 30)]

    restored = client.delete("/orgs/acme/repos/acme/svc-legacy/automation/stale_cache_clear/exclusion")
    assert restored.status_code == 200 and restored.json()["excluded_repos"]["stale_cache_clear"] == []
    rows = automation_sweep._enabled_rows(db, org.tenant_id, "stale_cache_clear")
    assert "acme/svc-legacy" in [t.repo for t in automation_sweep._targets(rows, github, "Acme")]

    client.put("/orgs/acme/automation-patterns", json={**body, "enabled": False})
    assert automation_sweep._enabled_rows(db, org.tenant_id, "stale_cache_clear") == []
