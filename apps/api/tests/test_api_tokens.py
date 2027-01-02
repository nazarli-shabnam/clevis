"""Tests for API tokens, the machine score endpoints, the score badge and the CI action script."""

import http.client
import importlib.util
import json
import ssl
import threading
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import anyio
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event, text

from src.core.auth import UserOut, require_auth
from src.core.db import ApiToken, AuditLog, User, get_db
from src.repositories import api_token_repo, org_membership_repo, org_repo, scan_results_repo
from src.routers.api_tokens import router as tokens_router

CHECKS = [
    {"id": "repository_secret_scanning_enabled", "title": "Secret scanning", "status": "fail", "value": {"secret": "x"}},
    {"id": "organization_members_mfa_required", "title": "MFA", "status": "pass", "value": True},
]


def _make_user(db, email: str) -> UserOut:
    user = User(email=email, name=None, password_hash=None, is_workspace_admin=False)
    db.add(user)
    db.commit()
    db.refresh(user)
    return UserOut(id=user.id, email=user.email, name=user.name, is_workspace_admin=False)


def _client(db, user=None):
    app = FastAPI()
    app.include_router(tokens_router)
    app.dependency_overrides[get_db] = lambda: db
    if user is not None:
        app.dependency_overrides[require_auth] = lambda: user
        db.execute(text(f"SET app.user_id = {user.id}"))
    return TestClient(app)


@pytest.fixture()
def acme(db):
    admin = _make_user(db, "tok-admin@e.com")
    member = _make_user(db, "tok-member@e.com")
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=admin.id, role="admin")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=member.id, role="member")
    return {"org": org, "admin": admin, "member": member}


def _new_token(db, acme) -> str:
    resp = _client(db, acme["admin"]).post("/orgs/acme/api-tokens", json={"name": "ci"})
    assert resp.status_code == 201
    return resp.json()["token"]


@pytest.fixture(autouse=True)
def _reset_badge_state():
    from src.core import rate_limit
    from src.routers import api_tokens

    api_tokens._badge_cache.clear()
    rate_limit._account_buckets.clear()
    yield
    api_tokens._badge_cache.clear()
    rate_limit._account_buckets.clear()


def _scan(db, org, score=80, checks=CHECKS):
    scan_results_repo.insert(
        db, owner="acme", score=score, total_checks=len(checks), failed_checks=1, checks=checks, tenant_id=org.tenant_id
    )


def _age_scans(db, minutes):
    db.execute(text("UPDATE scan_results SET created_at = now() - make_interval(mins => :m)"), {"m": minutes})
    db.expire_all()


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


# --- management ---

def test_create_returns_the_token_once_and_stores_only_its_hash(db, acme):
    resp = _client(db, acme["admin"]).post("/orgs/acme/api-tokens", json={"name": "ci"})

    body = resp.json()
    assert body["token"].startswith("clv_") and body["scope"] == "read"
    row = db.get(ApiToken, body["id"])
    assert row.token_hash == api_token_repo.hash_token(body["token"])
    assert body["token"] not in json.dumps({"hash": row.token_hash, "prefix": row.prefix})
    listing = _client(db, acme["admin"]).get("/orgs/acme/api-tokens").json()
    assert "token" not in listing[0] and listing[0]["prefix"] == body["token"][:8]
    log = db.query(AuditLog).filter(AuditLog.action == "api_token.created").one()
    assert body["token"] not in log.payload


def test_create_rejects_a_blank_name_and_strips_surrounding_spaces(db, acme):
    client = _client(db, acme["admin"])
    assert client.post("/orgs/acme/api-tokens", json={"name": "   "}).status_code == 422
    resp = client.post("/orgs/acme/api-tokens", json={"name": "  ci  "})
    assert resp.status_code == 201 and resp.json()["name"] == "ci"


def test_management_requires_org_admin(db, acme):
    client = _client(db, acme["member"])
    assert client.post("/orgs/acme/api-tokens", json={"name": "ci"}).status_code == 403
    assert client.get("/orgs/acme/api-tokens").status_code == 403


def test_api_token_creation_takes_the_tenant_lock_before_counting(db, acme):
    # The cap is a read-then-insert: without a per-tenant lock two concurrent creates both read a count under it.
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    bind = db.get_bind()
    event.listen(bind, "before_cursor_execute", record)
    try:
        assert _client(db, acme["admin"]).post("/orgs/acme/api-tokens", json={"name": "ci"}).status_code == 201
    finally:
        event.remove(bind, "before_cursor_execute", record)

    lock = next(i for i, s in enumerate(statements) if "pg_advisory_xact_lock" in s and "api_tokens" in s)
    count = next(i for i, s in enumerate(statements) if "FROM api_tokens" in s)
    assert lock < count


def test_active_token_cap(db, acme):
    client = _client(db, acme["admin"])
    for i in range(20):
        assert client.post("/orgs/acme/api-tokens", json={"name": f"t{i}"}).status_code == 201
    assert client.post("/orgs/acme/api-tokens", json={"name": "extra"}).status_code == 409


def test_revoked_token_stops_working_and_revoke_is_audited(db, acme):
    token = _new_token(db, acme)
    _scan(db, acme["org"])
    machine = _client(db)
    assert machine.get("/api/v1/orgs/acme/score", headers=_bearer(token)).status_code == 200

    token_id = _client(db, acme["admin"]).get("/orgs/acme/api-tokens").json()[0]["id"]
    assert _client(db, acme["admin"]).delete(f"/orgs/acme/api-tokens/{token_id}").status_code == 204

    assert _client(db).get("/api/v1/orgs/acme/score", headers=_bearer(token)).status_code == 401
    assert db.query(AuditLog).filter(AuditLog.action == "api_token.revoked").count() == 1
    assert _client(db, acme["admin"]).delete("/orgs/acme/api-tokens/99999").status_code == 404


# --- machine endpoints ---

def test_score_returns_latest_scan_without_check_values(db, acme):
    token = _new_token(db, acme)
    _scan(db, acme["org"], score=50)
    _scan(db, acme["org"], score=80)

    resp = _client(db).get("/api/v1/orgs/acme/score", headers=_bearer(token))

    assert resp.status_code == 200
    body = resp.json()
    assert body["score"] == 80 and body["org"] == "acme"
    assert [c["status"] for c in body["checks"]] == ["fail", "pass"]
    assert all(set(c) == {"id", "title", "status", "waived", "scored"} for c in body["checks"])  # no per-check values
    assert db.query(ApiToken).one().last_used_at is not None


def test_score_marks_a_waived_check_as_waived_and_unscored(db, acme):
    token = _new_token(db, acme)
    _waived_scan(db, acme["org"])  # a real, active waiver: a bare "waived" stamp with no waiver behind it counts as lapsed

    body = _client(db).get("/api/v1/orgs/acme/score", headers=_bearer(token)).json()

    by_id = {c["id"]: c for c in body["checks"]}
    assert by_id["repository_secret_scanning_enabled"]["status"] == "fail"
    assert (by_id["repository_secret_scanning_enabled"]["waived"], by_id["repository_secret_scanning_enabled"]["scored"]) == (True, False)
    assert (by_id["organization_members_mfa_required"]["waived"], by_id["organization_members_mfa_required"]["scored"]) == (False, True)


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer clv_nope"}, {"Authorization": "Basic abc"}, {"Authorization": "Bearer "}])
def test_score_rejects_missing_or_unknown_credentials(db, acme, headers):
    _scan(db, acme["org"])
    assert _client(db).get("/api/v1/orgs/acme/score", headers=headers).status_code == 401


def test_token_cannot_read_another_orgs_score(db, acme):
    token = _new_token(db, acme)
    other = org_repo.get_or_create(db, github_login="other")
    scan_results_repo.insert(db, owner="other", score=10, total_checks=1, failed_checks=1, checks=[], tenant_id=other.tenant_id)

    assert _client(db).get("/api/v1/orgs/other/score", headers=_bearer(token)).status_code == 404


def test_session_jwt_style_bearer_is_not_accepted_as_an_api_token(db, acme):
    _scan(db, acme["org"])
    assert _client(db).get("/api/v1/orgs/acme/score", headers=_bearer("eyJhbGciOi.fake.jwt")).status_code == 401


def test_score_404_before_any_scan(db, acme):
    token = _new_token(db, acme)
    assert _client(db).get("/api/v1/orgs/acme/score", headers=_bearer(token)).status_code == 404


def test_scan_runs_overview_persists_and_returns_it(db, acme):
    token = _new_token(db, acme)
    overview = {"owner": "acme", "score": 70, "total_checks": 2, "failed_checks": 1, "repo_count": 3, "checks": CHECKS}
    with (
        patch("src.routers.api_tokens.resolve_org_token", return_value="ghs_x"),
        patch("src.routers.analytics.get_overview", return_value=overview),
    ):
        resp = _client(db).post("/api/v1/orgs/acme/scan", headers=_bearer(token))

    assert resp.status_code == 200 and resp.json()["score"] == 70
    assert resp.json()["reused"] is False and resp.json()["scan_age_seconds"] < 60  # run for this request
    assert scan_results_repo.latest_with_checks(db, "acme", acme["org"].tenant_id)["score"] == 70


def test_a_scan_that_just_finished_is_returned_instead_of_scanning_again(db, acme):
    token = _new_token(db, acme)
    _scan(db, acme["org"], score=88)
    with (
        patch("src.routers.api_tokens.resolve_org_token", return_value="ghs_x") as resolve,
        patch("src.routers.analytics.get_overview") as overview,
    ):
        resp = _client(db).post("/api/v1/orgs/acme/scan", headers=_bearer(token))

    assert resp.status_code == 200 and resp.json()["score"] == 88
    assert resp.json()["reused"] is True and 0 <= resp.json()["scan_age_seconds"] < 60
    overview.assert_not_called()
    resolve.assert_not_called()  # no GitHub token was even minted


def test_a_scan_older_than_the_reuse_window_is_rerun(db, acme):
    token = _new_token(db, acme)
    _scan(db, acme["org"], score=88)
    _age_scans(db, minutes=2)
    overview = {"owner": "acme", "score": 70, "total_checks": 2, "failed_checks": 1, "repo_count": 3, "checks": CHECKS}
    with (
        patch("src.routers.api_tokens.resolve_org_token", return_value="ghs_x"),
        patch("src.routers.analytics.get_overview", return_value=overview) as get_overview,
    ):
        resp = _client(db).post("/api/v1/orgs/acme/scan", headers=_bearer(token))

    assert resp.status_code == 200 and resp.json()["score"] == 70
    assert resp.json()["reused"] is False
    get_overview.assert_called_once()


def test_concurrent_scans_for_one_org_run_once(db, acme):
    import asyncio
    import threading
    import time

    import anyio

    from src.routers import api_tokens

    token = _new_token(db, acme)
    resolved = api_token_repo.resolve(db, token)
    overview = {"owner": "acme", "score": 70, "total_checks": 2, "failed_checks": 1, "repo_count": 3, "checks": CHECKS}
    scanning = threading.Event()

    def slow_overview(*_args, **_kwargs):
        scanning.set()
        time.sleep(0.2)  # long enough that the second caller arrives while the first is scanning
        return overview

    async def second_once_the_first_is_scanning():
        # Both calls share this test's one Session, which two threads must not use at once (run_scan's DB steps
        # run in worker threads). Production requests each have their own; here the second call starts only once
        # the first holds no connection, during its GitHub scan, and then has to queue behind it.
        await anyio.to_thread.run_sync(lambda: scanning.wait(10))
        return await api_tokens.run_scan("acme", resolved, db)

    async def both():
        return await asyncio.gather(api_tokens.run_scan("acme", resolved, db), second_once_the_first_is_scanning())

    api_tokens._scan_locks.clear()
    with (
        patch("src.routers.api_tokens.resolve_org_token", return_value="ghs_x"),
        patch("src.routers.analytics.get_overview", side_effect=slow_overview) as get_overview,
    ):
        first, second = asyncio.run(both())

    get_overview.assert_called_once()
    assert first.score == second.score == 70


def test_scan_without_github_credentials_is_a_400(db, acme):
    token = _new_token(db, acme)
    resp = _client(db).post("/api/v1/orgs/acme/scan", headers=_bearer(token))
    assert resp.status_code == 400


def test_score_finds_a_scan_stored_under_a_different_owner_case(db, acme):
    token = _new_token(db, acme)
    scan_results_repo.insert(
        db, owner="Acme", score=66, total_checks=1, failed_checks=0, checks=[], tenant_id=acme["org"].tenant_id
    )
    resp = _client(db).get("/api/v1/orgs/acme/score", headers=_bearer(token))
    assert resp.status_code == 200 and resp.json()["score"] == 66


# --- badge ---

def test_badge_is_opt_in_and_shows_only_the_score(db, acme):
    _scan(db, acme["org"], score=95)
    public = _client(db)
    assert public.get("/badges/acme/score.svg").status_code == 404  # off by default

    admin = _client(db, acme["admin"])
    assert admin.put("/orgs/acme/badge", json={"enabled": True}).json() == {"enabled": True}
    resp = _client(db).get("/badges/ACME/score.svg")  # login match is case-insensitive

    assert resp.status_code == 200 and resp.headers["content-type"].startswith("image/svg+xml")
    assert "95" in resp.text and "#4c1" in resp.text
    assert "max-age=300" in resp.headers["cache-control"]
    assert db.query(AuditLog).filter(AuditLog.action == "badge.enabled").count() == 1

    admin.put("/orgs/acme/badge", json={"enabled": False})
    assert _client(db).get("/badges/acme/score.svg").status_code == 404


def test_badge_setting_can_be_read_by_an_admin_but_not_a_member(db, acme):
    admin = _client(db, acme["admin"])
    assert admin.get("/orgs/acme/badge").json() == {"enabled": False}
    admin.put("/orgs/acme/badge", json={"enabled": True})
    assert admin.get("/orgs/acme/badge").json() == {"enabled": True}
    assert _client(db, acme["member"]).get("/orgs/acme/badge").status_code == 403


def test_badge_reads_are_cached_and_opting_out_takes_effect_at_once(db, acme):
    _scan(db, acme["org"], score=95)
    admin = _client(db, acme["admin"])
    admin.put("/orgs/acme/badge", json={"enabled": True})
    public = _client(db)
    assert "95" in public.get("/badges/acme/score.svg").text

    _scan(db, acme["org"], score=40)  # newer scan, but the cached answer is still served
    assert "95" in public.get("/badges/acme/score.svg").text

    admin.put("/orgs/acme/badge", json={"enabled": False})  # invalidates the cache entry
    assert public.get("/badges/acme/score.svg").status_code == 404


def test_badge_cache_misses_are_rate_limited_per_ip_not_per_org(db, acme):
    public = _client(db)
    codes = [public.get(f"/badges/org-{i}/score.svg").status_code for i in range(62)]
    assert codes[:60] == [404] * 60
    assert codes[60:] == [429, 429]  # cycling through org names doesn't dodge the limit
    assert public.get("/badges/org-0/score.svg").status_code == 404  # cached answers stay free


def test_badge_404s_look_identical_for_unknown_and_disabled_orgs(db, acme):
    _scan(db, acme["org"], score=90)  # scanned, but the badge was never enabled
    a = _client(db).get("/badges/acme/score.svg")
    b = _client(db).get("/badges/does-not-exist/score.svg")
    assert (a.status_code, a.text) == (b.status_code, b.text) == (404, a.text)


def test_an_enabled_badge_with_no_scan_is_a_valid_unknown_image(db, acme):
    _client(db, acme["admin"]).put("/orgs/acme/badge", json={"enabled": True})  # enabled but never scanned

    resp = _client(db).get("/badges/acme/score.svg")

    assert resp.status_code == 200 and resp.headers["content-type"].startswith("image/svg+xml")
    assert "unknown" in resp.text and "#9f9f9f" in resp.text


@pytest.mark.parametrize(
    ("score", "label", "color"),
    [
        (100, "100", "#4c1"),
        (90, "90", "#4c1"),
        (89, "89", "#dfb317"),
        (70, "70", "#dfb317"),
        (69, "69", "#e05d44"),
        (0, "0", "#e05d44"),
        (None, "unknown", "#9f9f9f"),
    ],
)
def test_badge_colour_thresholds(score, label, color):
    from src.routers import api_tokens

    svg = api_tokens._badge_svg(score)

    assert f">{label}</text>" in svg
    assert f'fill="{color}"' in svg


def test_badge_can_show_how_old_the_score_is(db, acme):
    _scan(db, acme["org"], score=88)
    db.execute(text("UPDATE scan_results SET created_at = now() - interval '12 days'"))
    db.commit()
    _client(db, acme["admin"]).put("/orgs/acme/badge", json={"enabled": True})

    plain = _client(db).get("/badges/acme/score.svg").text
    aged = _client(db).get("/badges/acme/score.svg?age=1").text

    assert "88" in plain and "ago" not in plain
    assert "88 - 12d ago" in aged


def test_badge_age_label_units():
    from datetime import datetime, timedelta, timezone

    from src.routers import api_tokens

    now = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
    assert api_tokens._age_label(now - timedelta(days=3, hours=5), now) == "3d ago"
    assert api_tokens._age_label(now - timedelta(hours=7), now) == "7h ago"
    assert api_tokens._age_label(now - timedelta(minutes=5), now) == "just now"
    assert api_tokens._age_label(now + timedelta(hours=1), now) == "just now"


def test_badge_setting_requires_admin(db, acme):
    assert _client(db, acme["member"]).put("/orgs/acme/badge", json={"enabled": True}).status_code == 403


# --- CI action script ---

def _load_check():
    path = Path(__file__).resolve().parents[3] / "actions" / "clevis-score" / "check.py"
    spec = importlib.util.spec_from_file_location("clevis_score_check", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_action_evaluate_ignores_a_waived_named_check():
    check = _load_check()
    data = {"score": 100, "checks": [{"id": "a", "title": "A", "status": "fail", "waived": True, "scored": False}]}
    assert check.evaluate(data, 0, ["a"]) == []


def test_action_evaluate_threshold_and_named_checks():
    check = _load_check()
    data = {"score": 80, "checks": [{"id": "a", "title": "A", "status": "fail"}, {"id": "b", "title": "B", "status": "pass"}]}

    assert check.evaluate(data, 80, []) == []
    assert "below the threshold" in check.evaluate(data, 90, [])[0]
    assert "'a'" in check.evaluate(data, 0, ["a", "b"])[0] and len(check.evaluate(data, 0, ["a", "b"])) == 1
    assert "not found" in check.evaluate(data, 0, ["missing"])[0]
    assert check.evaluate({"checks": []}, 0, []) == ["response did not contain a numeric score"]


def test_action_max_scan_age(capsys):
    check = _load_check()
    env = {"CLEVIS_API_URL": "https://c.example", "CLEVIS_ORG": "acme", "CLEVIS_TOKEN": "clv_x", "CLEVIS_THRESHOLD": "75"}
    old = {"score": 80, "checks": [], "scan_age_seconds": 3601}

    with patch.object(check, "fetch_score", return_value=old) as fetch:
        for unset in ({}, {"CLEVIS_MAX_SCAN_AGE": ""}):
            assert check.main({**env, **unset}) == 0
        assert check.main({**env, "CLEVIS_MAX_SCAN_AGE": "3601"}) == 0
        capsys.readouterr()
        assert check.main({**env, "CLEVIS_MAX_SCAN_AGE": "3600"}) == 1
        assert "::error::Clevis gate failed: the scan is 3601 s old" in capsys.readouterr().out

        fetch.reset_mock()
        assert check.main({**env, "CLEVIS_MAX_SCAN_AGE": "7 days"}) == 2
        assert capsys.readouterr().err == "max-scan-age must be an integer\n"
        fetch.assert_not_called()

    for no_age in ({"score": 80, "checks": []}, {"score": 80, "checks": [], "scan_age_seconds": None}):
        with patch.object(check, "fetch_score", return_value=no_age):
            assert check.main(env) == 0
            assert check.main({**env, "CLEVIS_MAX_SCAN_AGE": "3600"}) == 1  # fails closed
            assert "has no scan age" in capsys.readouterr().out


def test_action_rejects_mistyped_refresh_and_impossible_threshold(capsys):
    check = _load_check()
    env = {"CLEVIS_API_URL": "https://c.example", "CLEVIS_ORG": "acme", "CLEVIS_TOKEN": "clv_x"}

    with patch.object(check, "fetch_score", return_value={"score": 100, "checks": []}) as fetch:
        for refresh in ("yes", "1", "ture", "true false"):
            assert check.main({**env, "CLEVIS_REFRESH": refresh}) == 2, refresh
            assert capsys.readouterr().err == 'refresh must be "true" or "false"\n'
        for threshold in ("150", "101", "-5"):
            assert check.main({**env, "CLEVIS_THRESHOLD": threshold}) == 2, threshold
            assert capsys.readouterr().err == "threshold must be from 0 to 100\n"
        fetch.assert_not_called()

        for refresh, fresh in (("", False), ("false", False), ("False", False), ("true", True), ("TRUE", True), ("True ", True)):
            fetch.reset_mock()
            assert check.main({**env, "CLEVIS_REFRESH": refresh}) == 0, refresh
            fetch.assert_called_once_with("https://c.example", "acme", "clv_x", fresh)
        for threshold in ("", "0", "100"):
            assert check.main({**env, "CLEVIS_THRESHOLD": threshold}) == 0, threshold


def test_action_main_exit_codes(tmp_path):
    check = _load_check()
    env = {"CLEVIS_API_URL": "https://c.example", "CLEVIS_ORG": "acme", "CLEVIS_TOKEN": "clv_x", "CLEVIS_THRESHOLD": "75",
           "GITHUB_OUTPUT": str(tmp_path / "out")}
    with patch.object(check, "fetch_score", return_value={"score": 80, "checks": []}) as fetch:
        assert check.main(env) == 0
        fetch.assert_called_once_with("https://c.example", "acme", "clv_x", False)
    assert (tmp_path / "out").read_text() == "score=80\n"
    (tmp_path / "out").write_text("")
    reused = {"score": 80, "checks": [], "reused": True, "scan_age_seconds": 42}
    with patch.object(check, "fetch_score", return_value=reused):
        assert check.main(env) == 0
    assert (tmp_path / "out").read_text() == "score=80\nreused=true\nscan-age-seconds=42\n"
    with patch.object(check, "fetch_score", return_value={"score": 60, "checks": []}):
        assert check.main(env) == 1
    with patch.object(check, "fetch_score", side_effect=RuntimeError("x")), pytest.raises(RuntimeError):
        check.main(env)  # unexpected errors are not swallowed into a pass
    assert check.main({**env, "CLEVIS_TOKEN": ""}) == 2
    assert check.main({**env, "CLEVIS_THRESHOLD": "abc"}) == 2


def test_action_threshold_target_uses_the_orgs_target_score(capsys):
    check = _load_check()
    env = {"CLEVIS_API_URL": "https://c.example", "CLEVIS_ORG": "acme", "CLEVIS_TOKEN": "clv_x", "CLEVIS_THRESHOLD": "target"}
    with patch.object(check, "fetch_score", return_value={"score": 80, "checks": [], "target_score": 80}):
        assert check.main(env) == 0
        assert "(threshold 80)" in capsys.readouterr().out
    with patch.object(check, "fetch_score", return_value={"score": 80, "checks": [], "target_score": 81}):
        assert check.main(env) == 1
        assert "below the threshold 81" in capsys.readouterr().out
    for unset in ({"score": 80, "checks": [], "target_score": None}, {"score": 80, "checks": []}):
        with patch.object(check, "fetch_score", return_value=unset):
            assert check.main(env) == 2
            assert "has no target score" in capsys.readouterr().err


def test_score_reports_the_orgs_target_score(db, acme):
    token = _new_token(db, acme)
    _scan(db, acme["org"])
    client = _client(db)
    assert client.get("/api/v1/orgs/acme/score", headers=_bearer(token)).json()["target_score"] is None

    acme["org"].target_score = 90
    db.commit()
    assert client.get("/api/v1/orgs/acme/score", headers=_bearer(token)).json()["target_score"] == 90
    # The reused-scan answer of POST /scan carries it too.
    reused = client.post("/api/v1/orgs/acme/scan", headers=_bearer(token)).json()
    assert (reused["reused"], reused["target_score"]) == (True, 90)


def test_action_null_score_is_exit_2_not_a_failed_gate(capsys):
    check = _load_check()
    env = {"CLEVIS_API_URL": "https://c.example", "CLEVIS_ORG": "acme", "CLEVIS_TOKEN": "clv_x", "CLEVIS_THRESHOLD": "0"}
    with patch.object(check, "fetch_score", return_value={"score": None, "checks": []}):
        assert check.main(env) == 2
    captured = capsys.readouterr()
    assert "no scored checks yet" in captured.err
    assert "None" not in captured.out + captured.err


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (b'{"detail": "No scan yet; run one with POST /scan"}', "HTTP 404: No scan yet; run one with POST /scan"),
        (rb'{"detail": "a\nb"}', "HTTP 404: a b"),
        (b"<html>nope</html>", "HTTP 404"),
        (b'{"detail": [{"msg": "x"}]}', "HTTP 404"),
        (b'{"detail": "' + b"x" * 5000 + b'"}', "HTTP 404"),
    ],
    ids=["detail", "multiline", "not-json", "non-string", "oversize"],
)
def test_action_http_errors_print_the_api_detail(body, expected, capsys):
    import io
    import urllib.error

    check = _load_check()
    env = {"CLEVIS_API_URL": "https://c.example", "CLEVIS_ORG": "acme", "CLEVIS_TOKEN": "clv_x"}
    err = urllib.error.HTTPError("https://c.example", 404, "no", {}, io.BytesIO(body))
    with patch.object(check, "fetch_score", side_effect=err):
        assert check.main(env) == 2
    assert capsys.readouterr().err.strip() == f"Clevis API returned {expected}"


def test_action_main_maps_http_and_network_errors_to_exit_2(capsys):
    import urllib.error

    check = _load_check()
    env = {"CLEVIS_API_URL": "https://c.example", "CLEVIS_ORG": "acme", "CLEVIS_TOKEN": "clv_secret"}
    http_err = urllib.error.HTTPError("https://c.example", 401, "no", {}, None)
    with patch.object(check, "fetch_score", side_effect=http_err):
        assert check.main(env) == 2
    with patch.object(check, "fetch_score", side_effect=urllib.error.URLError("down")):
        assert check.main(env) == 2
    assert "clv_secret" not in capsys.readouterr().err


@pytest.mark.parametrize(
    "error",
    [
        ConnectionResetError("reset"),
        ssl.SSLError("bad record mac"),
        http.client.IncompleteRead(b"par"),
        TimeoutError("slow"),
        json.JSONDecodeError("bad", "", 0),
    ],
)
def test_action_read_errors_exit_2_not_a_traceback_that_looks_like_a_failed_gate(error, capsys):
    check = _load_check()
    env = {"CLEVIS_API_URL": "https://c.example", "CLEVIS_ORG": "acme", "CLEVIS_TOKEN": "clv_secret"}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self):
            raise error

    with patch("urllib.request.OpenerDirector.open", return_value=_Resp()):
        assert check.main(env) == 2  # a real body-read failure, not a patched fetch_score
    err = capsys.readouterr().err
    expected = "unreadable response" if isinstance(error, json.JSONDecodeError) else "Could not reach the Clevis API"
    assert expected in err


def test_action_rejects_a_non_object_response_with_exit_2():
    check = _load_check()
    env = {"CLEVIS_API_URL": "https://c.example", "CLEVIS_ORG": "acme", "CLEVIS_TOKEN": "clv_x"}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self):
            return b"[1, 2]"

    with patch("urllib.request.OpenerDirector.open", return_value=_Resp()):
        assert check.main(env) == 2


def test_action_error_annotations_cannot_smuggle_a_second_workflow_command(capsys):
    check = _load_check()
    env = {"CLEVIS_API_URL": "https://c.example", "CLEVIS_ORG": "acme", "CLEVIS_TOKEN": "clv_x", "CLEVIS_FAIL_ON_CHECKS": "a"}
    evil = "Evil\r\n::set-output name=pwned::1\n::error::fake"
    data = {"score": 100, "checks": [{"id": "a", "title": evil, "status": "fail"}]}
    with patch.object(check, "fetch_score", return_value=data):
        assert check.main(env) == 1

    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("::")]
    assert len(lines) == 1 and lines[0].startswith("::error::Clevis gate failed: ")


def test_action_never_sends_the_token_over_plain_http_or_to_a_redirect_target(capsys):
    import urllib.error

    check = _load_check()
    base = {"CLEVIS_ORG": "acme", "CLEVIS_TOKEN": "clv_secret"}
    for url in ("http://clevis.example.com", "ftp://clevis.example.com", "clevis.example.com"):
        with patch.object(check, "fetch_score") as fetch:
            assert check.main({**base, "CLEVIS_API_URL": url}) == 2
            fetch.assert_not_called()
    check.check_api_url("http://localhost:8080")  # local dev is allowed
    check.check_api_url("https://clevis.example.com")

    # A redirect is surfaced as an HTTP error instead of being followed with the Authorization header.
    req = urllib.request.Request("https://clevis.example.com/x", headers={"Authorization": "Bearer clv_secret"})
    handler = check._NoRedirect()
    assert handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example.com/") is None
    assert "clv_secret" not in capsys.readouterr().err


# --- scope, expiry, last_used throttle, scan attribution ---

def test_token_with_an_unrecognised_scope_is_rejected_by_machine_endpoints(db, acme):
    token = _new_token(db, acme)
    _scan(db, acme["org"])
    db.execute(text("UPDATE api_tokens SET scope = 'write'"))

    machine = _client(db)
    assert machine.get("/api/v1/orgs/acme/score", headers=_bearer(token)).status_code == 403
    assert machine.post("/api/v1/orgs/acme/scan", headers=_bearer(token)).status_code == 403
    assert db.query(ApiToken).one().last_used_at is None  # a rejected token is not "used"


def test_expiring_token_works_until_it_expires_and_never_expires_by_default(db, acme):
    admin = _client(db, acme["admin"])
    expiring = admin.post("/orgs/acme/api-tokens", json={"name": "short", "expires_in_days": 7}).json()
    forever = admin.post("/orgs/acme/api-tokens", json={"name": "forever"}).json()
    assert expiring["expires_at"] is not None and forever["expires_at"] is None
    _scan(db, acme["org"])
    machine = _client(db)
    assert machine.get("/api/v1/orgs/acme/score", headers=_bearer(expiring["token"])).status_code == 200

    db.execute(text("UPDATE api_tokens SET expires_at = now() - interval '1 second' WHERE id = :id"), {"id": expiring["id"]})

    assert machine.get("/api/v1/orgs/acme/score", headers=_bearer(expiring["token"])).status_code == 401
    assert machine.get("/api/v1/orgs/acme/score", headers=_bearer(forever["token"])).status_code == 200


@pytest.mark.parametrize("days", [0, -1, 3651])
def test_expires_in_days_must_be_within_bounds(db, acme, days):
    resp = _client(db, acme["admin"]).post("/orgs/acme/api-tokens", json={"name": "ci", "expires_in_days": days})
    assert resp.status_code == 422


def test_last_used_at_is_written_at_most_once_a_minute(db, acme):
    token = _new_token(db, acme)
    _scan(db, acme["org"])
    machine = _client(db)
    machine.get("/api/v1/orgs/acme/score", headers=_bearer(token))
    first = db.query(ApiToken).one().last_used_at
    assert first is not None

    machine.get("/api/v1/orgs/acme/score", headers=_bearer(token))
    db.expire_all()
    assert db.query(ApiToken).one().last_used_at == first  # within the minute: not rewritten

    db.execute(text("UPDATE api_tokens SET last_used_at = now() - interval '2 minutes'"))
    machine.get("/api/v1/orgs/acme/score", headers=_bearer(token))
    db.expire_all()
    assert db.query(ApiToken).one().last_used_at > first - timedelta(minutes=1)


def test_scan_is_audited_under_the_token_and_so_are_its_alerts(db, acme):
    token = _new_token(db, acme)
    token_id = db.query(ApiToken).one().id
    _scan(db, acme["org"], score=90)
    _age_scans(db, minutes=5)  # old enough that the scan endpoint runs a new one instead of reusing it
    overview = {"owner": "acme", "score": 60, "total_checks": 2, "failed_checks": 1, "repo_count": 3, "checks": CHECKS}
    with (
        patch("src.routers.api_tokens.resolve_org_token", return_value="ghs_x"),
        patch("src.routers.analytics.get_overview", return_value=overview),
        patch("src.routers.analytics.notifications.notify_score_drop") as notify,
    ):
        resp = _client(db).post("/api/v1/orgs/acme/scan", headers=_bearer(token))

    assert resp.status_code == 200
    entry = db.query(AuditLog).filter(AuditLog.action == "api_token.scan").one()
    assert entry.actor == f"api_token:{token_id}"
    assert json.loads(entry.payload) == {"token_id": token_id, "score": 60, "previous_score": 90}
    assert notify.call_args.kwargs["actor"] == f"api_token:{token_id}"


def test_expired_tokens_do_not_count_toward_the_active_cap(db, acme):
    client = _client(db, acme["admin"])
    for i in range(20):
        assert client.post("/orgs/acme/api-tokens", json={"name": f"t{i}", "expires_in_days": 1}).status_code == 201
    assert client.post("/orgs/acme/api-tokens", json={"name": "extra"}).status_code == 409

    db.execute(text("UPDATE api_tokens SET expires_at = now() - interval '1 hour'"))
    db.expire_all()  # the raw UPDATE bypasses the ORM identity map

    assert client.post("/orgs/acme/api-tokens", json={"name": "extra"}).status_code == 201


def test_a_failing_scan_audit_write_does_not_fail_the_stored_scan(db, acme):
    token = _new_token(db, acme)
    overview = {"owner": "acme", "score": 70, "total_checks": 2, "failed_checks": 1, "repo_count": 3, "checks": CHECKS}
    with (
        patch("src.routers.api_tokens.resolve_org_token", return_value="ghs_x"),
        patch("src.routers.analytics.get_overview", return_value=overview),
        patch("src.routers.api_tokens.audit_repo.write", side_effect=RuntimeError("audit down")),
    ):
        resp = _client(db).post("/api/v1/orgs/acme/scan", headers=_bearer(token))

    assert resp.status_code == 200 and resp.json()["score"] == 70


@pytest.mark.parametrize("checks", [None, 5, "x", [None, 3]])
def test_action_malformed_checks_field_is_handled_without_a_traceback(checks):
    check = _load_check()
    assert check.evaluate({"score": 90, "checks": checks}, 80, []) == []
    assert "not found" in check.evaluate({"score": 90, "checks": checks}, 80, ["a"])[0]


def test_action_score_summary_line_cannot_smuggle_a_workflow_command(capsys):
    check = _load_check()
    env = {"CLEVIS_API_URL": "https://c.example", "CLEVIS_ORG": "acme", "CLEVIS_TOKEN": "clv_x"}
    with patch.object(check, "fetch_score", return_value={"score": "1\n::error::fake", "checks": []}):
        assert check.main(env) == 1  # non-numeric score fails the gate

    out_lines = capsys.readouterr().out.splitlines()
    assert not any(line.startswith("::error::fake") for line in out_lines)


def test_an_in_flight_badge_lookup_cannot_repopulate_the_cache_after_an_opt_out(db):
    """A lookup that read the old (opted-in) score before an opt-out invalidated the entry must not write
    that score back afterwards, or the badge keeps showing for up to the cache TTL."""
    from types import SimpleNamespace

    from src.routers import api_tokens

    api_tokens._badge_cache.clear()

    class _SlowDb:
        def execute(self, *_args, **_kwargs):
            api_tokens._badge_invalidate("Acme")  # the opt-out lands while this read is in flight
            return SimpleNamespace(first=lambda: SimpleNamespace(score=80, checks_json="[]", tenant_id=1, org_id=1))

    request = SimpleNamespace(client=SimpleNamespace(host="203.0.113.9"))

    assert api_tokens._badge_state(_SlowDb(), request, "Acme") == (80, None)  # this request still gets its read
    assert "acme" not in api_tokens._badge_cache  # but the stale answer is not cached


def test_an_undisturbed_badge_lookup_is_still_cached(db):
    from types import SimpleNamespace

    from src.routers import api_tokens

    api_tokens._badge_cache.clear()
    calls = []

    class _Db:
        def execute(self, *_args, **_kwargs):
            calls.append(1)
            return SimpleNamespace(first=lambda: SimpleNamespace(score=91, checks_json="[]", tenant_id=1, org_id=1))

    request = SimpleNamespace(client=SimpleNamespace(host="203.0.113.10"))

    assert api_tokens._badge_state(_Db(), request, "Quiet") == (91, None)
    assert api_tokens._badge_state(_Db(), request, "Quiet") == (91, None)
    assert len(calls) == 1


def test_token_lookup_policy_is_tied_to_the_table_owner_not_a_settable_flag(db):
    """A session setting like app.api_token_lookup can be set by any role, so the policy that lets
    resolve_api_token read api_tokens under FORCE RLS must key on identity (current_user), and the
    function must not rely on that setting."""
    qual = db.execute(
        text("SELECT qual FROM pg_policies WHERE tablename = 'api_tokens' AND policyname = 'token_lookup'")
    ).scalar()
    assert qual is not None and "current_user" in qual.lower() and "api_token_lookup" not in qual
    body = db.execute(text("SELECT prosrc || coalesce(array_to_string(proconfig, ','), '') FROM pg_proc WHERE proname = 'resolve_api_token'")).scalar()
    assert "api_token_lookup" not in body


def test_a_non_owner_session_cannot_unlock_api_tokens_by_setting_the_old_lookup_flag(db):
    if not db.execute(text("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")).scalar():
        pytest.skip("needs a superuser connection to create a throwaway role")
    from src.repositories import org_repo

    org = org_repo.get_or_create(db, github_login="lookup-flag-org")
    api_token_repo.create(db, tenant_id=org.tenant_id, name="ci", created_by="t@e.com")
    db.flush()
    db.execute(text("CREATE ROLE rls_probe_reader NOSUPERUSER NOBYPASSRLS"))
    db.execute(text("GRANT USAGE ON SCHEMA public TO rls_probe_reader"))
    db.execute(text("GRANT SELECT ON api_tokens TO rls_probe_reader"))
    db.execute(text("RESET app.tenant_id"))
    db.execute(text("SET LOCAL ROLE rls_probe_reader"))
    try:
        db.execute(text("SET app.api_token_lookup = 'on'"))
        assert db.execute(text("SELECT count(*) FROM api_tokens")).scalar() == 0
    finally:
        db.execute(text("RESET ROLE"))


def test_api_token_scan_holds_no_connection_while_queued_or_scanning_and_restores_context_to_persist(db, acme):
    from src.core import db as db_module

    token = _new_token(db, acme)
    seen = {"releases": 0}
    real_release = db_module.release_connection

    def release(session):
        real_release(session)
        seen["releases"] += 1

    def setting(name):
        return db.execute(text("SELECT current_setting(:n, true)"), {"n": name}).scalar()

    def overview(*_args, **_kwargs):
        seen["released_before_github"] = seen["releases"] >= 2  # once before the lock, once before the scan
        seen["tenant_during_github"] = setting("app.tenant_id")
        return {"owner": "acme", "score": 70, "total_checks": 2, "failed_checks": 1, "repo_count": 3, "checks": CHECKS}

    with (
        patch("src.routers.api_tokens.release_connection", release),
        patch("src.routers.api_tokens.resolve_org_token", return_value="ghs_x"),
        patch("src.routers.analytics.get_overview", side_effect=overview),
    ):
        resp = _client(db).post("/api/v1/orgs/acme/scan", headers=_bearer(token))

    assert resp.status_code == 200 and resp.json()["score"] == 70
    assert seen["released_before_github"] is True
    assert seen["tenant_during_github"] in {"", None}  # nothing leaks onto the pooled connection
    assert scan_results_repo.latest_with_checks(db, "acme", acme["org"].tenant_id)["score"] == 70


@pytest.mark.asyncio
async def test_a_connection_release_does_not_wait_for_a_worker_thread_held_by_a_pool_waiter():
    from src.routers import api_tokens as module

    limiter = anyio.to_thread.current_default_thread_limiter()
    old_total = limiter.total_tokens
    started, gate, released = threading.Event(), threading.Event(), []

    def pool_waiter():
        started.set()
        gate.wait(10)

    limiter.total_tokens = 1
    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(anyio.to_thread.run_sync, pool_waiter)
            while not started.is_set():
                await anyio.sleep(0.01)
            with patch.object(module, "release_connection", released.append), anyio.fail_after(5):
                await module._release("session")
            gate.set()
    finally:
        gate.set()
        limiter.total_tokens = old_total

    assert released == ["session"]


# --- creator leaves the org (#1020) ---

def _second_admin(db, acme):
    boss = _make_user(db, "tok-boss@e.com")
    org_membership_repo.get_or_create(db, org_id=acme["org"].id, user_id=boss.id, role="admin")
    return boss


def test_token_records_its_creator_and_is_flagged_once_the_creator_is_removed(db, acme):
    from src.repositories import tenant_repo

    boss = _second_admin(db, acme)
    _new_token(db, acme)
    row = db.query(ApiToken).one()
    assert row.created_by_user_id == acme["admin"].id
    listing = _client(db, boss).get("/orgs/acme/api-tokens").json()
    assert listing[0]["creator_left"] is False

    tenant_repo.delete_membership(db, acme["org"].tenant_id, acme["admin"].id)

    listing = _client(db, boss).get("/orgs/acme/api-tokens").json()
    assert listing[0]["creator_left"] is True and listing[0]["revoked_at"] is None  # flagged, still valid by default


def test_a_token_with_an_unknown_creator_is_never_flagged(db, acme):
    _new_token(db, acme)
    db.query(ApiToken).update({ApiToken.created_by_user_id: None})
    db.commit()
    boss = _second_admin(db, acme)
    assert _client(db, boss).get("/orgs/acme/api-tokens").json()[0]["creator_left"] is False


def test_disabled_creator_token_is_flagged_until_reenabled(db, acme):
    from datetime import datetime, timezone

    boss = _second_admin(db, acme)
    _new_token(db, acme)
    assert _client(db, boss).post("/orgs/acme/api-tokens", json={"name": "active"}).status_code == 201
    unknown_resp = _client(db, boss).post("/orgs/acme/api-tokens", json={"name": "unknown"})
    assert unknown_resp.status_code == 201
    db.query(ApiToken).filter(ApiToken.id == unknown_resp.json()["id"]).update({ApiToken.created_by_user_id: None})
    db.commit()

    def by_name():
        return {t["name"]: t for t in _client(db, boss).get("/orgs/acme/api-tokens").json()}

    tokens = by_name()
    assert tokens["ci"]["creator_left"] is False
    assert tokens["active"]["creator_left"] is False
    assert tokens["unknown"]["creator_left"] is False

    creator = db.get(User, acme["admin"].id)
    creator.disabled_at = datetime.now(timezone.utc)
    db.commit()

    tokens = by_name()
    assert tokens["ci"]["creator_left"] is True and tokens["ci"]["revoked_at"] is None
    assert tokens["active"]["creator_left"] is False
    assert tokens["unknown"]["creator_left"] is False

    creator.disabled_at = None
    db.commit()

    tokens = by_name()
    assert tokens["ci"]["creator_left"] is False
    assert tokens["active"]["creator_left"] is False
    assert tokens["unknown"]["creator_left"] is False


def test_policy_on_revokes_the_leavers_tokens_only_and_audits(db, acme):
    from src.repositories import tenant_repo

    boss = _second_admin(db, acme)
    leaver_token = _new_token(db, acme)
    boss_token = _client(db, boss).post("/orgs/acme/api-tokens", json={"name": "boss"}).json()["token"]
    resp = _client(db, boss).put("/orgs/acme/api-token-policy", json={"revoke_on_creator_leave": True})
    assert resp.json() == {"revoke_on_creator_leave": True}
    assert _client(db, boss).get("/orgs/acme/api-token-policy").json() == {"revoke_on_creator_leave": True}

    tenant_repo.delete_membership(db, acme["org"].tenant_id, acme["admin"].id)

    assert api_token_repo.resolve(db, leaver_token) is None
    assert api_token_repo.resolve(db, boss_token) is not None
    log = db.query(AuditLog).filter(AuditLog.action == "api_token.auto_revoked").one()
    assert json.loads(log.payload)["reason"] == "creator_left_org"
    assert log.target == "acme" and json.loads(log.payload)["token_name"]  # the org login, not the token name


def test_turning_the_policy_on_revokes_tokens_whose_creator_already_left_and_audits_it(db, acme):
    from src.repositories import tenant_repo

    boss = _second_admin(db, acme)
    leaver_token = _new_token(db, acme)
    boss_token = _client(db, boss).post("/orgs/acme/api-tokens", json={"name": "boss"}).json()["token"]
    unknown_token = _client(db, boss).post("/orgs/acme/api-tokens", json={"name": "unknown"}).json()["token"]
    db.query(ApiToken).filter(ApiToken.name == "unknown").update({ApiToken.created_by_user_id: None})
    db.commit()
    tenant_repo.delete_membership(db, acme["org"].tenant_id, acme["admin"].id)  # policy still off: nothing revoked
    assert api_token_repo.resolve(db, leaver_token) is not None

    assert _client(db, boss).put("/orgs/acme/api-token-policy", json={"revoke_on_creator_leave": True}).status_code == 200

    assert api_token_repo.resolve(db, leaver_token) is None
    assert api_token_repo.resolve(db, boss_token) is not None  # creator still a member
    assert api_token_repo.resolve(db, unknown_token) is not None  # unknown creator is not "departed"
    revoked = db.query(AuditLog).filter(AuditLog.action == "api_token.auto_revoked").one()
    assert revoked.target == "acme"
    assert json.loads(revoked.payload) | {"token_id": None, "token_name": None} == {
        "token_id": None, "token_name": None, "reason": "creator_left_org", "creator_user_id": acme["admin"].id,
        "when": "policy_enabled",
    }
    updated = db.query(AuditLog).filter(AuditLog.action == "api_token_policy.updated").one()
    assert json.loads(updated.payload) == {"revoke_on_creator_leave": True, "revoked_existing": 1}


def test_saving_the_policy_again_or_turning_it_off_does_not_sweep(db, acme):
    from src.repositories import tenant_repo

    boss = _second_admin(db, acme)
    leaver_token = _new_token(db, acme)
    _client(db, boss).put("/orgs/acme/api-token-policy", json={"revoke_on_creator_leave": True})
    # A departure while the policy is on is handled by the per-removal revoke; simulate one it never saw by
    # re-opening the token and saving "on" again: no catch-up, since the policy was already on.
    tenant_repo.delete_membership(db, acme["org"].tenant_id, acme["admin"].id)
    assert api_token_repo.resolve(db, leaver_token) is None
    db.query(ApiToken).update({ApiToken.revoked_at: None})
    db.commit()

    _client(db, boss).put("/orgs/acme/api-token-policy", json={"revoke_on_creator_leave": True})
    assert api_token_repo.resolve(db, leaver_token) is not None
    _client(db, boss).put("/orgs/acme/api-token-policy", json={"revoke_on_creator_leave": False})
    assert api_token_repo.resolve(db, leaver_token) is not None


def test_creating_a_token_still_works_for_a_current_member_when_the_policy_is_on(db, acme):
    _client(db, acme["admin"]).put("/orgs/acme/api-token-policy", json={"revoke_on_creator_leave": True})

    resp = _client(db, acme["admin"]).post("/orgs/acme/api-tokens", json={"name": "ci"})

    assert resp.status_code == 201


def test_policy_off_by_default_keeps_the_leavers_token_working(db, acme):
    from src.repositories import tenant_repo

    _second_admin(db, acme)
    token = _new_token(db, acme)
    assert _client(db, acme["admin"]).get("/orgs/acme/api-token-policy").json() == {"revoke_on_creator_leave": False}

    tenant_repo.delete_membership(db, acme["org"].tenant_id, acme["admin"].id)

    assert api_token_repo.resolve(db, token) is not None


def test_removing_a_member_through_the_members_route_revokes_when_opted_in(db, acme):
    from src.routers.org_memberships import router as members_router

    boss = _second_admin(db, acme)
    token = _new_token(db, acme)
    _client(db, boss).put("/orgs/acme/api-token-policy", json={"revoke_on_creator_leave": True})
    app = FastAPI()
    app.include_router(members_router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[require_auth] = lambda: boss
    db.execute(text(f"SET app.user_id = {boss.id}"))
    # Members route only manages invite-sourced rows; make the leaver's one.
    db.execute(text("UPDATE memberships SET source = 'invite' WHERE user_id = :u"), {"u": acme["admin"].id})
    db.commit()

    assert TestClient(app).delete(f"/orgs/acme/members/{acme['admin'].id}").status_code in (200, 204)

    assert api_token_repo.resolve(db, token) is None


def test_only_org_admins_can_read_or_change_the_policy(db, acme):
    member = _client(db, acme["member"])
    assert member.get("/orgs/acme/api-token-policy").status_code == 403
    assert member.put("/orgs/acme/api-token-policy", json={"revoke_on_creator_leave": True}).status_code == 403


# --- a waiver that has lapsed since the scan stops lifting the published score (#1385) ---

def _waived_scan(db, org, *, extra_failure=False):
    """Persist a scan with secret scanning waived and optionally another, unwaived failure."""
    from datetime import datetime, timedelta, timezone

    from src.core.db import CheckWaiver
    from src.services import scan_service

    w = CheckWaiver(
        tenant_id=org.tenant_id, check_id="repository_secret_scanning_enabled", repos=None, reason="r", owner="o",
        created_by="t@e.com", expires_at=datetime.now(timezone.utc) + timedelta(days=5),
    )
    db.add(w)
    db.commit()
    result = {
        "owner": "acme", "score": None, "total_checks": 0, "failed_checks": 0,
        "checks": [
            {"id": "repository_secret_scanning_enabled", "title": "Secret scanning", "status": "fail",
             "value": {"repos": ["legacy", "payments"]}, "scored": True},
            {"id": "organization_members_mfa_required", "title": "MFA", "status": "pass", "value": True, "scored": True},
        ],
    }
    if extra_failure:
        result["checks"].append(
            {"id": "repository_default_branch_protection_enabled", "title": "Branch protection",
             "status": "fail", "value": {}, "scored": True}
        )
    scan_service.persist_scan(db, result, tenant_id=org.tenant_id)
    assert result["score"] == (50 if extra_failure else 100)
    return w


@pytest.mark.parametrize("edit", ["narrow", "move", "metadata"])
def test_score_and_badge_recheck_coverage_after_waiver_edits(db, acme, edit):
    token = _new_token(db, acme)
    waiver = _waived_scan(db, acme["org"])
    _client(db, acme["admin"]).put("/orgs/acme/badge", json={"enabled": True})
    if edit == "narrow":
        waiver.repos = ["legacy"]  # payments still fails
    elif edit == "move":
        waiver.check_id = "repository_default_branch_protection_enabled"
    else:
        waiver.reason, waiver.owner = "updated reason", "new owner"
    db.commit()

    body = _client(db).get("/api/v1/orgs/acme/score", headers=_bearer(token)).json()
    expected = (100, 0, 1) if edit == "metadata" else (50, 1, 2)
    assert (body["score"], body["failed_checks"], body["total_checks"]) == expected
    secret = next(c for c in body["checks"] if c["id"] == "repository_secret_scanning_enabled")
    assert secret["waived"] == (edit == "metadata")
    assert secret["scored"] == (edit != "metadata")
    assert f'aria-label="security score: {expected[0]}"' in _client(db).get("/badges/acme/score.svg").text


def test_moving_a_waiver_does_not_waive_another_failure_until_rescan(db, acme):
    token = _new_token(db, acme)
    waiver = _waived_scan(db, acme["org"], extra_failure=True)
    waiver.check_id = "repository_default_branch_protection_enabled"
    db.commit()

    body = _client(db).get("/api/v1/orgs/acme/score", headers=_bearer(token)).json()
    assert (body["score"], body["failed_checks"], body["total_checks"]) == (33, 2, 3)
    assert all(c["scored"] and not c["waived"] for c in body["checks"])


def test_new_waiver_does_not_apply_to_an_unwaived_failure_until_rescan(db, acme):
    from src.core.db import CheckWaiver

    token = _new_token(db, acme)
    waiver = _waived_scan(db, acme["org"], extra_failure=True)
    db.add(CheckWaiver(
        tenant_id=waiver.tenant_id, check_id="repository_default_branch_protection_enabled", repos=None,
        reason="new", owner="o", created_by="t@e.com", expires_at=waiver.expires_at,
    ))
    db.commit()

    body = _client(db).get("/api/v1/orgs/acme/score", headers=_bearer(token)).json()
    assert (body["score"], body["failed_checks"], body["total_checks"]) == (50, 1, 2)
    assert [c["id"] for c in body["checks"] if c["waived"]] == ["repository_secret_scanning_enabled"]


@pytest.mark.parametrize("scored_at_scan", [False, True])
def test_edited_waiver_uses_scan_policy_even_when_all_informational_checks_were_waived(db, acme, scored_at_scan):
    from datetime import datetime, timedelta, timezone

    from src.core.db import CheckWaiver
    from src.services import scan_service

    token = _new_token(db, acme)
    org = acme["org"]
    org.score_hygiene_checks = scored_at_scan
    waiver = CheckWaiver(
        tenant_id=org.tenant_id, check_id="organization_members_2fa_enabled", repos=None, reason="r", owner="o",
        created_by="t@e.com", expires_at=datetime.now(timezone.utc) + timedelta(days=5),
    )
    db.add(waiver)
    db.commit()
    result = {
        "owner": "acme", "score": None, "total_checks": 0, "failed_checks": 0,
        "checks": [
            {"id": waiver.check_id, "title": "Member 2FA", "status": "fail", "informational": True,
             "value": {}, "scored": scored_at_scan},
            {"id": "organization_members_mfa_required", "title": "MFA", "status": "pass", "value": True, "scored": True},
        ],
    }
    scan_service.persist_scan(db, result, tenant_id=org.tenant_id)
    assert result["score"] == 100

    org.score_hygiene_checks = not scored_at_scan
    db.commit()
    before = _client(db).get("/api/v1/orgs/acme/score", headers=_bearer(token)).json()
    assert before["score_without_waivers"] == (50 if scored_at_scan else 100)

    waiver.check_id = "repository_secret_scanning_enabled"
    db.commit()
    body = _client(db).get("/api/v1/orgs/acme/score", headers=_bearer(token)).json()
    assert body["score"] == (50 if scored_at_scan else 100)
    member = next(c for c in body["checks"] if c["id"] == "organization_members_2fa_enabled")
    assert not member["waived"] and member["scored"] is scored_at_scan


@pytest.mark.parametrize("scored_at_scan", [False, True])
def test_legacy_waiver_uses_an_unwaived_informational_check_for_the_scan_policy(db, acme, scored_at_scan):
    token = _new_token(db, acme)
    org = acme["org"]
    org.score_hygiene_checks = not scored_at_scan
    db.commit()
    _scan(db, org, score=100, checks=[
        {"id": "organization_members_2fa_enabled", "title": "Member 2FA", "status": "fail", "informational": True,
         "scored": False, "waived": {"waiver_ids": [1]}},
        {"id": "repository_no_outside_collaborator_admins", "title": "Admins", "status": "pass",
         "informational": True, "scored": scored_at_scan},
        {"id": "organization_members_mfa_required", "title": "MFA", "status": "pass", "scored": True},
    ])
    body = _client(db).get("/api/v1/orgs/acme/score", headers=_bearer(token)).json()
    assert body["score"] == (66 if scored_at_scan else 100)


def test_legacy_stamp_does_not_inherit_a_later_hygiene_setting(db, acme):
    from datetime import datetime, timezone

    from src.core.db import CheckWaiver

    token = _new_token(db, acme)
    org = acme["org"]
    org.score_hygiene_checks = False
    waiver = CheckWaiver(
        tenant_id=org.tenant_id, check_id="organization_members_2fa_enabled", repos=None, reason="r", owner="o",
        created_by="t@e.com", expires_at=datetime.now(timezone.utc) + timedelta(days=5),
    )
    db.add(waiver)
    db.commit()
    _scan(db, org, score=100, checks=[
        {"id": waiver.check_id, "title": "Member 2FA", "status": "fail", "informational": True,
         "scored": False, "waived": {"waiver_ids": [waiver.id]}},
        {"id": "organization_members_mfa_required", "title": "MFA", "status": "pass", "scored": True},
    ])
    client = _client(db)
    for enabled in (False, True):
        org.score_hygiene_checks = enabled
        db.commit()
        body = client.get("/api/v1/orgs/acme/score", headers=_bearer(token)).json()
        assert (body["score"], body["score_without_waivers"]) == (100, 100)


def test_score_api_stops_counting_a_waiver_that_expired_after_the_scan(db, acme):
    from datetime import datetime, timedelta, timezone

    token = _new_token(db, acme)
    waiver = _waived_scan(db, acme["org"])
    assert _client(db).get("/api/v1/orgs/acme/score", headers=_bearer(token)).json()["score"] == 100

    waiver.expires_at = datetime.now(timezone.utc) - timedelta(hours=1)
    db.commit()
    body = _client(db).get("/api/v1/orgs/acme/score", headers=_bearer(token)).json()
    assert body["score"] == 50 and body["failed_checks"] == 1 and body["total_checks"] == 2
    assert not any(c["waived"] for c in body["checks"]) and all(c["scored"] for c in body["checks"])


def test_score_api_stops_counting_a_revoked_waiver_and_badge_follows(db, acme):
    token = _new_token(db, acme)
    waiver = _waived_scan(db, acme["org"])
    _client(db, acme["admin"]).put("/orgs/acme/badge", json={"enabled": True})
    assert "100" in _client(db).get("/badges/acme/score.svg").text

    db.delete(waiver)
    db.commit()
    from src.routers import api_tokens

    api_tokens._badge_cache.clear()
    assert _client(db).get("/api/v1/orgs/acme/score", headers=_bearer(token)).json()["score"] == 50
    assert "50" in _client(db).get("/badges/acme/score.svg").text


def test_an_active_waiver_keeps_lifting_the_score(db, acme):
    token = _new_token(db, acme)
    _waived_scan(db, acme["org"])
    assert _client(db).get("/api/v1/orgs/acme/score", headers=_bearer(token)).json()["score"] == 100


def test_score_api_reports_the_score_without_waivers_only_when_a_check_is_waived(db, acme):
    token = _new_token(db, acme)
    _scan(db, acme["org"], score=50)
    plain = _client(db).get("/api/v1/orgs/acme/score", headers=_bearer(token)).json()
    assert plain["score_without_waivers"] is None and plain["waivers_add"] is None

    _waived_scan(db, acme["org"])
    body = _client(db).get("/api/v1/orgs/acme/score", headers=_bearer(token)).json()
    assert body["score"] == 100 and body["score_without_waivers"] == 50 and body["waivers_add"] == 50


def _alert_sync(db, tenant, kind, days=0, repo="acme/private"):
    db.execute(text(f"SET app.tenant_id = {int(tenant)}"))
    db.execute(text(
        "INSERT INTO security_alert_syncs (tenant_id, repo, kind, synced_at) "
        "VALUES (:t, :repo, :kind, now() - make_interval(days => :days))"
    ), {"t": tenant, "repo": repo, "kind": kind, "days": days})


def test_alert_summary_requires_own_org_and_never_treats_missing_coverage_as_zero(db, acme):
    token = _new_token(db, acme)
    client = _client(db)
    url = "/api/v1/orgs/acme/alerts/summary"
    assert client.get(url).status_code == 401
    org_repo.get_or_create(db, github_login="other")
    assert client.get(url.replace("acme", "other"), headers=_bearer(token)).status_code == 404
    empty = {"synced": False, "severities": None}
    assert client.get(url, headers=_bearer(token)).json()["kinds"] == dict.fromkeys(("dependabot", "code_scanning"), empty)

    tenant = acme["org"].tenant_id
    _alert_sync(db, tenant, "dependabot")
    _alert_sync(db, tenant, "code_scanning", days=31)
    kinds = client.get(url, headers=_bearer(token)).json()["kinds"]
    assert kinds["code_scanning"] == empty
    assert kinds["dependabot"]["synced"]
    assert all(row["open"] == row["breaches"] == 0 for row in kinds["dependabot"]["severities"].values())
    # A second repository has only one kind synced. One fresh listing must not certify the other.
    _alert_sync(db, tenant, "code_scanning", repo="acme/second")
    assert client.get(url, headers=_bearer(token)).json()["kinds"]["dependabot"] == empty


def test_alert_summary_treats_a_webhook_only_repo_as_incomplete(db, acme):
    tenant = acme["org"].tenant_id
    token = _new_token(db, acme)
    for kind in ("dependabot", "code_scanning"):
        _alert_sync(db, tenant, kind)
    db.execute(text(
        "INSERT INTO security_alerts (tenant_id, repo, kind, number, state, severity, created_at, updated_at) "
        "VALUES (:t, 'acme/new', 'dependabot', 1, 'open', 'critical', now(), now())"
    ), {"t": tenant})
    response = _client(db).get("/api/v1/orgs/acme/alerts/summary", headers=_bearer(token))
    assert response.status_code == 200
    assert all(not kind["synced"] and kind["severities"] is None for kind in response.json()["kinds"].values())


@pytest.mark.parametrize("chained", [False, True])
def test_alert_summary_requires_fresh_listings_after_a_verified_rename(db, acme, chained):
    from src.repositories import repo_move_repo, security_alert_repo

    tenant = acme["org"].tenant_id
    token = _new_token(db, acme)
    client = _client(db)

    def coverage():
        response = client.get("/api/v1/orgs/acme/alerts/summary", headers=_bearer(token))
        assert response.status_code == 200
        return {k for k, result in response.json()["kinds"].items() if result["synced"]}

    for kind in ("dependabot", "code_scanning"):
        _alert_sync(db, tenant, kind, repo="Acme/Old")
    if chained:
        repo_move_repo.record(db, tenant, 11, "acme/middle", "acme/new")
    target = repo_move_repo.record(db, tenant, 11, "acme/old", "acme/middle" if chained else "acme/new")
    security_alert_repo.rename_repo(db, tenant, "acme/old", target)
    db.commit()
    assert coverage() == set()
    _alert_sync(db, tenant, "dependabot", repo="acme/new")
    assert coverage() == {"dependabot"}
    _alert_sync(db, tenant, "code_scanning", repo="acme/new")
    assert coverage() == {"dependabot", "code_scanning"}

    # A new alert at the old name could be a different repository. Require its own listing.
    db.execute(text(
        "INSERT INTO security_alerts (tenant_id, repo, kind, number, state, severity, created_at, updated_at) "
        "VALUES (:t, 'acme/old', 'dependabot', 1, 'open', 'critical', now(), now())"
    ), {"t": tenant})
    assert coverage() == set()


@pytest.mark.parametrize("case", ["unverified", "stale", "reused", "collision", "cycle", "transfer"])
def test_alert_summary_keeps_ambiguous_or_stale_names_in_coverage(db, acme, case):
    from src.repositories import repo_move_repo, security_alert_repo

    tenant = acme["org"].tenant_id
    token = _new_token(db, acme)
    target = "other/new" if case == "transfer" else "acme/new"
    _alert_sync(db, tenant, "dependabot", days=31, repo="acme/old")
    if case != "unverified":
        repo_move_repo.record(db, tenant, 11, "acme/old", target)
    if case == "reused":
        repo_move_repo.record(db, tenant, 22, "acme/old", "acme/elsewhere")
    if case == "collision":
        repo_move_repo.record(db, tenant, 22, "acme/other", target)
    if case == "cycle":
        repo_move_repo.record(db, tenant, 11, target, "acme/old")
    if case != "stale":
        security_alert_repo.rename_repo(db, tenant, "acme/old", target)
    for kind in ("dependabot", "code_scanning"):
        _alert_sync(db, tenant, kind, repo=target)
    response = _client(db).get("/api/v1/orgs/acme/alerts/summary", headers=_bearer(token))
    assert response.status_code == 200
    assert all(not result["synced"] for result in response.json()["kinds"].values())


def test_alert_summary_after_an_org_rename_requires_both_new_owner_listings(db, acme):
    tenant = org_repo.get_or_create(db, github_login="acme", github_org_id=81).tenant_id
    token = _new_token(db, acme)
    client = _client(db)

    def coverage():
        response = client.get("/api/v1/orgs/newco/alerts/summary", headers=_bearer(token))
        assert response.status_code == 200
        return {k for k, result in response.json()["kinds"].items() if result["synced"]}

    for kind in ("dependabot", "code_scanning"):
        _alert_sync(db, tenant, kind)
    db.commit()
    org_repo.get_or_create(db, github_login="newco", github_org_id=81)
    assert coverage() == set()
    for kind in ("dependabot", "code_scanning"):
        db.execute(text(f"SET app.tenant_id = {int(tenant)}"))
        db.execute(text(
            "INSERT INTO security_alert_syncs (tenant_id, repo, kind) VALUES (:t, 'newco/private', :kind) "
            "ON CONFLICT (tenant_id, repo, kind) DO UPDATE SET synced_at = now()"
        ), {"t": tenant, "kind": kind})
        db.commit()
        assert coverage() == ({"dependabot"} if kind == "dependabot" else {"dependabot", "code_scanning"})


@pytest.mark.parametrize("existing", ["ACME/private", "newco/private"])
def test_org_rename_sync_key_collision_does_not_abort_or_certify_the_move(db, acme, existing):
    tenant = org_repo.get_or_create(db, github_login="acme", github_org_id=81).tenant_id
    token = _new_token(db, acme)
    _alert_sync(db, tenant, "dependabot")
    _alert_sync(db, tenant, "dependabot", repo=existing)
    db.commit()

    renamed = org_repo.get_or_create(db, github_login="newco", github_org_id=81)
    assert renamed.tenant_id == tenant
    response = _client(db).get("/api/v1/orgs/newco/alerts/summary", headers=_bearer(token))
    assert response.status_code == 200
    assert not response.json()["kinds"]["dependabot"]["synced"]


def test_alert_summary_requires_fresh_listings_after_unsuspend(db, acme):
    from datetime import datetime, timezone

    from src.repositories import installation_repo
    from src.services.backfill_service import ALERT_SYNC_TTL

    org = acme["org"]
    token = _new_token(db, acme)
    for kind in ("dependabot", "code_scanning"):
        _alert_sync(db, org.tenant_id, kind)
    for account, installation_id in [(org, 123), (org_repo.get_or_create(db, github_login="other"), 456)]:
        installation_repo.upsert(
            db, account_login=account.github_login, account_type="Organization", auth_mode="app",
            installation_id=installation_id, org_id=account.id,
        )
    client = _client(db)
    url = "/api/v1/orgs/acme/alerts/summary"

    def summary():
        return client.get(url, headers=_bearer(token)).json()["kinds"]

    now = datetime.now(timezone.utc)
    installation_repo.set_suspended(db, 456, now, actor="github")
    assert all(item["synced"] for item in summary().values())
    installation_repo.set_suspended(db, 456, None, actor="github")
    assert all(item["synced"] for item in summary().values())
    installation_repo.set_suspended(db, 123, now, actor="github")
    unknown = dict.fromkeys(("dependabot", "code_scanning"), {"synced": False, "severities": None})
    assert summary() == unknown
    installation_repo.set_suspended(db, 123, None, actor="github")
    resumed_at = datetime.now(timezone.utc)
    assert summary() == unknown

    tenant = org.tenant_id
    db.execute(text(f"SET LOCAL app.tenant_id = {tenant}"))
    syncs = db.execute(text(
        "SELECT synced_at FROM security_alert_syncs WHERE tenant_id = :t"
    ), {"t": tenant}).scalars().all()
    assert len(syncs) == 2 and all(at < resumed_at - ALERT_SYNC_TTL for at in syncs)

    # A repeated unsuspend must not invalidate a listing completed after recovery.
    db.execute(text(
        "UPDATE security_alert_syncs SET synced_at = now() WHERE tenant_id = :t AND kind = 'dependabot'"
    ), {"t": tenant})
    db.commit()
    assert installation_repo.set_suspended(db, 123, None, actor="github") is None
    kinds = summary()
    assert kinds["dependabot"]["synced"]
    assert kinds["code_scanning"] == unknown["code_scanning"]


@pytest.mark.parametrize("reused", [False, True], ids=["rename", "reused-name"])
def test_unsuspend_keeps_a_relisted_old_name_in_alert_coverage(db, acme, reused):
    from datetime import datetime, timezone

    from src.repositories import installation_repo, repo_move_repo, security_alert_repo

    org = acme["org"]
    tenant = org.tenant_id
    token = _new_token(db, acme)
    installation_repo.upsert(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=123, org_id=org.id,
    )
    _alert_sync(db, tenant, "dependabot", repo="acme/old")
    repo_move_repo.record(db, tenant, 11, "acme/old", "acme/new")
    security_alert_repo.rename_repo(db, tenant, "acme/old", "acme/new")
    _alert_sync(db, tenant, "dependabot", repo="acme/new")

    def refresh(repo):
        db.execute(text(f"SET LOCAL app.tenant_id = {tenant}"))
        db.execute(text(
            "UPDATE security_alert_syncs SET synced_at = now() WHERE tenant_id = :t AND repo = :repo"
        ), {"t": tenant, "repo": repo})
        db.commit()

    if reused:
        refresh("acme/old")  # A different repository has since been listed under the old name.
    installation_repo.set_suspended(db, 123, datetime.now(timezone.utc), actor="github")
    installation_repo.set_suspended(db, 123, None, actor="github")
    refresh("acme/new")

    client = _client(db)

    def synced():
        response = client.get("/api/v1/orgs/acme/alerts/summary", headers=_bearer(token))
        assert response.status_code == 200
        return response.json()["kinds"]["dependabot"]["synced"]

    if reused:
        assert not synced()
        refresh("acme/old")
    assert synced()


def test_alert_summary_matches_burndown_and_drives_the_action(db, acme, capsys):
    from datetime import datetime, timezone

    from src.core.db import SecurityAlert
    from src.services import dependabot_burndown as burndown

    token = _new_token(db, acme)
    tenant = acme["org"].tenant_id
    now = datetime.now(timezone.utc)
    windows = {"dependabot": {"critical": 7, "high": 30}, "code_scanning": {"critical": 3, "high": 10}}
    for kind in windows:
        _alert_sync(db, tenant, kind)
    rows = []
    for number, (kind, severity, days, state) in enumerate([
        ("dependabot", "critical", 5, "open"),
        ("dependabot", "high", 31, "open"),
        ("dependabot", "medium", 60, "open"),
        ("dependabot", "critical", 90, "fixed"),
        ("code_scanning", "critical", 5, "open"),
        ("code_scanning", "critical", 1, "open"),
        ("code_scanning", "high", 40, "dismissed"),
    ], 1):
        rows.append(SecurityAlert(
            tenant_id=tenant, repo="Acme/Private", number=number, kind=kind, severity=severity, state=state,
            created_at=now - timedelta(days=days), updated_at=now, details={"title": "private title"},
        ))
    db.add_all(rows)
    db.flush()
    with patch.object(burndown, "sla_days", side_effect=windows.get):
        response = _client(db).get("/api/v1/orgs/ACME/alerts/summary", headers=_bearer(token))
    assert response.status_code == 200
    assert "private" not in response.text.lower()
    data = response.json()
    assert data["org"] == "acme"
    for kind in windows:
        expected = burndown.summarize([r for r in rows if r.kind == kind], now, windows[kind])
        assert data["kinds"][kind] == {"synced": True, "severities": {
            row["severity"]: {key: row[key] for key in ("open", "breaches", "sla_days")} for row in expected
        }}

    check = _load_check()
    env = {"CLEVIS_API_URL": "https://c.example/", "CLEVIS_ORG": "acme", "CLEVIS_TOKEN": token,
           "CLEVIS_FAIL_ON_SLA_BREACH": "true"}
    with patch.object(check, "_request", side_effect=[{"score": 100}, data]) as request:
        assert check.main(env) == 1
        request.assert_called_with("GET", "https://c.example/api/v1/orgs/acme/alerts/summary", token)
    output = capsys.readouterr().out
    assert "dependabot" in output and "high" in output and "code_scanning" in output and "critical" in output
    assert token not in output


def test_action_sla_gate_is_opt_in_and_fails_closed(capsys):
    check = _load_check()
    env = {"CLEVIS_API_URL": "https://c.example", "CLEVIS_ORG": "acme", "CLEVIS_TOKEN": "clv_x"}
    with patch.object(check, "_request", return_value={"score": 100}) as request:
        assert check.main(env) == 0
        assert check.main({**env, "CLEVIS_FAIL_ON_SLA_BREACH": "yes"}) == 2
        assert request.call_count == 1
    env["CLEVIS_FAIL_ON_SLA_BREACH"] = "true"

    def run(summary):
        with patch.object(check, "_request", side_effect=[{"score": 100}, summary]):
            return check.main(env)

    good = {"org": "acme", "kinds": {kind: {"synced": True, "severities": {
        severity: {"open": 1, "breaches": 0, "sla_days": days}
        for severity, days in (("critical", 7), ("high", 30), ("medium", None), ("low", None))
    }} for kind in ("dependabot", "code_scanning")}}
    assert run(good) == 0
    assert run({}) == 2
    assert run({**good, "org": "other"}) == 2
    assert run(TimeoutError()) == 2
    counts = good["kinds"]["dependabot"]["severities"]
    critical = counts.pop("critical")
    assert run(good) == 2
    counts["critical"] = critical
    for invalid in (-1, 2, False, None, "0"):
        critical["breaches"] = invalid
        assert run(good) == 2
    good["kinds"]["dependabot"] = {"synced": False, "severities": None}
    assert run(good) == 2
    assert "sync" in capsys.readouterr().err.lower()


@pytest.mark.parametrize("unavailable", ["dependabot", "code_scanning", "timeout", "http"])
def test_unavailable_sla_keeps_score_outputs_and_known_failures(tmp_path, capsys, unavailable):
    check = _load_check()
    out = tmp_path / "outputs"
    env = {"CLEVIS_API_URL": "https://c.example", "CLEVIS_ORG": "acme", "CLEVIS_TOKEN": "clv_x",
           "CLEVIS_THRESHOLD": "90", "CLEVIS_FAIL_ON_SLA_BREACH": "true", "GITHUB_OUTPUT": str(out)}
    score = {"score": 80, "reused": True, "scan_age_seconds": 12}
    counts = {s: {"open": 1, "breaches": int(s == "critical")} for s in ("critical", "high", "medium", "low")}
    kinds = {k: {"synced": k != unavailable, "severities": counts if k != unavailable else None}
             for k in ("dependabot", "code_scanning")}
    summary = {"org": "acme", "kinds": kinds}
    if unavailable == "timeout":
        summary = TimeoutError()
    elif unavailable == "http":
        import urllib.error

        summary = urllib.error.HTTPError("https://c.example", 503, "unavailable", {}, None)
    with patch.object(check, "_request", side_effect=[score, summary]):
        assert check.main(env) == 2
    output = capsys.readouterr()
    assert "Clevis score for acme: 80" in output.out
    assert "below the threshold 90" in output.out
    assert out.read_text() == "score=80\nreused=true\nscan-age-seconds=12\n"
    if unavailable == "http":
        assert "HTTP 503" in output.err
    elif unavailable != "timeout":
        assert f"{unavailable} alerts are not fully synced" in output.err
        assert output.out.count("1 of 1 open alerts past SLA") == 1


def test_token_openapi_lists_only_the_token_callable_routes():
    """The trimmed reference (#1345): only /api/v1 routes, each with its scope and bearer auth, no settings routes."""
    import src.routers.api_tokens as mod

    mod._token_openapi = None
    app = FastAPI()
    app.include_router(tokens_router)
    doc = TestClient(app).get("/api/v1/openapi.json").json()
    mod._token_openapi = None

    assert set(doc["paths"]) == {
        "/api/v1/orgs/{org_login}/score", "/api/v1/orgs/{org_login}/scan", "/api/v1/orgs/{org_login}/alerts/summary",
    }
    for methods in doc["paths"].values():
        for operation in methods.values():
            assert operation["x-required-scope"] == "read"
            assert operation["security"] == [{"bearerToken": []}]
    assert doc["components"]["securitySchemes"]["bearerToken"]["scheme"] == "bearer"
    assert "ScoreOut" in doc["components"]["schemas"]



@pytest.mark.parametrize("gone", ["deleted their account", "disabled"])
def test_the_policy_still_revokes_tokens_of_a_creator_who(db, acme, gone):
    from datetime import datetime, timezone

    from src.core.db import User
    from src.services import account_deletion

    boss = _second_admin(db, acme)
    token = _new_token(db, acme)
    creator = db.get(User, acme["admin"].id)
    if gone == "disabled":
        creator.disabled_at = datetime.now(timezone.utc)
        db.commit()
    else:
        account_deletion.delete_account(db, creator)
        assert _client(db, boss).get("/orgs/acme/api-tokens").json()[0]["creator_left"] is True

    assert _client(db, boss).put("/orgs/acme/api-token-policy", json={"revoke_on_creator_leave": True}).status_code == 200
    assert api_token_repo.resolve(db, token) is None
