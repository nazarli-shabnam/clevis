"""Health probe for saved PATs (#1739): the probe, the stored result, the slow sweep, the save path and the feed."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.core._crypto import encrypt_job_token
from src.core.auth import UserOut, require_auth, require_workspace_admin
from src.core.config import settings
from src.core.db import SavedToken, User, get_db
from src.repositories import org_membership_repo, org_repo
from src.routers import tokens as tokens_module
from src.routers.org_notifications import router as notifications_router
from src.routers.tokens import router as tokens_router
from src.services import saved_token_health as health
from src.services.saved_token_health import Probe

NOW = datetime.now(timezone.utc)


def _enc(token="ghp_x"):
    return encrypt_job_token(token, settings.job_secret_key.get_secret_value())


def _row(db, org="acme-sth", token="ghp_x", tenant_id=None):
    db.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": "" if tenant_id is None else str(tenant_id)})
    row = SavedToken(org=org, label=None, encrypted_token=_enc(token), tenant_id=tenant_id)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _response(status, headers=None):
    return httpx.Response(status, headers=headers or {}, request=httpx.Request("GET", "https://api.github.com/user"))


def test_probe_reads_scopes_and_expiry_from_a_working_token():
    headers = {"x-oauth-scopes": "repo, read:org", "github-authentication-token-expiration": "2027-01-31 12:30:00 UTC"}
    with patch.object(health.httpx, "get", return_value=_response(200, headers)) as get:
        probe = health.probe_token("ghp_x")
    assert get.call_args.kwargs["headers"]["Authorization"] == "Bearer ghp_x"
    assert probe == Probe("ok", "repo, read:org", datetime(2027, 1, 31, 12, 30, tzinfo=timezone.utc), None)


def test_probe_of_a_non_expiring_fine_grained_token_has_no_scopes_or_expiry():
    with patch.object(health.httpx, "get", return_value=_response(200)):
        assert health.probe_token("github_pat_x") == Probe("ok")


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        # Some tokens send a numeric offset instead of the "UTC" name (go-github parses both). The instant is the
        # same; the value is normalized to UTC so the stored/compared expiry is unambiguous.
        ("2027-01-31 14:05:00 -0500", datetime(2027, 1, 31, 19, 5, tzinfo=timezone.utc)),
        ("2027-01-31 23:23:18 +0200", datetime(2027, 1, 31, 21, 23, 18, tzinfo=timezone.utc)),
    ],
)
def test_probe_reads_an_expiry_sent_with_a_numeric_offset(header, expected):
    headers = {"github-authentication-token-expiration": header}
    with patch.object(health.httpx, "get", return_value=_response(200, headers)):
        assert health.probe_token("ghp_x").expires_at == expected


def test_an_unparseable_expiry_is_dropped_without_raising():
    headers = {"github-authentication-token-expiration": "not a timestamp"}
    with patch.object(health.httpx, "get", return_value=_response(200, headers)):
        probe = health.probe_token("ghp_x")
    assert probe.status == "ok"
    assert probe.expires_at is None


def test_a_401_is_invalid_but_other_failures_are_only_unknown():
    with patch.object(health.httpx, "get", return_value=_response(401)):
        assert health.probe_token("t").status == "invalid"
    for code in (403, 429, 502):
        with patch.object(health.httpx, "get", return_value=_response(code)):
            probe = health.probe_token("t")
        assert probe.status == "unknown" and str(code) in probe.error
    with patch.object(health.httpx, "get", side_effect=httpx.ConnectError("down")):
        assert health.probe_token("t").status == "unknown"


def test_an_undecryptable_token_is_reported_invalid_without_calling_github():
    with patch.object(health.httpx, "get") as get:
        probe = health.probe_encrypted("not-a-fernet-token")
    assert probe.status == "invalid" and "JOB_SECRET_KEY" in probe.error
    get.assert_not_called()


def test_record_stores_the_result_and_leaves_updated_at_alone(db):
    row = _row(db)
    updated = row.updated_at
    expires = NOW + timedelta(days=30)
    health.record(db, row.id, None, row.encrypted_token, Probe("ok", "repo", expires, None))
    db.refresh(row)
    assert (row.health_status, row.scopes, row.expires_at) == ("ok", "repo", expires)
    assert row.health_checked_at is not None and row.health_changed_at is not None
    assert row.updated_at == updated


def test_status_change_time_only_moves_when_the_status_changes(db):
    row = _row(db)
    health.record(db, row.id, None, row.encrypted_token, Probe("invalid", error="bad"))
    db.refresh(row)
    first = row.health_changed_at
    health.record(db, row.id, None, row.encrypted_token, Probe("invalid", error="bad"))
    db.refresh(row)
    assert row.health_changed_at == first and row.health_checked_at >= first
    health.record(db, row.id, None, row.encrypted_token, Probe("ok"))
    db.refresh(row)
    assert row.health_changed_at >= first and row.health_status == "ok"


def test_an_expiry_learned_later_moves_the_change_time_but_a_repeat_does_not(db):
    row = _row(db)
    health.record(db, row.id, None, row.encrypted_token, Probe("ok"))
    db.refresh(row)
    first = row.health_changed_at
    expires = NOW + timedelta(days=3)
    health.record(db, row.id, None, row.encrypted_token, Probe("ok", None, expires, None))
    db.refresh(row)
    learned = row.health_changed_at
    assert learned > first
    health.record(db, row.id, None, row.encrypted_token, Probe("ok", None, expires, None))
    db.refresh(row)
    assert row.health_changed_at == learned


def test_an_inconclusive_probe_keeps_what_an_earlier_one_learned(db):
    row = _row(db)
    expires = NOW + timedelta(days=5)
    health.record(db, row.id, None, row.encrypted_token, Probe("ok", "repo", expires))
    health.record(db, row.id, None, row.encrypted_token, Probe("unknown", error="rate limited"))
    db.refresh(row)
    assert row.health_status == "unknown" and row.expires_at == expires and row.scopes == "repo"


def test_a_result_for_a_token_that_was_re_saved_meanwhile_is_dropped(db):
    row = _row(db)
    stale_ciphertext = row.encrypted_token
    row.encrypted_token = _enc("ghp_new")
    db.commit()
    health.record(db, row.id, None, stale_ciphertext, Probe("invalid", error="old token"))
    db.refresh(row)
    assert row.health_status is None


def test_the_sweep_probes_every_row_and_one_failure_does_not_stop_the_rest(db):
    good, bad = _row(db, "acme-a", "ghp_a"), _row(db, "acme-b", "ghp_b")

    def fake(encrypted):
        if encrypted == bad.encrypted_token:
            raise RuntimeError("boom")
        return Probe("ok", "repo")

    with patch.object(health, "probe_encrypted", side_effect=fake):
        health.run_saved_token_health_sweep(db)
    db.refresh(good)
    db.refresh(bad)
    assert good.health_status == "ok" and bad.health_status is None


# ---- save path ----


def _admin_client(db):
    admin = User(email="sth-admin@example.com", name=None, password_hash=None, is_workspace_admin=True)
    db.add(admin)
    db.commit()
    db.refresh(admin)
    user = UserOut(id=admin.id, email=admin.email, name=None, is_workspace_admin=True)
    app = FastAPI()
    app.include_router(tokens_router, prefix="/tokens")
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[require_workspace_admin] = lambda: user
    app.dependency_overrides[require_auth] = lambda: user
    db.execute(text(f"SET app.user_id = {user.id}"))
    return TestClient(app)


def test_saving_a_token_probes_it_and_a_re_save_discards_the_old_result(db, monkeypatch):
    monkeypatch.setattr(tokens_module, "check_saved_token", health.check_saved_token)
    client = _admin_client(db)
    with (
        patch("src.services.org_provisioning.connect_admin_org_from_token", return_value=None),
        patch.object(health.httpx, "get", return_value=_response(200, {"x-oauth-scopes": "repo"})),
    ):
        first = client.put("/tokens/acme-save", json={"token": "ghp_one"}).json()
    assert first["health_status"] == "ok" and first["scopes"] == "repo"

    with (
        patch("src.services.org_provisioning.connect_admin_org_from_token", return_value=None),
        patch.object(health.httpx, "get", return_value=_response(401)),
    ):
        second = client.put("/tokens/acme-save", json={"token": "ghp_two"}).json()
    assert second["health_status"] == "invalid" and second["scopes"] is None
    assert client.get("/tokens").json()[0]["health_status"] == "invalid"


def test_a_failing_probe_never_fails_the_save(db, monkeypatch):
    monkeypatch.setattr(tokens_module, "check_saved_token", health.check_saved_token)
    client = _admin_client(db)
    with (
        patch("src.services.org_provisioning.connect_admin_org_from_token", return_value=None),
        patch.object(health, "probe_encrypted", side_effect=RuntimeError("boom")),
    ):
        resp = client.put("/tokens/acme-save2", json={"token": "ghp_one"})
    assert resp.status_code == 200 and resp.json()["health_status"] is None


# ---- notification feed ----


@pytest.fixture()
def world(db):
    users = {}
    for name in ("admin", "member"):
        u = User(email=f"{name}@sth.com", name=None, password_hash=None, is_workspace_admin=False)
        db.add(u)
        users[name] = u
    db.commit()
    for u in users.values():
        db.refresh(u)
    org = org_repo.get_or_create(db, github_login="acme-sth")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=users["admin"].id, role="admin")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=users["member"].id, role="member")
    return {"users": users, "org": org}


def _feed_client(db, user):
    app = FastAPI()
    app.include_router(notifications_router)
    app.dependency_overrides[require_auth] = lambda: UserOut(id=user.id, email=user.email, name=None, is_workspace_admin=False)
    app.dependency_overrides[get_db] = lambda: db
    db.execute(text(f"SET app.user_id = {user.id}"))
    return TestClient(app)


def _items(client):
    return [i for i in client.get("/orgs/acme-sth/notifications").json()["items"] if i["kind"] == "saved_token_health"]


def test_feed_warns_admins_about_an_invalid_expiring_or_expired_saved_token(db, world):
    org = world["org"]
    invalid = _row(db, "acme-sth", "ghp_a", org.tenant_id)
    invalid.health_status, invalid.health_changed_at = "invalid", NOW - timedelta(hours=3)
    db.commit()
    soon = _row(db, "acme-sth-2", "ghp_b", org.tenant_id)
    soon.health_status, soon.expires_at = "ok", NOW + timedelta(days=3, hours=1)
    db.commit()
    gone = _row(db, "acme-sth-3", "ghp_c", org.tenant_id)
    gone.health_status, gone.expires_at = "ok", NOW - timedelta(days=1)
    db.commit()
    fine = _row(db, "acme-sth-4", "ghp_d", org.tenant_id)
    fine.health_status, fine.expires_at = "ok", NOW + timedelta(days=90)
    db.commit()
    other_org = _row(db, "elsewhere", "ghp_e", None)
    other_org.health_status = "invalid"
    db.commit()

    items = {i["id"]: i for i in _items(_feed_client(db, world["users"]["admin"]))}
    assert set(items) == {f"saved_token_health:{invalid.id}", f"saved_token_health:{soon.id}", f"saved_token_health:{gone.id}"}
    assert "no longer works" in items[f"saved_token_health:{invalid.id}"]["title"]
    assert "expires in 4 days" in items[f"saved_token_health:{soon.id}"]["title"]
    assert "has expired" in items[f"saved_token_health:{gone.id}"]["title"]


def test_feed_hides_it_from_plain_members_and_when_muted(db, world):
    row = _row(db, "acme-sth", "ghp_a", world["org"].tenant_id)
    row.health_status, row.health_changed_at = "invalid", NOW
    db.commit()
    assert _items(_feed_client(db, world["users"]["member"])) == []
    admin = _feed_client(db, world["users"]["admin"])
    assert len(_items(admin)) == 1
    admin.put("/orgs/acme-sth/notifications/preferences", json={"muted_kinds": ["saved_token_health"]})
    assert _items(admin) == []


def test_an_item_can_be_dismissed_and_a_made_up_id_cannot(db, world):
    row = _row(db, "acme-sth", "ghp_a", world["org"].tenant_id)
    row.health_status, row.health_changed_at = "invalid", NOW
    db.commit()
    admin = _feed_client(db, world["users"]["admin"])
    assert admin.post(f"/orgs/acme-sth/notifications/saved_token_health:{row.id}/dismiss").status_code == 204
    assert admin.post("/orgs/acme-sth/notifications/saved_token_health:999999/dismiss").status_code == 404
    assert _feed_client(db, world["users"]["member"]).post(f"/orgs/acme-sth/notifications/saved_token_health:{row.id}/dismiss").status_code == 404


def test_a_resave_hides_the_old_dismissal_and_read_state_of_the_expiry_warning(db, world):
    from src.repositories import notification_dismissal_repo
    org = world["org"]
    row = _row(db, "acme-sth", "ghp_a", org.tenant_id)
    row.health_status, row.expires_at = "ok", NOW + timedelta(days=3)
    db.commit()
    admin = world["users"]["admin"]
    notification_dismissal_repo.dismiss(db, admin.id, org.tenant_id, f"saved_token_health:{row.id}")
    # the re-save (updated_at set by hand: the test transaction's now() is frozen at its start)
    row.encrypted_token, row.expires_at, row.updated_at = _enc("ghp_new"), NOW + timedelta(days=5), datetime.now(timezone.utc) + timedelta(seconds=1)
    db.commit()
    db.refresh(row)
    item = _items(_feed_client(db, admin))[0]
    assert datetime.fromisoformat(item["at"]) >= row.updated_at - timedelta(seconds=1) and item["read"] is False


def test_the_sweep_reaches_rows_owned_by_an_org_and_rows_owned_by_none(db, world):
    owned = _row(db, "acme-sth", "ghp_a", world["org"].tenant_id)
    probed = []

    def fake(encrypted):
        probed.append(encrypted)
        return Probe("ok", "repo")

    owned_ciphertext = owned.encrypted_token
    loose = _row(db, "nobody-sth", "ghp_b")
    loose_ciphertext = loose.encrypted_token
    with patch.object(health, "probe_encrypted", side_effect=fake):
        health.run_saved_token_health_sweep(db)

    assert sorted(probed) == sorted([owned_ciphertext, loose_ciphertext])
