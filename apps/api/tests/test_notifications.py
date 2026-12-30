"""Tests for alert destinations (CRUD, test-send, score-drop dispatch, SSRF guard)."""

import hashlib
import hmac
import json
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import anyio
import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event, text

from src.core.auth import UserOut, require_auth
from src.core.config import settings
from src.core.db import AuditLog, NotificationDestination, ScanResult, User, get_db
from src.repositories import notification_repo, org_membership_repo, org_repo
from src.repositories import scan_results_repo
from src.services.scan_service import notify_score_drop_best_effort as _notify_score_drop_best_effort
from src.services.scan_service import persist_scan_and_alert
from src.routers.notifications import router as notif_router
from src.services import notifications

HOOK = "https://hooks.slack.com/services/T000/B000/SECRETSECRET"


def _public_dns():
    return patch("src.services.notifications.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("8.8.8.8", 443))])


def _client_cm(status_code: int):
    """Stand-in for httpx.AsyncClient(...): .stream(...) yields a response with that status."""
    stream = MagicMock()
    stream.__aenter__ = AsyncMock(return_value=httpx.Response(status_code))
    stream.__aexit__ = AsyncMock(return_value=False)
    client = MagicMock()
    client.stream.return_value = stream
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=client)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


def _make_user(db, email: str) -> UserOut:
    user = User(email=email, name=None, password_hash=None, is_workspace_admin=False)
    db.add(user)
    db.commit()
    db.refresh(user)
    return UserOut(id=user.id, email=user.email, name=user.name, is_workspace_admin=False)


def _client(db, user):
    app = FastAPI()
    app.include_router(notif_router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[require_auth] = lambda: user
    db.execute(text(f"SET app.user_id = {user.id}"))
    return TestClient(app)


@pytest.fixture()
def acme(db):
    admin = _make_user(db, "notif-admin@e.com")
    member = _make_user(db, "notif-member@e.com")
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=admin.id, role="admin")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=member.id, role="member")
    return {"org": org, "admin": admin, "member": member}


def _create(client, **overrides):
    body = {"kind": "slack", "name": "alerts", "url": HOOK, **overrides}
    with _public_dns():
        return client.post("/orgs/acme/notification-destinations", json=body)


# --- SSRF guard ---

@pytest.mark.parametrize(
    "url",
    ["http://hooks.slack.com/x", "https://user:pw@hooks.slack.com/x", "ftp://hooks.slack.com/x", "https:///nohost"],
)
def test_validate_rejects_non_https_and_credentialed_urls(url):
    with pytest.raises(notifications.UnsafeDestinationURL):
        notifications.validate_destination_url(url)


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.5", "169.254.169.254", "192.168.1.1", "::1", "fd00::1"])
def test_validate_rejects_hosts_resolving_to_non_public_addresses(ip):
    with patch("src.services.notifications.socket.getaddrinfo", return_value=[(2, 1, 6, "", (ip, 443))]):
        with pytest.raises(notifications.UnsafeDestinationURL):
            notifications.validate_destination_url("https://internal.example.com/hook")


@pytest.mark.parametrize("ip", ["64:ff9b::7f00:1", "64:ff9b::a00:1", "64:ff9b::c0a8:101"])
def test_validate_rejects_nat64_addresses_with_private_embedded_ipv4(ip):
    with patch(
        "src.services.notifications.socket.getaddrinfo",
        return_value=[(socket.AF_INET6, 1, 6, "", (ip, 443))],
    ):
        with pytest.raises(notifications.UnsafeDestinationURL):
            notifications.validate_destination_url("https://internal.example.com/hook")


def test_validate_rejects_local_use_nat64_prefix():
    with patch(
        "src.services.notifications.socket.getaddrinfo",
        return_value=[(socket.AF_INET6, 1, 6, "", ("64:ff9b:1::808:808", 443))],
    ):
        with pytest.raises(notifications.UnsafeDestinationURL):
            notifications.validate_destination_url("https://internal.example.com/hook")


def test_validate_accepts_nat64_address_with_public_embedded_ipv4():
    with patch(
        "src.services.notifications.socket.getaddrinfo",
        return_value=[(socket.AF_INET6, 1, 6, "", ("64:ff9b::808:808", 443))],
    ):
        notifications.validate_destination_url("https://public.example.com/hook")


def test_validate_rejects_when_any_resolved_address_is_private():
    infos = [(2, 1, 6, "", ("8.8.8.8", 443)), (2, 1, 6, "", ("10.0.0.1", 443))]
    with patch("src.services.notifications.socket.getaddrinfo", return_value=infos):
        with pytest.raises(notifications.UnsafeDestinationURL):
            notifications.validate_destination_url("https://mixed.example.com/hook")


def test_validate_rejects_unresolvable_host():
    with patch("src.services.notifications.socket.getaddrinfo", side_effect=socket.gaierror):
        with pytest.raises(notifications.UnsafeDestinationURL):
            notifications.validate_destination_url("https://nope.invalid/hook")


def test_validate_accepts_public_https_url():
    with _public_dns():
        notifications.validate_destination_url(HOOK)


@pytest.mark.parametrize("url", ["https://hooks.example.com:notaport/x", "https://hooks.example.com:99999/x", "https://[::1/x"])
def test_validate_maps_malformed_urls_to_unsafe(url):
    with pytest.raises(notifications.UnsafeDestinationURL):
        notifications.validate_destination_url(url)


def test_validate_maps_overlong_idn_label_to_unsafe():
    with pytest.raises(notifications.UnsafeDestinationURL):
        notifications.validate_destination_url("https://" + "a" * 70 + ".example.com/hook")  # real getaddrinfo: UnicodeError


def test_create_returns_422_not_500_for_a_bad_port(db, acme):
    resp = _create(_client(db, acme["admin"]), url="https://hooks.example.com:99999/x")
    assert resp.status_code == 422


def test_retry_after_accepts_http_dates_and_falls_back_on_malformed_headers():
    with patch.object(notifications, "datetime") as clock:
        clock.now.return_value = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)
        assert notifications._retry_delay("Sun Dec 27 12:00:02 2026") == 2
        assert notifications._retry_delay("Sun, 27 Dec 2026 12:00:02 -0000") == 2
        assert notifications._retry_delay("Sun, 27 Dec 2026 13:00:02 +0100") == 2
    assert notifications._retry_delay("Sun, 06 Nov 1994 08:49:37 GMT") == 0
    assert notifications._retry_delay("invalid") == notifications._retry_delay(None)
    assert notifications._retry_delay(" 42 ") == 42


def test_transient_429_retries_once_without_pausing_or_recording_a_failed_delivery(db, acme):
    org = acme["org"]
    dest = _dest(db, org)
    dest.consecutive_failures = notifications.PAUSE_AFTER_FAILURES - 1
    db.commit()
    cm = _client_cm(200)
    stream = cm.__aenter__.return_value.stream
    stream.return_value.__aenter__.side_effect = [
        httpx.Response(429, headers={"Retry-After": "2"}), httpx.Response(200)
    ]
    with (
        _public_dns() as dns,
        patch("src.services.notifications.decrypt_job_token", return_value=HOOK),
        patch("src.services.notifications.httpx.AsyncClient", return_value=cm),
        patch("src.services.notifications.anyio.sleep", new_callable=AsyncMock) as sleep,
    ):
        notifications.notify_score_drop(db, org.tenant_id, "acme", previous=90, current=70)

    sleep.assert_awaited_once_with(2)
    assert dns.call_count == 1
    assert stream.call_count == 2 and stream.call_args_list[0] == stream.call_args_list[1]
    db.refresh(dest)
    assert (dest.enabled, dest.consecutive_failures, dest.last_status) == (True, 0, "ok")
    [log] = db.query(AuditLog).filter(AuditLog.action == "notification.sent").all()
    assert json.loads(log.payload)["ok"] is True


@pytest.mark.parametrize("first", [httpx.Response(503), httpx.ConnectTimeout("connect"), httpx.PoolTimeout("pool")])
def test_transient_post_attempts_are_bounded(first):
    cm = _client_cm(503)
    stream = cm.__aenter__.return_value.stream
    stream.return_value.__aenter__.side_effect = [first, httpx.Response(502)]
    with patch("src.services.notifications.httpx.AsyncClient", return_value=cm):
        assert notifications._post(HOOK, "8.8.8.8", b"{}", {}) == (502, False)
    assert stream.call_count == 2


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.WriteTimeout, httpx.TimeoutException])
def test_post_does_not_replay_a_possible_delivery(error):
    cm = _client_cm(200)
    stream = cm.__aenter__.return_value.stream
    stream.return_value.__aenter__.side_effect = [error("slow"), httpx.Response(200)]
    with patch("src.services.notifications.httpx.AsyncClient", return_value=cm), pytest.raises(error):
        notifications._post(HOOK, "8.8.8.8", b"{}", {})
    stream.assert_called_once()


@pytest.mark.parametrize("code", [500, 502, 504])
def test_post_does_not_retry_an_ambiguous_server_failure(code):
    cm = _client_cm(code)
    with patch("src.services.notifications.httpx.AsyncClient", return_value=cm):
        assert notifications._post(HOOK, "8.8.8.8", b"{}", {}) == (code, False)
    cm.__aenter__.return_value.stream.assert_called_once()


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.ConnectError])
def test_post_keeps_the_known_status_if_the_retry_has_no_response(error):
    cm = _client_cm(503)
    stream = cm.__aenter__.return_value.stream
    stream.return_value.__aenter__.side_effect = [httpx.Response(503, headers={"Retry-After": "0"}), error("failed")]
    with patch("src.services.notifications.httpx.AsyncClient", return_value=cm):
        assert notifications._post(HOOK, "8.8.8.8", b"{}", {}) == (503, False)
    assert stream.call_count == 2


@pytest.mark.parametrize(("budget", "attempts"), [(10, 2), (1, 1), (0.1, 1)])
def test_post_repeated_timeout_respects_remaining_delivery_budget(budget, attempts):
    cm = _client_cm(200)
    stream = cm.__aenter__.return_value.stream
    stream.return_value.__aenter__.side_effect = httpx.ConnectTimeout("slow")
    with (
        patch("src.services.notifications.httpx.AsyncClient", return_value=cm),
        patch("src.services.notifications.anyio.sleep", new_callable=AsyncMock) as sleep,
        pytest.raises(httpx.ConnectTimeout),
    ):
        notifications._post(HOOK, "8.8.8.8", b"{}", {}, deadline=budget)
    assert stream.call_count == attempts
    assert sleep.await_count == attempts - 1


@pytest.mark.parametrize("code", [429, 503])
def test_post_skips_retry_when_delay_leaves_too_little_request_time(code):
    cm = _client_cm(code)
    stream = cm.__aenter__.return_value.stream
    stream.return_value.__aenter__.return_value = httpx.Response(code, headers={"Retry-After": "14"})
    with (
        patch("src.services.notifications.httpx.AsyncClient", return_value=cm),
        patch("src.services.notifications.anyio.sleep", new_callable=AsyncMock) as sleep,
    ):
        assert notifications._post(HOOK, "8.8.8.8", b"{}", {}, deadline=15) == (code, False)
    sleep.assert_not_awaited()
    assert stream.call_count == 1


@pytest.mark.parametrize(("remaining", "sleeps"), [(5.25, 0), (10, 1)])
def test_post_rechecks_request_time_after_backoff(remaining, sleeps):
    cm = _client_cm(503)
    stream = cm.__aenter__.return_value.stream
    with (
        patch("src.services.notifications.httpx.AsyncClient", return_value=cm),
        patch("src.services.notifications.anyio.sleep", new_callable=AsyncMock) as sleep,
        patch("src.services.notifications.anyio.current_effective_deadline", return_value=remaining),
        patch("src.services.notifications.anyio.current_time", side_effect=[0, remaining - 5]),
    ):
        assert notifications._post(HOOK, "8.8.8.8", b"{}", {}) == (503, False)
    assert sleep.await_count == sleeps
    assert stream.call_count == 1


@pytest.mark.parametrize("code", [302, 400, 401, 403, 404, 422, 429, 503])
def test_post_skips_permanent_errors_and_delays_beyond_budget(code):
    cm = _client_cm(code)
    stream = cm.__aenter__.return_value.stream
    delay = "30" if code in (429, 503) else "0"
    stream.return_value.__aenter__.return_value = httpx.Response(code, headers={"Retry-After": delay})
    with patch("src.services.notifications.httpx.AsyncClient", return_value=cm):
        assert notifications._post(HOOK, "8.8.8.8", b"{}", {}, deadline=1) == (code, False)
    stream.assert_called_once()


def test_post_connects_to_the_pinned_ip_but_verifies_and_names_the_hostname():
    client_cm = _client_cm(204)
    with patch("src.services.notifications.httpx.AsyncClient", return_value=client_cm) as ctor:
        status, ok = notifications._post("https://hooks.slack.com:8443/a?b=1", "8.8.8.8", b"{}", {"X-A": "1"})
    assert (status, ok) == (204, True)
    assert ctor.call_args.kwargs["follow_redirects"] is False
    args, kwargs = client_cm.__aenter__.return_value.stream.call_args
    assert args == ("POST", "https://8.8.8.8:8443/a?b=1")
    assert kwargs["headers"]["Host"] == "hooks.slack.com:8443"
    assert kwargs["extensions"] == {"sni_hostname": "hooks.slack.com"}


def test_post_sends_an_idn_hostname_as_punycode_in_host_and_sni():
    client_cm = _client_cm(200)
    with patch("src.services.notifications.httpx.AsyncClient", return_value=client_cm):
        notifications._post("https://bücher.de:8443/hook", "8.8.8.8", b"{}", {})
    _, kwargs = client_cm.__aenter__.return_value.stream.call_args
    assert kwargs["headers"]["Host"] == "xn--bcher-kva.de:8443"
    assert kwargs["extensions"] == {"sni_hostname": "xn--bcher-kva.de"}
    kwargs["headers"]["Host"].encode("ascii")


def test_pin_prefers_ipv4_over_an_earlier_ipv6_record():
    infos = [(socket.AF_INET6, 1, 6, "", ("2001:4860::1", 443, 0, 0)), (socket.AF_INET, 1, 6, "", ("8.8.8.8", 443))]
    with patch("src.services.notifications.socket.getaddrinfo", return_value=infos):
        assert notifications._resolve_public_ip(HOOK) == "8.8.8.8"


def test_post_brackets_ipv6_pins():
    client_cm = _client_cm(200)
    with patch("src.services.notifications.httpx.AsyncClient", return_value=client_cm):
        notifications._post("https://hooks.example.com/x", "2001:4860::1", b"{}", {})
    assert client_cm.__aenter__.return_value.stream.call_args.args[1] == "https://[2001:4860::1]/x"


def test_test_send_is_rate_limited_per_org(db, acme):
    client = _client(db, acme["admin"])
    dest_id = _create(client).json()["id"]
    with _public_dns(), patch("src.services.notifications._post", return_value=(200, True)):
        codes = [client.post(f"/orgs/acme/notification-destinations/{dest_id}/test").status_code for _ in range(6)]
    assert codes == [200] * 5 + [429]


# --- payloads / signing ---

def test_payload_shapes_per_kind():
    assert notifications.build_payload("slack", "score_drop", "hi", {}) == {"text": "hi"}
    teams = notifications.build_payload("teams", "score_drop", "hi", {})
    assert teams["attachments"][0]["content"]["body"][0]["text"] == "hi"
    generic = notifications.build_payload("generic", "score_drop", "hi", {"a": 1})
    assert generic["event"] == "score_drop" and generic["data"] == {"a": 1}


def test_signature_is_hmac_sha256_hex_of_the_body():
    body = b'{"x":1}'
    expected = hmac.new(b"s3cret", b"1700000000." + body, hashlib.sha256).hexdigest()
    assert notifications.sign("s3cret", body, "1700000000") == "sha256=" + expected
    assert notifications.sign("s3cret", body, "1700000001") != "sha256=" + expected  # timestamp is covered


# --- CRUD ---

def test_create_stores_encrypted_url_and_never_returns_it(db, acme):
    resp = _create(_client(db, acme["admin"]), secret="topsecret", kind="generic")

    assert resp.status_code == 201
    body = resp.json()
    assert "url" not in body and "secret" not in body and "encrypted_url" not in body
    assert body["signed"] is True and body["events"] == ["score_drop"] and body["min_score_drop"] == 10
    row = db.get(NotificationDestination, body["id"])
    assert HOOK not in row.encrypted_url and row.encrypted_url.startswith("v2:")
    assert "topsecret" not in (row.encrypted_secret or "")
    log = db.query(AuditLog).filter(AuditLog.action == "notification.destination_created").one()
    assert HOOK not in log.payload


def test_create_and_update_reject_a_blank_name_and_strip_surrounding_spaces(db, acme):
    client = _client(db, acme["admin"])
    assert _create(client, name="   ").status_code == 422
    created = _create(client, name="  alerts  ")
    assert created.status_code == 201 and created.json()["name"] == "alerts"
    url = f"/orgs/acme/notification-destinations/{created.json()['id']}"
    assert client.patch(url, json={"name": "   "}).status_code == 422
    patched = client.patch(url, json={"name": "  renamed  "})
    assert patched.status_code == 200 and patched.json()["name"] == "renamed"


def test_create_requires_admin(db, acme):
    assert _create(_client(db, acme["member"])).status_code == 403


def test_create_rejects_unsafe_url_with_422(db, acme):
    client = _client(db, acme["admin"])
    resp = client.post("/orgs/acme/notification-destinations", json={"kind": "slack", "name": "x", "url": "http://hooks.slack.com/x"})
    assert resp.status_code == 422


def test_secret_is_only_kept_for_generic_destinations(db, acme):
    body = _create(_client(db, acme["admin"]), kind="slack", secret="ignored").json()
    assert body["signed"] is False


def test_create_rejects_an_empty_signing_secret_for_a_generic_destination(db, acme):
    client = _client(db, acme["admin"])
    resp = _create(client, kind="generic", secret="")
    assert resp.status_code == 422
    assert client.get("/orgs/acme/notification-destinations").json() == []


def test_destination_creation_takes_the_tenant_lock_before_counting(db, acme):
    # The cap is a read-then-insert: without a per-tenant lock two concurrent creates both read a count under it.
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    bind = db.get_bind()
    event.listen(bind, "before_cursor_execute", record)
    try:
        assert _create(_client(db, acme["admin"])).status_code == 201
    finally:
        event.remove(bind, "before_cursor_execute", record)

    lock = next(i for i, s in enumerate(statements) if "pg_advisory_xact_lock" in s and "notification_destinations" in s)
    count = next(i for i, s in enumerate(statements) if "FROM notification_destinations" in s)
    assert lock < count


def test_create_caps_destinations_per_org(db, acme):
    client = _client(db, acme["admin"])
    for i in range(10):
        assert _create(client, name=f"d{i}").status_code == 201
    assert _create(client, name="one-too-many").status_code == 409


def test_list_and_delete_are_scoped_to_the_org(db, acme):
    client = _client(db, acme["admin"])
    created = _create(client).json()
    assert [d["id"] for d in client.get("/orgs/acme/notification-destinations").json()] == [created["id"]]

    assert client.delete("/orgs/acme/notification-destinations/999999").status_code == 404
    assert client.delete(f"/orgs/acme/notification-destinations/{created['id']}").status_code == 204
    assert client.get("/orgs/acme/notification-destinations").json() == []
    assert db.query(AuditLog).filter(AuditLog.action == "notification.destination_deleted").count() == 1


# --- test-send ---

def test_test_send_posts_signed_body_and_audits_without_the_url(db, acme):
    client = _client(db, acme["admin"])
    dest_id = _create(client, kind="generic", secret="topsecret").json()["id"]

    with _public_dns(), patch("src.services.notifications._post", return_value=(200, True)) as post:
        resp = client.post(f"/orgs/acme/notification-destinations/{dest_id}/test")

    assert resp.json() == {"ok": True, "detail": "Delivered"}
    url, ip, body, headers = post.call_args.args
    assert (url, ip) == (HOOK, "8.8.8.8")
    assert headers["X-Clevis-Signature"] == notifications.sign("topsecret", body, headers["X-Clevis-Timestamp"])
    log = db.query(AuditLog).filter(AuditLog.action == "notification.test_sent").one()
    assert HOOK not in log.payload


def test_test_send_failure_reports_a_reason_without_leaking_the_url(db, acme):
    client = _client(db, acme["admin"])
    dest_id = _create(client).json()["id"]

    with _public_dns(), patch(
        "src.services.notifications._post", side_effect=httpx.ConnectError(f"cannot reach {HOOK}")
    ):
        resp = client.post(f"/orgs/acme/notification-destinations/{dest_id}/test")

    assert resp.json() == {"ok": False, "detail": "Delivery failed; see the audit log"}
    assert "request failed" in db.query(AuditLog).filter(AuditLog.action == "notification.test_sent").one().payload


def test_test_send_non_2xx_is_a_failure(db, acme):
    client = _client(db, acme["admin"])
    dest_id = _create(client).json()["id"]
    with _public_dns(), patch("src.services.notifications._post", return_value=(404, False)):
        resp = client.post(f"/orgs/acme/notification-destinations/{dest_id}/test").json()
    # The target's status code is not echoed back (status-code oracle); it is only audit-logged.
    assert resp == {"ok": False, "detail": "Delivery failed; see the audit log"}
    assert "HTTP 404" in db.query(AuditLog).filter(AuditLog.action == "notification.test_sent").one().payload


def test_send_revalidates_the_url_at_delivery_time(db, acme):
    dest_id = _create(_client(db, acme["admin"])).json()["id"]
    dest = db.get(NotificationDestination, dest_id)
    # DNS now points at an internal address: the stored destination must be refused, not called.
    with patch("src.services.notifications.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("10.0.0.9", 443))]), patch(
        "src.services.notifications._post"
    ) as post:
        ok, detail = notifications.send(dest, "test", "hi")
    assert ok is False and "public address" in detail
    post.assert_not_called()


def _hanging_post(cancelled, hang_url=None):
    """A _post_async stand-in that never answers, like an endpoint dripping its headers (only for `hang_url`
    when given; every other URL answers 200 at once). Records that it was cancelled, i.e. that the in-flight
    request was torn down rather than left running."""
    async def post(url, ip, body, headers):
        if hang_url is None or url == hang_url:
            try:
                await anyio.sleep(30)
            except anyio.get_cancelled_exc_class():
                cancelled.append(url)
                raise
        return 200, True
    return post


def test_send_gives_up_on_an_endpoint_that_never_finishes_responding_and_cancels_the_request(db, acme):
    dest_id = _create(_client(db, acme["admin"])).json()["id"]
    dest = db.get(NotificationDestination, dest_id)
    cancelled = []
    threads_before = threading.active_count()
    with _public_dns(), patch.object(notifications, "_DELIVERY_DEADLINE_SECONDS", 0.2), patch(
        "src.services.notifications._post_async", side_effect=_hanging_post(cancelled)
    ):
        started = time.monotonic()
        assert notifications.send(dest, "test", "hi") == (False, "timed out")
        assert time.monotonic() - started < 5
    assert cancelled == [HOOK]  # torn down before send() returned, not abandoned in the background
    assert threading.active_count() <= threads_before  # and no worker thread was left behind


def test_a_slow_dns_lookup_counts_toward_the_delivery_deadline(db, acme):
    dest_id = _create(_client(db, acme["admin"])).json()["id"]
    dest = db.get(NotificationDestination, dest_id)
    release = threading.Event()

    def slow_lookup(*args, **kwargs):
        release.wait(5)
        return [(2, 1, 6, "", ("8.8.8.8", 443))]

    with patch("src.services.notifications.socket.getaddrinfo", side_effect=slow_lookup), patch.object(
        notifications, "_DELIVERY_DEADLINE_SECONDS", 0.2
    ), patch("src.services.notifications._post") as post:
        started = time.monotonic()
        assert notifications.send(dest, "test", "hi") == (False, "timed out")
        assert time.monotonic() - started < 2
        release.set()
    post.assert_not_called()


def test_stuck_dns_lookups_can_only_pin_a_bounded_number_of_threads(monkeypatch):
    release = threading.Event()
    calls: list[str] = []

    def stuck(url):
        calls.append(url)
        release.wait(5)
        return "8.8.8.8"

    monkeypatch.setattr(notifications, "_resolve_public_ip", stuck)
    monkeypatch.setattr(notifications, "_resolver_slots", threading.BoundedSemaphore(2))
    try:
        for _ in range(2):
            with pytest.raises(notifications.DeliveryTimeout):
                notifications._resolve_within("https://x.example/h", 0.05)
        # Both slots are still held by the stuck lookups: a third delivery gives up without starting another.
        with pytest.raises(notifications.DeliveryTimeout):
            notifications._resolve_within("https://x.example/h", 0.05)
        assert len(calls) == 2
    finally:
        release.set()
    time.sleep(0.2)  # the stuck lookups end and hand their slots back
    assert notifications._resolve_within("https://x.example/h", 1) == "8.8.8.8"


def test_a_thread_that_cannot_start_hands_its_resolver_slot_back(monkeypatch):
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(notifications, "_resolver_slots", slots)
    with patch("src.services.notifications.threading.Thread.start", side_effect=RuntimeError("no threads")):
        with pytest.raises(RuntimeError):
            notifications._resolve_within("https://x.example/h", 0.05)
    assert slots.acquire(blocking=False)  # the slot was released, not leaked


def test_the_post_gets_only_what_is_left_of_the_deadline_after_the_lookup(db, acme):
    dest_id = _create(_client(db, acme["admin"])).json()["id"]
    dest = db.get(NotificationDestination, dest_id)
    with _public_dns(), patch("src.services.notifications._post", return_value=(200, True)) as post:
        assert notifications.send(dest, "test", "hi") == (True, "HTTP 200")
    deadline = post.call_args.kwargs["deadline"]
    assert 0 < deadline <= notifications._DELIVERY_DEADLINE_SECONDS


def test_a_lookup_error_inside_the_deadline_is_still_reported_as_unsafe(db, acme):
    dest_id = _create(_client(db, acme["admin"])).json()["id"]
    dest = db.get(NotificationDestination, dest_id)
    with patch("src.services.notifications.socket.getaddrinfo", side_effect=socket.gaierror("no such host")):
        assert notifications.send(dest, "test", "hi") == (False, "destination host could not be resolved")


def test_send_still_maps_errors_raised_while_posting(db, acme):
    dest_id = _create(_client(db, acme["admin"])).json()["id"]
    dest = db.get(NotificationDestination, dest_id)
    with _public_dns(), patch(
        "src.services.notifications._post_async", side_effect=httpx.ReadTimeout("slow")
    ):
        assert notifications.send(dest, "test", "hi") == (False, "request failed")


def test_a_hanging_destination_does_not_stall_delivery_to_the_others(db, acme):
    client = _client(db, acme["admin"])
    other = "https://hooks.slack.com/services/T000/B000/OTHERSECRET"
    hung_id = _create(client, name="slow", events=["waiver_expired"]).json()["id"]
    ok_id = _create(client, name="fine", url=other, events=["waiver_expired"]).json()["id"]
    cancelled = []
    expired = [{"check_id": "branch_protection", "repos": ["api"], "owner": None, "reason": None}]
    with _public_dns(), patch.object(notifications, "_DELIVERY_DEADLINE_SECONDS", 0.2), patch(
        "src.services.notifications._post_async", side_effect=_hanging_post(cancelled, hang_url=HOOK)
    ):
        started = time.monotonic()
        notifications.notify_waiver_expired(db, acme["org"].tenant_id, "acme", expired)
        assert time.monotonic() - started < 5
    assert cancelled == [HOOK]

    results = {
        json.loads(log.payload)["destination_id"]: json.loads(log.payload)
        for log in db.query(AuditLog).filter(AuditLog.action == "notification.sent")
    }
    assert (results[hung_id]["ok"], results[hung_id]["detail"]) == (False, "timed out")
    assert (results[ok_id]["ok"], results[ok_id]["detail"]) == (True, "HTTP 200")
    hung = db.get(NotificationDestination, hung_id)
    db.refresh(hung)
    assert hung.last_error == "timed out"


# --- score drop ---

def _dest(db, org, *, events=("score_drop",), min_drop=10, enabled=True, kind="slack"):
    return notification_repo.create(
        db,
        tenant_id=org.tenant_id,
        kind=kind,
        name="n",
        encrypted_url="v2:x",
        events=list(events),
        min_score_drop=min_drop,
        enabled=enabled,
    )


def test_score_drop_notifies_only_matching_destinations_and_audits(db, acme):
    org = acme["org"]
    hit = _dest(db, org)
    _dest(db, org, min_drop=30)  # threshold not met
    _dest(db, org, enabled=False)
    _dest(db, org, events=())

    with patch("src.services.notifications.send", return_value=(True, "HTTP 200")) as send:
        notifications.notify_score_drop(db, org.tenant_id, "acme", previous=90, current=70)

    assert [c.args[0].id for c in send.call_args_list] == [hit.id]
    assert "dropped 20 points" in send.call_args.args[2]
    logs = db.query(AuditLog).filter(AuditLog.action == "notification.sent").all()
    assert len(logs) == 1 and json.loads(logs[0].payload)["ok"] is True


def test_no_notification_when_score_did_not_drop(db, acme):
    _dest(db, acme["org"])
    with patch("src.services.notifications.send") as send:
        notifications.notify_score_drop(db, acme["org"].tenant_id, "acme", previous=70, current=70)
        notifications.notify_score_drop(db, acme["org"].tenant_id, "acme", previous=70, current=95)
    send.assert_not_called()


def test_score_drop_respects_cooldown_and_releases_failed_claims(db, acme):
    org = acme["org"]
    dest = _dest(db, org)
    with patch("src.services.notifications.send", return_value=(True, "HTTP 200")) as send:
        notifications.notify_score_drop(db, org.tenant_id, "acme", previous=90, current=70)
        notifications.notify_score_drop(db, org.tenant_id, "acme", previous=90, current=60)  # inside cooldown
    assert send.call_count == 1

    dest.last_notified_at = datetime.now(timezone.utc) - notifications.ALERT_COOLDOWN - timedelta(minutes=1)
    db.commit()
    with patch("src.services.notifications.send", return_value=(False, "request failed")) as send:
        notifications.notify_score_drop(db, org.tenant_id, "acme", previous=90, current=70)
    assert send.call_count == 1
    db.refresh(dest)
    assert dest.last_notified_at is None  # failed delivery doesn't burn the cooldown


def test_delivery_health_tracks_failures_and_recovers(db, acme):
    org = acme["org"]
    dest = _dest(db, org, events=("sla_breach",))
    assert (dest.last_status, dest.consecutive_failures) == (None, 0)

    for expected in (1, 2):
        with patch("src.services.notifications.send", return_value=(False, "HTTP 404")):
            notifications._notify_event(db, org.tenant_id, "acme", "sla_breach", "t", {}, actor="system")
        db.refresh(dest)
        assert (dest.last_status, dest.last_error, dest.consecutive_failures) == ("failed", "HTTP 404", expected)
        assert dest.last_attempt_at is not None

    with patch("src.services.notifications.send", return_value=(True, "HTTP 200")):
        notifications._notify_event(db, org.tenant_id, "acme", "sla_breach", "t", {}, actor="system")
    db.refresh(dest)
    assert (dest.last_status, dest.last_error, dest.consecutive_failures) == ("ok", None, 0)


def test_score_drop_failure_is_recorded_on_the_destination(db, acme):
    org = acme["org"]
    dest = _dest(db, org)
    with patch("src.services.notifications.send", return_value=(False, "request failed")):
        notifications.notify_score_drop(db, org.tenant_id, "acme", previous=90, current=70)
    db.refresh(dest)
    assert (dest.last_status, dest.last_error, dest.consecutive_failures) == ("failed", "request failed", 1)


@pytest.mark.parametrize(
    ("func", "event", "args", "item"),
    [
        ("notify_automation_failed", "automation_failed", ("api",), {"workflow": "Build & <Test>", "message": "m"}),
        ("notify_stale_prs", "stale_pr_summary", ("Build & <Test>",), {"number": 4, "title": "t", "action": "commented"}),
        ("notify_new_critical_alerts", "new_critical_alert", (), {"repo": "Build & <Test>", "kind": "dependabot", "number": 3, "severity": "critical"}),
        ("notify_sla_breaches", "sla_breach", (), {"repo": "Build & <Test>", "number": 3, "severity": "high", "sla_days": 7}),
    ],
)
def test_only_chat_destinations_get_chat_escaped_names(db, acme, func, event, args, item):
    org = acme["org"]
    for kind in notifications.KINDS:
        _dest(db, org, events=(event,), kind=kind)
    with patch("src.services.notifications.send", return_value=(True, "HTTP 200")) as send:
        getattr(notifications, func)(db, org.tenant_id, "acme", *args, [item])
    sent = {c.args[0].kind: c.args[2] for c in send.call_args_list}
    assert sent.keys() == set(notifications.KINDS)
    for kind in ("slack", "teams"):
        assert "Build &amp; &lt;Test&gt;" in sent[kind]
    for kind in ("email", "generic"):
        assert "Build & <Test>" in sent[kind] and "&amp;" not in sent[kind] and "&lt;" not in sent[kind]


def test_plain_safe_flattens_and_caps_without_escaping():
    assert notifications._plain_safe("Build & <Test>\n  *x*") == "Build & <Test> *x*"
    assert notifications._plain_safe("a" * 100, limit=10) == "a" * 9 + "…"


def test_best_effort_wrapper_swallows_errors(db, acme):
    with patch("src.routers.analytics.notifications.notify_score_drop", side_effect=RuntimeError("boom")):
        _notify_score_drop_best_effort(db, acme["org"], 90, 50)  # must not raise


def test_settings_key_is_available_for_encryption():
    assert settings.job_secret_key.get_secret_value()


# --- persist_scan_and_alert (shared by the session and API-token scan paths) ---

def _chk(check_id, status="pass", **extra):
    return {"id": check_id, "title": check_id, "status": status, "value": {}, **extra}


def _result(score, checks, owner="acme"):
    return {"owner": owner, "score": score, "total_checks": len(checks), "failed_checks": 0, "checks": checks}


def _seed(db, org, score, checks, owner="acme"):
    scan_results_repo.insert(
        db, owner=owner, score=score, total_checks=len(checks), failed_checks=0, checks=checks, tenant_id=org.tenant_id
    )


def _run_persist(db, org, result):
    with patch("src.services.notifications.send", return_value=(True, "HTTP 200")) as send:
        persist_scan_and_alert(db, org, result, org.tenant_id)
    return send


def test_baseline_matches_owner_case_insensitively(db, acme):
    org = acme["org"]
    _dest(db, org)
    checks = [_chk("a"), _chk("b")]
    _seed(db, org, 90, checks, owner="ACME")  # stored by a scan typed in another casing
    assert _run_persist(db, org, _result(70, checks)).call_count == 1


@pytest.mark.parametrize("blob", ["{not json", '{"a": 1}', ""])
def test_unparseable_newest_scan_is_no_baseline_so_the_older_clean_one_is_used(db, acme, blob):
    org = acme["org"]
    _dest(db, org)
    checks = [_chk("a"), _chk("b")]
    _seed(db, org, 90, checks)
    db.add(ScanResult(owner="acme", score=95, total_checks=2, failed_checks=0, checks_json=blob, tenant_id=org.tenant_id))
    db.flush()
    assert _run_persist(db, org, _result(70, checks)).call_count == 1


def test_scan_with_no_score_is_stored_and_never_alerts(db, acme):
    org = acme["org"]
    _dest(db, org)
    checks = [_chk("a")]
    _seed(db, org, 90, checks)
    # An unscored scan (score None) follows a scored one: stored, but nothing to compare, so no alert.
    assert _run_persist(db, org, _result(None, checks)).call_count == 0
    assert scan_results_repo.latest_with_checks(db, "acme", org.tenant_id)["score"] is None
    # And the next scored scan has no numeric baseline either.
    assert _run_persist(db, org, _result(40, checks)).call_count == 0


def test_no_alert_when_either_scan_has_errored_checks(db, acme):
    org = acme["org"]
    _dest(db, org)
    _seed(db, org, 90, [_chk("a"), _chk("b")])
    assert _run_persist(db, org, _result(50, [_chk("a"), _chk("b", "error")])).call_count == 0


def test_drop_after_an_errored_scan_is_compared_with_the_last_clean_scan(db, acme):
    org = acme["org"]
    _dest(db, org)
    clean = [_chk("a"), _chk("b")]
    _seed(db, org, 90, clean)
    # B: a GitHub hiccup errors a check and lowers the score; intended: no alert
    assert _run_persist(db, org, _result(70, [_chk("a"), _chk("b", "error")])).call_count == 0
    # C: clean again and b really fails; B's errored b is bridged by A's pass, so the drop is reported
    dropped = [_chk("a"), _chk("b", "fail")]
    assert _run_persist(db, org, _result(50, dropped)).call_count == 1
    # D: unchanged, now compared with C: nothing new to report
    assert _run_persist(db, org, _result(50, dropped)).call_count == 0


def test_malformed_stored_checks_are_skipped_as_baseline_without_failing_the_scan(db, acme):
    org = acme["org"]
    _dest(db, org)
    clean = [_chk("a"), _chk("b")]
    _seed(db, org, 90, clean)
    _seed(db, org, 70, ["not-a-dict"])  # newest row has a non-dict check element
    assert _run_persist(db, org, _result(70, clean)).call_count == 1  # the malformed row is skipped: 90 -> 70


def test_without_a_clean_baseline_only_the_checks_both_scans_evaluated_count(db, acme):
    org = acme["org"]
    _dest(db, org)
    _seed(db, org, 90, [_chk("a"), _chk("b", "error")])
    assert _run_persist(db, org, _result(50, [_chk("a"), _chk("b", "fail")])).call_count == 0  # only b moved
    _seed(db, org, 90, [_chk("a"), _chk("b", "error")])
    assert _run_persist(db, org, _result(10, [_chk("a", "fail"), _chk("b", "error")])).call_count == 1


def test_no_alert_when_the_scored_check_set_changed(db, acme):
    org = acme["org"]
    _dest(db, org)
    _seed(db, org, 90, [_chk("a"), _chk("b")])
    now = [_chk("a"), _chk("b"), _chk("hygiene", "fail")]  # score_hygiene_checks toggled on
    assert _run_persist(db, org, _result(60, now)).call_count == 0
    # an unscored (informational) extra check doesn't change the basis
    _seed(db, org, 90, [_chk("a"), _chk("b")])
    now = [_chk("a"), _chk("b"), _chk("hygiene", "fail", scored=False)]
    assert _run_persist(db, org, _result(60, now)).call_count == 1


def test_unstamped_informational_checks_fall_back_to_unscored(db, acme):
    org = acme["org"]
    _dest(db, org)
    # legacy rows carry no ``scored`` stamp: informational ones are unscored, the rest scored
    _seed(db, org, 90, [_chk("a"), _chk("b")])
    now = [_chk("a"), _chk("b"), _chk("hygiene", "fail", informational=True)]
    assert _run_persist(db, org, _result(60, now)).call_count == 1
    # an unstamped non-informational extra check is scored, so the basis changed
    _seed(db, org, 90, [_chk("a"), _chk("b")])
    now = [_chk("a"), _chk("b"), _chk("extra", "fail")]
    assert _run_persist(db, org, _result(60, now)).call_count == 0


def test_explicit_scored_stamp_wins_over_informational(db, acme):
    org = acme["org"]
    _dest(db, org)
    # hygiene scoring on: an informational check stamped scored=True is part of the basis
    _seed(db, org, 90, [_chk("a"), _chk("h", informational=True, scored=True)])
    now = [_chk("a"), _chk("h", "fail", informational=True, scored=True)]
    assert _run_persist(db, org, _result(60, now)).call_count == 1
    _seed(db, org, 90, [_chk("a"), _chk("h", informational=True, scored=True)])
    now = [_chk("a"), _chk("h", "fail", informational=True, scored=False)]
    assert _run_persist(db, org, _result(60, now)).call_count == 0


def test_event_deltas_apply_to_the_stored_set_not_a_stale_copy(db, acme):
    client = _client(db, acme["admin"])
    dest_id = _create(client, events=["score_drop", "waiver_expired"]).json()["id"]
    url = f"/orgs/acme/notification-destinations/{dest_id}"

    # Another admin already removed waiver_expired; this admin's stale view still lists it.
    assert client.patch(url, json={"remove_events": ["waiver_expired"]}).status_code == 200
    body = client.patch(url, json={"add_events": ["automation_failed", "automation_failed"]}).json()
    assert body["events"] == ["score_drop", "automation_failed"]

    assert client.patch(url, json={"remove_events": ["score_drop"]}).json()["events"] == ["automation_failed"]
    assert client.patch(url, json={"events": ["score_drop"], "add_events": ["waiver_expired"]}).status_code == 422


def test_remove_secret_makes_a_signed_webhook_unsigned_and_is_audited(db, acme):
    client = _client(db, acme["admin"])
    dest_id = _create(client, kind="generic", secret="old-secret").json()["id"]
    url = f"/orgs/acme/notification-destinations/{dest_id}"
    assert client.get("/orgs/acme/notification-destinations").json()[0]["signed"] is True

    resp = client.patch(url, json={"remove_secret": True})

    assert resp.status_code == 200 and resp.json()["signed"] is False
    assert db.get(NotificationDestination, dest_id).encrypted_secret is None
    log = db.query(AuditLog).filter(AuditLog.action == "notification.destination_updated").one()
    assert json.loads(log.payload)["changed"] == ["secret_removed"]
    # Already unsigned: a repeat is a no-op, not an error.
    assert client.patch(url, json={"remove_secret": True}).json()["signed"] is False


def test_remove_secret_is_refused_with_a_new_secret_or_on_a_non_generic_destination(db, acme):
    client = _client(db, acme["admin"])
    generic = _create(client, kind="generic", secret="s").json()["id"]
    slack = _create(client, kind="slack").json()["id"]
    assert client.patch(f"/orgs/acme/notification-destinations/{generic}", json={"remove_secret": True, "secret": "n"}).status_code == 422
    assert client.patch(f"/orgs/acme/notification-destinations/{slack}", json={"remove_secret": True}).status_code == 422
    assert client.patch(f"/orgs/acme/notification-destinations/{slack}", json={"remove_secret": False}).status_code == 200


def _mark_failing(db, dest_id, times=3):
    for _ in range(times):
        notification_repo.record_delivery(db, dest_id, False, "HTTP 404")


@pytest.mark.parametrize(
    "patch_body,start_enabled,resets",
    [
        ({"url": HOOK + "2"}, True, True),
        ({"secret": "new-secret"}, True, True),
        ({"enabled": True}, False, True),
        ({"name": "renamed"}, True, False),
        ({"name": "renamed", "url": HOOK, "secret": "old-secret"}, True, False),  # same target resubmitted
        ({"enabled": True}, True, False),  # already on: nothing was fixed
    ],
)
def test_editing_the_target_or_re_enabling_clears_the_failure_status(db, acme, patch_body, start_enabled, resets):
    client = _client(db, acme["admin"])
    dest_id = _create(client, kind="generic", secret="old-secret").json()["id"]
    dest = db.get(NotificationDestination, dest_id)
    dest.enabled = start_enabled
    db.commit()
    _mark_failing(db, dest_id)
    with _public_dns():
        assert client.patch(f"/orgs/acme/notification-destinations/{dest_id}", json=patch_body).status_code == 200
    db.refresh(dest)
    state = (dest.last_status, dest.last_error, dest.consecutive_failures)
    assert state == ((None, None, 0) if resets else ("failed", "HTTP 404", 3))


def test_a_host_that_cannot_be_idna_encoded_is_refused_when_the_destination_is_saved_not_at_every_delivery():
    """#1323: the Host header and SNI are sent in punycode; a label over 63 characters cannot be encoded, and would
    otherwise be accepted now and fail every delivery with an "internal error"."""
    with pytest.raises(notifications.UnsafeDestinationURL, match="not valid"):
        notifications.validate_destination_url("https://" + "a" * 64 + ".example.com/hook")


# --- delivery history and resend (#1737) ---

def _failed_score_drop(db, org, dest):
    with patch("src.services.notifications.send", return_value=(False, "HTTP 500")):
        notifications.notify_score_drop(db, org.tenant_id, "acme", previous=90, current=70)
    rows = db.query(AuditLog).filter(AuditLog.action == "notification.sent").order_by(AuditLog.id.desc()).all()
    return next(r for r in rows if json.loads(r.payload)["destination_id"] == dest.id)


def test_a_delivery_audit_row_keeps_the_exact_message(db, acme):
    dest = _dest(db, acme["org"])
    row = _failed_score_drop(db, acme["org"], dest)
    message = json.loads(row.payload)["message"]
    assert message["text"].startswith("Clevis: security score for acme dropped 20 points")
    assert message["data"] == {"org": "acme", "previous": 90, "current": 70}


def test_an_oversized_message_is_stored_without_its_data_and_cannot_be_replayed(db, acme):
    dest = _dest(db, acme["org"])
    payload = notifications.sent_payload(dest, "x", False, "d", "t", {"blob": "y" * 5000})
    assert payload["message"] == {"text": "t", "truncated": True}


def test_history_lists_attempts_newest_first_for_this_destination_only(db, acme):
    org = acme["org"]
    mine, other = _dest(db, org), _dest(db, org)
    _failed_score_drop(db, org, mine)
    client = _client(db, acme["admin"])
    rows = client.get(f"/orgs/acme/notification-destinations/{mine.id}/deliveries").json()
    # both destinations were messaged by the same drop; each sees only its own row
    assert len(rows) == 1 and rows[0]["ok"] is False and rows[0]["can_resend"] is True and rows[0]["event"] == "score_drop"
    assert len(client.get(f"/orgs/acme/notification-destinations/{other.id}/deliveries").json()) == 1
    assert _client(db, acme["member"]).get(f"/orgs/acme/notification-destinations/{mine.id}/deliveries").status_code == 403


def test_resend_replays_the_stored_message_and_audits_it(db, acme):
    org = acme["org"]
    dest = _dest(db, org)
    row = _failed_score_drop(db, org, dest)
    client = _client(db, acme["admin"])
    with patch("src.services.notifications.send", return_value=(True, "HTTP 200")) as send:
        resp = client.post(f"/orgs/acme/notification-destinations/{dest.id}/deliveries/{row.id}/resend")
    assert resp.json() == {"ok": True, "detail": "Delivered"}
    assert send.call_args.args[1:4] == ("score_drop", json.loads(row.payload)["message"]["text"], {"org": "acme", "previous": 90, "current": 70})
    newest = db.query(AuditLog).filter(AuditLog.action == "notification.sent").order_by(AuditLog.id.desc()).first()
    payload = json.loads(newest.payload)
    assert payload["resend_of"] == row.id and payload["ok"] is True and newest.actor == acme["admin"].email
    # a successful delivery has nothing left to resend
    assert client.post(f"/orgs/acme/notification-destinations/{dest.id}/deliveries/{newest.id}/resend").status_code == 409


def test_resend_refuses_rows_it_cannot_replay_or_that_belong_elsewhere(db, acme):
    org = acme["org"]
    dest, other = _dest(db, org), _dest(db, org)
    row = _failed_score_drop(db, org, dest)
    client = _client(db, acme["admin"])
    assert client.post(f"/orgs/acme/notification-destinations/{other.id}/deliveries/{row.id}/resend").status_code == 404
    assert client.post(f"/orgs/acme/notification-destinations/{dest.id}/deliveries/999999/resend").status_code == 404
    old = AuditLog(actor="system", action="notification.sent", target="acme", tenant_id=org.tenant_id,
                   payload=json.dumps({"destination_id": dest.id, "kind": "slack", "event": "score_drop", "ok": False, "detail": "x"}))
    db.add(old)
    db.commit()
    assert client.post(f"/orgs/acme/notification-destinations/{dest.id}/deliveries/{old.id}/resend").status_code == 409
    assert _client(db, acme["member"]).post(f"/orgs/acme/notification-destinations/{dest.id}/deliveries/{row.id}/resend").status_code == 403


def test_resend_is_rate_limited_and_re_checks_the_url(db, acme):
    org = acme["org"]
    dest = _dest(db, org)
    row = _failed_score_drop(db, org, dest)
    client = _client(db, acme["admin"])
    # the stored ciphertext is not a real URL, so the real send fails closed instead of reaching anything
    resp = client.post(f"/orgs/acme/notification-destinations/{dest.id}/deliveries/{row.id}/resend")
    assert resp.status_code == 200 and resp.json()["ok"] is False
    codes = [client.post(f"/orgs/acme/notification-destinations/{dest.id}/deliveries/{row.id}/resend").status_code for _ in range(11)]
    assert 429 in codes


def test_a_failed_scheduled_automation_reaches_automation_failed_destinations(db, acme):
    org = acme["org"]
    hit = _dest(db, org, events=("automation_failed",))
    _dest(db, org, events=("score_drop",))
    with patch("src.services.notifications.send", return_value=(True, "HTTP 200")) as send:
        notifications.notify_scheduled_automation_failed(
            db, org.tenant_id, "acme", "PR nudge", 3, "NoGitHubTokenAvailable", actor="system:pr_nudge"
        )
    assert [c.args[0].id for c in send.call_args_list] == [hit.id]
    assert "PR nudge has failed 3 times" in send.call_args.args[2] and "NoGitHubTokenAvailable" in send.call_args.args[2]


def test_a_long_automation_failure_reason_reaches_the_message_whole(db, acme):
    org = acme["org"]
    _dest(db, org, events=("automation_failed",))
    reason = "A GitHub App installation exists for 'acme' but minting a token for it failed. It may need to be reinstalled"
    with patch("src.services.notifications.send", return_value=(True, "HTTP 200")) as send:
        notifications.notify_scheduled_automation_failed(db, org.tenant_id, "acme", "PR nudge", 1, reason, actor="system:pr_nudge")
    assert reason in send.call_args.args[2]


# --- auto-pause after repeated failures (#1408) ---------------------------------------------------------------------


def _fail_n_times(db, org, n):
    for _ in range(n):
        with patch("src.services.notifications.send", return_value=(False, "HTTP 404")):
            notifications.notify_waiver_expired(
                db, org.tenant_id, "acme", [{"check_id": "c", "repos": None, "owner": "o", "reason": "r"}]
            )
        db.expire_all()


def test_a_destination_is_paused_on_the_tenth_failed_send_in_a_row(db, acme):
    org = acme["org"]
    dest = _dest(db, org, events=("waiver_expired",))

    _fail_n_times(db, org, notifications.PAUSE_AFTER_FAILURES - 1)
    assert db.get(NotificationDestination, dest.id).enabled is True

    _fail_n_times(db, org, 1)
    paused = db.get(NotificationDestination, dest.id)
    assert (paused.enabled, paused.last_status, paused.consecutive_failures) == (False, "paused", 10)
    assert paused.last_error == "HTTP 404"
    rows = db.query(AuditLog).filter(AuditLog.action == "notification.destination_paused").all()
    assert len(rows) == 1 and json.loads(rows[0].payload)["destination_id"] == dest.id

    with patch("src.services.notifications.send") as send:  # paused: no more outbound calls or audit noise
        notifications.notify_waiver_expired(db, org.tenant_id, "acme", [{"check_id": "c", "repos": None, "owner": "o", "reason": "r"}])
    send.assert_not_called()


def test_a_success_resets_the_streak_so_a_flaky_destination_is_not_paused(db, acme):
    org = acme["org"]
    dest = _dest(db, org, events=("waiver_expired",))
    _fail_n_times(db, org, 9)
    with patch("src.services.notifications.send", return_value=(True, "HTTP 200")):
        notifications.notify_waiver_expired(db, org.tenant_id, "acme", [{"check_id": "c", "repos": None, "owner": "o", "reason": "r"}])
    db.expire_all()
    _fail_n_times(db, org, 9)

    assert db.get(NotificationDestination, dest.id).enabled is True


def test_only_one_of_several_concurrent_failures_announces_the_pause(db, acme):
    dest = _dest(db, acme["org"], events=("waiver_expired",))
    db.query(NotificationDestination).filter(NotificationDestination.id == dest.id).update({"consecutive_failures": 12})
    db.commit()

    assert notification_repo.pause_if_failing(db, dest.id, 10) == 12  # the count it actually paused at
    assert notification_repo.pause_if_failing(db, dest.id, 10) is None


def test_a_paused_destination_keeps_its_marker_through_later_sends_and_a_url_change(db, acme):
    admin = _client(db, acme["admin"])
    dest_id = _create(admin, events=["waiver_expired"]).json()["id"]
    _fail_n_times(db, acme["org"], 10)

    notification_repo.record_delivery(db, dest_id, True, "HTTP 200")  # a test send, or one already in flight
    notification_repo.record_delivery(db, dest_id, False, "HTTP 500")
    row = db.query(NotificationDestination).filter(NotificationDestination.id == dest_id).one()
    db.refresh(row)
    assert (row.last_status, row.enabled, row.consecutive_failures) == ("paused", False, 10)
    assert row.last_error != "HTTP 500"

    with _public_dns():
        out = admin.patch(f"/orgs/acme/notification-destinations/{dest_id}", json={"url": HOOK + "X"}).json()
    assert (out["enabled"], out["last_status"]) == (False, "paused")


def test_re_enabling_a_paused_destination_clears_its_failure_state(db, acme):
    org = acme["org"]
    dest = _dest(db, org, events=("waiver_expired",))
    _fail_n_times(db, org, 10)
    admin = _client(db, acme["admin"])

    out = admin.patch(f"/orgs/acme/notification-destinations/{dest.id}", json={"enabled": True}).json()

    assert (out["enabled"], out["last_status"], out["consecutive_failures"]) == (True, None, 0)



def _alert_of(kind, severity, repo="acme/api", number=1):
    return {"repo": repo, "kind": kind, "severity": severity, "number": number}


_FEED = "http://ui.test/notifications?org=acme&kind=critical_alert&unread=1"
_BURNDOWN = "http://ui.test/security/burndown?org=acme&kind=all"
_REPO_SECRETS = "https://github.com/acme/api/security/secret-scanning"
_ORG_SECRETS = "https://github.com/orgs/acme/security/alerts/secret-scanning"


@pytest.mark.parametrize(
    ("alerts", "review"),
    [
        ([_alert_of("dependabot", "critical"), _alert_of("code_scanning", "critical")], _FEED),
        ([_alert_of("dependabot", "high")], _BURNDOWN),
        ([_alert_of("dependabot", "critical"), _alert_of("code_scanning", "high")], _BURNDOWN),
        ([_alert_of("secret_scanning", None), _alert_of("secret_scanning", None, number=2)], _REPO_SECRETS),
        ([_alert_of("secret_scanning", None), _alert_of("secret_scanning", None, repo="acme/web")], _ORG_SECRETS),
        ([_alert_of("dependabot", "high"), _alert_of("secret_scanning", None)], f"{_BURNDOWN} and {_REPO_SECRETS}"),
        ([_alert_of("dependabot", "critical"), _alert_of("secret_scanning", None)], f"{_FEED} and {_REPO_SECRETS}"),
    ],
    ids=["all-critical", "high", "critical-and-high", "secrets-one-repo", "secrets-two-repos", "high-and-secret", "critical-and-secret"],
)
def test_the_alert_message_links_to_pages_that_list_the_alerts_it_names(monkeypatch, alerts, review):
    """#2202: high and secret scanning alerts are not in the feed the message used to link to."""
    monkeypatch.setattr(settings, "cors_origins", ["http://ui.test"])
    monkeypatch.setattr(settings, "github_api_base", "https://api.github.com")
    with patch("src.services.notifications._notify_event") as notify:
        notifications.notify_new_critical_alerts(None, 1, "acme", alerts)
    assert notify.call_args.args[4].endswith(f". Review: {review}")


def test_manual_test_and_resend_failures_do_not_advance_auto_pause_but_success_resets_it(db, acme):
    org = acme["org"]
    dest = _dest(db, org, events=("waiver_expired", "score_drop"))
    admin = _client(db, acme["admin"])

    with patch("src.routers.notifications.check_account_rate_limit"), patch(
        "src.services.notifications.send", return_value=(False, "HTTP 404")
    ):
        for _ in range(notifications.PAUSE_AFTER_FAILURES + 2):
            resp = admin.post(f"/orgs/acme/notification-destinations/{dest.id}/test")
            assert resp.status_code == 200 and resp.json()["ok"] is False

    db.expire_all()
    row = db.get(NotificationDestination, dest.id)
    assert (row.enabled, row.last_status, row.consecutive_failures) == (True, "failed", 0)
    assert row.last_error == "HTTP 404"

    failed_alert = _failed_score_drop(db, org, dest)
    db.expire_all()
    assert db.get(NotificationDestination, dest.id).consecutive_failures == 1

    with patch("src.routers.notifications.check_account_rate_limit"), patch(
        "src.services.notifications.send", return_value=(False, "HTTP 502")
    ):
        resp = admin.post(f"/orgs/acme/notification-destinations/{dest.id}/deliveries/{failed_alert.id}/resend")
        assert resp.status_code == 200 and resp.json()["ok"] is False

    db.expire_all()
    row = db.get(NotificationDestination, dest.id)
    assert (row.enabled, row.last_status, row.consecutive_failures) == (True, "failed", 1)
    assert row.last_error == "HTTP 502"

    # A successful manual Test still resets the real failure streak.
    with patch("src.routers.notifications.check_account_rate_limit"), patch(
        "src.services.notifications.send", return_value=(True, "HTTP 200")
    ):
        resp = admin.post(f"/orgs/acme/notification-destinations/{dest.id}/test")
        assert resp.status_code == 200 and resp.json()["ok"] is True

    db.expire_all()
    row = db.get(NotificationDestination, dest.id)
    assert (row.enabled, row.last_status, row.consecutive_failures, row.last_error) == (True, "ok", 0, None)

    # Real alert-send failures still pause at the tenth in a row even with failed Test clicks in between.
    _fail_n_times(db, org, notifications.PAUSE_AFTER_FAILURES - 1)
    with patch("src.routers.notifications.check_account_rate_limit"), patch(
        "src.services.notifications.send", return_value=(False, "HTTP 404")
    ):
        admin.post(f"/orgs/acme/notification-destinations/{dest.id}/test")
    db.expire_all()
    assert (db.get(NotificationDestination, dest.id).enabled, db.get(NotificationDestination, dest.id).consecutive_failures) == (True, 9)

    _fail_n_times(db, org, 1)
    db.expire_all()
    paused = db.get(NotificationDestination, dest.id)
    assert (paused.enabled, paused.last_status, paused.consecutive_failures) == (False, "paused", 10)

